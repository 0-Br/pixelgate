"""监听回环地址的假网关，代替真实的网关与上游。

假网关绑在 `127.0.0.1:0`，端口由内核分配。它在 `/v1/images/generations` 与
`/v1/images/edits` 上应答，按 `queue` 排进来的 `FakeResponse` 逐个应答，队列空了就返回
一张合成的 PNG；每个请求都记下路径、请求体的字段名、图片的文件名与 `Authorization`
头是否存在，不记头的取值。
"""

import base64
import contextlib
import email
import io
import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from PIL import Image

MIB = 1024 * 1024
#: 被 `hold` 的应答最多等多久就放行，保证测试结束时服务线程能退出。
HOLD_LIMIT_SECONDS = 10.0
#: 服务循环查看停止信号的间隔；缺省的 0.5 秒会使每个测试的收尾多等半秒。
POLL_INTERVAL_SECONDS = 0.01
#: 成功响应里缺省的输出 token 数。
DEFAULT_OUTPUT_TOKENS = 600
DEFAULT_INPUT_TOKENS = 40


def png_bytes(width: int = 32, height: int = 24, mode: str = "RGB") -> bytes:
    """一张合成 PNG 的字节。"""
    buffer = io.BytesIO()
    Image.new(mode, (width, height)).save(buffer, format="PNG")
    return buffer.getvalue()


@dataclass(frozen=True, slots=True)
class FakeResponse:
    """假网关的一次应答。

    `status` 不是 200 时返回一个错误体；`hold` 为真时一直等到夹具放行或者超过上限才
    应答，用来制造超时；`truncate` 声明完整的长度而只写一半；`oversize` 给出时写出这么多
    字节的响应体；`no_image` 为真时 `data` 是空表；`b64` 给出时原样放进 `b64_json`。
    """

    status: int = 200
    image: bytes | None = None
    b64: str | None = None
    no_image: bool = False
    headers: dict[str, str] = field(default_factory=dict)
    hold: bool = False
    truncate: bool = False
    oversize: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RecordedRequest:
    """假网关收到的一个请求。"""

    path: str
    fields: list[str]
    values: dict[str, str]
    files: list[str]
    authorization: bool
    accept_encoding: str | None


def _parse_body(
    content_type: str, raw: bytes
) -> tuple[list[str], dict[str, str], list[str]]:
    """取出请求体的字段名（按出现的次序）、文本字段的取值与图片的文件名。"""
    if content_type.startswith("application/json"):
        parsed: dict[str, Any] = json.loads(raw)
        values = {key: str(value) for key, value in parsed.items()}
        return list(parsed), values, []
    if content_type.startswith("multipart/form-data"):
        message = email.message_from_bytes(
            b"Content-Type: "
            + content_type.encode()
            + b"\r\nMIME-Version: 1.0\r\n\r\n"
            + raw
        )
        names: list[str] = []
        values: dict[str, str] = {}
        files: list[str] = []
        for part in message.walk():
            if part.get_content_maintype() == "multipart":
                continue
            name = part.get_param("name", header="content-disposition")
            if not isinstance(name, str):
                continue
            if name not in names:
                names.append(name)
            filename = part.get_filename()
            payload = part.get_payload(decode=True)
            if filename is not None:
                files.append(filename)
            elif isinstance(payload, bytes):
                values[name] = payload.decode("utf-8")
        return names, values, files
    return [], {}, []


class FakeGateway:
    """回环上的假网关。

    `requests` 是收到的请求，`port` 是监听的端口；`queue` 排入下一次应答，`release`
    放行被 `hold` 住的应答，`close` 停止服务。
    """

    def __init__(self) -> None:
        self.requests: list[RecordedRequest] = []
        self._queue: list[FakeResponse] = []
        self._lock = threading.Lock()
        self._released = threading.Event()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self))
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": POLL_INTERVAL_SECONDS},
            daemon=True,
        )
        self._thread.start()

    @property
    def port(self) -> int:
        """内核分配的监听端口。"""
        return int(self._server.server_address[1])

    def queue(self, response: FakeResponse) -> None:
        """排入一次应答，按先后被请求取用。"""
        with self._lock:
            self._queue.append(response)

    def release(self) -> None:
        """放行被 `hold` 住的应答。"""
        self._released.set()

    def close(self) -> None:
        """放行一切等待中的应答并停止服务。"""
        self.release()
        self._server.shutdown()
        self._server.server_close()

    def _record(self, request: RecordedRequest) -> FakeResponse:
        with self._lock:
            self.requests.append(request)
            return self._queue.pop(0) if self._queue else FakeResponse()

    def _wait_released(self) -> None:
        self._released.wait(HOLD_LIMIT_SECONDS)


def _payload(response: FakeResponse) -> dict[str, Any]:
    """成功响应的 JSON 体，形态取自订阅路线上的实际返回。"""
    if response.no_image:
        data: list[dict[str, Any]] = []
    else:
        b64 = response.b64
        if b64 is None:
            image = response.image if response.image is not None else png_bytes()
            b64 = base64.b64encode(image).decode("ascii")
        data = [{"b64_json": b64}]
    body: dict[str, Any] = {
        "created": 1789000000,
        "data": data,
        "size": "1536x1024",
        "quality": "medium",
        "background": "opaque",
        "output_format": "png",
        "usage": {
            "input_tokens": DEFAULT_INPUT_TOKENS,
            "output_tokens": DEFAULT_OUTPUT_TOKENS,
            "total_tokens": DEFAULT_INPUT_TOKENS + DEFAULT_OUTPUT_TOKENS,
        },
    }
    body.update(response.extra)
    return body


def _make_handler(gateway: FakeGateway) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            names, values, files = _parse_body(
                self.headers.get("Content-Type", ""), raw
            )
            response = gateway._record(
                RecordedRequest(
                    path=self.path,
                    fields=names,
                    values=values,
                    files=files,
                    authorization="Authorization" in self.headers,
                    accept_encoding=self.headers.get("Accept-Encoding"),
                )
            )
            if response.hold:
                gateway._wait_released()
            if response.oversize is not None:
                self._send_oversize(response)
            elif response.status != 200:
                self._send_json(
                    response, response.status, {"error": {"message": "上游返回错误"}}
                )
            elif response.truncate:
                self._send_half(response)
            else:
                self._send_json(response, 200, _payload(response))

        def log_message(
            self,
            format: str,  # noqa: A002  覆写基类方法，参数名随基类签名
            *args: object,
        ) -> None:
            """不写访问日志，测试输出只留断言信息。"""

        def _headers(self, response: FakeResponse, length: int) -> None:
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(length))
            for name, value in response.headers.items():
                self.send_header(name, value)
            self.end_headers()

        def _send_json(
            self, response: FakeResponse, status: int, body: dict[str, Any]
        ) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self._headers(response, len(raw))
            self.wfile.write(raw)

        def _send_half(self, response: FakeResponse) -> None:
            """声明完整的长度，只写一半就断开。"""
            raw = json.dumps(_payload(response)).encode("utf-8")
            self.send_response(200)
            self._headers(response, len(raw))
            self.wfile.write(raw[: len(raw) // 2])
            self.wfile.flush()
            self.close_connection = True

        def _send_oversize(self, response: FakeResponse) -> None:
            """按 1 MiB 一块写出指定字节数的响应体，客户端中止读取之后停下。

            写完之后总是断开连接：客户端读到上限就关闭了连接，处理器再回到循环里读下一个
            请求行时会收到连接重置，由服务类打印到错误输出。
            """
            total = response.oversize or 0
            chunk = b"x" * MIB
            self.send_response(200)
            self._headers(response, total)
            sent = 0
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                while sent < total:
                    piece = chunk[: min(len(chunk), total - sent)]
                    self.wfile.write(piece)
                    sent += len(piece)
            self.close_connection = True

    return Handler
