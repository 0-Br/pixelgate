"""批次的执行：提示词的合成，任务到请求的展开，并行，重发，后台与取消，结果的文本。

一次提交的流程：
1. 展开预设与任务；
2. 合成每个任务的提示词；
3. 读入并检验输入图；
4. 用量模块做提交时的检查，大额的一批在这时占用大额的授权；
5. 构造这一批唯一的 `Gateway`，client key 在这时取一次；
6. 建立批次、存放输入图；第 5、6 步失败时归还占用的授权；
7. 把每个候选作为一次独立的请求交给线程池。

线程池在一个 `Runner` 里只有一个，工作线程数等于 `max_parallel`，所以一个进程里同时
在途的请求数不超过它。

每个请求在发出之前写下 `started` 的记录。之后无论发生什么，记录都换成终态。请求发出
之前的失败记 `failed`；发出之后结果不明的失败记 `unknown`，其中包括写盘失败与没有预料
到的异常。上游明确返回的错误（状态码错误、没有图片、图片无法解码）记 `failed`，除非
这个任务此前已经有一次结果不明的请求。

重发的规则：
- 连不上网关时，配置了拉起命令的，在一批之内运行它至多一次，然后重发一次；
- 结果未知时重发一次；
- 上游明确的错误不重发。

一批出完之后写出总览图，配置了 `open_command` 时运行它，命令失败只记日志。
"""

import hashlib
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

from pixelgate.config import Config
from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.gateway import Gateway, ImageResult, InputImage
from pixelgate.imaging import (
    MIME_TYPES,
    SUFFIXES,
    SheetTile,
    make_sheet,
    prepare_input,
    strip_metadata,
)
from pixelgate.library import (
    MAX_INPUTS,
    MAX_PROMPT_CHARS,
    BatchRecord,
    BatchRequest,
    ErrorRecord,
    ImageRecord,
    InputRecord,
    Library,
    Preset,
    PromptRecord,
    QuotaRecord,
    TaskSpec,
    image_id,
    now_iso,
)
from pixelgate.quota import Quota

logger = logging.getLogger(__name__)

#: 画幅两数之比的范围。
MIN_RATIO = 1 / 3
MAX_RATIO = 3.0
#: 重发之前等多久，秒。
RETRY_DELAY_SECONDS = 2.0
#: 拉起网关之后等多久再重发，秒。
GATEWAY_START_WAIT_SECONDS = 3.0
#: 关闭执行器时，等 `open_command` 启动的进程至多多久，秒。
OPEN_WAIT_SECONDS = 10.0
TRANSPARENT_SENTENCE = "背景完全透明，主体本身不透明。"

#: 请求已经发出、结果未知的类别：重发一次，两次都未知时记 `unknown`。
UNKNOWN_CATEGORIES = frozenset(
    {
        ErrorCategory.UPSTREAM_INTERRUPTED,
        ErrorCategory.TIMEOUT,
        ErrorCategory.RESPONSE_TOO_LARGE,
    }
)
#: 上游明确返回的错误：不重发，记 `failed`。
EXPLICIT_CATEGORIES = frozenset(
    {
        ErrorCategory.UPSTREAM_ERROR,
        ErrorCategory.UPSTREAM_NO_IMAGE,
        ErrorCategory.UPSTREAM_BAD_IMAGE,
    }
)

_ASPECT_RE = re.compile(r"\s*(\d+)\s*:\s*(\d+)\s*")


@dataclass(frozen=True, slots=True)
class PromptParts:
    """合成的提示词：各个组成部分与按次序拼成的全文。"""

    style: str | None
    task: str
    aspect: str | None
    transparent: str | None
    full: str


@dataclass(frozen=True, slots=True)
class _Prepared:
    """一张检验过的输入图：要发出的字节、它的后缀与 MIME、原文件的摘要。"""

    data: bytes
    suffix: str
    mime: str
    source: str
    original_sha256: str


@dataclass(frozen=True, slots=True)
class _Job:
    """一次请求要用到的全部内容。"""

    number: int
    task: TaskSpec
    candidate: int
    parts: PromptParts
    preset: str | None
    aspect: str | None
    transparent: bool
    refs: tuple[str, ...]
    parent: str | None


@dataclass
class _Run:
    """一批在本进程里执行的状态。"""

    batch: BatchRecord
    gateway: Gateway
    owns_gateway: bool
    total: int
    done: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)
    start_lock: threading.Lock = field(default_factory=threading.Lock)
    finished: int = 0
    gateway_started: bool = False
    halt: PixelgateError | None = None
    inputs: dict[str, tuple[_Prepared, str]] = field(default_factory=dict)


@dataclass
class _Attempts:
    """一个任务在执行中累计的事实，异常处理时据以决定终态。"""

    count: int = 0
    in_flight: bool = False
    responded: bool = False
    unknown_seen: bool = False
    under_credits: bool = False
    unreachable_retried: bool = False
    unknown_retried: bool = False


class Runner:
    """在本进程里执行一批批任务。

    参数
    ----------
    config : Config
        配置。
    library : Library
        生成库。
    quota : Quota
        用量。
    gateway : Gateway | None
        给出时每一批都用它；None 时每一批在提交时构造一个，这一批结束时关闭。
    sleep : Callable[[float], None]
        重发之前的等待，测试里换成不等待的函数。
    """

    def __init__(
        self,
        config: Config,
        library: Library,
        quota: Quota,
        *,
        gateway: Gateway | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """保存依赖并建立这个执行器唯一的线程池，工作线程数是 `max_parallel`。"""
        self._config = config
        self._library = library
        self._quota = quota
        self._gateway = gateway
        self._sleep = sleep
        self._pool = ThreadPoolExecutor(
            max_workers=config.max_parallel, thread_name_prefix="pixelgate"
        )
        self._runs: dict[str, _Run] = {}
        self._runs_lock = threading.Lock()
        self._opened: list[subprocess.Popen[bytes]] = []

    # -------------------------------------------------------------------------
    # 提交与收取

    def submit(self, request: BatchRequest, *, wait: bool = True) -> BatchRecord:
        """提交一批任务。

        参数
        ----------
        request : BatchRequest
            一批任务。
        wait : bool
            为真时等到这一批出完再返回；为假时立即返回，这一批在本进程里继续执行。

        返回
        ----------
        BatchRecord
            返回时的批次记录。

        异常
        ----------
        PixelgateError
            批次建立之前的失败：`request_invalid`（画幅、合成之后的提示词长度、展开
            预设之后的输入图数），`not_found`（预设或图号），输入图的各类错误，
            `approval_required`（提交时的用量检查），`auth_helper_failed`（构造网关时
            取 key）。这些情形下不建立批次；检查之后的失败（取 key、建立批次、存放
            输入图）归还占用的大额授权。
        """
        preset = (
            self._library.load_preset(request.preset)
            if request.preset is not None
            else None
        )
        jobs = _expand(request, preset)
        prepared = self._prepare_inputs(jobs)
        held = self._quota.check_submission(len(jobs))
        owns_gateway = self._gateway is None
        try:
            gateway = (
                self._gateway if self._gateway is not None else Gateway(self._config)
            )
            try:
                batch = self._library.create_batch(request)
                stored = {
                    ref: (item, self._library.store_input(item.data, item.suffix))
                    for ref, item in prepared.items()
                }
            except BaseException:
                if owns_gateway:
                    gateway.close()
                raise
        except BaseException:
            if held is not None:
                self._quota.release(held)
            raise
        run = _Run(
            batch=batch,
            gateway=gateway,
            owns_gateway=owns_gateway,
            total=len(jobs),
            inputs=stored,
        )
        with self._runs_lock:
            self._runs[batch.id] = run
        for job in jobs:
            future = self._pool.submit(self._run_job, run, job)
            future.add_done_callback(_log_unexpected)
        if wait:
            run.done.wait()
        return self._library.load_batch(batch.id)

    def collect(self, batch_id: str, *, wait: bool = True) -> BatchRecord:
        """查询一批；这一批在本进程里还在执行并且 `wait` 为真时，等到它出完。"""
        with self._runs_lock:
            run = self._runs.get(batch_id)
        if run is not None and wait:
            run.done.wait()
        return self._library.load_batch(batch_id)

    def shutdown(self) -> None:
        """等在执行的请求做完，关闭线程池，并等 `open_command` 启动的进程至多一会儿。"""
        self._pool.shutdown(wait=True)
        for process in self._opened:
            try:
                process.wait(timeout=OPEN_WAIT_SECONDS)
            except subprocess.TimeoutExpired:
                logger.warning(
                    "打开总览图的命令仍在运行：进程 %s", process.pid, exc_info=True
                )

    # -------------------------------------------------------------------------
    # 输入图

    def _prepare_inputs(self, jobs: Sequence[_Job]) -> dict[str, _Prepared]:
        """读入并检验这一批用到的每一个图片引用，同一个引用只读一次。"""
        prepared: dict[str, _Prepared] = {}
        for job in jobs:
            refs = [*([job.parent] if job.parent is not None else []), *job.refs]
            for ref in refs:
                if ref in prepared:
                    continue
                data, source = self._library.resolve_ref(ref)
                sent, decoded = prepare_input(data)
                prepared[ref] = _Prepared(
                    data=sent,
                    suffix=SUFFIXES[decoded.format],
                    mime=MIME_TYPES[decoded.format],
                    source=source,
                    original_sha256=hashlib.sha256(data).hexdigest(),
                )
        return prepared

    def _job_inputs(
        self, run: _Run, job: _Job
    ) -> tuple[list[InputImage], list[InputRecord], str | None]:
        """一个任务要发出的输入图（父图在第一张）、记录里的输入与父图的图号。"""
        images: list[InputImage] = []
        records: list[InputRecord] = []
        parent_id: str | None = None
        named = [("parent", job.parent)] if job.parent is not None else []
        named += [(f"ref-{index}", ref) for index, ref in enumerate(job.refs, 1)]
        for role, ref in named:
            item, stored = run.inputs[ref]
            images.append(
                InputImage(name=f"{role}.{item.suffix}", data=item.data, mime=item.mime)
            )
            records.append(
                InputRecord(
                    sha256=hashlib.sha256(item.data).hexdigest(),
                    source=item.source,
                    stored=stored,
                )
            )
            if role == "parent":
                parent_id = self._parent_id(item)
        return images, records, parent_id

    def _parent_id(self, item: _Prepared) -> str | None:
        """父图的图号：引用本身是图号时取它，是文件路径时按原文件的摘要反查。"""
        if not Path(item.source).is_absolute():
            return item.source
        found = self._library.find_by_sha(item.original_sha256)
        return found.id if found is not None else None

    # -------------------------------------------------------------------------
    # 一次请求

    def _new_record(
        self, run: _Run, job: _Job, inputs: list[InputRecord], parent: str | None
    ) -> ImageRecord:
        return ImageRecord(
            id=image_id(run.batch.id, job.number),
            batch_id=run.batch.id,
            number=job.number,
            task_name=job.task.name,
            intent=job.task.intent,
            candidate=job.candidate,
            prompt=PromptRecord(
                full=job.parts.full,
                style=job.parts.style,
                task=job.parts.task,
                aspect=job.parts.aspect,
                transparent=job.parts.transparent,
                preset=job.preset,
            ),
            inputs=inputs,
            parent=parent,
            operation="edit" if job.parent is not None else "generate",
            aspect=job.aspect,
            transparent=job.transparent,
            pid=os.getpid(),
            started_at=now_iso(),
        )

    def _run_job(self, run: _Run, job: _Job) -> None:
        """执行一个候选：写下 `started`，发出请求，把记录换成终态。

        这一批的最后一个候选做完时收尾这一批。
        """
        try:
            images, inputs, parent = self._job_inputs(run, job)
            record = self._new_record(run, job, inputs, parent)
            try:
                self._library.start_image(run.batch.id, record)
            except PixelgateError as err:
                logger.exception(
                    "第 %s 张的 started 记录写不下（%s），这个任务不发出",
                    job.number,
                    err.category.value,
                )
                return
            final, data = self._execute(run, job, record, images)
            self._finish(final, data)
        finally:
            with run.lock:
                run.finished += 1
                last = run.finished == run.total
            if last:
                self._finalize(run)

    def _before_send(self, run: _Run) -> None:
        """发出之前查看取消的记号与这一批是否因为授权停下。"""
        if run.halt is not None:
            raise run.halt
        if self._library.cancel_requested(run.batch.id):
            raise PixelgateError(ErrorCategory.CANCELLED)

    def _start_gateway(self, run: _Run) -> None:
        """一批之内至多拉起一次网关；别的任务等这一次拉起做完再重发。"""
        with run.start_lock:
            if run.gateway_started:
                return
            run.gateway_started = True
            if self._config.gateway_start_command and run.gateway.start():
                self._sleep(GATEWAY_START_WAIT_SECONDS)

    def _send_once(
        self, run: _Run, job: _Job, images: Sequence[InputImage], facts: _Attempts
    ) -> ImageResult | None:
        """发出一次请求；需要重发时返回 None，不能再重发时抛出。"""
        self._before_send(run)
        try:
            if self._quota.check_request():
                facts.under_credits = True
        except PixelgateError as err:
            if err.category is ErrorCategory.APPROVAL_REQUIRED:
                run.halt = err
            raise
        facts.count += 1
        facts.in_flight = True
        try:
            response = run.gateway.send(
                prompt=job.parts.full, transparent=job.transparent, images=images
            )
        except PixelgateError as err:
            facts.in_flight = False
            category = err.category
            if (
                category is ErrorCategory.GATEWAY_UNREACHABLE
                and not facts.unreachable_retried
            ):
                facts.unreachable_retried = True
                self._start_gateway(run)
                self._sleep(RETRY_DELAY_SECONDS)
                return None
            if category in UNKNOWN_CATEGORIES:
                facts.unknown_seen = True
                if not facts.unknown_retried:
                    facts.unknown_retried = True
                    self._sleep(RETRY_DELAY_SECONDS)
                    return None
            raise
        facts.in_flight = False
        facts.responded = True
        return response

    def _execute(
        self,
        run: _Run,
        job: _Job,
        record: ImageRecord,
        images: Sequence[InputImage],
    ) -> tuple[ImageRecord, bytes | None]:
        """发出请求直到成功或者不能再重发，返回终态的记录与要写进生成库的图片。"""
        facts = _Attempts()
        try:
            response: ImageResult | None = None
            while response is None:
                response = self._send_once(run, job, images, facts)
            self._quota.observe(response.quota)
            # 缺省原样保存上游返回的文件；配置要求时只留像素与解码必需的数据块。
            data = (
                strip_metadata(response.data)
                if self._config.strip_metadata
                else response.data
            )
            quota = (
                None
                if response.quota is None
                else QuotaRecord.model_validate(response.quota, from_attributes=True)
            )
            final = record.model_copy(
                update={
                    "state": "completed",
                    "attempts": facts.count,
                    "upstream_size": response.upstream_size,
                    "upstream_quality": response.upstream_quality,
                    "upstream_background": response.background,
                    "input_tokens": response.input_tokens,
                    "output_tokens": response.output_tokens,
                    "upstream_request_id": response.request_id,
                    "quota": quota,
                    "under_credits": facts.under_credits,
                    "finished_at": now_iso(),
                }
            )
        except PixelgateError as err:
            return self._failed(record, facts, err), None
        except Exception:
            # 唯一的宽泛捕获：任何异常下记录都要换成终态，不能停在 started。异常的原文
            # 只进日志，记录里只有类别 internal_error。
            logger.exception("第 %s 张执行时出现没有预料到的异常", job.number)
            return self._failed(
                record, facts, PixelgateError(ErrorCategory.INTERNAL_ERROR)
            ), None
        return final, data

    @staticmethod
    def _failed(
        record: ImageRecord, facts: _Attempts, err: PixelgateError
    ) -> ImageRecord:
        """失败的终态：发出之后结果不明的记 `unknown`，其余记 `failed`。"""
        sent = facts.in_flight or facts.responded
        unknown = facts.unknown_seen or (
            sent and err.category not in EXPLICIT_CATEGORIES
        )
        state: Literal["failed", "unknown"] = "unknown" if unknown else "failed"
        return record.model_copy(
            update={
                "state": state,
                "attempts": facts.count,
                "under_credits": facts.under_credits,
                "error": ErrorRecord(
                    category=err.category,
                    message=err.message_safe,
                    http_status=err.http_status,
                ),
                "finished_at": now_iso(),
            }
        )

    def _finish(self, final: ImageRecord, data: bytes | None) -> None:
        """把终态写进生成库；写图片失败时改记 `unknown`，因为上游已经出过图。"""
        try:
            self._library.finish_image(final, data)
        except PixelgateError as err:
            logger.exception(
                "第 %s 张的终态写不下（%s）", final.number, err.category.value
            )
            fallback = final.model_copy(
                update={
                    "state": "unknown" if final.state != "failed" else "failed",
                    "image": None,
                    "error": ErrorRecord(
                        category=err.category, message=err.message_safe
                    ),
                }
            )
            try:
                self._library.finish_image(fallback, None)
            except PixelgateError as again:
                logger.exception(
                    "第 %s 张的记录停在 started（%s）",
                    final.number,
                    again.category.value,
                )

    # -------------------------------------------------------------------------
    # 一批的收尾

    def _finalize(self, run: _Run) -> None:
        """写出总览图，运行打开的命令，写下结束的时刻，关闭这一批自己的网关。"""
        try:
            self._write_sheet(run)
        except PixelgateError as err:
            logger.exception(
                "批次 %s 的总览图写不下（%s）", run.batch.id, err.category.value
            )
        try:
            self._library.finish_batch(run.batch.id)
        except PixelgateError as err:
            logger.exception(
                "批次 %s 的结束时刻写不下（%s）", run.batch.id, err.category.value
            )
        finally:
            if run.owns_gateway:
                run.gateway.close()
            run.done.set()

    def _write_sheet(self, run: _Run) -> None:
        """按这一批的记录拼出总览图写进生成库，再运行打开它的命令；一张图都没有时不写。"""
        batch = self._library.load_batch(run.batch.id)
        records = load_images(self._library, batch)
        tiles = [
            SheetTile(
                label=f"{record.number:02d}",
                caption=_display_name(record, records),
                data=(
                    self._library.image_bytes(record.id)
                    if record.state == "completed"
                    else None
                ),
            )
            for record in records
        ]
        if not tiles:
            return
        sheet = make_sheet(
            tiles, title=batch.request.note, font_path=self._config.sheet_font
        )
        path = self._library.write_sheet(batch.id, sheet)
        self._open(str(path))

    def _open(self, path: str) -> None:
        """以总览图的路径为末尾的参数启动 `open_command`，不等它结束；失败只记日志。"""
        command = self._config.open_command
        if not command:
            return
        try:
            # 命令来自校验过的配置，参数表直接执行，没有 shell 参与。
            process = subprocess.Popen(
                [*command, path],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as err:
            logger.warning(
                "打开总览图的命令无法运行（%s）", type(err).__name__, exc_info=True
            )
            return
        self._opened.append(process)


def _aspect_sentence(aspect: str) -> str:
    """把 `宽:高` 换成一句写明比例与横竖的话；比例超出 1:3 到 3:1 时报错。"""
    match = _ASPECT_RE.fullmatch(aspect)
    if match is None:
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID, detail="画幅须写成 宽:高，例如 3:2"
        )
    width, height = int(match[1]), int(match[2])
    if width == 0 or height == 0 or not MIN_RATIO <= width / height <= MAX_RATIO:
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID,
            detail="画幅的两数之比须在 1:3 与 3:1 之间",
        )
    if width > height:
        orientation = "横幅"
    elif width < height:
        orientation = "竖幅"
    else:
        orientation = "方形"
    return f"画面的宽高比为 {width}:{height}，{orientation}构图。"


def _expand(request: BatchRequest, preset: Preset | None) -> list[_Job]:
    """把一批展开成逐个候选的请求，同时合成提示词、核对输入图的上限。"""
    jobs: list[_Job] = []
    style = request.style or (preset.style if preset else None)
    preset_refs = list(preset.references) if preset else []
    number = 0
    for task in request.tasks:
        refs = (*preset_refs, *request.references, *task.references)
        count = len(refs) + (task.parent is not None)
        if count > MAX_INPUTS:
            raise PixelgateError(
                ErrorCategory.REQUEST_INVALID,
                detail=f"任务 {task.name} 展开预设之后的输入图超过 {MAX_INPUTS} 张",
            )
        aspect = task.aspect or request.aspect or (preset.aspect if preset else None)
        transparent = (
            task.transparent if task.transparent is not None else request.transparent
        )
        parts = compose_prompt(
            style=style, prompt=task.prompt, aspect=aspect, transparent=transparent
        )
        for candidate in range(1, task.candidates + 1):
            number += 1
            jobs.append(
                _Job(
                    number=number,
                    task=task,
                    candidate=candidate,
                    parts=parts,
                    preset=request.preset,
                    aspect=aspect,
                    transparent=transparent,
                    refs=refs,
                    parent=task.parent,
                )
            )
    return jobs


def _process_alive(pid: int) -> bool:
    """进程是否还在；没有权限探查时按还在。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _log_unexpected(future: Future[None]) -> None:
    """工作线程里漏出的异常记进日志，免得没有声响。"""
    error = future.exception()
    if error is not None:
        logger.error("工作线程异常结束（%s）", type(error).__name__)


def _display_name(record: ImageRecord, records: Sequence[ImageRecord]) -> str:
    """任务名；同一个任务有几个候选时接上候选的序号。"""
    several = any(
        other.task_name == record.task_name and other.candidate > 1 for other in records
    )
    return f"{record.task_name} #{record.candidate}" if several else record.task_name


def _elapsed(record: ImageRecord) -> str:
    """一张图从开始到结束用了多久，写成“N.N 秒”；还没有结束时写“-”。"""
    if record.finished_at is None:
        return "-"
    seconds = (
        datetime.fromisoformat(record.finished_at)
        - datetime.fromisoformat(record.started_at)
    ).total_seconds()
    return f"{seconds:.1f} 秒"


def _state_text(record: ImageRecord) -> str:
    """结果的文本里一张图的状态：中断写作“中断”，失败的后面括注错误类别。"""
    if record.state == "started":
        return "中断" if is_interrupted(record) else "started"
    if record.error is not None:
        return f"{record.state}（{record.error.category.value}）"
    return record.state


def compose_prompt(
    *, style: str | None, prompt: str, aspect: str | None, transparent: bool
) -> PromptParts:
    """按固定的次序合成提示词：风格段，任务的提示词，画幅句，透明句。

    参数
    ----------
    style : str | None
        风格段；空串按没有给出。
    prompt : str
        任务的提示词。
    aspect : str | None
        画幅，写成 `宽:高`；没有给出时不加画幅句。
    transparent : bool
        是否要透明背景；为真时加透明句。

    返回
    ----------
    PromptParts
        各部分之间以一个空行分隔拼成全文。

    异常
    ----------
    PixelgateError
        `request_invalid`：画幅的形态不对、比例越界，或者全文超过 32000 个字符。
    """
    style_part = style or None
    aspect_part = None if aspect is None else _aspect_sentence(aspect)
    transparent_part = TRANSPARENT_SENTENCE if transparent else None
    parts = [style_part, prompt, aspect_part, transparent_part]
    full = "\n\n".join(part for part in parts if part)
    if len(full) > MAX_PROMPT_CHARS:
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID,
            detail=f"合成之后的提示词超过 {MAX_PROMPT_CHARS} 个字符",
        )
    return PromptParts(
        style=style_part,
        task=prompt,
        aspect=aspect_part,
        transparent=transparent_part,
        full=full,
    )


def load_images(library: Library, batch: BatchRecord) -> list[ImageRecord]:
    """一批里已经登记的图的记录，按编号的先后。

    批次记录里的图号按开始执行的先后登记，并行时与编号的先后不同，所以这里重新排序。
    """
    records = [library.load_image(item) for item in batch.images]
    return sorted(records, key=lambda record: record.number)


def is_interrupted(record: ImageRecord) -> bool:
    """记录停在 `started` 而执行它的进程已经不在，即这张图的执行被中断了。

    没有权限探查那个进程时按还在计，不算中断。
    """
    return record.state == "started" and not _process_alive(record.pid)


def sheet_tile(library: Library, label: str, record: ImageRecord) -> SheetTile:
    """总览图或对照图的一格：编号、任务名，以及成功出图时的图片。"""
    data = library.image_bytes(record.id) if record.state == "completed" else None
    return SheetTile(label=label, caption=record.task_name, data=data)


def batch_sheet(library: Library, batch_id: str, *, font_path: Path | None) -> bytes:
    """一批的总览图；磁盘上还没有时按现有的记录临时拼一张，不写进生成库。

    参数
    ----------
    library : Library
        生成库。
    batch_id : str
        批次号。
    font_path : Path | None
        临时拼图时用的字体，取配置里的 `sheet_font`。

    返回
    ----------
    bytes
        JPEG 的字节：已经写出的总览图，或者临时拼的一张。

    异常
    ----------
    PixelgateError
        `not_found`：批次不存在，或者这一批还没有登记任何图。
    """
    batch = library.load_batch(batch_id)
    try:
        return library.sheet_bytes(batch.id)
    except PixelgateError as err:
        if err.category is not ErrorCategory.NOT_FOUND:
            raise
    records = load_images(library, batch)
    if not records:
        raise PixelgateError(
            ErrorCategory.NOT_FOUND, detail=f"批次 {batch_id} 还没有图"
        )
    tiles = [sheet_tile(library, f"{record.number:02d}", record) for record in records]
    return make_sheet(tiles, title=batch.request.note, font_path=font_path)


def describe_batch(
    batch: BatchRecord, images: Sequence[ImageRecord], notices: Sequence[str]
) -> str:
    """一批的结果写成给人与模型读的文本。

    参数
    ----------
    batch : BatchRecord
        批次的记录。
    images : Sequence[ImageRecord]
        这一批的图的记录，按编号的先后。
    notices : Sequence[str]
        用量的提示，每条一行写在末尾。

    返回
    ----------
    str
        第一行写批次号与各状态的张数；其后每张图一行，写编号、任务名、状态、实际尺寸与
        耗时；有图在 credits 的授权之下发出时写明张数与读到的余额；最后是提示。停在
        `started` 而执行它的进程已经不在的记录写作“中断”。
    """
    counts: dict[str, int] = {}
    for record in images:
        key = _state_text(record).split("（")[0]
        counts[key] = counts.get(key, 0) + 1
    summary = "，".join(f"{state} {count}" for state, count in counts.items())
    progress = "已出完" if batch.finished_at is not None else "进行中"
    lines = [f"批次 {batch.id}：{len(images)} 张，{progress}；{summary}"]
    for record in images:
        name = _display_name(record, images)
        size = (
            f"{record.image.width}x{record.image.height}"
            if record.image is not None
            else "-"
        )
        lines.append(
            f"{record.number:02d}  {name}  {_state_text(record)}  {size}  "
            f"{_elapsed(record)}"
        )
    under_credits = [record for record in images if record.under_credits]
    if under_credits:
        balances = [
            record.quota.credits_balance
            for record in under_credits
            if record.quota is not None and record.quota.credits_balance is not None
        ]
        balance = (
            f"读到的余额是 {balances[-1]}" if balances else "读不到 credits 的余额"
        )
        lines.append(
            f"这一批有 {len(under_credits)} 张图在 credits 的授权之下发出，{balance}"
        )
    lines.extend(f"提示：{notice}" for notice in notices)
    return "\n".join(lines)
