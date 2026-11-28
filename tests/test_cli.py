"""命令行入口：在进程之内调用 `main`，核对退出码、输出与写下的文件。

出图经回环的假网关；`authorize` 的终端由替身的标准输入代替；`serve` 只核对解析到达
`server.run`，不运行 stdio 服务。
"""

import hashlib
import io
import json
import logging
import re
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from conftest import TomlValue, started_record
from fake_gateway import FakeGateway, FakeResponse, png_bytes
from pixelgate import cli, server
from pixelgate.cli import main
from pixelgate.config import (
    CONFIG_FILENAME,
    FORMAT_FILENAME,
    Roots,
    init_roots,
    template_text,
)
from pixelgate.gateway import QuotaReading
from pixelgate.library import (
    BATCH_ID_PATTERN,
    BATCHES_DIR,
    BatchRequest,
    Library,
    Preset,
)
from pixelgate.quota import USAGE_FILENAME
from pixelgate.server import GUIDE_TOPICS, guide_index, read_guide

type WriteConfig = Callable[[Mapping[str, TomlValue]], Path]

_BATCH_LINE_RE = re.compile(rf"批次 ({BATCH_ID_PATTERN})：")
#: 设计 §10 的全部子命令。
ALL_COMMANDS = (
    "init",
    "check",
    "serve",
    "run",
    "status",
    "cancel",
    "list",
    "show",
    "source",
    "view",
    "sheet",
    "mark",
    "note",
    "export",
    "preset",
    "usage",
    "clean",
    "authorize",
    "guide",
)


def _root_args(roots: Roots) -> list[str]:
    return [
        "--config-dir",
        str(roots.config_dir),
        "--data-dir",
        str(roots.data_dir),
        "--state-dir",
        str(roots.state_dir),
    ]


class _Terminal(io.StringIO):
    """替身的交互终端：标准输入报告自己是终端，内容是预先写好的键入。"""

    def isatty(self) -> bool:
        return True


@pytest.fixture
def other_roots(tmp_path: Path) -> Roots:
    """与环境变量不同的三个根，用来核对命令行选项优先于环境变量。"""
    base = tmp_path / "other"
    return Roots(
        config_dir=base / "config",
        data_dir=base / "data",
        state_dir=base / "state",
    )


@pytest.fixture
def ready(
    roots: Roots,
    fake_gateway: FakeGateway,
    valid_config: dict[str, TomlValue],
    write_config: WriteConfig,
) -> Roots:
    """建立好配置与数据根的三个根，配置指向假网关。"""
    init_roots(roots)
    write_config(
        {**valid_config, "base_url": f"http://127.0.0.1:{fake_gateway.port}/v1"}
    )
    return roots


@pytest.fixture
def library(ready: Roots) -> Library:
    return Library(ready.data_dir)


def _write_batch(tmp_path: Path, data: Mapping[str, Any]) -> Path:
    path = tmp_path / "batch.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], data: Mapping[str, Any]
) -> str:
    """提交一批，返回批次号；输出被读走。"""
    assert main(["run", str(_write_batch(tmp_path, data))]) == 0
    match = _BATCH_LINE_RE.search(capsys.readouterr().out)
    assert match is not None
    return match.group(1)


def _one_image(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> str:
    """出一张图，返回它的图号。"""
    batch_id = _run(tmp_path, capsys, {"tasks": [{"name": "a", "prompt": "一只猫"}]})
    return f"{batch_id}/01"


def _json_out(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    """标准输出里的一个 JSON 对象。"""
    data: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert isinstance(data, dict)
    return data


def _json_list(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    """标准输出里的一个 JSON 数组。"""
    data: list[dict[str, Any]] = json.loads(capsys.readouterr().out)
    assert isinstance(data, list)
    return data


# -----------------------------------------------------------------------------
# init 与 check


def test_init_creates_roots_with_permissions(
    other_roots: Roots, loose_umask: None
) -> None:
    assert main(["init", *_root_args(other_roots)]) == 0
    config_path = other_roots.config_dir / CONFIG_FILENAME
    format_path = other_roots.data_dir / FORMAT_FILENAME
    assert config_path.read_text(encoding="utf-8") == template_text()
    assert other_roots.config_dir.stat().st_mode & 0o777 == 0o700
    assert other_roots.data_dir.stat().st_mode & 0o777 == 0o700
    assert config_path.stat().st_mode & 0o777 == 0o600
    assert format_path.stat().st_mode & 0o777 == 0o600


def test_init_prints_created_paths(
    other_roots: Roots, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["init", *_root_args(other_roots)])
    out = capsys.readouterr().out
    assert str(other_roots.config_dir / CONFIG_FILENAME) in out


def test_init_uses_env_roots_without_options(roots: Roots) -> None:
    assert main(["init"]) == 0
    assert (roots.config_dir / CONFIG_FILENAME).is_file()


def test_init_second_run_does_not_overwrite(other_roots: Roots) -> None:
    main(["init", *_root_args(other_roots)])
    config_path = other_roots.config_dir / CONFIG_FILENAME
    config_path.write_text("# 使用者改过\n", encoding="utf-8")
    assert main(["init", *_root_args(other_roots)]) == 0
    assert config_path.read_text(encoding="utf-8") == "# 使用者改过\n"


def test_init_refuses_nonempty_data_root(
    other_roots: Roots, capsys: pytest.CaptureFixture[str]
) -> None:
    other_roots.data_dir.mkdir(parents=True)
    (other_roots.data_dir / "old.json").write_text("{}", encoding="utf-8")
    assert main(["init", *_root_args(other_roots)]) == 1
    assert "library_error" in capsys.readouterr().err
    assert not other_roots.config_dir.exists()


def test_check_ok(
    roots: Roots,
    write_config: WriteConfig,
    valid_config: dict[str, TomlValue],
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(["init"])
    capsys.readouterr()
    write_config(valid_config)
    assert main(["check"]) == 0
    assert capsys.readouterr().out == "ok\n"


def test_check_invalid_config_returns_2(
    roots: Roots, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["init"])
    capsys.readouterr()
    assert main(["check"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "config_invalid" in captured.err


def test_check_without_init_returns_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check"]) == 2
    assert "pixelgate init" in capsys.readouterr().err


def test_check_accepts_root_options(
    other_roots: Roots,
    key_helper: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    main(["init", *_root_args(other_roots)])
    (other_roots.config_dir / CONFIG_FILENAME).write_text(
        f'base_url = "http://127.0.0.1:18317/v1"\nclient_key_helper = "{key_helper}"\n',
        encoding="utf-8",
    )
    capsys.readouterr()
    assert main(["check", *_root_args(other_roots)]) == 0
    assert capsys.readouterr().out == "ok\n"


# -----------------------------------------------------------------------------
# 用法


def test_root_option_before_subcommand_is_usage_error(other_roots: Roots) -> None:
    assert main(["--config-dir", str(other_roots.config_dir), "check"]) == 2


def test_unknown_subcommand_is_usage_error() -> None:
    assert main(["bogus"]) == 2


def test_missing_subcommand_is_usage_error() -> None:
    assert main([]) == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["run"],
        ["export", "20261128T203015-ab12/01"],
        ["list", "--state", "bogus"],
        ["clean", "--older-than", "-1"],
        ["authorize", "large", "0", "用途"],
        ["preset"],
    ],
    ids=["run-no-file", "export-no-target", "bad-state", "bad-days", "zero", "preset"],
)
def test_usage_errors_return_2(argv: list[str]) -> None:
    assert main(argv) == 2


def test_help_lists_all_commands(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--help"]) == 0
    out = capsys.readouterr().out
    for name in ALL_COMMANDS:
        assert name in out


def test_unexpected_exception_returns_internal_error(
    ready: Roots,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def boom(_data_dir: Path) -> Library:
        raise RuntimeError("内部的秘密")

    monkeypatch.setattr(cli, "Library", boom)
    assert main(["list"]) == 1
    err = capsys.readouterr().err
    assert "internal_error" in err
    assert "内部的秘密" not in err


def test_unexpected_exception_logs_traceback(
    ready: Roots, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(_data_dir: Path) -> Library:
        raise RuntimeError("内部的秘密")

    monkeypatch.setattr(cli, "Library", boom)
    with caplog.at_level(logging.ERROR, logger=cli.__name__):
        assert main(["list"]) == 1
    [entry] = [item for item in caplog.records if item.name == cli.__name__]
    assert entry.levelno == logging.ERROR
    assert entry.exc_info is not None


def test_main_configures_logging_to_stderr(
    roots: Roots,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def probe(_roots: Roots) -> list[Path]:
        logging.getLogger("pixelgate.probe").warning("探针")
        return []

    monkeypatch.setattr(cli, "init_roots", probe)
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    for handler in saved_handlers:
        root.removeHandler(handler)
    try:
        assert main(["init"]) == 0
    finally:
        for handler in root.handlers[:]:
            root.removeHandler(handler)
        for handler in saved_handlers:
            root.addHandler(handler)
        root.setLevel(saved_level)
    captured = capsys.readouterr()
    assert "WARNING" in captured.err
    assert "pixelgate.probe" in captured.err
    assert "探针" in captured.err
    assert "探针" not in captured.out


def test_cli_import_does_not_load_mcp() -> None:
    code = (
        "import sys, pixelgate.cli; "
        "sys.exit(int('mcp' in sys.modules or 'pixelgate.server' in sys.modules))"
    )
    completed = subprocess.run([sys.executable, "-c", code], check=False, timeout=60)
    assert completed.returncode == 0


# -----------------------------------------------------------------------------
# run


def test_run_prints_batch_id_and_one_line_per_image(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_batch(
        tmp_path,
        {"tasks": [{"name": "a", "prompt": "猫"}, {"name": "b", "prompt": "狗"}]},
    )
    assert main(["run", str(path)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert _BATCH_LINE_RE.match(lines[0]) is not None
    assert "已出完" in lines[0]
    assert [line.split()[0] for line in lines[1:3]] == ["01", "02"]
    assert all("completed" in line for line in lines[1:3])


def test_run_reads_toml_file(
    ready: Roots,
    tmp_path: Path,
    fake_gateway: FakeGateway,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "batch.toml"
    path.write_text(
        'style = "水彩"\n\n[[tasks]]\nname = "a"\nprompt = "一只猫"\n',
        encoding="utf-8",
    )
    assert main(["run", str(path)]) == 0
    assert _BATCH_LINE_RE.search(capsys.readouterr().out) is not None
    assert fake_gateway.requests[0].values["prompt"].startswith("水彩")


def test_run_waits_until_batch_finished(
    ready: Roots, library: Library, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    batch_id = _run(tmp_path, capsys, {"tasks": [{"name": "a", "prompt": "猫"}]})
    assert library.load_batch(batch_id).finished_at is not None
    assert library.load_image(f"{batch_id}/01").state == "completed"


def test_run_with_failed_image_returns_1(
    ready: Roots,
    tmp_path: Path,
    fake_gateway: FakeGateway,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_gateway.queue(FakeResponse(status=500))
    path = _write_batch(tmp_path, {"tasks": [{"name": "a", "prompt": "猫"}]})
    assert main(["run", str(path)]) == 1
    out = capsys.readouterr().out
    assert "failed（upstream_error）" in out


def test_run_unknown_suffix_is_usage_error(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "batch.yaml"
    path.write_text("tasks: []\n", encoding="utf-8")
    assert main(["run", str(path)]) == 2
    assert "request_invalid" in capsys.readouterr().err


def test_run_unparsable_file_is_usage_error(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "batch.json"
    path.write_text('{"tasks": [{"prompt": "秘密的提示词"', encoding="utf-8")
    assert main(["run", str(path)]) == 2
    err = capsys.readouterr().err
    assert "request_invalid" in err
    assert "秘密的提示词" not in err


def test_run_missing_file_is_usage_error(ready: Roots, tmp_path: Path) -> None:
    assert main(["run", str(tmp_path / "nothing.json")]) == 2


def test_run_invalid_batch_creates_nothing(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_batch(tmp_path, {"tasks": [{"name": "a"}]})
    assert main(["run", str(path)]) == 2
    assert "tasks.0.prompt" in capsys.readouterr().err
    assert not (ready.data_dir / BATCHES_DIR).exists()


def test_run_without_config_returns_2(
    roots: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    init_roots(roots)
    path = _write_batch(tmp_path, {"tasks": [{"name": "a", "prompt": "猫"}]})
    assert main(["run", str(path)]) == 2
    assert "config_invalid" in capsys.readouterr().err


def test_run_prints_sheet_path_last(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write_batch(tmp_path, {"tasks": [{"name": "a", "prompt": "猫"}]})
    assert main(["run", str(path)]) == 0
    last = capsys.readouterr().out.splitlines()[-1]
    assert last.startswith("总览图：")
    sheet = Path(last.removeprefix("总览图："))
    assert sheet.is_absolute()
    assert sheet.is_file()


# -----------------------------------------------------------------------------
# status、list、show、cancel


def test_status_of_batch_json_parses(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    batch_id = _run(tmp_path, capsys, {"tasks": [{"name": "a", "prompt": "猫"}]})
    assert main(["status", batch_id, "--json"]) == 0
    data = _json_out(capsys)
    assert data["batch"]["id"] == batch_id
    assert [item["id"] for item in data["images"]] == [f"{batch_id}/01"]


def test_status_of_batch_prints_lines(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    batch_id = _run(tmp_path, capsys, {"tasks": [{"name": "a", "prompt": "猫"}]})
    assert main(["status", batch_id]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith(f"批次 {batch_id}：1 张，已出完")
    assert lines[1].startswith("01  a  completed")


def test_status_without_id_lists_unfinished_batches(
    ready: Roots,
    library: Library,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    finished = _run(tmp_path, capsys, {"tasks": [{"name": "a", "prompt": "猫"}]})
    pending = library.create_batch(
        BatchRequest.model_validate({"tasks": [{"name": "b", "prompt": "狗"}]})
    )
    assert main(["status", "--json"]) == 0
    data = _json_list(capsys)
    assert [item["batch"]["id"] for item in data] == [pending.id]
    assert finished != pending.id


def test_status_without_unfinished_batches(
    ready: Roots, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["status"]) == 0
    assert capsys.readouterr().out == "没有进行中的批次\n"


def test_status_unknown_batch_returns_1(
    ready: Roots, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["status", "20261128T203015-ab12"]) == 1
    assert "not_found" in capsys.readouterr().err


def test_status_json_marks_interrupted_image(
    ready: Roots, library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    batch = library.create_batch(
        BatchRequest.model_validate({"tasks": [{"name": "a", "prompt": "猫"}]})
    )
    library.start_image(batch.id, started_record(batch))
    assert main(["status", batch.id, "--json"]) == 0
    [image] = _json_out(capsys)["images"]
    assert image["interrupted"] is True


def test_list_json_marks_finished_image_not_interrupted(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _one_image(tmp_path, capsys)
    assert main(["list", "--json"]) == 0
    [image] = _json_list(capsys)
    assert image["interrupted"] is False


def test_list_json_parses(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    assert main(["list", "--json"]) == 0
    data = _json_list(capsys)
    assert [item["id"] for item in data] == [image]
    assert data[0]["life_state"] == "candidate"


def test_list_prints_one_line_per_image(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    assert main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert lines[0].split()[:4] == [image, "candidate", "a", "32x24"]


def test_list_filters_by_state(
    ready: Roots,
    tmp_path: Path,
    fake_gateway: FakeGateway,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_gateway.queue(FakeResponse(status=500))
    path = _write_batch(tmp_path, {"tasks": [{"name": "a", "prompt": "猫"}]})
    main(["run", str(path)])
    _one_image(tmp_path, capsys)
    assert main(["list", "--state", "failed", "--json"]) == 0
    data = _json_list(capsys)
    assert len(data) == 1
    assert data[0]["state"] == "failed"


def test_list_filters_by_batch(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _one_image(tmp_path, capsys)
    _one_image(tmp_path, capsys)
    assert main(["list", "--batch", first.split("/")[0], "--json"]) == 0
    assert [item["id"] for item in _json_list(capsys)] == [first]


def test_list_filters_by_since(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _one_image(tmp_path, capsys)
    assert main(["list", "--since", "2999-01-01", "--json"]) == 0
    assert _json_list(capsys) == []


def test_list_bad_since_is_usage_error(ready: Roots) -> None:
    assert main(["list", "--since", "昨天"]) == 2


def test_show_image_json_parses(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    assert main(["show", image, "--json"]) == 0
    data = _json_out(capsys)
    assert data["id"] == image
    assert data["prompt"]["full"] == "一只猫"


def test_show_image_prints_prompt(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    assert main(["show", image]) == 0
    out = capsys.readouterr().out
    assert image in out
    assert "一只猫" in out


def test_show_batch_json_parses(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    batch_id = image.split("/")[0]
    assert main(["show", batch_id, "--json"]) == 0
    data = _json_out(capsys)
    assert data["batch"]["id"] == batch_id
    assert data["images"][0]["id"] == image


def test_show_unknown_image_returns_1(ready: Roots) -> None:
    assert main(["show", "20261128T203015-ab12/01"]) == 1


def test_cancel_places_marker(
    ready: Roots, library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    batch = library.create_batch(
        BatchRequest.model_validate({"tasks": [{"name": "a", "prompt": "猫"}]})
    )
    assert main(["cancel", batch.id]) == 0
    assert library.cancel_requested(batch.id)
    assert batch.id in capsys.readouterr().out


def test_cancel_unknown_batch_returns_1(ready: Roots) -> None:
    assert main(["cancel", "20261128T203015-ab12"]) == 1


# -----------------------------------------------------------------------------
# mark 与 note


def test_mark_changes_record(
    ready: Roots,
    library: Library,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    image = _one_image(tmp_path, capsys)
    assert main(["mark", image, "selected", "--note", "用这张"]) == 0
    record = library.load_image(image)
    assert record.mark == "selected"
    assert [note.text for note in record.notes] == ["用这张"]


def test_mark_bad_value_is_usage_error(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    assert main(["mark", image, "best"]) == 2


def test_note_adds_note(
    ready: Roots,
    library: Library,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    image = _one_image(tmp_path, capsys)
    assert main(["note", image, "颜色偏暗"]) == 0
    assert [note.text for note in library.load_image(image).notes] == ["颜色偏暗"]


# -----------------------------------------------------------------------------
# export 与 source


def test_export_writes_only_the_image_and_records_it(
    ready: Roots,
    library: Library,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    image = _one_image(tmp_path, capsys)
    target = tmp_path / "out"
    target.mkdir()
    assert main(["export", image, str(target)]) == 0
    files = list(target.iterdir())
    assert len(files) == 1
    assert files[0].read_bytes() == library.image_bytes(image)
    [export] = library.load_image(image).exports
    assert export.path == str(files[0])
    assert export.sha256 == hashlib.sha256(files[0].read_bytes()).hexdigest()


def test_export_to_file_path(
    ready: Roots,
    library: Library,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    image = _one_image(tmp_path, capsys)
    target = tmp_path / "figure.png"
    assert main(["export", image, str(target)]) == 0
    assert target.read_bytes() == library.image_bytes(image)


def test_export_existing_target_returns_1_and_keeps_it(
    ready: Roots,
    library: Library,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    image = _one_image(tmp_path, capsys)
    target = tmp_path / "figure.png"
    target.write_bytes(b"old")
    assert main(["export", image, str(target)]) == 1
    assert target.read_bytes() == b"old"
    assert library.load_image(image).exports == []


def test_export_converts_to_jpeg(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    target = tmp_path / "out"
    target.mkdir()
    assert main(["export", image, str(target), "--format", "jpeg"]) == 0
    [written] = list(target.iterdir())
    assert written.suffix == ".jpg"
    with Image.open(written) as opened:
        assert opened.format == "JPEG"


def test_export_shrinks_long_edge(
    ready: Roots,
    tmp_path: Path,
    fake_gateway: FakeGateway,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_gateway.queue(FakeResponse(image=png_bytes(64, 48)))
    image = _one_image(tmp_path, capsys)
    target = tmp_path / "small.png"
    assert main(["export", image, str(target), "--max-edge", "16"]) == 0
    with Image.open(target) as opened:
        assert opened.size == (16, 12)


def test_export_missing_parent_returns_1(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    assert main(["export", image, str(tmp_path / "no" / "x.png")]) == 1


def test_source_finds_original(
    ready: Roots,
    library: Library,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    image = _one_image(tmp_path, capsys)
    copy = tmp_path / "copy.png"
    copy.write_bytes(library.image_bytes(image))
    assert main(["source", str(copy), "--json"]) == 0
    data = _json_out(capsys)
    assert data["id"] == image
    assert data["match"] == "image"


def test_source_finds_export(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    target = tmp_path / "figure.jpg"
    main(["export", image, str(target), "--format", "jpeg"])
    capsys.readouterr()
    assert main(["source", str(target), "--json"]) == 0
    data = _json_out(capsys)
    assert data["id"] == image
    assert data["match"] == "export"
    assert data["export"]["path"] == str(target)


def test_source_prints_image_id(
    ready: Roots,
    library: Library,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    image = _one_image(tmp_path, capsys)
    copy = tmp_path / "copy.png"
    copy.write_bytes(library.image_bytes(image))
    assert main(["source", str(copy)]) == 0
    assert capsys.readouterr().out.splitlines()[0].startswith(image)


def test_source_unknown_file_returns_1(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "other.png"
    other.write_bytes(png_bytes(5, 5))
    assert main(["source", str(other)]) == 1
    assert "not_found" in capsys.readouterr().err


# -----------------------------------------------------------------------------
# view 与 sheet


def test_view_writes_png(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    output = tmp_path / "view.png"
    assert main(["view", image, "-o", str(output), "--max-edge", "8"]) == 0
    with Image.open(output) as opened:
        assert opened.format == "PNG"
        assert opened.size == (8, 6)
    assert str(output) in capsys.readouterr().out


def test_view_crop_keeps_resolution(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    output = tmp_path / "crop.png"
    argv = ["view", image, "-o", str(output), "--crop", "0", "0", "0.5", "0.5"]
    assert main(argv) == 0
    with Image.open(output) as opened:
        assert opened.size == (16, 12)


def test_view_existing_output_returns_1(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    output = tmp_path / "view.png"
    output.write_bytes(b"old")
    assert main(["view", image, "-o", str(output)]) == 1
    assert output.read_bytes() == b"old"


def test_sheet_of_batch_writes_jpeg(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    output = tmp_path / "sheet.jpg"
    assert main(["sheet", image.split("/")[0], "-o", str(output)]) == 0
    with Image.open(output) as opened:
        assert opened.format == "JPEG"


def test_sheet_compares_images(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = _one_image(tmp_path, capsys)
    second = _one_image(tmp_path, capsys)
    output = tmp_path / "compare.jpg"
    assert main(["sheet", first, second, "-o", str(output)]) == 0
    with Image.open(output) as opened:
        assert opened.format == "JPEG"
    out = capsys.readouterr().out
    assert first in out
    assert second in out


# -----------------------------------------------------------------------------
# preset


def test_preset_save_then_run_uses_it(
    ready: Roots,
    tmp_path: Path,
    fake_gateway: FakeGateway,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["preset", "save", "线稿", "--style", "黑白线稿"]) == 0
    _run(tmp_path, capsys, {"preset": "线稿", "tasks": [{"name": "a", "prompt": "猫"}]})
    assert fake_gateway.requests[0].values["prompt"].startswith("黑白线稿")


def test_preset_list_show_remove(
    ready: Roots, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["preset", "save", "线稿", "--style", "黑白线稿", "--aspect", "3:2"])
    capsys.readouterr()
    assert main(["preset", "list"]) == 0
    assert capsys.readouterr().out == "线稿\n"
    assert main(["preset", "show", "线稿"]) == 0
    shown = capsys.readouterr().out
    assert "黑白线稿" in shown
    assert "3:2" in shown
    assert main(["preset", "remove", "线稿"]) == 0
    capsys.readouterr()
    assert main(["preset", "list"]) == 0
    assert capsys.readouterr().out == ""


def test_preset_accepts_root_options(
    other_roots: Roots, capsys: pytest.CaptureFixture[str]
) -> None:
    init_roots(other_roots)
    argv = ["preset", "save", "p", "--style", "s", *_root_args(other_roots)]
    assert main(argv) == 0
    assert Library(other_roots.data_dir).list_presets() == ["p"]


def test_preset_show_unknown_returns_1(ready: Roots) -> None:
    assert main(["preset", "show", "没有"]) == 1


# -----------------------------------------------------------------------------
# usage 与 clean


def test_usage_json_parses(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _one_image(tmp_path, capsys)
    assert main(["usage", "--json"]) == 0
    data = _json_out(capsys)
    assert data["estimated"] is True
    assert data["images_in_window"] == 1
    assert data["disk"]["candidate"] > 0


def test_usage_prints_estimate(
    ready: Roots, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["usage"]) == 0
    out = capsys.readouterr().out
    assert "估算" in out
    assert "通常偏低" in out


def test_usage_and_notice_share_local_reset_time(
    ready: Roots,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    reset = int(time.time()) + 6 * 3600
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "Asia/Tokyo")
            time.tzset()
            _config, _library, quota = cli._runtime(ready)
            quota.observe(
                QuotaReading(
                    used_percent=55,
                    window_minutes=1440,
                    reset_at=reset,
                    active_limit="imagegen_premium",
                    has_credits=None,
                    credits_balance=None,
                    observed_at="2026-11-28T00:00:00Z",
                )
            )
            [notice] = quota.take_notices()
            assert main(["usage"]) == 0
            out = capsys.readouterr().out
    finally:
        time.tzset()
    stamp = datetime.fromtimestamp(reset, ZoneInfo("Asia/Tokyo")).isoformat(
        timespec="seconds"
    )
    assert stamp in notice
    assert stamp in out


def _age_record(roots: Roots, image: str) -> None:
    """把一张图的开始时刻改到很久以前，使它落进清理的期限。"""
    batch_id, number = image.split("/")
    path = roots.data_dir / BATCHES_DIR / batch_id / f"{number}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["started_at"] = "2020-01-01T00:00:00Z"
    path.write_text(json.dumps(data), encoding="utf-8")


def test_clean_without_apply_deletes_nothing(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    _age_record(ready, image)
    before = sorted(path for path in ready.data_dir.rglob("*"))
    assert main(["clean"]) == 0
    assert image in capsys.readouterr().out
    assert sorted(path for path in ready.data_dir.rglob("*")) == before


def test_clean_preview_reports_preset_kept(
    ready: Roots, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = _one_image(tmp_path, capsys)
    _age_record(ready, image)
    Library(ready.data_dir).save_preset(
        Preset(name="p", style=None, references=[image])
    )
    assert main(["clean"]) == 0
    out = capsys.readouterr().out
    assert "1 张图因为被风格预设引用而保留" in out
    assert image not in out


def test_clean_with_apply_deletes(
    ready: Roots,
    library: Library,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    image = _one_image(tmp_path, capsys)
    _age_record(ready, image)
    assert main(["clean", "--apply"]) == 0
    assert list(library.iter_images()) == []


# -----------------------------------------------------------------------------
# authorize


def _grants(roots: Roots) -> list[dict[str, Any]]:
    path = roots.state_dir / USAGE_FILENAME
    if not path.exists():
        return []
    grants: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))[
        "grants"
    ]
    return grants


def test_authorize_in_terminal_writes_grant(
    ready: Roots,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", _Terminal("yes\n"))
    assert main(["authorize", "credits", "5", "补出三张"]) == 0
    [grant] = _grants(ready)
    assert grant["kind"] == "credits"
    assert grant["images"] == 5
    assert "credits" in capsys.readouterr().out


def test_authorize_without_confirmation_grants_nothing(
    ready: Roots, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "stdin", _Terminal("no\n"))
    assert main(["authorize", "large", "5", "一大批"]) == 1
    assert _grants(ready) == []


def test_authorize_without_terminal_returns_2(
    ready: Roots,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("yes\n"))
    assert main(["authorize", "large", "5", "一大批"]) == 2
    assert "终端" in capsys.readouterr().err
    assert _grants(ready) == []


def test_authorize_blank_reason_rejected_before_prompt(
    ready: Roots,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", _Terminal("yes\n"))
    assert main(["authorize", "large", "5", "  "]) == 2
    err = capsys.readouterr().err
    assert "request_invalid" in err
    assert cli.CONFIRM_WORD not in err
    assert _grants(ready) == []


# -----------------------------------------------------------------------------
# guide 与 serve


def test_guide_prints_topic(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["guide", GUIDE_TOPICS[0]]) == 0
    assert capsys.readouterr().out == read_guide(GUIDE_TOPICS[0]).rstrip("\n") + "\n"


def test_guide_without_topic_prints_index(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["guide"]) == 0
    assert capsys.readouterr().out == guide_index() + "\n"


def test_guide_unknown_topic_returns_2() -> None:
    assert main(["guide", "bogus"]) == 2


def test_serve_reaches_server_run(
    other_roots: Roots,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[Roots] = []
    monkeypatch.setattr(server, "run", seen.append)
    assert main(["serve", *_root_args(other_roots)]) == 0
    assert seen == [other_roots]
    assert capsys.readouterr().out == ""


def test_serve_setup_failure_returns_2(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["serve"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "config_invalid" in captured.err
