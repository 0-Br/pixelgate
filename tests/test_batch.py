"""批次的执行：提示词的合成、展开、并行、重发、记录的终态、后台、取消、总览图与结果的文本。

大部分用例用替身的 `Gateway`，使重发、并行与失败的路径确定地发生；另有几个用例经回环的
假网关走完整条路径。等待与重发的间隔经参数注入，不真实地等待。
"""

import hashlib
import io
import os
import threading
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import pytest
from PIL import Image, PngImagePlugin

from conftest import CLIENT_KEY, GONE_PID, started_record
from fake_gateway import FakeGateway, FakeResponse
from pixelgate.batch import (
    PromptParts,
    Runner,
    batch_sheet,
    compose_prompt,
    describe_batch,
    is_interrupted,
    load_images,
)
from pixelgate.config import Config, Roots
from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.gateway import Gateway, ImageResult, InputImage, QuotaReading
from pixelgate.library import (
    BatchRecord,
    BatchRequest,
    ImageRecord,
    Library,
    Preset,
    parse_batch_request,
)
from pixelgate.quota import Quota

#: 高于任何实际的读数重置时刻，使测试里的读数一直有效。
FAR_RESET = 4_000_000_000


def png_with_text(width: int = 6, height: int = 4) -> bytes:
    info = PngImagePlugin.PngInfo()
    info.add_text("Software", "generator")
    info.add(b"caBX", b"manifest")
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (10, 20, 30)).save(
        buffer, format="PNG", pnginfo=info
    )
    return buffer.getvalue()


def png_chunks(data: bytes) -> set[str]:
    position, types = 8, set()
    while position < len(data):
        length = int.from_bytes(data[position : position + 4], "big")
        types.add(data[position + 4 : position + 8].decode("latin-1"))
        position += 12 + length
    return types


def reading(used: int, *, balance: str | None = None) -> QuotaReading:
    return QuotaReading(
        used_percent=used,
        window_minutes=1440,
        reset_at=FAR_RESET,
        active_limit="imagegen_premium",
        has_credits=None,
        credits_balance=balance,
        observed_at="2026-11-28T00:00:00Z",
    )


def result(quota: QuotaReading | None = None) -> ImageResult:
    return ImageResult(
        data=png_with_text(),
        upstream_size="1536x1024",
        upstream_quality="medium",
        background="opaque",
        input_tokens=40,
        output_tokens=600,
        request_id="req-placeholder",
        quota=quota,
    )


def error(category: ErrorCategory, status: int | None = None) -> PixelgateError:
    return PixelgateError(category, http_status=status)


type Action = ImageResult | PixelgateError | Callable[[], ImageResult]


class StubGateway(Gateway):
    """替身网关：按排好的动作逐次应答，记下每次调用；没有排的动作时返回一张图。"""

    def __init__(self) -> None:  # 不调用基类：替身不取 key，也不构造客户端
        self.calls: list[dict[str, object]] = []
        self.actions: deque[Action] = deque()
        self.starts = 0
        self.start_result = True
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()

    def send(
        self, *, prompt: str, transparent: bool, images: Sequence[InputImage]
    ) -> ImageResult:
        with self._lock:
            self.calls.append(
                {
                    "prompt": prompt,
                    "transparent": transparent,
                    "images": [image.name for image in images],
                }
            )
            action = self.actions.popleft() if self.actions else result()
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if isinstance(action, PixelgateError):
                raise action
            if callable(action):
                return action()
            return action
        finally:
            with self._lock:
                self.in_flight -= 1

    def start(self) -> bool:
        self.starts += 1
        return self.start_result

    def close(self) -> None:
        """替身没有连接要关闭。"""


@pytest.fixture
def quota(roots: Roots, config: Config, library: Library) -> Quota:
    return Quota(roots.state_dir, config, library)


@pytest.fixture
def stub() -> StubGateway:
    return StubGateway()


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def make_runner(
    config: Config,
    library: Library,
    quota: Quota,
    stub: StubGateway,
    sleeps: list[float],
) -> Iterator[Callable[..., Runner]]:
    """构造执行器，测试结束时关闭；`real=True` 时不注入替身网关。"""
    runners: list[Runner] = []

    def _make(*, real: bool = False, **overrides: object) -> Runner:
        configured = config.model_copy(update=overrides) if overrides else config
        runner = Runner(
            configured,
            library,
            quota,
            gateway=None if real else stub,
            sleep=sleeps.append,
        )
        runners.append(runner)
        return runner

    yield _make
    for runner in runners:
        runner.shutdown()


def request(*tasks: dict[str, object], **batch: object) -> BatchRequest:
    return parse_batch_request({**batch, "tasks": list(tasks)})


def task(name: str = "t", **fields: object) -> dict[str, object]:
    return {"name": name, "prompt": f"{name} 的提示词", **fields}


def records_of(library: Library, batch: BatchRecord) -> list[ImageRecord]:
    return load_images(library, library.load_batch(batch.id))


def png_file(tmp_path: Path, name: str, size: tuple[int, int] = (8, 8)) -> str:
    path = tmp_path / name
    Image.new("RGB", size).save(path, format="PNG")
    return str(path)


# -----------------------------------------------------------------------------
# 提示词的合成


def test_compose_order() -> None:
    parts = compose_prompt(
        style="水彩", prompt="一只猫", aspect="3:2", transparent=True
    )
    assert isinstance(parts, PromptParts)
    assert parts.style == "水彩"
    assert parts.task == "一只猫"
    assert parts.aspect is not None
    assert "3:2" in parts.aspect
    assert "横" in parts.aspect
    assert parts.transparent is not None
    assert "透明" in parts.transparent
    assert parts.full == "\n\n".join(
        [parts.style, parts.task, parts.aspect, parts.transparent]
    )


def test_compose_without_optional_parts() -> None:
    parts = compose_prompt(style=None, prompt="一只猫", aspect=None, transparent=False)
    assert (parts.style, parts.aspect, parts.transparent) == (None, None, None)
    assert parts.full == "一只猫"


@pytest.mark.parametrize(
    ("aspect", "word"), [("2:3", "竖"), ("1:1", "方"), ("3:1", "横")]
)
def test_compose_orientation(aspect: str, word: str) -> None:
    parts = compose_prompt(style=None, prompt="猫", aspect=aspect, transparent=False)
    assert parts.aspect is not None
    assert word in parts.aspect


@pytest.mark.parametrize(
    "aspect", ["4:1", "1:4", "3:0", "0:2", "16x9", "宽:高", "-1:2"]
)
def test_compose_rejects_bad_aspect(aspect: str) -> None:
    with pytest.raises(PixelgateError) as caught:
        compose_prompt(style=None, prompt="猫", aspect=aspect, transparent=False)
    assert caught.value.category is ErrorCategory.REQUEST_INVALID


def test_compose_rejects_long_prompt() -> None:
    with pytest.raises(PixelgateError) as caught:
        compose_prompt(
            style="风" * 20000, prompt="猫" * 12001, aspect=None, transparent=False
        )
    assert caught.value.category is ErrorCategory.REQUEST_INVALID


# -----------------------------------------------------------------------------
# 展开、预设与输入图


def test_candidates_expand_to_requests(
    make_runner: Callable[..., Runner], stub: StubGateway, library: Library
) -> None:
    batch = make_runner().submit(request(task("a", candidates=3), task("b")))
    records = records_of(library, batch)
    assert len(stub.calls) == 4
    assert [(r.number, r.task_name, r.candidate) for r in records] == [
        (1, "a", 1),
        (2, "a", 2),
        (3, "a", 3),
        (4, "b", 1),
    ]
    assert all(record.state == "completed" for record in records)


def test_preset_defaults_and_task_overrides(
    make_runner: Callable[..., Runner],
    stub: StubGateway,
    library: Library,
    tmp_path: Path,
) -> None:
    library.save_preset(
        Preset(
            name="wc",
            style="水彩",
            references=[png_file(tmp_path, "p.png")],
            aspect="2:3",
        )
    )
    batch = make_runner().submit(
        request(
            task("a"),
            task("b", aspect="1:1"),
            preset="wc",
            references=[png_file(tmp_path, "b.png")],
        )
    )
    first, second = records_of(library, batch)
    assert first.prompt.style == "水彩"
    assert first.prompt.preset == "wc"
    assert first.aspect == "2:3"
    assert second.aspect == "1:1"
    assert len(first.inputs) == 2
    assert stub.calls[0]["images"] == ["ref-1.png", "ref-2.png"]


def test_batch_style_overrides_preset(
    make_runner: Callable[..., Runner], library: Library
) -> None:
    library.save_preset(Preset(name="wc", style="水彩", references=[], aspect=None))
    batch = make_runner().submit(request(task("a"), preset="wc", style="线描"))
    assert records_of(library, batch)[0].prompt.style == "线描"


def test_preset_inputs_counted_against_limit(
    make_runner: Callable[..., Runner], library: Library, tmp_path: Path
) -> None:
    refs = [png_file(tmp_path, f"r{i}.png") for i in range(10)]
    library.save_preset(Preset(name="many", style=None, references=refs, aspect=None))
    with pytest.raises(PixelgateError) as caught:
        make_runner().submit(request(task("a", references=refs[:7]), preset="many"))
    assert caught.value.category is ErrorCategory.REQUEST_INVALID
    assert list(library.iter_images()) == []


def test_parent_first_and_edit_recorded(
    make_runner: Callable[..., Runner],
    stub: StubGateway,
    library: Library,
    tmp_path: Path,
) -> None:
    first = make_runner().submit(request(task("a")))
    parent_id = library.load_batch(first.id).images[0]
    batch = make_runner().submit(
        request(task("b", parent=parent_id, references=[png_file(tmp_path, "r.png")]))
    )
    record = records_of(library, batch)[0]
    assert stub.calls[-1]["images"] == ["parent.png", "ref-1.png"]
    assert record.operation == "edit"
    assert record.parent == parent_id
    assert record.inputs[0].source == parent_id


def test_large_input_is_shrunk_and_stored(
    make_runner: Callable[..., Runner], library: Library, tmp_path: Path, roots: Roots
) -> None:
    source = png_file(tmp_path, "big.png", (3000, 1000))
    batch = make_runner().submit(request(task("a", references=[source])))
    record = records_of(library, batch)[0]
    stored = roots.data_dir / record.inputs[0].stored
    with Image.open(stored) as image:
        assert max(image.size) == 2048
    assert Path(source).stat().st_size > 0


def test_missing_input_rejects_submission(
    make_runner: Callable[..., Runner], library: Library, tmp_path: Path
) -> None:
    with pytest.raises(PixelgateError) as caught:
        make_runner().submit(request(task("a", references=[str(tmp_path / "no.png")])))
    assert caught.value.category is ErrorCategory.INPUT_MISSING
    assert list(library.iter_images()) == []


# -----------------------------------------------------------------------------
# 并行与重发


def test_in_flight_limited_by_max_parallel(
    make_runner: Callable[..., Runner], stub: StubGateway
) -> None:
    total = 7
    gate = threading.Condition()
    entered = [0]

    def blocking() -> ImageResult:
        with gate:
            entered[0] += 1
            gate.notify_all()
            # 等到在途的请求达到上限或者全部发出，再放行。
            gate.wait_for(lambda: stub.in_flight >= 2 or entered[0] == total, timeout=5)
        return result()

    stub.actions.extend(blocking for _ in range(total))
    make_runner(max_parallel=2).submit(request(task("a", candidates=total)))
    assert stub.max_in_flight == 2
    assert len(stub.calls) == total


def test_unreachable_starts_gateway_once_per_batch(
    make_runner: Callable[..., Runner],
    stub: StubGateway,
    library: Library,
    sleeps: list[float],
) -> None:
    unreachable = error(ErrorCategory.GATEWAY_UNREACHABLE)
    stub.actions.extend([unreachable, result(), unreachable, result()])
    runner = make_runner(max_parallel=1, gateway_start_command=("gateway-ctl",))
    batch = runner.submit(request(task("a", candidates=2)))
    assert stub.starts == 1
    assert len(stub.calls) == 4
    assert all(r.state == "completed" for r in records_of(library, batch))
    assert sleeps


def test_unreachable_without_command_retries_once(
    make_runner: Callable[..., Runner], stub: StubGateway, library: Library
) -> None:
    unreachable = error(ErrorCategory.GATEWAY_UNREACHABLE)
    stub.actions.extend([unreachable, unreachable])
    batch = make_runner().submit(request(task("a")))
    [record] = records_of(library, batch)
    assert stub.starts == 0
    assert len(stub.calls) == 2
    assert record.state == "failed"
    assert record.error is not None
    assert record.error.category is ErrorCategory.GATEWAY_UNREACHABLE
    assert record.attempts == 2


@pytest.mark.parametrize(
    "category",
    [
        ErrorCategory.TIMEOUT,
        ErrorCategory.UPSTREAM_INTERRUPTED,
        ErrorCategory.RESPONSE_TOO_LARGE,
    ],
)
def test_unknown_retried_once_then_unknown(
    make_runner: Callable[..., Runner],
    stub: StubGateway,
    library: Library,
    category: ErrorCategory,
) -> None:
    stub.actions.extend([error(category), error(category)])
    batch = make_runner().submit(request(task("a")))
    [record] = records_of(library, batch)
    assert len(stub.calls) == 2
    assert record.state == "unknown"
    assert record.error is not None
    assert record.error.category is category


def test_unknown_then_success(
    make_runner: Callable[..., Runner], stub: StubGateway, library: Library
) -> None:
    stub.actions.extend([error(ErrorCategory.TIMEOUT), result()])
    batch = make_runner().submit(request(task("a")))
    [record] = records_of(library, batch)
    assert record.state == "completed"
    assert record.attempts == 2


@pytest.mark.parametrize(
    "category",
    [
        ErrorCategory.UPSTREAM_ERROR,
        ErrorCategory.UPSTREAM_NO_IMAGE,
        ErrorCategory.UPSTREAM_BAD_IMAGE,
        ErrorCategory.TARGET_DENIED,
    ],
)
def test_explicit_errors_not_retried(
    make_runner: Callable[..., Runner],
    stub: StubGateway,
    library: Library,
    category: ErrorCategory,
) -> None:
    stub.actions.append(error(category, 503))
    batch = make_runner().submit(request(task("a")))
    [record] = records_of(library, batch)
    assert len(stub.calls) == 1
    assert record.state == "failed"
    assert record.error is not None
    assert record.error.http_status == 503


def test_one_failure_does_not_affect_others(
    make_runner: Callable[..., Runner], stub: StubGateway, library: Library
) -> None:
    stub.actions.append(error(ErrorCategory.UPSTREAM_ERROR, 500))
    batch = make_runner(max_parallel=1).submit(request(task("a"), task("b"), task("c")))
    states = [record.state for record in records_of(library, batch)]
    assert states == ["failed", "completed", "completed"]


# -----------------------------------------------------------------------------
# 记录的状态


def test_record_is_started_while_request_in_flight(
    make_runner: Callable[..., Runner], stub: StubGateway, library: Library
) -> None:
    seen: list[str] = []

    def peek() -> ImageResult:
        batch_dir = next((library.data_dir / "batches").iterdir())
        seen.append(library.load_image(f"{batch_dir.name}/01").state)
        return result()

    stub.actions.append(peek)
    make_runner().submit(request(task("a")))
    assert seen == ["started"]


def test_unexpected_error_after_response_is_unknown(
    make_runner: Callable[..., Runner],
    library: Library,
    quota: Quota,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(reading: QuotaReading | None) -> None:
        raise RuntimeError("注入的意外异常 secret-text")

    monkeypatch.setattr(quota, "observe", broken)
    batch = make_runner().submit(request(task("a")))
    [record] = records_of(library, batch)
    assert record.state == "unknown"
    assert record.error is not None
    assert record.error.category is ErrorCategory.INTERNAL_ERROR
    assert "secret-text" not in record.error.message


def test_write_failure_after_response_is_unknown(
    make_runner: Callable[..., Runner],
    library: Library,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = library.finish_image

    def failing(record: ImageRecord, data: bytes | None) -> None:
        if data is not None:
            raise PixelgateError(ErrorCategory.LIBRARY_ERROR, detail="磁盘满")
        original(record, data)

    monkeypatch.setattr(library, "finish_image", failing)
    batch = make_runner().submit(request(task("a")))
    [record] = records_of(library, batch)
    assert record.state == "unknown"
    assert record.error is not None
    assert record.error.category is ErrorCategory.LIBRARY_ERROR


def test_unexpected_error_before_send_is_failed(
    make_runner: Callable[..., Runner],
    stub: StubGateway,
    library: Library,
    quota: Quota,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> bool:
        raise RuntimeError("注入")

    monkeypatch.setattr(quota, "check_request", broken)
    batch = make_runner().submit(request(task("a"), task("b")))
    records = records_of(library, batch)
    assert stub.calls == []
    assert [record.state for record in records] == ["failed", "failed"]
    assert all(
        record.error is not None
        and record.error.category is ErrorCategory.INTERNAL_ERROR
        for record in records
    )


def test_no_record_left_started(
    make_runner: Callable[..., Runner], stub: StubGateway, library: Library
) -> None:
    stub.actions.extend(
        [
            error(ErrorCategory.TIMEOUT),
            error(ErrorCategory.TIMEOUT),
            error(ErrorCategory.UPSTREAM_ERROR),
            error(ErrorCategory.GATEWAY_UNREACHABLE),
            error(ErrorCategory.GATEWAY_UNREACHABLE),
        ]
    )
    make_runner(max_parallel=1).submit(
        request(task("a"), task("b"), task("c"), task("d"))
    )
    assert all(record.state != "started" for record in library.iter_images())


def test_stored_image_is_upstream_file_by_default(
    make_runner: Callable[..., Runner], library: Library
) -> None:
    batch = make_runner().submit(request(task("a")))
    [record] = records_of(library, batch)
    data = library.image_bytes(record.id)
    assert data == png_with_text()
    assert record.image is not None
    assert record.image.bytes == len(data)
    assert record.image.sha256 == hashlib.sha256(data).hexdigest()


def test_stored_image_has_no_metadata_when_configured(
    make_runner: Callable[..., Runner], library: Library
) -> None:
    batch = make_runner(strip_metadata=True).submit(request(task("a")))
    [record] = records_of(library, batch)
    data = library.image_bytes(record.id)
    assert png_chunks(data) <= {"IHDR", "PLTE", "tRNS", "IDAT", "IEND"}
    assert record.image is not None
    assert record.image.sha256 == hashlib.sha256(data).hexdigest()
    with (
        Image.open(io.BytesIO(data)) as stored,
        Image.open(io.BytesIO(png_with_text())) as original,
    ):
        assert stored.tobytes() == original.tobytes()


def test_record_keeps_upstream_facts(
    make_runner: Callable[..., Runner], stub: StubGateway, library: Library
) -> None:
    stub.actions.append(result(reading(12)))
    batch = make_runner().submit(request(task("a", intent="说明猫")))
    [record] = records_of(library, batch)
    assert record.intent == "说明猫"
    assert record.upstream_size == "1536x1024"
    assert record.output_tokens == 600
    assert record.upstream_request_id == "req-placeholder"
    assert record.quota is not None
    assert record.quota.used_percent == 12
    assert record.attempts == 1
    assert record.pid == os.getpid()


# -----------------------------------------------------------------------------
# 用量


def test_submission_checked_before_batch(
    make_runner: Callable[..., Runner], quota: Quota, library: Library
) -> None:
    quota.observe(reading(10))
    with pytest.raises(PixelgateError) as caught:
        make_runner().submit(request(*(task(f"t{i}", candidates=8) for i in range(13))))
    assert caught.value.category is ErrorCategory.APPROVAL_REQUIRED
    assert not (library.data_dir / "batches").exists() or not any(
        (library.data_dir / "batches").iterdir()
    )


def _large_request() -> BatchRequest:
    """缺省的每张 600 个 token、每 1% 4800 个 token：104 张约 13%，要大额的授权。"""
    return request(*(task(f"t{i}", candidates=8) for i in range(13)))


def test_large_grant_kept_when_helper_fails(
    make_runner: Callable[..., Runner], quota: Quota, tmp_path: Path
) -> None:
    helper = tmp_path / "failing-helper"
    helper.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    helper.chmod(0o700)
    quota.observe(reading(10))
    quota.grant("large", 104, "测试")
    runner = make_runner(real=True, client_key_helper=helper)
    with pytest.raises(PixelgateError) as caught:
        runner.submit(_large_request())
    assert caught.value.category is ErrorCategory.AUTH_HELPER_FAILED
    assert quota.check_submission(104) is not None


def test_large_grant_returned_when_batch_creation_fails(
    make_runner: Callable[..., Runner],
    quota: Quota,
    library: Library,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quota.observe(reading(10))
    quota.grant("large", 104, "测试")

    def _fail(_request: BatchRequest) -> BatchRecord:
        raise PixelgateError(ErrorCategory.LIBRARY_ERROR, detail="写盘失败")

    with monkeypatch.context() as patch:
        patch.setattr(library, "create_batch", _fail)
        with pytest.raises(PixelgateError) as caught:
            make_runner().submit(_large_request())
    assert caught.value.category is ErrorCategory.LIBRARY_ERROR
    assert quota.check_submission(104) is not None


def test_concurrent_submissions_share_no_large_grant(
    make_runner: Callable[..., Runner], quota: Quota, monkeypatch: pytest.MonkeyPatch
) -> None:
    quota.observe(reading(10))
    quota.grant("large", 104, "测试")
    runner = make_runner()
    barrier = threading.Barrier(2, timeout=10)
    check = quota.check_submission

    def _check_together(images: int) -> object:
        barrier.wait()  # 两次提交都走到检查这一步之后才一起检查
        return check(images)

    monkeypatch.setattr(quota, "check_submission", _check_together)
    outcomes: list[str] = []

    def _submit() -> None:
        try:
            runner.submit(_large_request())
        except PixelgateError as err:
            outcomes.append(err.category.value)
        else:
            outcomes.append("ok")

    threads = [threading.Thread(target=_submit) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["approval_required", "ok"]


def test_large_grant_used_by_successful_submission(
    make_runner: Callable[..., Runner], quota: Quota
) -> None:
    quota.observe(reading(10))
    quota.grant("large", 104, "测试")
    runner = make_runner()
    runner.submit(_large_request())
    with pytest.raises(PixelgateError) as caught:
        runner.submit(_large_request())
    assert caught.value.category is ErrorCategory.APPROVAL_REQUIRED


def test_readings_passed_to_quota(
    make_runner: Callable[..., Runner], stub: StubGateway, quota: Quota
) -> None:
    stub.actions.append(result(reading(55)))
    make_runner().submit(request(task("a")))
    assert quota.snapshot().used_percent == 55
    assert len(quota.take_notices()) == 1


def test_approval_stops_remaining_tasks(
    make_runner: Callable[..., Runner],
    stub: StubGateway,
    quota: Quota,
    library: Library,
) -> None:
    quota.observe(reading(100))
    quota.grant("credits", 1, "测试")
    batch = make_runner(max_parallel=1).submit(request(task("a"), task("b"), task("c")))
    records = records_of(library, batch)
    assert len(stub.calls) == 1
    assert [record.state for record in records] == ["completed", "failed", "failed"]
    assert records[0].under_credits is True
    assert all(
        record.error is not None
        and record.error.category is ErrorCategory.APPROVAL_REQUIRED
        for record in records[1:]
    )


def test_description_counts_credit_images(
    make_runner: Callable[..., Runner],
    stub: StubGateway,
    quota: Quota,
    library: Library,
) -> None:
    quota.observe(reading(100))
    quota.grant("credits", 2, "测试")
    stub.actions.extend([result(reading(100, balance="7.5"))] * 2)
    batch = make_runner(max_parallel=1).submit(request(task("a", candidates=2)))
    text = describe_batch(
        library.load_batch(batch.id), records_of(library, batch), ["一行提示"]
    )
    assert "2 张图在 credits 的授权之下发出" in text
    assert "7.5" in text
    assert "一行提示" in text


# -----------------------------------------------------------------------------
# 后台、取消、总览图与打开


def test_no_wait_returns_then_collect_waits(
    make_runner: Callable[..., Runner], stub: StubGateway, library: Library
) -> None:
    release = threading.Event()

    def held() -> ImageResult:
        release.wait(5)
        return result()

    stub.actions.append(held)
    runner = make_runner()
    batch = runner.submit(request(task("a")), wait=False)
    assert batch.finished_at is None
    release.set()
    collected = runner.collect(batch.id)
    assert collected.finished_at is not None
    assert [r.state for r in records_of(library, collected)] == ["completed"]


def test_collect_without_wait(
    make_runner: Callable[..., Runner], stub: StubGateway
) -> None:
    release = threading.Event()

    def held() -> ImageResult:
        release.wait(5)
        return result()

    stub.actions.append(held)
    runner = make_runner()
    batch = runner.submit(request(task("a")), wait=False)
    assert runner.collect(batch.id, wait=False).finished_at is None
    release.set()
    assert runner.collect(batch.id).finished_at is not None


def test_cancel_stops_unsent_tasks(
    make_runner: Callable[..., Runner], stub: StubGateway, library: Library
) -> None:
    started = threading.Event()
    release = threading.Event()

    def held() -> ImageResult:
        started.set()
        release.wait(5)
        return result()

    stub.actions.append(held)
    runner = make_runner(max_parallel=1)
    batch = runner.submit(request(task("a"), task("b"), task("c")), wait=False)
    assert started.wait(5)
    library.request_cancel(batch.id)
    release.set()
    runner.collect(batch.id)
    records = records_of(library, batch)
    assert [record.state for record in records] == ["completed", "failed", "failed"]
    assert all(
        record.error is not None and record.error.category is ErrorCategory.CANCELLED
        for record in records[1:]
    )
    assert len(stub.calls) == 1


def test_sheet_written_and_open_command_run(
    make_runner: Callable[..., Runner],
    stub: StubGateway,
    library: Library,
    tmp_path: Path,
) -> None:
    marker = tmp_path / "opened"
    script = tmp_path / "open.sh"
    script.write_text(f'#!/bin/sh\nprintf "%s" "$1" > {marker}\n', encoding="utf-8")
    script.chmod(0o700)
    stub.actions.append(error(ErrorCategory.UPSTREAM_ERROR))
    runner = make_runner(open_command=(str(script),))
    batch = runner.submit(request(task("a"), task("b")))
    sheet = library.data_dir / "batches" / batch.id / "sheet.jpg"
    assert sheet.is_file()
    runner.shutdown()
    assert marker.read_text(encoding="utf-8") == str(sheet)


def test_open_command_failure_does_not_affect_result(
    make_runner: Callable[..., Runner], library: Library, tmp_path: Path
) -> None:
    runner = make_runner(open_command=(str(tmp_path / "missing-viewer"),))
    batch = runner.submit(request(task("a")))
    assert library.load_batch(batch.id).finished_at is not None
    assert [r.state for r in records_of(library, batch)] == ["completed"]


# -----------------------------------------------------------------------------
# 结果的文本


def test_description_lists_each_image(
    make_runner: Callable[..., Runner], stub: StubGateway, library: Library
) -> None:
    stub.actions.append(error(ErrorCategory.UPSTREAM_ERROR, 500))
    batch = make_runner(max_parallel=1).submit(request(task("a"), task("b")))
    text = describe_batch(library.load_batch(batch.id), records_of(library, batch), [])
    lines = text.splitlines()
    assert batch.id in lines[0]
    assert any(line.startswith("01") and "upstream_error" in line for line in lines)
    assert any(line.startswith("02") and "6x4" in line for line in lines)
    assert "credits" not in text


def test_description_reports_interrupted(library: Library) -> None:
    batch = library.create_batch(request(task("a")))
    record = started_record(batch)
    library.start_image(batch.id, record)
    text = describe_batch(library.load_batch(batch.id), [record], [])
    assert "中断" in text


def test_is_interrupted_when_process_gone(library: Library) -> None:
    batch = library.create_batch(request(task("a")))
    assert is_interrupted(started_record(batch))


def test_is_interrupted_false_while_process_alive(library: Library) -> None:
    batch = library.create_batch(request(task("a")))
    assert not is_interrupted(started_record(batch, os.getpid()))


def test_is_interrupted_false_for_finished_record(
    make_runner: Callable[..., Runner], library: Library
) -> None:
    batch = make_runner().submit(request(task("a")))
    [record] = records_of(library, batch)
    assert not is_interrupted(record.model_copy(update={"pid": GONE_PID}))


# -----------------------------------------------------------------------------
# 一批的总览图


def test_batch_sheet_reads_written_sheet(
    make_runner: Callable[..., Runner], library: Library
) -> None:
    batch = make_runner().submit(request(task("a")))
    sheet = batch_sheet(library, batch.id, font_path=None)
    assert sheet == library.sheet_bytes(batch.id)


def test_batch_sheet_built_from_records_when_missing(library: Library) -> None:
    batch = library.create_batch(request(task("a")))
    library.start_image(batch.id, started_record(batch))
    sheet = batch_sheet(library, batch.id, font_path=None)
    with Image.open(io.BytesIO(sheet)) as opened:
        assert opened.format == "JPEG"
    assert not (library.data_dir / "batches" / batch.id / "sheet.jpg").exists()


def test_batch_sheet_without_images_is_not_found(library: Library) -> None:
    batch = library.create_batch(request(task("a")))
    with pytest.raises(PixelgateError) as caught:
        batch_sheet(library, batch.id, font_path=None)
    assert caught.value.category is ErrorCategory.NOT_FOUND


# -----------------------------------------------------------------------------
# 经回环的假网关走完整条路径


def test_real_gateway_built_once_and_key_read_once(
    make_runner: Callable[..., Runner],
    fake_gateway: FakeGateway,
    library: Library,
    tmp_path: Path,
) -> None:
    counter = tmp_path / "helper-calls"
    helper = tmp_path / "counting-helper"
    helper.write_text(
        f"#!/bin/sh\necho x >> {counter}\necho {CLIENT_KEY}\n", encoding="utf-8"
    )
    helper.chmod(0o700)
    for _ in range(4):
        fake_gateway.queue(FakeResponse(image=png_with_text()))
    runner = make_runner(real=True, client_key_helper=helper)
    batch = runner.submit(request(task("a", candidates=2), task("b", transparent=True)))
    records = records_of(library, batch)
    assert counter.read_text(encoding="utf-8").count("x") == 1
    assert len(fake_gateway.requests) == 3
    assert all(record.state == "completed" for record in records)
    assert library.image_bytes(records[0].id) == png_with_text()
    field_sets = sorted(sorted(item.fields) for item in fake_gateway.requests)
    assert field_sets == [
        ["background", "model", "prompt"],
        ["model", "prompt"],
        ["model", "prompt"],
    ]


def test_real_gateway_quota_headers_reach_quota(
    make_runner: Callable[..., Runner], fake_gateway: FakeGateway, quota: Quota
) -> None:
    fake_gateway.queue(
        FakeResponse(
            headers={
                "X-Codex-Primary-Used-Percent": "81",
                "X-Codex-Primary-Window-Minutes": "1440",
                "X-Codex-Primary-Reset-At": str(FAR_RESET),
            }
        )
    )
    make_runner(real=True).submit(request(task("a")))
    assert quota.snapshot().used_percent == 81
