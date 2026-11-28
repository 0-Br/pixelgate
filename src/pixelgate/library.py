"""生成库：数据根里批次与图的记录、状态与标记、谱系、输入图、清理、预设、格式版本与锁。

数据根的布局：

```text
<数据根>/
  format                     整数的格式版本
  .lock                      修改已有记录时持有的文件锁
  batches/<批次号>/
    batch.json               这一批的请求与状态
    <编号>.png               每张图
    <编号>.json              每张图的记录
    sheet.jpg                总览图
    cancel                   取消的记号
  inputs/<sha256>.<后缀>     输入图，按内容存放，相同的内容只存一份
  presets/<名字>.toml        风格预设
```

建立批次目录、写图片、输入图、总览图与新记录都用排他创建，不覆盖已有的文件。修改已有的
记录（状态的换出、标记、备注、导出的去处、批次的图号表）与预设时持有数据根里的文件锁，
只锁住读出、修改、写回这一小段；写回先写临时文件再改名。每一次读写之前都核对格式版本。

本模块不导入 `config`，因为 `config` 的初始化要引用这里的格式版本与写入的办法。
"""

import contextlib
import errno
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import tomllib
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.imaging import MAX_INPUT_BYTES, SUFFIXES, AlphaStats, alpha_stats, decode

logger = logging.getLogger(__name__)

#: 数据根的格式版本。不符时拒绝读写；迁移的命令在第一次需要迁移时建立。
FORMAT_VERSION = 2
FORMAT_FILENAME = "format"
DIR_MODE = 0o700
FILE_MODE = 0o600
#: `os.link` 报这几种错误时，认为目标的文件系统不支持硬链接（FAT、exFAT、Windows 盘）。
_NO_HARD_LINK_ERRNOS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP})
INIT_HINT = "请先运行 pixelgate init"

#: 一批任务的上限。
MAX_TASKS = 64
MAX_CANDIDATES = 8
#: 一个任务的输入图（父图加参考图）的上限。
MAX_INPUTS = 16
#: 提示词合成之后的字符上限；这里只能核对单段的长度，合成之后的全文由批次的执行核对。
MAX_PROMPT_CHARS = 32_000
MAX_TASK_NAME_CHARS = 64

#: 清理的缺省期限，天。
CLEAN_AFTER_DAYS = 60
CLEAN_FAILED_AFTER_DAYS = 7
#: 没有被引用的输入图至少放这么久才清理，免得删掉刚存进来、记录还没写下的输入图。
INPUT_GRACE = timedelta(days=1)

BATCHES_DIR = "batches"
INPUTS_DIR = "inputs"
PRESETS_DIR = "presets"
LOCK_FILENAME = ".lock"
BATCH_FILENAME = "batch.json"
SHEET_FILENAME = "sheet.jpg"
CANCEL_FILENAME = "cancel"
#: 建立批次目录时遇到重名，最多换几次随机部分。
_BATCH_ID_ATTEMPTS = 16

BATCH_ID_PATTERN = r"\d{8}T\d{6}-[0-9a-f]{4}"
_BATCH_ID_RE = re.compile(BATCH_ID_PATTERN)
_IMAGE_ID_RE = re.compile(rf"(?P<batch>{BATCH_ID_PATTERN})/(?P<number>\d{{2,3}})")
_PRESET_NAME_RE = re.compile(r"\w[\w-]{0,63}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")

type RequestState = Literal["started", "completed", "failed", "unknown"]
type Mark = Literal["candidate", "selected", "rejected"]
type LifeState = Literal["failed", "exported", "selected", "rejected", "candidate"]

LIFE_STATES: tuple[LifeState, ...] = (
    "failed",
    "exported",
    "selected",
    "rejected",
    "candidate",
)
_MARKS: tuple[Mark, ...] = ("candidate", "selected", "rejected")

#: 修改一条记录的函数：读入当前的记录，返回要改动的字段。
type RecordChange = Callable[[ImageRecord], dict[str, object]]


class TaskSpec(BaseModel):
    """一批里的一个任务。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(
        min_length=1,
        max_length=MAX_TASK_NAME_CHARS,
        description="任务名，一批之内唯一",
    )
    intent: str | None = Field(
        default=None, description="这张图要说明什么，写入记录，不发给上游"
    )
    prompt: str = Field(
        min_length=1, max_length=MAX_PROMPT_CHARS, description="任务的提示词"
    )
    candidates: int = Field(
        default=1,
        ge=1,
        le=MAX_CANDIDATES,
        description="候选数，每个候选都是一次独立的请求",
    )
    aspect: str | None = Field(
        default=None, description="画幅，写成 宽:高，覆盖这一批的缺省"
    )
    transparent: bool | None = Field(
        default=None, description="是否要透明背景，覆盖这一批的缺省"
    )
    references: list[str] = Field(
        default_factory=list,
        max_length=MAX_INPUTS,
        description="追加的参考图：文件的绝对路径或者图号",
    )
    parent: str | None = Field(
        default=None,
        description="父图：文件的绝对路径或者图号；给了就是对父图的修改",
    )

    @field_validator("prompt")
    @classmethod
    def _prompt_not_blank(cls, value: str) -> str:
        """提示词不能只有空白。"""
        if not value.strip():
            raise ValueError("提示词不能为空")
        return value


class BatchRequest(BaseModel):
    """一次提交的一批任务：共用的项与若干任务。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    note: str | None = Field(
        default=None, description="这一批是什么，写在总览图的标题上"
    )
    style: str | None = Field(
        default=None, description="共用的风格段，拼在每个任务的提示词之前"
    )
    preset: str | None = Field(
        default=None, description="风格预设的名字；预设给出风格段、参考图与画幅的缺省"
    )
    references: list[str] = Field(
        default_factory=list,
        max_length=MAX_INPUTS,
        description="共用的参考图：文件的绝对路径或者图号",
    )
    aspect: str | None = Field(default=None, description="画幅的缺省，写成 宽:高")
    transparent: bool = Field(default=False, description="透明背景的缺省")
    tasks: list[TaskSpec] = Field(
        min_length=1, max_length=MAX_TASKS, description="任务，至少一个"
    )

    @model_validator(mode="after")
    def _check_tasks(self) -> Self:
        """任务名在一批之内唯一，每个任务的父图与参考图合计不超过 `MAX_INPUTS`。"""
        names = [task.name for task in self.tasks]
        if len(set(names)) != len(names):
            raise ValueError("任务名在一批之内须唯一")
        for task in self.tasks:
            inputs = (
                (task.parent is not None) + len(self.references) + len(task.references)
            )
            if inputs > MAX_INPUTS:
                raise ValueError(f"一个任务的输入图至多 {MAX_INPUTS} 张")
        return self


class Preset(BaseModel):
    """风格预设：风格段、参考图与画幅的缺省。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=rf"^{_PRESET_NAME_RE.pattern}$")
    style: str | None = None
    references: list[str] = Field(default_factory=list, max_length=MAX_INPUTS)
    aspect: str | None = None


class PromptRecord(BaseModel):
    """最终发出的提示词与它的各个组成部分。"""

    model_config = ConfigDict(extra="forbid")

    full: str
    style: str | None
    task: str
    aspect: str | None
    transparent: str | None
    preset: str | None


class InputRecord(BaseModel):
    """发出的一张输入图：内容摘要、来源（文件路径或图号）与存放的位置（相对数据根）。"""

    model_config = ConfigDict(extra="forbid")

    sha256: str
    source: str
    stored: str


class ImageInfo(BaseModel):
    """写进生成库的图片的事实。"""

    model_config = ConfigDict(extra="forbid")

    sha256: str
    width: int
    height: int
    bytes: int
    mode: str
    alpha: AlphaStats | None


class QuotaRecord(BaseModel):
    """一次响应带回的窗口读数，字段与 `gateway.QuotaReading` 逐一相同。"""

    model_config = ConfigDict(extra="forbid")

    used_percent: int
    window_minutes: int
    reset_at: int
    active_limit: str | None
    has_credits: bool | None
    credits_balance: str | None
    observed_at: str


class ErrorRecord(BaseModel):
    """失败的类别与可以对外的说明。"""

    model_config = ConfigDict(extra="forbid")

    category: ErrorCategory
    message: str
    http_status: int | None = None


class Note(BaseModel):
    """一条备注。"""

    model_config = ConfigDict(extra="forbid")

    at: str
    text: str


class ExportRecord(BaseModel):
    """一次导出：目标路径、时刻与导出文件的摘要。"""

    model_config = ConfigDict(extra="forbid")

    path: str
    at: str
    sha256: str


class ImageRecord(BaseModel):
    """一张图的记录。缺失的值是 null，不以请求的值代替返回的值。

    说明
    ----------
    `state` 是请求的状态：`started` 在请求发出之前写盘，只允许换成另外三种之一；
    请求发出之前的失败记 `failed`，发出之后的失败记 `unknown`。`image` 由生成库在
    写图片时按图片的内容填写。`under_credits` 写明这张图是否在 credits 的授权之下
    发出。`pid` 是执行这个请求的进程，供查询时把停在 `started` 而进程已经不在的记录
    报告为中断。
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    batch_id: str
    number: int = Field(ge=1)
    task_name: str
    intent: str | None
    candidate: int = Field(ge=1)
    prompt: PromptRecord
    inputs: list[InputRecord] = Field(default_factory=list)
    parent: str | None = None
    operation: Literal["generate", "edit"]
    aspect: str | None
    transparent: bool
    attempts: int = 0
    state: RequestState = "started"
    image: ImageInfo | None = None
    upstream_size: str | None = None
    upstream_quality: str | None = None
    upstream_background: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    upstream_request_id: str | None = None
    quota: QuotaRecord | None = None
    under_credits: bool = False
    error: ErrorRecord | None = None
    pid: int
    started_at: str
    finished_at: str | None = None
    mark: Mark = "candidate"
    notes: list[Note] = Field(default_factory=list)
    exports: list[ExportRecord] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_id(self) -> Self:
        """批次号的形态正确，图号等于批次号加编号。"""
        if _BATCH_ID_RE.fullmatch(self.batch_id) is None:
            raise ValueError("批次号的形态不对")
        if self.id != image_id(self.batch_id, self.number):
            raise ValueError("图号须是批次号加两位以上的编号")
        return self


class BatchRecord(BaseModel):
    """一批的记录：请求、建立的时刻、已经登记的图号与结束的时刻。"""

    model_config = ConfigDict(extra="forbid")

    id: str
    request: BatchRequest
    created_at: str
    images: list[str] = Field(default_factory=list)
    finished_at: str | None = None


@dataclass(frozen=True, slots=True)
class CleanPlan:
    """一次清理的预演：要删除的图号、输入图（相对数据根）与合计的字节数。

    `preset_kept` 是本来到期、因为被风格预设的参考图引用而保留的图的张数，不含沿父图与
    参考图连带保留的图。执行时按同样的期限重新推一遍，只删除两次都在清单里的，所以预演
    之后被选中、导出或被预设引用的图不会被删。
    """

    images: list[str]
    inputs: list[str]
    bytes: int
    older_than_days: int
    failed_older_than_days: int
    preset_kept: int


class Library:
    """一个数据根上的生成库。

    参数
    ----------
    data_dir : Path
        数据根，须已由 `pixelgate init` 建立。

    异常
    ----------
    PixelgateError
        `config_invalid`：数据根不存在；`library_error`：格式版本不符或缺少 `format`。
    """

    def __init__(self, data_dir: Path) -> None:
        """记下数据根，并核对它已经初始化、格式版本相符。"""
        self.data_dir = data_dir
        check_data_root(data_dir)

    # -------------------------------------------------------------------------
    # 内部的路径与读写

    def _guard(self) -> None:
        """每次读写之前核对格式版本，数据根中途被别的版本改动时拒绝。"""
        check_data_root(self.data_dir)

    @property
    def _batches(self) -> Path:
        return self.data_dir / BATCHES_DIR

    def _lock(self) -> contextlib.AbstractContextManager[None]:
        return file_lock(self.data_dir / LOCK_FILENAME)

    def _batch_dir(self, batch_id: str) -> Path:
        """一批的目录；批次号不合法或者目录不存在时报 `not_found`。"""
        if _BATCH_ID_RE.fullmatch(batch_id) is None:
            raise _not_found(f"批次号 {batch_id}")
        path = self._batches / batch_id
        if not path.is_dir():
            raise _not_found(f"批次号 {batch_id}")
        return path

    def _image_paths(self, image_id_text: str) -> tuple[Path, Path]:
        """一张图的记录与图片的路径；批次不存在或图号不合法时报 `not_found`。"""
        match = _IMAGE_ID_RE.fullmatch(image_id_text)
        if match is None:
            raise _not_found(f"图号 {image_id_text}")
        directory = self._batch_dir(match["batch"])
        number = match["number"]
        return directory / f"{number}.json", directory / f"{number}.png"

    @staticmethod
    def _read_record(path: Path) -> ImageRecord:
        """读出一张图的记录；不存在报 `not_found`，读不出或不合法报 `library_error`。"""
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise _not_found(f"记录 {path.name}") from None
        except OSError as err:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{path} 无法读取"
            ) from err
        try:
            return ImageRecord.model_validate_json(text)
        except ValidationError:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{path} 不是合法的记录"
            ) from None

    def _read_batch(self, batch_id: str) -> BatchRecord:
        """读出一批的记录，不核对格式版本；出错的类别同 `_read_record`。"""
        path = self._batch_dir(batch_id) / BATCH_FILENAME
        try:
            return BatchRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise _not_found(f"批次号 {batch_id}") from None
        except OSError as err:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{path} 无法读取"
            ) from err
        except ValidationError:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{path} 不是合法的批次记录"
            ) from None

    @staticmethod
    def _dump(model: BaseModel) -> bytes:
        return (model.model_dump_json(indent=2) + "\n").encode("utf-8")

    def _modify_record(self, image_id_text: str, change: RecordChange) -> ImageRecord:
        """在锁里读出一张图的记录，按 `change` 改动之后写回。"""
        self._guard()
        record_path, _image_path = self._image_paths(image_id_text)
        with self._lock():
            current = self._read_record(record_path)
            changed = ImageRecord.model_validate(
                {**current.model_dump(), **change(current)}
            )
            write_atomic(record_path, self._dump(changed))
        return changed

    # -------------------------------------------------------------------------
    # 批次与图

    def create_batch(self, request: BatchRequest) -> BatchRecord:
        """建立一个批次目录并写出 `batch.json`。

        返回
        ----------
        BatchRecord
            新的批次，批次号由提交的时刻（UTC）与四位随机的十六进制数组成。
        """
        self._guard()
        ensure_dir(self._batches)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        for _attempt in range(_BATCH_ID_ATTEMPTS):
            batch_id = f"{stamp}-{secrets.token_hex(2)}"
            directory = self._batches / batch_id
            try:
                directory.mkdir(mode=DIR_MODE)
            except FileExistsError:
                continue
            except OSError as err:
                raise PixelgateError(
                    ErrorCategory.LIBRARY_ERROR, detail=f"{directory} 无法建立"
                ) from err
            directory.chmod(DIR_MODE)
            record = BatchRecord(id=batch_id, request=request, created_at=now_iso())
            _create(directory / BATCH_FILENAME, self._dump(record))
            return record
        raise PixelgateError(ErrorCategory.LIBRARY_ERROR, detail="批次号接连重名")

    def load_batch(self, batch_id: str) -> BatchRecord:
        """读出一批的记录；不存在时报 `not_found`。"""
        self._guard()
        return self._read_batch(batch_id)

    def list_batches(self) -> list[str]:
        """全部批次的批次号，按批次号（即提交的时刻）排列。

        只认 `batches/` 下名字符合批次号形态的目录，别的条目不计。
        """
        self._guard()
        if not self._batches.is_dir():
            return []
        return sorted(
            path.name
            for path in self._batches.iterdir()
            if path.is_dir() and _BATCH_ID_RE.fullmatch(path.name) is not None
        )

    def finish_batch(self, batch_id: str) -> BatchRecord:
        """写下一批结束的时刻；已经写过时保留原来的时刻。"""
        self._guard()
        path = self._batch_dir(batch_id) / BATCH_FILENAME
        with self._lock():
            record = self._read_batch(batch_id)
            if record.finished_at is None:
                record = record.model_copy(update={"finished_at": now_iso()})
                write_atomic(path, self._dump(record))
        return record

    def start_image(self, batch_id: str, record: ImageRecord) -> None:
        """在请求发出之前写下一张图 `started` 的记录，并把图号登记进批次。

        异常
        ----------
        PixelgateError
            `library_error`：记录的状态不是 `started`、批次号不符，或者记录已经存在；
            `not_found`：批次不存在。
        """
        self._guard()
        if record.state != "started":
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail="新的记录须是 started"
            )
        if record.batch_id != batch_id:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail="记录的批次号与目标批次不符"
            )
        record_path, _image_path = self._image_paths(record.id)
        _create(record_path, self._dump(record))
        batch_path = record_path.parent / BATCH_FILENAME
        with self._lock():
            batch = self._read_batch(batch_id)
            if record.id not in batch.images:
                batch = batch.model_copy(update={"images": [*batch.images, record.id]})
                write_atomic(batch_path, self._dump(batch))

    def finish_image(self, record: ImageRecord, data: bytes | None) -> None:
        """把一张图的记录从 `started` 换成终态，`completed` 时先写图片。

        参数
        ----------
        record : ImageRecord
            终态的记录。`image` 一项由本方法按图片的内容重新填写。
        data : bytes | None
            `completed` 时是要写进生成库的图片，按原样写盘，其余的状态为 None。

        异常
        ----------
        PixelgateError
            `library_error`：磁盘上没有这张图 `started` 的记录，新的状态不是终态，
            `completed` 与图片的有无不相符，或者图片文件已经存在（不覆盖，记录保持
            原样）。
            `upstream_bad_image`：图片无法解码。
        """
        self._guard()
        if record.state == "started":
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail="终态不能是 started"
            )
        if (record.state == "completed") != (data is not None):
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR,
                detail="只有 completed 带图片，并且 completed 必须带图片",
            )
        record_path, image_path = self._image_paths(record.id)
        final = record
        if data is not None:
            decoded = decode(
                data,
                bad=ErrorCategory.UPSTREAM_BAD_IMAGE,
                oversize=ErrorCategory.UPSTREAM_BAD_IMAGE,
            )
            final = record.model_copy(
                update={
                    "image": ImageInfo(
                        sha256=hashlib.sha256(data).hexdigest(),
                        width=decoded.width,
                        height=decoded.height,
                        bytes=len(data),
                        mode=decoded.mode,
                        alpha=alpha_stats(data),
                    )
                }
            )
        with self._lock():
            try:
                current = self._read_record(record_path)
            except PixelgateError as err:
                if err.category is ErrorCategory.NOT_FOUND:
                    raise PixelgateError(
                        ErrorCategory.LIBRARY_ERROR,
                        detail=f"{record.id} 没有 started 的记录",
                    ) from None
                raise
            if current.state != "started":
                raise PixelgateError(
                    ErrorCategory.LIBRARY_ERROR,
                    detail=f"{record.id} 已经是 {current.state}，只允许从 started 换出",
                )
            if data is not None:
                _create(image_path, data)
            write_atomic(record_path, self._dump(final))

    def load_image(self, image_id: str) -> ImageRecord:
        """读出一张图的记录；不存在时报 `not_found`。"""
        self._guard()
        record_path, _image_path = self._image_paths(image_id)
        return self._read_record(record_path)

    def image_bytes(self, image_id: str) -> bytes:
        """读出一张图的图片；没有图片时报 `not_found`。"""
        self._guard()
        _record_path, image_path = self._image_paths(image_id)
        try:
            return image_path.read_bytes()
        except FileNotFoundError:
            raise _not_found(f"图号 {image_id} 的图片") from None
        except OSError as err:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{image_path} 无法读取"
            ) from err

    def iter_images(self) -> Iterator[ImageRecord]:
        """按批次号与编号的先后逐个给出全部的记录。"""
        self._guard()
        if not self._batches.is_dir():
            return
        for directory in sorted(self._batches.iterdir()):
            if _BATCH_ID_RE.fullmatch(directory.name) is None or not directory.is_dir():
                continue
            paths = [
                path
                for path in directory.glob("*.json")
                if path.stem.isdigit() and _visible(path)
            ]
            for path in sorted(paths, key=lambda item: int(item.stem)):
                yield self._read_record(path)

    def find_by_sha(self, sha256: str) -> ImageRecord | None:
        """按内容摘要反查：图片本身或者某次导出的文件。没有时为 None。"""
        for record in self.iter_images():
            if record.image is not None and record.image.sha256 == sha256:
                return record
            if any(item.sha256 == sha256 for item in record.exports):
                return record
        return None

    # -------------------------------------------------------------------------
    # 标记、备注与导出

    def set_mark(self, image_id: str, mark: str, note: str | None) -> ImageRecord:
        """改一张图的标记，可以同时加一条备注。

        异常
        ----------
        PixelgateError
            `request_invalid`：标记不是候选、选中或否决之一；`not_found`：图不存在。
        """
        if mark not in _MARKS:
            raise PixelgateError(
                ErrorCategory.REQUEST_INVALID,
                detail=f"标记只能是 {'、'.join(_MARKS)}",
            )

        def change(current: ImageRecord) -> dict[str, object]:
            notes = [*current.notes]
            if note is not None:
                notes.append(Note(at=now_iso(), text=note))
            return {"mark": mark, "notes": notes}

        return self._modify_record(image_id, change)

    def add_note(self, image_id: str, text: str) -> ImageRecord:
        """给一张图加一条带时刻的备注。"""
        return self._modify_record(
            image_id,
            lambda current: {"notes": [*current.notes, Note(at=now_iso(), text=text)]},
        )

    def add_export(self, image_id: str, dest: Path, sha256: str) -> ImageRecord:
        """记下一次导出的目标路径、时刻与导出文件的摘要；不向目标写任何文件。"""
        if _SHA256_RE.fullmatch(sha256) is None:
            raise PixelgateError(
                ErrorCategory.REQUEST_INVALID, detail="摘要须为 64 位小写十六进制"
            )
        entry = ExportRecord(path=str(dest), at=now_iso(), sha256=sha256)
        return self._modify_record(
            image_id, lambda current: {"exports": [*current.exports, entry]}
        )

    # -------------------------------------------------------------------------
    # 输入图与引用

    def store_input(self, data: bytes, suffix: str) -> str:
        """按内容存放一张输入图，相同的内容只存一份。

        参数
        ----------
        data : bytes
            要发出的那一份字节。
        suffix : str
            后缀，取 `png`、`jpg` 或 `webp`。

        返回
        ----------
        str
            相对数据根的位置，形如 `inputs/<sha256>.<后缀>`。
        """
        self._guard()
        if suffix not in SUFFIXES.values():
            raise PixelgateError(
                ErrorCategory.REQUEST_INVALID,
                detail=f"输入图的后缀只能是 {'、'.join(SUFFIXES.values())}",
            )
        directory = self.data_dir / INPUTS_DIR
        ensure_dir(directory)
        relative = f"{INPUTS_DIR}/{hashlib.sha256(data).hexdigest()}.{suffix}"
        target = self.data_dir / relative
        if not target.exists():
            write_new(target, data)
        return relative

    def resolve_ref(self, ref: str) -> tuple[bytes, str]:
        """取出一个图片引用的字节。

        参数
        ----------
        ref : str
            文件的绝对路径或者图号。

        返回
        ----------
        tuple[bytes, str]
            图片的字节与写进记录的来源（图号，或者文件的路径）。

        异常
        ----------
        PixelgateError
            `not_found`：图号不存在或者那张图没有成功出图；`input_missing`：文件不存在、
            不是普通文件或者不可读；`input_too_large`：文件超过体积上限；
            `request_invalid`：既不是图号也不是绝对路径。
        """
        if _IMAGE_ID_RE.fullmatch(ref) is not None:
            record = self.load_image(ref)
            if record.state != "completed":
                raise _not_found(f"图号 {ref} 没有成功出图")
            return self.image_bytes(ref), ref
        path = Path(ref)
        if not path.is_absolute():
            raise PixelgateError(
                ErrorCategory.REQUEST_INVALID,
                detail="图片的引用须为文件的绝对路径或者图号",
            )
        try:
            if not path.is_file():
                raise PixelgateError(ErrorCategory.INPUT_MISSING, detail=ref)
            if path.stat().st_size > MAX_INPUT_BYTES:
                raise PixelgateError(ErrorCategory.INPUT_TOO_LARGE, detail=ref)
            data = path.read_bytes()
        except OSError:
            raise PixelgateError(ErrorCategory.INPUT_MISSING, detail=ref) from None
        return data, ref

    # -------------------------------------------------------------------------
    # 总览图与取消

    def write_sheet(self, batch_id: str, data: bytes) -> Path:
        """写出一批的总览图；已经有总览图时报 `library_error`，不覆盖。"""
        self._guard()
        path = self._batch_dir(batch_id) / SHEET_FILENAME
        _create(path, data)
        return path

    def sheet_bytes(self, batch_id: str) -> bytes:
        """读出一批的总览图；批次或总览图不存在时报 `not_found`。"""
        self._guard()
        path = self._batch_dir(batch_id) / SHEET_FILENAME
        try:
            return path.read_bytes()
        except FileNotFoundError:
            raise _not_found(f"批次 {batch_id} 的总览图") from None
        except OSError as err:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{path} 无法读取"
            ) from err

    def sheet_path(self, batch_id: str) -> Path:
        """一批的总览图在数据根里的路径；批次或总览图不存在时报 `not_found`。"""
        self._guard()
        path = self._batch_dir(batch_id) / SHEET_FILENAME
        if not path.is_file():
            raise _not_found(f"批次 {batch_id} 的总览图")
        return path

    def request_cancel(self, batch_id: str) -> None:
        """在批次目录里放下取消的记号；已经放过时什么都不做。"""
        self._guard()
        write_new(self._batch_dir(batch_id) / CANCEL_FILENAME, b"")

    def cancel_requested(self, batch_id: str) -> bool:
        """这一批是否已经放下了取消的记号。"""
        self._guard()
        return (self._batch_dir(batch_id) / CANCEL_FILENAME).exists()

    # -------------------------------------------------------------------------
    # 清理与占用

    def _image_size(self, record: ImageRecord) -> int:
        """一张图的记录与图片合计占用的字节数，不存在的文件不计。"""
        record_path, image_path = self._image_paths(record.id)
        return sum(
            path.stat().st_size for path in (record_path, image_path) if path.exists()
        )

    def plan_clean(
        self,
        *,
        older_than_days: int = CLEAN_AFTER_DAYS,
        failed_older_than_days: int = CLEAN_FAILED_AFTER_DAYS,
    ) -> CleanPlan:
        """预演一次清理，不删除任何文件。

        参数
        ----------
        older_than_days : int
            候选与否决的图早于这么多天时删除。
        failed_older_than_days : int
            失败的图早于这么多天时删除。

        返回
        ----------
        CleanPlan
            要删除的图与输入图。已导出与选中的图永久保留；风格预设的参考图里以图号给出的
            图同样保留；被保留的图的父图与参考图（来源是图号的）一并保留，逐级向上；没有被
            留下的记录引用、并且放了一天以上的输入图随清理删除。

        异常
        ----------
        PixelgateError
            `library_error`：某个预设无法读取或者不合法。
        """
        records = list(self.iter_images())
        by_id = {record.id: record for record in records}
        preset_refs = {
            ref
            for name in self.list_presets()
            for ref in self.load_preset(name).references
            if _IMAGE_ID_RE.fullmatch(ref) is not None and ref in by_id
        }
        moment = datetime.now(UTC)

        def expired(record: ImageRecord) -> bool:
            state = life_state(record)
            if state in ("exported", "selected"):
                return False
            days = failed_older_than_days if state == "failed" else older_than_days
            return moment - _parse_time(record.started_at) > timedelta(days=days)

        kept = {record.id for record in records if not expired(record)}
        preset_kept = len(preset_refs - kept)
        kept |= preset_refs
        pending = list(kept)
        while pending:
            record = by_id[pending.pop()]
            related = [record.parent, *(item.source for item in record.inputs)]
            for other in related:
                if other is not None and other in by_id and other not in kept:
                    kept.add(other)
                    pending.append(other)
        doomed = [record for record in records if record.id not in kept]
        referenced = {
            item.stored
            for record in records
            if record.id in kept
            for item in record.inputs
        }
        inputs: list[str] = []
        input_bytes = 0
        directory = self.data_dir / INPUTS_DIR
        if directory.is_dir():
            for path, stat in _input_files(directory):
                relative = f"{INPUTS_DIR}/{path.name}"
                age = moment - datetime.fromtimestamp(stat.st_mtime, UTC)
                if relative not in referenced and age > INPUT_GRACE:
                    inputs.append(relative)
                    input_bytes += stat.st_size
        return CleanPlan(
            images=[record.id for record in doomed],
            inputs=inputs,
            bytes=sum(self._image_size(record) for record in doomed) + input_bytes,
            older_than_days=older_than_days,
            failed_older_than_days=failed_older_than_days,
            preset_kept=preset_kept,
        )

    def apply_clean(self, plan: CleanPlan) -> None:
        """执行一次清理：只删除预演与这时重新推出的清单里都有的图与输入图。

        一批的图都删完时，整个批次目录一并删去。
        """
        fresh = self.plan_clean(
            older_than_days=plan.older_than_days,
            failed_older_than_days=plan.failed_older_than_days,
        )
        images = [item for item in plan.images if item in set(fresh.images)]
        inputs = [item for item in plan.inputs if item in set(fresh.inputs)]
        by_batch: dict[str, list[str]] = {}
        for item in images:
            by_batch.setdefault(item.split("/")[0], []).append(item)
        with self._lock():
            for batch_id, ids in by_batch.items():
                for item in ids:
                    record_path, image_path = self._image_paths(item)
                    image_path.unlink(missing_ok=True)
                    record_path.unlink(missing_ok=True)
                batch = self._read_batch(batch_id)
                left = [item for item in batch.images if item not in ids]
                directory = self._batch_dir(batch_id)
                if not left:
                    shutil.rmtree(directory)
                    logger.info("清理：删去批次 %s", batch_id)
                    continue
                batch = batch.model_copy(update={"images": left})
                write_atomic(directory / BATCH_FILENAME, self._dump(batch))
            for relative in inputs:
                (self.data_dir / relative).unlink(missing_ok=True)
        logger.info("清理：删去 %d 张图、%d 张输入图", len(images), len(inputs))

    def disk_usage(self) -> dict[str, int]:
        """生成库按状态占用的字节数，另有 `inputs` 与 `sheets` 两项。"""
        usage: dict[str, int] = dict.fromkeys((*LIFE_STATES, "inputs", "sheets"), 0)
        for record in self.iter_images():
            usage[life_state(record)] += self._image_size(record)
        directory = self.data_dir / INPUTS_DIR
        if directory.is_dir():
            usage["inputs"] = sum(
                stat.st_size for _path, stat in _input_files(directory)
            )
        if self._batches.is_dir():
            usage["sheets"] = sum(
                path.stat().st_size
                for path in self._batches.glob(f"*/{SHEET_FILENAME}")
            )
        return usage

    # -------------------------------------------------------------------------
    # 预设

    def _preset_path(self, name: str) -> Path:
        """一个预设文件的路径；名字不合法时报 `request_invalid`。"""
        if _PRESET_NAME_RE.fullmatch(name) is None:
            raise PixelgateError(
                ErrorCategory.REQUEST_INVALID,
                detail="预设名只能由文字、数字、下划线与连字符组成，至多 64 个字符",
            )
        return self.data_dir / PRESETS_DIR / f"{name}.toml"

    def save_preset(self, preset: Preset) -> None:
        """保存一个预设；同名的预设被替换。"""
        self._guard()
        path = self._preset_path(preset.name)
        ensure_dir(path.parent)
        lines = []
        if preset.style is not None:
            lines.append(f"style = {json.dumps(preset.style, ensure_ascii=False)}")
        references = ", ".join(
            json.dumps(item, ensure_ascii=False) for item in preset.references
        )
        lines.append(f"references = [{references}]")
        if preset.aspect is not None:
            lines.append(f"aspect = {json.dumps(preset.aspect, ensure_ascii=False)}")
        with self._lock():
            write_atomic(path, ("\n".join(lines) + "\n").encode("utf-8"))

    def load_preset(self, name: str) -> Preset:
        """读出一个预设；不存在时报 `not_found`。"""
        self._guard()
        path = self._preset_path(name)
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise _not_found(f"预设 {name}") from None
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{path} 无法读取"
            ) from None
        try:
            return Preset.model_validate({**data, "name": name})
        except ValidationError:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{path} 不是合法的预设"
            ) from None

    def list_presets(self) -> list[str]:
        """全部预设的名字，按名字排列。"""
        self._guard()
        directory = self.data_dir / PRESETS_DIR
        if not directory.is_dir():
            return []
        return sorted(
            path.stem
            for path in directory.glob("*.toml")
            if _PRESET_NAME_RE.fullmatch(path.stem) is not None
        )

    def remove_preset(self, name: str) -> None:
        """删除一个预设；不存在时报 `not_found`。"""
        self._guard()
        path = self._preset_path(name)
        with self._lock():
            try:
                path.unlink()
            except FileNotFoundError:
                raise _not_found(f"预设 {name}") from None


def _parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _visible(path: Path) -> bool:
    """不以点开头：以点开头的是写到一半的临时文件，遍历生成库时一律跳过。"""
    return not path.name.startswith(".")


def _input_files(directory: Path) -> list[tuple[Path, os.stat_result]]:
    """输入图目录里的文件与各自的 `stat`，按文件名排列。

    跳过以点开头的临时文件，以及列出之后、`stat` 之前被删去的条目。
    """
    files: list[tuple[Path, os.stat_result]] = []
    for path in sorted(directory.iterdir()):
        if not _visible(path):
            continue
        try:
            files.append((path, path.stat()))
        except FileNotFoundError:
            continue
    return files


def _create(path: Path, data: bytes) -> None:
    """排他创建文件；已存在时报 `library_error`，不改动它。"""
    if not write_new(path, data):
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR, detail=f"{path} 已存在，不覆盖"
        )


def _write_temporary(path: Path, data: bytes) -> Path:
    """在 `path` 的目录里排他建立一个 0600 的临时文件并写入，返回它的路径。

    临时文件名是 `.<目标名>.<8 位十六进制>.tmp`。无法建立或写入时报 `library_error`，
    写入失败时删去写了一半的临时文件。
    """
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    if not _write_exclusive(temporary, data):
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR, detail=f"{temporary} 已存在，不覆盖"
        )
    return temporary


def _write_exclusive(path: Path, data: bytes) -> bool:
    """排他建立一个 0600 的文件并写入；已存在时不改动它，返回 False。

    有两个用途：`_write_temporary` 用它建立临时文件；`write_new` 在不支持硬链接的文件
    系统上用它直接建立目标，这时对并发的读者不原子。写入失败时关闭文件、删去写了一半的
    文件，报 `library_error`。
    """
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    except FileExistsError:
        return False
    except OSError as err:
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR, detail=f"{path} 无法建立"
        ) from err
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), FILE_MODE)
            handle.write(data)
    except OSError as err:
        path.unlink(missing_ok=True)
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR, detail=f"{path} 写入失败"
        ) from err
    return True


def _read_format(data_dir: Path) -> int | None:
    """读数据根的格式版本；没有 `format` 文件时返回 None。"""
    path = data_dir / FORMAT_FILENAME
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as err:
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR, detail=f"{path} 无法读取"
        ) from err
    try:
        return int(text.strip())
    except ValueError:
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR, detail=f"{path} 不是整数的格式版本"
        ) from None


def _not_found(what: str) -> PixelgateError:
    return PixelgateError(ErrorCategory.NOT_FOUND, detail=what)


def now_iso() -> str:
    """当前时刻的 ISO 8601 UTC 表示，秒精度。"""
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def ensure_dir(path: Path) -> list[Path]:
    """建立一个目录与它缺失的上级，新建的各级都是 0700，返回新建的路径。

    异常
    ----------
    PixelgateError
        `library_error`：路径已存在而不是目录，或者无法建立。
    """
    if path.exists():
        if not path.is_dir():
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{path} 已存在而不是目录"
            )
        return []
    missing = [path, *(parent for parent in path.parents if not parent.exists())]
    created: list[Path] = []
    for directory in reversed(missing):
        try:
            directory.mkdir(mode=DIR_MODE)
            directory.chmod(DIR_MODE)
        except FileExistsError:
            continue
        except OSError as err:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{directory} 无法建立"
            ) from err
        created.append(directory)
    return created


def write_new(path: Path, data: bytes) -> bool:
    """新建一个 0600 的文件并写入，不覆盖；文件已存在时不改动它，返回 False。

    内容先写进同目录里以点开头、以 `.tmp` 结尾的临时文件，写完之后以硬链接发布到目标，
    再删去临时文件。所以并发的读者要么看不到目标，要么读到完整的内容；几个写者同时新建
    同一个目标时只有一个成功，其余的返回 False。

    这一原子的保证只在支持硬链接的文件系统上成立。目标的文件系统不支持硬链接时（例如
    导出到 FAT、exFAT 或 Windows 盘），退回排他建立目标再写入的写法：仍然保证不覆盖，
    但并发的读者可能读到写了一半的内容。

    异常
    ----------
    PixelgateError
        `library_error`：无法建立、写入或发布。出错时不留下临时文件；退路里写入失败时
        删去写了一半的目标。
    """
    temporary = _write_temporary(path, data)
    try:
        os.link(temporary, path)
    except FileExistsError:
        return False
    except OSError as err:
        if err.errno not in _NO_HARD_LINK_ERRNOS:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{path} 无法建立"
            ) from err
        linked = False
    else:
        linked = True
    finally:
        temporary.unlink(missing_ok=True)
    return linked or _write_exclusive(path, data)


def write_atomic(path: Path, data: bytes) -> None:
    """先写同目录里的临时文件再改名，替换一个已有的文件；新文件是 0600。

    临时文件的写法与 `write_new` 相同。调用方负责持有锁，本函数只保证读者不会读到写了
    一半的内容：读者读到的要么是旧的内容，要么是完整的新内容。
    """
    temporary = _write_temporary(path, data)
    try:
        temporary.replace(path)
    except OSError as err:
        temporary.unlink(missing_ok=True)
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR, detail=f"{path} 写入失败"
        ) from err


@contextlib.contextmanager
def file_lock(path: Path) -> Generator[None]:
    """持有一把排他的文件锁；锁文件不存在时以 0600 建立。

    每次进入都重新打开锁文件，所以同一进程里的几个线程之间同样互斥。
    """
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, FILE_MODE)
    except OSError as err:
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR, detail=f"锁文件 {path} 无法打开"
        ) from err
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def check_format(data_dir: Path) -> bool:
    """核对一个已有的数据根，返回它是否已经带有 `format` 文件。

    异常
    ----------
    PixelgateError
        `library_error`：数据根不是目录、格式版本不符，或者没有 `format` 文件而
        目录非空。
    """
    if not data_dir.is_dir():
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR, detail=f"数据根 {data_dir} 不是目录"
        )
    version = _read_format(data_dir)
    if version is None:
        if any(data_dir.iterdir()):
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR,
                detail=(
                    f"数据根 {data_dir} 里已有内容而没有 {FORMAT_FILENAME} 文件，"
                    "请把旧的内容移到别处之后再运行 pixelgate init"
                ),
            )
        return False
    if version != FORMAT_VERSION:
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR,
            detail=(
                f"数据根 {data_dir} 的格式版本是 {version}，"
                f"本版本认得的是 {FORMAT_VERSION}"
            ),
        )
    return True


def check_data_root(data_dir: Path) -> None:
    """核对数据根已经初始化并且格式版本相符。

    异常
    ----------
    PixelgateError
        `config_invalid`：数据根不存在，说明里提到 `pixelgate init`；
        `library_error`：格式不符，或者缺少 `format` 文件。
    """
    if not data_dir.exists():
        raise PixelgateError(
            ErrorCategory.CONFIG_INVALID,
            detail=f"数据根 {data_dir} 不存在，{INIT_HINT}",
        )
    if not check_format(data_dir):
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR,
            detail=f"数据根 {data_dir} 缺少 {FORMAT_FILENAME} 文件，{INIT_HINT}",
        )


def field_locations(error: ValidationError) -> str:
    """校验失败的位置，只写字段名与序号，不写取值。

    参数
    ----------
    error : ValidationError
        pydantic 的校验错误。

    返回
    ----------
    str
        形如“字段 tasks.0.prompt、tasks.1.candidates”；位置为空时写“整体”。
    """
    places = sorted(
        {
            ".".join(str(part) for part in item["loc"]) or "整体"
            for item in error.errors()
        }
    )
    return "字段 " + "、".join(places)


def parse_batch_request(data: object) -> BatchRequest:
    """把已解析的入参校验成一批任务。

    参数
    ----------
    data : object
        JSON 或 TOML 解析出的对象。

    返回
    ----------
    BatchRequest
        校验之后的一批任务。

    异常
    ----------
    PixelgateError
        `request_invalid`：形态不合法、任务数或候选数或输入图数超出上限，说明里只有字段的
        位置。父图与参考图里的预设部分由批次的执行另行核对。
    """
    try:
        return BatchRequest.model_validate(data)
    except ValidationError as err:
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID, detail=field_locations(err)
        ) from None


def image_id(batch_id: str, number: int) -> str:
    """由批次号与编号组成图号，编号至少两位。"""
    return f"{batch_id}/{number:02d}"


def life_state(record: ImageRecord) -> LifeState:
    """一张图对使用者呈现的状态，由记录推出。

    请求的状态不是 `completed` 时为失败；其余按有没有导出、标记依次判断。
    """
    if record.state != "completed":
        return "failed"
    if record.exports:
        return "exported"
    if record.mark == "selected":
        return "selected"
    if record.mark == "rejected":
        return "rejected"
    return "candidate"
