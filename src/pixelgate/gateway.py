"""网关：凭据 helper、只连回环网关的传输守卫、两种请求、响应与额度响应头的解析、拉起。

出站的路径上有三道互相独立的约束。一是配置只接受回环的 `base_url`
（`config.gateway_port`）；二是传输层的 `GuardedTransport` 在建立连接之前核对协议、
主机、端口与路径，别的目标一律 `target_denied`；三是客户端不读环境里的代理与
`OPENAI_*` 变量、不跟随重定向、不自动重试。

一个 `Gateway` 在构造时经 helper 取一次 client key、构造一次客户端；构造期间摘掉会被
客户端读走的环境变量，构造完成即放回。此后它可以被多个线程同时调用 `send`，`send` 不改写
进程的环境，每次请求的状态（读到的字节数、响应头）都只留在这一次调用里。
"""

import base64
import binascii
import contextlib
import logging
import os
import re
import subprocess
import threading
from collections.abc import Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast

import httpx2
import openai
from openai.types import ImagesResponse

from pixelgate.config import GATEWAY_HOST, GATEWAY_SCHEME, Config
from pixelgate.errors import ErrorCategory, PixelgateError

logger = logging.getLogger(__name__)

HELPER_TIMEOUT_SECONDS = 5.0
REQUEST_TIMEOUT_SECONDS = 600.0
RESPONSE_MAX_BYTES = 64 * 1024 * 1024
#: 拉起网关的命令最多运行多久，取一个足够网关启动的上限。
START_TIMEOUT_SECONDS = 60.0

GENERATIONS_PATH = "/v1/images/generations"
EDITS_PATH = "/v1/images/edits"
IMAGE_PATHS = (GENERATIONS_PATH, EDITS_PATH)

#: 构造客户端时摘掉的环境变量：前六个会被 SDK 读走，其中组织与项目两个会变成请求头发给
#: 网关；其余八个会让 HTTP 客户端走代理。
CLEARED_ENV_VARS = (
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
    "OPENAI_CUSTOM_HEADERS",
    "OPENAI_ORG_ID",
    "OPENAI_PROJECT_ID",
    "OPENAI_WEBHOOK_SECRET",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

#: 建立连接的阶段就失败的传输异常，请求一个字节都没有发出。
CONNECT_FAILURES = (
    httpx2.ConnectError,
    httpx2.ProxyError,
    httpx2.UnsupportedProtocol,
)

#: 上游给出请求编号的响应头，按先后取第一个有值的。
REQUEST_ID_HEADERS = (
    "x-codex-imagegen-request-id",
    "x-oai-request-id",
    "x-request-id",
)

_KEY_RE = re.compile(r"[0-9a-f]{64}")
#: helper 的错误输出只记这么多个字符。
_STDERR_KEEP = 200
#: 摘除环境变量的窗口只许一个构造者进入，几个 `Gateway` 同时构造时不互相放回错的值。
_ENV_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True)
class QuotaReading:
    """一次响应带回的窗口读数。

    `reset_at` 是秒级的时间戳；`credits_balance` 是响应头的原文，空串记 None；
    `observed_at` 是读到的时刻，ISO 8601 UTC。
    """

    used_percent: int
    window_minutes: int
    reset_at: int
    active_limit: str | None
    has_credits: bool | None
    credits_balance: str | None
    observed_at: str


@dataclass(frozen=True, slots=True)
class InputImage:
    """一张随修改请求发出的输入图。"""

    name: str
    data: bytes
    mime: str


@dataclass(frozen=True, slots=True)
class ImageResult:
    """一次请求的结果：base64 解出的图片字节与上游给出的事实，缺失的值是 None。"""

    data: bytes
    upstream_size: str | None
    upstream_quality: str | None
    background: str | None
    input_tokens: int | None
    output_tokens: int | None
    request_id: str | None
    quota: QuotaReading | None


class _CountingStream(httpx2.SyncByteStream):
    """边转发响应体边累计字节数，超出上限立刻中止；计数只属于这一个响应。"""

    def __init__(self, stream: httpx2.SyncByteStream, max_bytes: int) -> None:
        """包住内层的字节流，记下这个响应的字节上限。"""
        self._stream = stream
        self._max_bytes = max_bytes

    def __iter__(self) -> Iterator[bytes]:
        """逐块转发响应体；累计的字节数超过上限时抛 `response_too_large`。"""
        total = 0
        for chunk in self._stream:
            total += len(chunk)
            if total > self._max_bytes:
                raise PixelgateError(ErrorCategory.RESPONSE_TOO_LARGE)
            yield chunk

    def close(self) -> None:
        """关闭内层的字节流。"""
        self._stream.close()


class GuardedTransport(httpx2.BaseTransport):
    """只放行配置里那个回环地址的两个图像端点，并限制响应体的字节数。

    核对发生在建立连接之前，被拒的目标连 TCP 连接都不会建立。本类没有随请求变化的状态，
    可以被多个线程同时使用。

    字节上限计数的是传输层吐出的字节，即解压之前的体积；`Gateway` 的客户端声明
    `Accept-Encoding: identity`，网关因此不压缩响应，计数的就是响应体实际的体积。

    参数
    ----------
    port : int
        配置里网关的端口。
    inner : httpx2.BaseTransport | None
        真正发出请求的传输，缺省是不读环境、不重试的 HTTP 传输。
    max_bytes : int | None
        响应体的字节上限，缺省取 `RESPONSE_MAX_BYTES`。
    """

    def __init__(
        self,
        port: int,
        *,
        inner: httpx2.BaseTransport | None = None,
        max_bytes: int | None = None,
    ) -> None:
        """记下放行的端口与字节上限，没有给出内层传输时建立缺省的一个。"""
        self.port = port
        self.max_bytes = RESPONSE_MAX_BYTES if max_bytes is None else max_bytes
        self._inner = (
            inner
            if inner is not None
            else httpx2.HTTPTransport(trust_env=False, retries=0)
        )

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        """核对目标之后转发请求，返回的响应体带字节计数。"""
        self._check_target(request.url)
        response = self._inner.handle_request(request)
        # 同步传输返回的一定是同步字节流，这里只收窄静态类型。
        stream = cast("httpx2.SyncByteStream", response.stream)
        return httpx2.Response(
            response.status_code,
            headers=response.headers,
            stream=_CountingStream(stream, self.max_bytes),
            request=request,
            extensions=response.extensions,
        )

    def close(self) -> None:
        """关闭内层的传输。"""
        self._inner.close()

    def _check_target(self, url: httpx2.URL) -> None:
        """协议、主机、端口与路径都相符时放行，否则抛 `target_denied`。"""
        allowed = (
            url.scheme == GATEWAY_SCHEME
            and url.host == GATEWAY_HOST
            and url.port == self.port
            and url.path in IMAGE_PATHS
        )
        if not allowed:
            raise PixelgateError(ErrorCategory.TARGET_DENIED, detail=url.path)


class Gateway:
    """一批任务共用的网关客户端。

    参数
    ----------
    config : Config
        配置。
    timeout : float
        单个请求的超时，秒。

    说明
    ----------
    构造时经 helper 取一次 client key，并在摘除环境变量的窗口里构造客户端；所以构造要在
    并行的线程启动之前完成。之后的 `send` 可以在多个线程里同时调用。

    异常
    ----------
    PixelgateError
        构造时 helper 失败，记 `auth_helper_failed`。
    """

    def __init__(
        self, config: Config, *, timeout: float = REQUEST_TIMEOUT_SECONDS
    ) -> None:
        """经 helper 取一次 client key，在摘除环境变量的窗口里构造两个客户端。"""
        self._config = config
        api_key = read_client_key(config)
        transport = GuardedTransport(config.port)
        # 两个客户端都在摘除的窗口里构造：代理变量只影响 HTTP 客户端，在窗口外构造它，
        # 摘除就不起作用。起主要作用的是 trust_env=False 与自带的传输，窗口是第二道。
        with _without_env(CLEARED_ENV_VARS):
            http_client = httpx2.Client(
                trust_env=False,
                follow_redirects=False,
                headers={"Accept-Encoding": "identity"},
                transport=transport,
                timeout=timeout,
            )
            self._api = openai.OpenAI(
                base_url=config.base_url,
                api_key=api_key,
                max_retries=0,
                timeout=timeout,
                http_client=http_client,
            )

    def send(
        self, *, prompt: str, transparent: bool, images: Sequence[InputImage]
    ) -> ImageResult:
        """发出一次请求，只发一次，不重发。

        没有输入图时发往生成端点，有输入图时发往修改端点，`images` 的次序就是发出的
        次序，父图应排在第一张。除输入图之外，请求只带型号名、提示词，要求透明时另带
        `background`。

        参数
        ----------
        prompt : str
            合成之后的提示词。
        transparent : bool
            是否要求透明背景。
        images : Sequence[InputImage]
            输入图，可以为空。

        返回
        ----------
        ImageResult
            图片的字节与上游给出的事实。

        异常
        ----------
        PixelgateError
            `target_denied`、`gateway_unreachable`（请求没有发出），`upstream_interrupted`、
            `timeout`、`response_too_large`（请求已经发出，结果未知），`upstream_error`
            （带状态码）、`upstream_no_image`、`upstream_bad_image`。
        """
        background = "transparent" if transparent else openai.omit
        try:
            if images:
                raw = self._api.images.with_raw_response.edit(
                    image=[(item.name, item.data, item.mime) for item in images],
                    prompt=prompt,
                    model=self._config.model,
                    background=background,
                )
            else:
                raw = self._api.images.with_raw_response.generate(
                    prompt=prompt,
                    model=self._config.model,
                    background=background,
                )
            response = raw.parse()
        except openai.APITimeoutError:
            raise PixelgateError(ErrorCategory.TIMEOUT) from None
        except openai.APIStatusError as err:
            raise PixelgateError(
                ErrorCategory.UPSTREAM_ERROR,
                detail=f"状态码 {err.status_code}",
                http_status=err.status_code,
            ) from None
        except openai.APIConnectionError as err:
            raise _connection_error(err) from err
        except openai.APIError:
            raise PixelgateError(ErrorCategory.UPSTREAM_NO_IMAGE) from None
        return _result_of(response, raw.headers)

    def start(self) -> bool:
        """运行配置里的 `gateway_start_command` 一次。

        返回
        ----------
        bool
            命令运行并以 0 退出时为真；没有配置、无法运行、超时或者退出码不是 0 时为假，
            后三种情形记日志。
        """
        command = self._config.gateway_start_command
        if not command:
            return False
        try:
            completed = subprocess.run(
                list(command),
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=START_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as err:
            logger.warning(
                "网关的拉起命令无法运行（%s）", type(err).__name__, exc_info=True
            )
            return False
        if completed.returncode != 0:
            logger.warning("网关的拉起命令以退出码 %s 结束", completed.returncode)
            return False
        return True

    def close(self) -> None:
        """关闭客户端与它的连接。"""
        self._api.close()


def _now() -> str:
    """当前时刻的 ISO 8601 UTC 表示，秒精度。"""
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _log_helper_failure(reason: str, stderr: bytes) -> None:
    """记 helper 的失败摘要；形似 key 的片段先抹掉再截断。"""
    text = stderr.decode("utf-8", errors="replace")
    # 先在全文上脱敏再截断：反过来时，跨过截断点的 key 不足 64 位，匹配不上。
    summary = _KEY_RE.sub("<redacted>", text)[:_STDERR_KEEP]
    logger.error("凭据 helper 失败：%s，错误输出：%s", reason, summary)


@contextlib.contextmanager
def _without_env(names: tuple[str, ...]) -> Generator[None]:
    """临时摘掉指定的环境变量，退出时原样放回。"""
    with _ENV_LOCK:
        saved = {name: os.environ[name] for name in names if name in os.environ}
        for name in saved:
            del os.environ[name]
        try:
            yield
        finally:
            os.environ.update(saved)


def _connection_error(err: openai.APIConnectionError) -> PixelgateError:
    """把连接层的异常还原成错误类别。

    传输守卫与字节上限在传输层抛 `PixelgateError`，SDK 把它包成 `APIConnectionError`，
    所以先顺着异常链找回原来的类别。找不到时：建立连接时失败记 `gateway_unreachable`；
    请求发出之后的读写或协议中断记 `upstream_interrupted`，分不清的也记它，因为把“上游
    可能已经出图”误报成“没有发出”的代价更大。
    """
    cause: BaseException | None = err.__cause__
    while cause is not None:
        if isinstance(cause, PixelgateError):
            return cause
        if isinstance(cause, CONNECT_FAILURES):
            return PixelgateError(ErrorCategory.GATEWAY_UNREACHABLE)
        cause = cause.__cause__
    return PixelgateError(ErrorCategory.UPSTREAM_INTERRUPTED)


def _optional_int(value: object) -> int | None:
    return value if isinstance(value, int) else None


def _optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _request_id(headers: Mapping[str, str]) -> str | None:
    """按 `REQUEST_ID_HEADERS` 的先后取第一个有值的请求编号，都没有时为 None。"""
    lowered = {name.lower(): value for name, value in headers.items()}
    for name in REQUEST_ID_HEADERS:
        value = lowered.get(name)
        if value:
            return value
    return None


def _result_of(response: ImagesResponse, headers: Mapping[str, str]) -> ImageResult:
    """从解析好的响应体与响应头取出结果。"""
    images = response.data or []
    b64 = images[0].b64_json if images else None
    if not b64:
        raise PixelgateError(ErrorCategory.UPSTREAM_NO_IMAGE)
    try:
        data = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise PixelgateError(ErrorCategory.UPSTREAM_BAD_IMAGE) from None
    usage = response.usage
    return ImageResult(
        data=data,
        upstream_size=_optional_str(getattr(response, "size", None)),
        upstream_quality=_optional_str(getattr(response, "quality", None)),
        background=_optional_str(getattr(response, "background", None)),
        input_tokens=_optional_int(getattr(usage, "input_tokens", None)),
        output_tokens=_optional_int(getattr(usage, "output_tokens", None)),
        request_id=_request_id(headers),
        quota=parse_quota(headers),
    )


def parse_quota(headers: Mapping[str, str]) -> QuotaReading | None:
    """从响应头解析窗口读数。

    参数
    ----------
    headers : Mapping[str, str]
        响应头，名字不分大小写。

    返回
    ----------
    QuotaReading | None
        已用百分比、窗口长度与重置时刻三项都在并且是整数时给出读数，否则为 None。
    """
    lowered = {name.lower(): value for name, value in headers.items()}
    try:
        used = int(lowered["x-codex-primary-used-percent"])
        window = int(lowered["x-codex-primary-window-minutes"])
        reset = int(lowered["x-codex-primary-reset-at"])
    except (KeyError, ValueError):
        return None
    has_credits = {"true": True, "false": False}.get(
        lowered.get("x-codex-credits-has-credits", "").strip().lower()
    )
    return QuotaReading(
        used_percent=used,
        window_minutes=window,
        reset_at=reset,
        active_limit=lowered.get("x-codex-active-limit") or None,
        has_credits=has_credits,
        credits_balance=lowered.get("x-codex-credits-balance") or None,
        observed_at=_now(),
    )


def read_client_key(config: Config) -> str:
    """调用凭据 helper 取得 client key。

    调用契约：不传参数，`HELPER_TIMEOUT_SECONDS` 秒超时，标准输出须恰为一行 64 位小写
    十六进制。取到的值只留在返回值里，不进入日志与异常的文本。

    参数
    ----------
    config : Config
        配置；用到其中的 `client_key_helper`。

    返回
    ----------
    str
        client key。

    异常
    ----------
    PixelgateError
        `auth_helper_failed`：helper 无法运行、超时、退出码不是 0，或者输出的形态不对。
    """
    helper = config.client_key_helper
    try:
        # 可执行文件的路径来自校验过的配置，参数表为空，没有 shell 参与。
        completed = subprocess.run(
            [str(helper)],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=HELPER_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as err:
        # 只记类名、不写回溯：helper 的异常对象可能带着它的输出，而输出就是 client key。
        logger.error("凭据 helper 无法运行：%s（%s）", helper, type(err).__name__)
        raise PixelgateError(
            ErrorCategory.AUTH_HELPER_FAILED, detail=str(helper)
        ) from None
    if completed.returncode != 0:
        _log_helper_failure(f"退出码 {completed.returncode}", completed.stderr)
        raise PixelgateError(ErrorCategory.AUTH_HELPER_FAILED, detail=str(helper))
    try:
        lines = completed.stdout.decode("ascii").splitlines()
    except UnicodeDecodeError:
        _log_helper_failure("输出不是文本", completed.stderr)
        raise PixelgateError(
            ErrorCategory.AUTH_HELPER_FAILED, detail=str(helper)
        ) from None
    if len(lines) != 1 or _KEY_RE.fullmatch(lines[0]) is None:
        _log_helper_failure("输出的形态不对", completed.stderr)
        raise PixelgateError(ErrorCategory.AUTH_HELPER_FAILED, detail=str(helper))
    return lines[0]
