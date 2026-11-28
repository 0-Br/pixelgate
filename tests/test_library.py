"""生成库：批次与图的记录、状态、标记、谱系、输入图、清理、预设、格式版本与锁。"""

import dataclasses
import errno
import hashlib
import io
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO, Any

import pytest
from PIL import Image
from pydantic import ValidationError

from pixelgate import library as library_module
from pixelgate.config import Roots, init_roots
from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.gateway import QuotaReading
from pixelgate.library import (
    FORMAT_FILENAME,
    FORMAT_VERSION,
    BatchRecord,
    BatchRequest,
    ErrorRecord,
    ImageRecord,
    Library,
    Preset,
    PromptRecord,
    QuotaRecord,
    TaskSpec,
    field_locations,
    life_state,
    parse_batch_request,
    write_new,
)

type MakeRecord = Callable[..., ImageRecord]


def png(width: int = 8, height: int = 6, mode: str = "RGB") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, (width, height)).save(buffer, format="PNG")
    return buffer.getvalue()


def ago(days: float) -> str:
    moment = datetime.now(UTC) - timedelta(days=days)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def request_of(tasks: int = 1, note: str | None = None) -> BatchRequest:
    return BatchRequest(
        note=note,
        tasks=[TaskSpec(name=f"t{i}", prompt="一只猫") for i in range(tasks)],
    )


def category_of(action: Callable[[], object]) -> ErrorCategory:
    with pytest.raises(PixelgateError) as caught:
        action()
    return caught.value.category


@pytest.fixture
def batch(library: Library) -> BatchRecord:
    return library.create_batch(request_of(2))


@pytest.fixture
def make_record(batch: BatchRecord) -> MakeRecord:
    """构造一张 `started` 的图的记录，字段可以覆盖。"""

    def _make(number: int = 1, **overrides: object) -> ImageRecord:
        fields: dict[str, object] = {
            "id": f"{batch.id}/{number:02d}",
            "batch_id": batch.id,
            "number": number,
            "task_name": "t0",
            "intent": None,
            "candidate": 1,
            "prompt": PromptRecord(
                full="一只猫",
                style=None,
                task="一只猫",
                aspect=None,
                transparent=None,
                preset=None,
            ),
            "operation": "generate",
            "aspect": None,
            "transparent": False,
            "pid": os.getpid(),
            "started_at": ago(0),
        }
        fields.update(overrides)
        return ImageRecord.model_validate(fields)

    return _make


def complete(
    library: Library, record: ImageRecord, data: bytes | None = None
) -> ImageRecord:
    """把一张图按 `completed` 写完，返回落盘之后的记录。"""
    library.start_image(record.batch_id, record)
    finished = record.model_copy(update={"state": "completed", "finished_at": ago(0)})
    library.finish_image(finished, png() if data is None else data)
    return library.load_image(record.id)


def fail(library: Library, record: ImageRecord) -> ImageRecord:
    library.start_image(record.batch_id, record)
    failed = record.model_copy(
        update={
            "state": "failed",
            "finished_at": ago(0),
            "error": ErrorRecord(
                category=ErrorCategory.UPSTREAM_ERROR,
                message="上游返回错误",
                http_status=503,
            ),
        }
    )
    library.finish_image(failed, None)
    return library.load_image(record.id)


# -----------------------------------------------------------------------------
# 一批任务的入参


def test_parse_valid_request() -> None:
    request = parse_batch_request(
        {"note": "配图", "tasks": [{"name": "a", "prompt": "猫", "candidates": 2}]}
    )
    assert request.tasks[0].candidates == 2
    assert request.transparent is False


@pytest.mark.parametrize(
    "data",
    [
        {"tasks": []},
        {"tasks": [{"name": f"t{i}", "prompt": "猫"} for i in range(65)]},
        {"tasks": [{"name": "a", "prompt": "猫", "candidates": 9}]},
        {"tasks": [{"name": "a", "prompt": "猫", "candidates": 0}]},
        {"tasks": [{"name": "a", "prompt": "猫"}, {"name": "a", "prompt": "狗"}]},
        {"tasks": [{"name": "a", "prompt": "猫", "colour": "red"}]},
        {"tasks": [{"name": "a", "prompt": "x" * 32001}]},
        {"tasks": [{"name": "a", "prompt": "   "}]},
        {
            "references": [f"/r/{i}.png" for i in range(10)],
            "tasks": [
                {
                    "name": "a",
                    "prompt": "猫",
                    "parent": "/p.png",
                    "references": [f"/s/{i}.png" for i in range(6)],
                }
            ],
        },
    ],
)
def test_parse_rejects_bad_request(data: dict[str, Any]) -> None:
    assert category_of(lambda: parse_batch_request(data)) is (
        ErrorCategory.REQUEST_INVALID
    )


def test_parse_accepts_sixteen_inputs() -> None:
    request = parse_batch_request(
        {
            "references": [f"/r/{i}.png" for i in range(10)],
            "tasks": [
                {
                    "name": "a",
                    "prompt": "猫",
                    "parent": "/p.png",
                    "references": [f"/s/{i}.png" for i in range(5)],
                }
            ],
        }
    )
    assert len(request.tasks) == 1


def test_parse_error_names_fields_not_values() -> None:
    with pytest.raises(PixelgateError) as caught:
        parse_batch_request({"tasks": [{"name": "a", "prompt": "猫", "colour": "zz9"}]})
    assert "colour" in caught.value.message_safe
    assert "zz9" not in caught.value.message_safe


# -----------------------------------------------------------------------------
# 格式版本与根


def test_format_version_is_two() -> None:
    assert FORMAT_VERSION == 2


def test_init_writes_library_format_version(roots: Roots) -> None:
    init_roots(roots)
    text = (roots.data_dir / FORMAT_FILENAME).read_text(encoding="utf-8")
    assert int(text) == FORMAT_VERSION


def test_library_rejects_other_format(roots: Roots) -> None:
    init_roots(roots)
    (roots.data_dir / FORMAT_FILENAME).write_text("1\n", encoding="utf-8")
    assert category_of(lambda: Library(roots.data_dir)) is ErrorCategory.LIBRARY_ERROR


def test_library_rejects_content_without_format(roots: Roots) -> None:
    roots.data_dir.mkdir(parents=True)
    (roots.data_dir / "20250101-120000").mkdir()
    assert category_of(lambda: Library(roots.data_dir)) is ErrorCategory.LIBRARY_ERROR


def test_library_rejects_empty_root_without_format(roots: Roots) -> None:
    roots.data_dir.mkdir(parents=True)
    assert category_of(lambda: Library(roots.data_dir)) is ErrorCategory.LIBRARY_ERROR


def test_library_missing_root_mentions_init(roots: Roots) -> None:
    with pytest.raises(PixelgateError) as caught:
        Library(roots.data_dir)
    assert caught.value.category is ErrorCategory.CONFIG_INVALID
    assert "pixelgate init" in caught.value.message_safe


def test_format_checked_on_every_write(library: Library, roots: Roots) -> None:
    (roots.data_dir / FORMAT_FILENAME).write_text("3\n", encoding="utf-8")
    assert category_of(lambda: library.create_batch(request_of())) is (
        ErrorCategory.LIBRARY_ERROR
    )


# -----------------------------------------------------------------------------
# 批次与图的记录


def test_create_batch_writes_batch_record(library: Library, roots: Roots) -> None:
    record = library.create_batch(request_of(note="配图"))
    assert len(record.id.split("-")[-1]) == 4
    assert (roots.data_dir / "batches" / record.id / "batch.json").is_file()
    loaded = library.load_batch(record.id)
    assert loaded.request.note == "配图"
    assert loaded.images == []
    assert loaded.finished_at is None


def test_batch_ids_are_distinct(library: Library) -> None:
    ids = {library.create_batch(request_of()).id for _ in range(5)}
    assert len(ids) == 5


def test_start_image_registers_with_batch(
    library: Library, batch: BatchRecord, make_record: MakeRecord
) -> None:
    record = make_record(1)
    library.start_image(batch.id, record)
    assert library.load_batch(batch.id).images == [record.id]
    assert library.load_image(record.id).state == "started"


def test_start_image_requires_started_state(
    library: Library, batch: BatchRecord, make_record: MakeRecord
) -> None:
    record = make_record(1, state="completed")
    assert category_of(lambda: library.start_image(batch.id, record)) is (
        ErrorCategory.LIBRARY_ERROR
    )


def test_start_image_does_not_overwrite(
    library: Library, batch: BatchRecord, make_record: MakeRecord
) -> None:
    library.start_image(batch.id, make_record(1))
    assert category_of(lambda: library.start_image(batch.id, make_record(1))) is (
        ErrorCategory.LIBRARY_ERROR
    )


def test_image_requires_started_record_on_disk(
    library: Library, make_record: MakeRecord, roots: Roots
) -> None:
    record = make_record(1, state="completed")
    assert category_of(lambda: library.finish_image(record, png())) is (
        ErrorCategory.LIBRARY_ERROR
    )
    assert not list((roots.data_dir / "batches" / record.batch_id).glob("*.png"))


def test_finish_only_once(library: Library, make_record: MakeRecord) -> None:
    record = complete(library, make_record(1))
    again = record.model_copy(update={"state": "unknown"})
    assert category_of(lambda: library.finish_image(again, None)) is (
        ErrorCategory.LIBRARY_ERROR
    )
    assert library.load_image(record.id).state == "completed"


def test_finish_rejects_started_as_terminal(
    library: Library, batch: BatchRecord, make_record: MakeRecord
) -> None:
    record = make_record(1)
    library.start_image(batch.id, record)
    assert category_of(lambda: library.finish_image(record, None)) is (
        ErrorCategory.LIBRARY_ERROR
    )


def test_completed_requires_image(
    library: Library, batch: BatchRecord, make_record: MakeRecord
) -> None:
    record = make_record(1)
    library.start_image(batch.id, record)
    done = record.model_copy(update={"state": "completed"})
    assert category_of(lambda: library.finish_image(done, None)) is (
        ErrorCategory.LIBRARY_ERROR
    )


def test_failed_rejects_image(
    library: Library, batch: BatchRecord, make_record: MakeRecord
) -> None:
    record = make_record(1)
    library.start_image(batch.id, record)
    failed = record.model_copy(update={"state": "failed"})
    assert category_of(lambda: library.finish_image(failed, png())) is (
        ErrorCategory.LIBRARY_ERROR
    )


def test_image_not_overwritten(
    library: Library, batch: BatchRecord, make_record: MakeRecord, roots: Roots
) -> None:
    record = make_record(1)
    library.start_image(batch.id, record)
    target = roots.data_dir / "batches" / batch.id / "01.png"
    target.write_bytes(b"already here")
    done = record.model_copy(update={"state": "completed"})
    assert category_of(lambda: library.finish_image(done, png())) is (
        ErrorCategory.LIBRARY_ERROR
    )
    assert target.read_bytes() == b"already here"
    assert library.load_image(record.id).state == "started"


def test_finish_records_image_facts(library: Library, make_record: MakeRecord) -> None:
    data = png(12, 10, "RGBA")
    record = complete(library, make_record(1), data)
    assert record.image is not None
    assert record.image.sha256 == hashlib.sha256(data).hexdigest()
    assert (record.image.width, record.image.height) == (12, 10)
    assert record.image.bytes == len(data)
    assert record.image.mode == "RGBA"
    assert record.image.alpha is not None
    assert library.image_bytes(record.id) == data


def test_record_keeps_quota_and_credits_flag(
    library: Library, batch: BatchRecord, make_record: MakeRecord
) -> None:
    reading = QuotaReading(
        used_percent=97,
        window_minutes=1440,
        reset_at=1789086400,
        active_limit="credits",
        has_credits=True,
        credits_balance="12.5",
        observed_at=ago(0),
    )
    record = make_record(1)
    library.start_image(batch.id, record)
    done = record.model_copy(
        update={
            "state": "completed",
            "quota": QuotaRecord.model_validate(reading, from_attributes=True),
            "under_credits": True,
        }
    )
    library.finish_image(done, png())
    loaded = library.load_image(record.id)
    assert loaded.quota is not None
    assert loaded.quota.active_limit == "credits"
    assert loaded.quota.credits_balance == "12.5"
    assert loaded.under_credits is True


def test_quota_record_mirrors_gateway_reading() -> None:
    gateway_fields = [field.name for field in dataclasses.fields(QuotaReading)]
    assert list(QuotaRecord.model_fields) == gateway_fields


def test_finish_batch_sets_finished_at(library: Library, batch: BatchRecord) -> None:
    assert library.finish_batch(batch.id).finished_at is not None
    assert library.load_batch(batch.id).finished_at is not None


def test_list_batches_sorted_and_skips_strays(library: Library) -> None:
    second = library.create_batch(request_of())
    first = library.create_batch(request_of())
    (library.data_dir / "batches" / "notes").mkdir()
    (library.data_dir / "batches" / "20261128T000000-0000").write_text("")
    assert library.list_batches() == sorted([first.id, second.id])


def test_list_batches_without_batches(library: Library) -> None:
    assert library.list_batches() == []


def test_iter_images_in_order(library: Library, make_record: MakeRecord) -> None:
    for number in (2, 1, 3):
        complete(library, make_record(number))
    assert [record.number for record in library.iter_images()] == [1, 2, 3]


def test_load_unknown_ids(library: Library, batch: BatchRecord) -> None:
    assert category_of(lambda: library.load_image(f"{batch.id}/09")) is (
        ErrorCategory.NOT_FOUND
    )
    assert category_of(lambda: library.load_batch("20990101T000000-abcd")) is (
        ErrorCategory.NOT_FOUND
    )
    assert category_of(lambda: library.load_image("../../etc/passwd")) is (
        ErrorCategory.NOT_FOUND
    )


# -----------------------------------------------------------------------------
# 输入图与引用


def test_same_input_stored_once(library: Library, roots: Roots) -> None:
    data = png()
    first = library.store_input(data, "png")
    second = library.store_input(data, "png")
    assert first == second
    assert first == f"inputs/{hashlib.sha256(data).hexdigest()}.png"
    assert len(list((roots.data_dir / "inputs").iterdir())) == 1


def test_store_input_rejects_odd_suffix(library: Library) -> None:
    assert category_of(lambda: library.store_input(png(), "../x")) is (
        ErrorCategory.REQUEST_INVALID
    )


def test_resolve_image_id(library: Library, make_record: MakeRecord) -> None:
    data = png(5, 5)
    record = complete(library, make_record(1), data)
    assert library.resolve_ref(record.id) == (data, record.id)


def test_resolve_path(library: Library, tmp_path: Path) -> None:
    path = tmp_path / "ref.png"
    path.write_bytes(png())
    assert library.resolve_ref(str(path)) == (png(), str(path))


def test_resolve_missing_id(library: Library, batch: BatchRecord) -> None:
    assert category_of(lambda: library.resolve_ref(f"{batch.id}/07")) is (
        ErrorCategory.NOT_FOUND
    )


def test_resolve_failed_image(library: Library, make_record: MakeRecord) -> None:
    record = fail(library, make_record(1))
    assert category_of(lambda: library.resolve_ref(record.id)) is (
        ErrorCategory.NOT_FOUND
    )


def test_resolve_missing_path(library: Library, tmp_path: Path) -> None:
    assert category_of(lambda: library.resolve_ref(str(tmp_path / "no.png"))) is (
        ErrorCategory.INPUT_MISSING
    )


def test_resolve_directory(library: Library, tmp_path: Path) -> None:
    assert category_of(lambda: library.resolve_ref(str(tmp_path))) is (
        ErrorCategory.INPUT_MISSING
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="root 不受文件权限的限制")
def test_resolve_unreadable_file(library: Library, tmp_path: Path) -> None:
    path = tmp_path / "locked.png"
    path.write_bytes(png())
    path.chmod(0o000)
    try:
        assert category_of(lambda: library.resolve_ref(str(path))) is (
            ErrorCategory.INPUT_MISSING
        )
    finally:
        path.chmod(0o600)


def test_resolve_relative_path(library: Library) -> None:
    assert category_of(lambda: library.resolve_ref("ref.png")) is (
        ErrorCategory.REQUEST_INVALID
    )


def test_resolve_too_large(library: Library, tmp_path: Path) -> None:
    path = tmp_path / "huge.png"
    with path.open("wb") as handle:
        handle.truncate(32 * 1024 * 1024 + 1)
    assert category_of(lambda: library.resolve_ref(str(path))) is (
        ErrorCategory.INPUT_TOO_LARGE
    )


# -----------------------------------------------------------------------------
# 标记、备注、导出与反查


def test_mark_and_note(library: Library, make_record: MakeRecord) -> None:
    record = complete(library, make_record(1))
    marked = library.set_mark(record.id, "selected", "构图最好")
    assert marked.mark == "selected"
    assert [note.text for note in marked.notes] == ["构图最好"]
    noted = library.add_note(record.id, "再加一条")
    assert [note.text for note in noted.notes] == ["构图最好", "再加一条"]
    assert library.load_image(record.id).mark == "selected"


def test_mark_rejects_unknown_value(library: Library, make_record: MakeRecord) -> None:
    record = complete(library, make_record(1))
    assert category_of(lambda: library.set_mark(record.id, "great", None)) is (
        ErrorCategory.REQUEST_INVALID
    )


def test_export_recorded_and_found(
    library: Library, make_record: MakeRecord, tmp_path: Path
) -> None:
    record = complete(library, make_record(1))
    exported = library.add_export(record.id, tmp_path / "out.jpg", "ab" * 32)
    assert exported.exports[0].path == str(tmp_path / "out.jpg")
    assert exported.exports[0].sha256 == "ab" * 32
    found = library.find_by_sha("ab" * 32)
    assert found is not None
    assert found.id == record.id


def test_find_by_original_sha(library: Library, make_record: MakeRecord) -> None:
    data = png(7, 7)
    record = complete(library, make_record(1), data)
    found = library.find_by_sha(hashlib.sha256(data).hexdigest())
    assert found is not None
    assert found.id == record.id
    assert library.find_by_sha("cd" * 32) is None


def test_concurrent_notes_all_kept(library: Library, make_record: MakeRecord) -> None:
    record = complete(library, make_record(1))

    def _add(worker: int) -> None:
        for index in range(5):
            library.add_note(record.id, f"{worker}-{index}")

    threads = [threading.Thread(target=_add, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(library.load_image(record.id).notes) == 40


def test_write_new_publishes_only_complete_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "new.json"
    seen: list[tuple[bool, list[str]]] = []
    real_fdopen = os.fdopen

    def spy(fd: int, mode: str) -> IO[Any]:
        # 内容写入之前：已经建立的只能是临时文件，目标还不存在。
        seen.append((target.exists(), sorted(p.name for p in tmp_path.iterdir())))
        return real_fdopen(fd, mode)

    with monkeypatch.context() as patch:
        patch.setattr(library_module.os, "fdopen", spy)
        assert write_new(target, b'{"complete": true}') is True
    [(target_existed, names)] = seen
    assert target_existed is False
    assert len(names) == 1
    assert names[0].startswith(".new.json.")
    assert names[0].endswith(".tmp")
    assert target.read_bytes() == b'{"complete": true}'
    assert target.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["new.json"]


def test_write_new_keeps_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "old.json"
    target.write_bytes(b"old")
    assert write_new(target, b"new") is False
    assert target.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["old.json"]


def _link_failing(code: int) -> Callable[..., None]:
    def _link(*_args: object, **_kwargs: object) -> None:
        raise OSError(code, os.strerror(code))

    return _link


def test_write_new_falls_back_without_hard_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "export.png"
    with monkeypatch.context() as patch:
        patch.setattr(library_module.os, "link", _link_failing(errno.EPERM))
        assert write_new(target, b"complete") is True
    assert target.read_bytes() == b"complete"
    assert target.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["export.png"]


def test_write_new_fallback_keeps_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "export.png"
    target.write_bytes(b"old")
    with monkeypatch.context() as patch:
        patch.setattr(library_module.os, "link", _link_failing(errno.EPERM))
        assert write_new(target, b"new") is False
    assert target.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["export.png"]


def test_write_new_other_link_error_is_library_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "export.png"
    with monkeypatch.context() as patch:
        patch.setattr(library_module.os, "link", _link_failing(errno.EIO))
        category = category_of(lambda: write_new(target, b"x"))
    assert category is ErrorCategory.LIBRARY_ERROR
    assert list(tmp_path.iterdir()) == []


def test_iter_images_while_records_are_created(
    library: Library, make_record: MakeRecord
) -> None:
    """回归的护栏：并发读到正在新建的记录时不报错。改之前也不一定每次失败。"""
    stop = threading.Event()
    errors: list[Exception] = []

    def _read() -> None:
        while not stop.is_set():
            try:
                list(library.iter_images())
            except Exception as err:  # noqa: BLE001  任何异常都要让测试失败，不只是 PixelgateError
                errors.append(err)
                return

    reader = threading.Thread(target=_read)
    reader.start()
    try:
        for number in range(1, 61):
            record = make_record(number)
            library.start_image(record.batch_id, record)
    finally:
        stop.set()
        reader.join()
    assert errors == []


def test_record_rewrite_leaves_no_temp_files(
    library: Library, make_record: MakeRecord, roots: Roots
) -> None:
    record = complete(library, make_record(1))
    library.add_note(record.id, "x")
    names = sorted(
        p.name for p in (roots.data_dir / "batches" / record.batch_id).iterdir()
    )
    assert names == ["01.json", "01.png", "batch.json"]


# -----------------------------------------------------------------------------
# 生命周期


def test_life_states(library: Library, make_record: MakeRecord, tmp_path: Path) -> None:
    failed = fail(library, make_record(1))
    candidate = complete(library, make_record(2))
    selected = library.set_mark(complete(library, make_record(3)).id, "selected", None)
    rejected = library.set_mark(complete(library, make_record(4)).id, "rejected", None)
    exported = library.add_export(
        library.set_mark(complete(library, make_record(5)).id, "rejected", None).id,
        tmp_path / "x.png",
        "ef" * 32,
    )
    assert life_state(failed) == "failed"
    assert life_state(candidate) == "candidate"
    assert life_state(selected) == "selected"
    assert life_state(rejected) == "rejected"
    assert life_state(exported) == "exported"


def test_started_counts_as_failed(make_record: MakeRecord) -> None:
    assert life_state(make_record(1)) == "failed"


# -----------------------------------------------------------------------------
# 清理


def _age_input(roots: Roots, stored: str, days: float) -> None:
    moment = (datetime.now(UTC) - timedelta(days=days)).timestamp()
    os.utime(roots.data_dir / stored, (moment, moment))


def test_clean_preview_deletes_nothing(
    library: Library, make_record: MakeRecord, roots: Roots
) -> None:
    complete(library, make_record(1, started_at=ago(90)))
    before = sorted(str(p) for p in roots.data_dir.rglob("*"))
    plan = library.plan_clean()
    assert plan.images
    assert sorted(str(p) for p in roots.data_dir.rglob("*")) == before


def test_clean_keeps_protected_and_lineage(
    library: Library, make_record: MakeRecord, roots: Roots, tmp_path: Path
) -> None:
    old = ago(90)
    grandparent = complete(library, make_record(1, started_at=old))
    reference_image = complete(library, make_record(2, started_at=old))
    parent = complete(library, make_record(3, started_at=old, parent=grandparent.id))
    stored = library.store_input(png(3, 3), "png")
    _age_input(roots, stored, 90)
    selected = complete(
        library,
        make_record(
            4,
            started_at=old,
            parent=parent.id,
            inputs=[
                {"sha256": "x" * 64, "source": parent.id, "stored": stored},
                {"sha256": "y" * 64, "source": reference_image.id, "stored": stored},
            ],
        ),
    )
    library.set_mark(selected.id, "selected", None)
    exported = complete(library, make_record(5, started_at=old))
    library.add_export(exported.id, tmp_path / "e.png", "12" * 32)
    old_candidate = complete(library, make_record(6, started_at=old))
    young_candidate = complete(library, make_record(7, started_at=ago(1)))
    old_rejected = complete(library, make_record(8, started_at=old))
    library.set_mark(old_rejected.id, "rejected", None)
    old_failed = fail(library, make_record(9, started_at=ago(8)))
    young_failed = fail(library, make_record(10, started_at=ago(3)))

    plan = library.plan_clean()
    assert set(plan.images) == {old_candidate.id, old_rejected.id, old_failed.id}
    assert plan.bytes > 0
    library.apply_clean(plan)

    remaining = {record.id for record in library.iter_images()}
    assert remaining == {
        grandparent.id,
        reference_image.id,
        parent.id,
        selected.id,
        exported.id,
        young_candidate.id,
        young_failed.id,
    }
    assert (roots.data_dir / stored).is_file()
    assert old_candidate.id not in library.load_batch(old_candidate.batch_id).images


def test_clean_keeps_preset_references_and_their_parents(
    library: Library, make_record: MakeRecord
) -> None:
    old = ago(90)
    parent = complete(library, make_record(1, started_at=old))
    styled = complete(library, make_record(2, started_at=old, parent=parent.id))
    library.save_preset(
        Preset(name="p", style=None, references=[styled.id, "/abs/ref.png"])
    )
    plan = library.plan_clean()
    assert styled.id not in plan.images
    assert parent.id not in plan.images
    assert plan.preset_kept == 1


def test_clean_drops_image_after_preset_removed(
    library: Library, make_record: MakeRecord
) -> None:
    styled = complete(library, make_record(1, started_at=ago(90)))
    library.save_preset(Preset(name="p", style=None, references=[styled.id]))
    library.remove_preset("p")
    plan = library.plan_clean()
    assert styled.id in plan.images
    assert plan.preset_kept == 0


def test_clean_preset_reference_to_kept_image_not_counted(
    library: Library, make_record: MakeRecord
) -> None:
    young = complete(library, make_record(1, started_at=ago(1)))
    library.save_preset(Preset(name="p", style=None, references=[young.id]))
    assert library.plan_clean().preset_kept == 0


def test_clean_unreadable_preset_is_library_error(
    library: Library, make_record: MakeRecord, roots: Roots
) -> None:
    complete(library, make_record(1, started_at=ago(90)))
    presets = roots.data_dir / "presets"
    presets.mkdir(exist_ok=True)
    (presets / "bad.toml").write_text("references = [", encoding="utf-8")
    assert category_of(library.plan_clean) is ErrorCategory.LIBRARY_ERROR


def _temporary_input(roots: Roots) -> Path:
    """在输入图目录里放一个放了三天、以点开头的临时文件，像写到一半的那种。"""
    directory = roots.data_dir / "inputs"
    directory.mkdir(exist_ok=True)
    path = directory / f".{'ab' * 32}.png.0011aabb.tmp"
    path.write_bytes(b"x" * 100)
    _age_input(roots, f"inputs/{path.name}", 3)
    return path


def test_disk_usage_skips_temporary_inputs(library: Library, roots: Roots) -> None:
    _temporary_input(roots)
    assert library.disk_usage()["inputs"] == 0


def test_clean_skips_temporary_inputs(library: Library, roots: Roots) -> None:
    _temporary_input(roots)
    assert library.plan_clean().inputs == []


def test_store_input_twice_writes_no_temporary(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = png(7, 7)
    first = library.store_input(data, "png")
    calls: list[Path] = []
    real = library_module.write_new

    def _counting(path: Path, payload: bytes) -> bool:
        calls.append(path)
        return real(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(library_module, "write_new", _counting)
        assert library.store_input(data, "png") == first
    assert calls == []


def test_clean_removes_unreferenced_old_inputs(
    library: Library, make_record: MakeRecord, roots: Roots
) -> None:
    orphan = library.store_input(png(4, 4), "png")
    fresh = library.store_input(png(5, 5), "png")
    _age_input(roots, orphan, 3)
    used = library.store_input(png(6, 6), "png")
    _age_input(roots, used, 3)
    complete(
        library,
        make_record(
            1, inputs=[{"sha256": "z" * 64, "source": "/a.png", "stored": used}]
        ),
    )
    plan = library.plan_clean()
    assert plan.inputs == [orphan]
    library.apply_clean(plan)
    assert not (roots.data_dir / orphan).exists()
    assert (roots.data_dir / fresh).is_file()
    assert (roots.data_dir / used).is_file()


def test_clean_removes_emptied_batch(
    library: Library, make_record: MakeRecord, roots: Roots
) -> None:
    record = complete(library, make_record(1, started_at=ago(90)))
    library.apply_clean(library.plan_clean())
    assert not (roots.data_dir / "batches" / record.batch_id).exists()


def test_apply_skips_images_protected_after_planning(
    library: Library, make_record: MakeRecord
) -> None:
    record = complete(library, make_record(1, started_at=ago(90)))
    plan = library.plan_clean()
    library.set_mark(record.id, "selected", None)
    library.apply_clean(plan)
    assert library.load_image(record.id).mark == "selected"


def test_disk_usage_by_state(library: Library, make_record: MakeRecord) -> None:
    complete(library, make_record(1))
    fail(library, make_record(2))
    usage = library.disk_usage()
    assert set(usage) >= {"failed", "exported", "selected", "rejected", "candidate"}
    assert usage["candidate"] > 0
    assert usage["failed"] > 0
    assert usage["selected"] == 0


# -----------------------------------------------------------------------------
# 取消、总览图与预设


def test_cancel_marker(library: Library, batch: BatchRecord) -> None:
    assert library.cancel_requested(batch.id) is False
    library.request_cancel(batch.id)
    library.request_cancel(batch.id)
    assert library.cancel_requested(batch.id) is True


def test_sheet_written_once(library: Library, batch: BatchRecord) -> None:
    path = library.write_sheet(batch.id, b"jpeg-bytes")
    assert path.read_bytes() == b"jpeg-bytes"
    assert category_of(lambda: library.write_sheet(batch.id, b"other")) is (
        ErrorCategory.LIBRARY_ERROR
    )
    assert path.read_bytes() == b"jpeg-bytes"


def test_sheet_bytes_reads_written_sheet(library: Library, batch: BatchRecord) -> None:
    library.write_sheet(batch.id, b"jpeg-bytes")
    assert library.sheet_bytes(batch.id) == b"jpeg-bytes"


def test_sheet_bytes_missing_is_not_found(library: Library, batch: BatchRecord) -> None:
    assert category_of(lambda: library.sheet_bytes(batch.id)) is (
        ErrorCategory.NOT_FOUND
    )
    assert category_of(lambda: library.sheet_bytes("20261128T000000-0000")) is (
        ErrorCategory.NOT_FOUND
    )


def test_sheet_path_of_written_sheet(library: Library, batch: BatchRecord) -> None:
    written = library.write_sheet(batch.id, b"jpeg-bytes")
    assert library.sheet_path(batch.id) == written
    assert written.read_bytes() == b"jpeg-bytes"


def test_sheet_path_missing_is_not_found(library: Library, batch: BatchRecord) -> None:
    assert category_of(lambda: library.sheet_path(batch.id)) is (
        ErrorCategory.NOT_FOUND
    )
    assert category_of(lambda: library.sheet_path("20261128T000000-0000")) is (
        ErrorCategory.NOT_FOUND
    )


def test_field_locations_lists_places_without_values() -> None:
    with pytest.raises(ValidationError) as caught:
        BatchRequest.model_validate(
            {"tasks": [{"name": "a", "prompt": "p", "candidates": "秘密的取值"}]}
        )
    text = field_locations(caught.value)
    assert text == "字段 tasks.0.candidates"
    assert "秘密的取值" not in text


def test_presets_round_trip(library: Library) -> None:
    preset = Preset(
        name="水彩",
        style="柔和的水彩，留白多",
        references=["/refs/a.png"],
        aspect="3:2",
    )
    library.save_preset(preset)
    library.save_preset(Preset(name="line", style=None, references=[], aspect=None))
    assert library.load_preset("水彩") == preset
    assert library.list_presets() == ["line", "水彩"]
    library.remove_preset("line")
    assert library.list_presets() == ["水彩"]


def test_preset_overwrite(library: Library) -> None:
    library.save_preset(Preset(name="p", style="旧", references=[], aspect=None))
    library.save_preset(Preset(name="p", style="新", references=[], aspect=None))
    assert library.load_preset("p").style == "新"


def test_preset_missing(library: Library) -> None:
    assert category_of(lambda: library.load_preset("none")) is ErrorCategory.NOT_FOUND
    assert category_of(lambda: library.remove_preset("none")) is (
        ErrorCategory.NOT_FOUND
    )


@pytest.mark.parametrize("name", ["../evil", "a/b", ".hidden", ""])
def test_preset_rejects_bad_name(library: Library, name: str) -> None:
    preset = Preset.model_construct(name=name, style=None, references=[], aspect=None)
    assert category_of(lambda: library.save_preset(preset)) is (
        ErrorCategory.REQUEST_INVALID
    )


# -----------------------------------------------------------------------------
# 权限


def test_permissions(roots: Roots, loose_umask: None, tmp_path: Path) -> None:
    init_roots(roots)
    library = Library(roots.data_dir)
    batch = library.create_batch(request_of())
    record = ImageRecord(
        id=f"{batch.id}/01",
        batch_id=batch.id,
        number=1,
        task_name="t0",
        intent=None,
        candidate=1,
        prompt=PromptRecord(
            full="猫", style=None, task="猫", aspect=None, transparent=None, preset=None
        ),
        operation="generate",
        aspect=None,
        transparent=False,
        pid=os.getpid(),
        started_at=ago(0),
    )
    complete(library, record)
    library.add_note(record.id, "n")
    library.store_input(png(2, 2), "png")
    library.save_preset(Preset(name="p", style=None, references=[], aspect=None))
    library.write_sheet(batch.id, b"jpeg")
    for path in [roots.data_dir, *roots.data_dir.rglob("*")]:
        expected = 0o700 if path.is_dir() else 0o600
        assert path.stat().st_mode & 0o777 == expected, path
