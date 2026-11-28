"""测试共用的夹具与三个根的隔离。

三个根的环境变量在本模块的开头、导入 `pixelgate` 之前指到会话级的临时目录，使被测的包
从第一次导入起就读不到使用者真实的配置与数据；每个测试另由自动夹具把它们改到这个测试
自己的 `tmp_path` 之下。上游由 `fake_gateway` 夹具里的回环假网关代替，凭据 helper 由
`key_helper` 写出的替身代替，测试里的 client key 是一眼可见的占位值。
"""

import os
import shutil
import tempfile

os.environ["PIXELGATE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="pixelgate-test-config-")
os.environ["PIXELGATE_DATA_DIR"] = tempfile.mkdtemp(prefix="pixelgate-test-data-")
os.environ["PIXELGATE_STATE_DIR"] = tempfile.mkdtemp(prefix="pixelgate-test-state-")

import json
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import pytest

from fake_gateway import FakeGateway
from pixelgate.config import CONFIG_FILENAME, Config, Roots, init_roots
from pixelgate.library import BatchRecord, ImageRecord, Library

#: 环境变量名到 `Roots` 字段名的对照。
ROOT_ENV = {
    "PIXELGATE_CONFIG_DIR": "config_dir",
    "PIXELGATE_DATA_DIR": "data_dir",
    "PIXELGATE_STATE_DIR": "state_dir",
}
#: 会话级的三个临时根，会话结束时删去。
_SESSION_ROOTS = tuple(Path(os.environ[name]) for name in ROOT_ENV)
#: 替身 helper 输出的占位 client key。
CLIENT_KEY = "ab" * 32
#: 超出 64 位 Linux 进程号上限（2**22）的进程号，探查它时进程一定不在。
GONE_PID = 2**22 + 12345

type TomlValue = str | int | list[str]


def started_record(batch: BatchRecord, pid: int = GONE_PID) -> ImageRecord:
    """这一批第 1 张图停在 `started` 的记录，执行它的进程是 `pid`。"""
    return ImageRecord.model_validate(
        {
            "id": f"{batch.id}/01",
            "batch_id": batch.id,
            "number": 1,
            "task_name": "a",
            "intent": None,
            "candidate": 1,
            "prompt": {
                "full": "猫",
                "style": None,
                "task": "猫",
                "aspect": None,
                "transparent": None,
                "preset": None,
            },
            "operation": "generate",
            "aspect": None,
            "transparent": False,
            "pid": pid,
            "started_at": "2026-11-28T00:00:00Z",
        }
    )


def toml_text(data: Mapping[str, TomlValue]) -> str:
    """把只含字符串、整数与字符串列表的映射写成 TOML 文本。

    JSON 的字符串转义是 TOML 基本字符串的子集，所以字符串直接用 `json.dumps` 写出。
    """
    lines = []
    for key, value in data.items():
        if isinstance(value, list):
            rendered = "[" + ", ".join(json.dumps(item) for item in value) + "]"
        else:
            rendered = json.dumps(value)
        lines.append(f"{key} = {rendered}")
    return "\n".join(lines) + "\n"


@pytest.fixture(scope="session", autouse=True)
def _session_roots_cleanup() -> Iterator[None]:
    """会话结束时删去导入之前建立的三个临时根。"""
    yield
    for path in _SESSION_ROOTS:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolated_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """把三个根的环境变量改到这个测试自己的临时目录，目录本身不预先建立。"""
    for name, field in ROOT_ENV.items():
        monkeypatch.setenv(name, str(tmp_path / "roots" / field))


@pytest.fixture
def roots(tmp_path: Path) -> Roots:
    """与自动夹具设下的环境变量一致的三个根，目录本身不预先建立。"""
    base = tmp_path / "roots"
    return Roots(
        config_dir=base / "config_dir",
        data_dir=base / "data_dir",
        state_dir=base / "state_dir",
    )


@pytest.fixture
def loose_umask() -> Iterator[None]:
    """把 umask 放到最松，检验权限位是代码显式设定的，而不是 umask 顺带给的。"""
    previous = os.umask(0o000)
    try:
        yield None
    finally:
        os.umask(previous)


@pytest.fixture
def key_helper(tmp_path: Path) -> Path:
    """写在临时目录里的替身 helper：可执行，输出一行占位的 client key。"""
    path = tmp_path / "bin" / "client-key-helper"
    path.parent.mkdir()
    path.write_text(f"#!/bin/sh\necho {CLIENT_KEY}\n", encoding="utf-8")
    path.chmod(0o700)
    return path


@pytest.fixture
def valid_config(key_helper: Path) -> dict[str, TomlValue]:
    """只含两个必需键的合法配置，测试可以随意改写返回的副本。"""
    return {
        "base_url": "http://127.0.0.1:18317/v1",
        "client_key_helper": str(key_helper),
    }


@pytest.fixture
def library(roots: Roots) -> Library:
    """在三个根上初始化之后打开的生成库。"""
    init_roots(roots)
    return Library(roots.data_dir)


@pytest.fixture
def fake_gateway() -> Iterator[FakeGateway]:
    """监听回环地址的假网关，测试结束时停止。"""
    gateway = FakeGateway()
    try:
        yield gateway
    finally:
        gateway.close()


@pytest.fixture
def config(fake_gateway: FakeGateway, key_helper: Path) -> Config:
    """指向假网关、凭据 helper 是替身的合法配置。"""
    return Config(
        base_url=f"http://127.0.0.1:{fake_gateway.port}/v1",
        client_key_helper=key_helper,
    )


@pytest.fixture
def write_config(roots: Roots) -> Callable[[Mapping[str, TomlValue]], Path]:
    """把一份配置写进本机配置目录，目录不存在时建立，返回配置文件的路径。"""

    def _write(data: Mapping[str, TomlValue]) -> Path:
        roots.config_dir.mkdir(parents=True, exist_ok=True)
        path = roots.config_dir / CONFIG_FILENAME
        path.write_text(toml_text(data), encoding="utf-8")
        return path

    return _write
