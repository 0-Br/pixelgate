"""用量：窗口读数的保存、阈值提示、大额的估算、授权的发放与核销。

用量文件在状态目录里，写明最近一次的窗口读数、本窗口里已经提示过的百分点、校准值与还
有效的授权。几个进程共用一个状态目录，读改写都持有状态目录里的一把文件锁，提示经用量
文件去重。窗口以重置时刻区分。

响应头里没有读数（或者最近的读数所在的窗口已经重置）时，已用百分比由生成库的记录
估算：回看的范围里已发出的图的输出 token 之和除以每一个百分点对应的 token 数。回看
的范围是最近 24 小时；保存的读数的窗口已经重置时，从由它推出的最近一次重置算起，不计
重置之前发出的图。估算只计本工具发出的请求，一切输出里都标明是估算。从已知的重置时刻算起时，
回看的范围都在新窗口之内，估算只会偏低；没有读数、只回看 24 小时时，回看里可能含有
真实窗口开始之前的图，估算也可能偏高。每一个百分点对应的 token 数是校准值：同一个
窗口里读到两次不同的百分比时，用其间的 token 增量更新它。

提示的百分点与大额的份额是把关的规则，写成本模块的常量，不做成配置。
"""

import contextlib
import logging
import math
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from pixelgate.config import Config
from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.gateway import QuotaReading
from pixelgate.library import (
    ImageRecord,
    Library,
    QuotaRecord,
    ensure_dir,
    file_lock,
    write_atomic,
)

logger = logging.getLogger(__name__)

#: 已用百分比越过这几个百分点时提示，每个窗口每个百分点一次。
NOTIFY_PERCENTS = (50, 80, 100)
#: 一批预计的消耗超过窗口总量的这个份额时，要先取得大额的授权。
LARGE_BATCH_FRACTION = 0.1
FULL_PERCENT = 100
#: 从来没有读数时，每一个百分点对应的输出 token 数；取自订阅路线的实测（约 4800）。
DEFAULT_TOKENS_PER_PERCENT = 4800.0
#: 近期没有出过图时，每张图的平均输出 token；取自实测里 3:2 画幅的中间一档。
DEFAULT_IMAGE_TOKENS = 600.0
#: 计算近期平均时取最近的多少张图。
RECENT_IMAGES = 50
#: 估算已用百分比时回看的时长。
ESTIMATE_WINDOW_SECONDS = 24 * 3600
#: 只有估算时，同一个百分点在这么长的时间之内只提示一次。
ESTIMATE_NOTICE_SECONDS = 24 * 3600
#: 大额的授权在发放之后多久失效。
LARGE_GRANT_SECONDS = 3600
#: 读数的窗口长度不明时，credits 的授权至多有效多久。
CREDITS_GRANT_FALLBACK_SECONDS = 24 * 3600

USAGE_FILENAME = "usage.json"
LOCK_FILENAME = "usage.lock"

type GrantKind = Literal["large", "credits"]


@dataclass(frozen=True, slots=True)
class UsageSnapshot:
    """当前的用量。

    `used_percent` 是已用百分比，`estimated` 为真时出自估算；`reset_at` 是窗口重置的
    时刻（秒级时间戳），只有读数时才有；`images_in_window` 与 `tokens_in_window` 是
    本窗口（估算时是回看的范围，见模块的说明）里本工具发出的图的张数与输出 token 之和。
    """

    used_percent: float | None
    estimated: bool
    reset_at: int | None
    images_in_window: int
    tokens_in_window: int


@dataclass(frozen=True, slots=True)
class Grant:
    """一份授权：种类、还剩的张数、用途与失效的时刻（秒级时间戳）。"""

    kind: GrantKind
    images: int
    reason: str
    expires_at: int


class _UsageState(BaseModel):
    """用量文件的内容。"""

    model_config = ConfigDict(extra="forbid")

    reading: QuotaRecord | None = None
    notified_reset_at: int | None = None
    notified: list[int] = Field(default_factory=list)
    #: 只有估算时每个百分点最近一次提示的时刻（秒级时间戳），与上面按窗口的去重分开。
    estimate_notified: dict[int, float] = Field(default_factory=dict)
    tokens_per_percent: float = DEFAULT_TOKENS_PER_PERCENT
    anchor_reset_at: int | None = None
    anchor_percent: int | None = None
    anchor_tokens: int | None = None
    grants: list[Grant] = Field(default_factory=list)


class Quota:
    """一个状态目录上的用量。

    参数
    ----------
    state_dir : Path
        状态目录，写入时按需建立。
    config : Config
        配置。
    library : Library
        生成库，估算与校准从它的记录取 token 数。
    now : Callable[[], float]
        时钟，返回秒级时间戳。
    """

    def __init__(
        self,
        state_dir: Path,
        config: Config,
        library: Library,
        *,
        now: Callable[[], float] = time.time,
    ) -> None:
        """保存依赖与时钟；状态目录这时不建立。"""
        self._state_dir = state_dir
        self._config = config
        self._library = library
        self._now = now
        self._notices: list[str] = []
        self._notices_lock = threading.Lock()

    # -------------------------------------------------------------------------
    # 用量文件

    @property
    def _path(self) -> Path:
        return self._state_dir / USAGE_FILENAME

    def _load(self) -> _UsageState:
        """读出用量文件；没有时是空的状态，读不出或不合法时报 `library_error`。"""
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return _UsageState()
        except OSError as err:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{self._path} 无法读取"
            ) from err
        try:
            return _UsageState.model_validate_json(text)
        except ValidationError:
            raise PixelgateError(
                ErrorCategory.LIBRARY_ERROR, detail=f"{self._path} 不是合法的用量文件"
            ) from None

    @contextlib.contextmanager
    def _transaction(self) -> Generator[_UsageState]:
        """在锁里读出用量文件，退出时写回；块里抛出异常时不写回。"""
        ensure_dir(self._state_dir)
        with file_lock(self._state_dir / LOCK_FILENAME):
            state = self._load()
            yield state
            data = (state.model_dump_json(indent=2) + "\n").encode("utf-8")
            write_atomic(self._path, data)

    def _read(self) -> _UsageState:
        """只读地取用量文件，不建立状态目录。"""
        if not self._state_dir.is_dir():
            return _UsageState()
        with file_lock(self._state_dir / LOCK_FILENAME):
            return self._load()

    def _notify(self, text: str) -> None:
        """记下一条提示，等 `take_notices` 取走。"""
        with self._notices_lock:
            self._notices.append(text)

    # -------------------------------------------------------------------------
    # 读数与估算

    def _valid_reading(self, state: _UsageState) -> QuotaRecord | None:
        """保存的读数；没有读数或者它的窗口已经重置时为 None。"""
        reading = state.reading
        if reading is None or self._now() >= reading.reset_at:
            return None
        return reading

    def _sent_since(self, start: float) -> tuple[list[ImageRecord], int]:
        """开始时刻不早于 `start` 的已发出的图，以及它们的输出 token 之和。"""
        records = [
            record
            for record in self._library.iter_images()
            if record.state in ("completed", "unknown")
            and _timestamp(record.started_at) >= start
        ]
        tokens = sum(record.output_tokens or 0 for record in records)
        return records, tokens

    def _snapshot(self, state: _UsageState) -> UsageSnapshot:
        """按有效的读数给出用量；没有时按回看范围里的输出 token 估算。

        回看的下界取最近 24 小时的起点与最近一次重置之中较晚的一个。最近一次重置由保存的
        读数推出：`reset_at` 加上整数个窗口长度、不晚于现在的最大值；窗口长度不大于零时
        取 `reset_at` 本身。重置之前发出的图属于上一个窗口，不计入。
        """
        reading = self._valid_reading(state)
        if reading is not None:
            start = reading.reset_at - reading.window_minutes * 60
            records, tokens = self._sent_since(start)
            return UsageSnapshot(
                used_percent=float(reading.used_percent),
                estimated=False,
                reset_at=reading.reset_at,
                images_in_window=len(records),
                tokens_in_window=tokens,
            )
        moment = self._now()
        start = moment - ESTIMATE_WINDOW_SECONDS
        if state.reading is not None:
            start = max(start, _latest_reset(state.reading, moment))
        records, tokens = self._sent_since(start)
        return UsageSnapshot(
            used_percent=tokens / state.tokens_per_percent,
            estimated=True,
            reset_at=None,
            images_in_window=len(records),
            tokens_in_window=tokens,
        )

    def _average_tokens(self) -> float:
        """近期每张图的平均输出 token；近期没有出过图时取缺省值。"""
        tokens = [
            record.output_tokens
            for record in self._library.iter_images()
            if record.state == "completed" and record.output_tokens is not None
        ][-RECENT_IMAGES:]
        return sum(tokens) / len(tokens) if tokens else DEFAULT_IMAGE_TOKENS

    def snapshot(self) -> UsageSnapshot:
        """当前的用量。"""
        return self._snapshot(self._read())

    def tokens_per_percent(self) -> float:
        """当前的校准值：每一个百分点对应的输出 token 数。"""
        return self._read().tokens_per_percent

    def observe(self, reading: QuotaReading | None) -> None:
        """保存一次响应带回的读数，更新校准值，必要时记下提示。

        参数
        ----------
        reading : QuotaReading | None
            响应头里的读数；None 表示这次响应没有带回读数。

        说明
        ----------
        已用百分比越过 `NOTIFY_PERCENTS` 之一时记一行提示，一次越过几个时只记一行；
        限额名与上一次不同，或者 credits 余额的响应头有值并且比上一次小时，记一行
        credits 正在被扣的提示。窗口重置时，已经提示过的百分点清空，credits 的授权
        失效。

        `reading` 为 None 而且没有还有效的读数时，按估算的百分比判断阈值，提示里写明
        是估算。估算没有重置时刻，所以同一个百分点在 24 小时之内只提示一次；这一种
        去重与按窗口的去重分开记，互不影响。
        """
        if reading is None:
            self._observe_estimate()
            return
        record = QuotaRecord.model_validate(reading, from_attributes=True)
        start = record.reset_at - record.window_minutes * 60
        _records, tokens = self._sent_since(start)
        with self._transaction() as state:
            previous = state.reading
            if state.notified_reset_at != record.reset_at:
                state.notified_reset_at = record.reset_at
                state.notified = []
                if previous is not None and previous.reset_at != record.reset_at:
                    state.grants = [
                        grant for grant in state.grants if grant.kind != "credits"
                    ]
            crossed = [
                percent
                for percent in NOTIFY_PERCENTS
                if record.used_percent >= percent and percent not in state.notified
            ]
            if crossed:
                state.notified = sorted({*state.notified, *crossed})
                self._notify(
                    f"图像额度已用 {record.used_percent}%，"
                    f"将在 {local_time(record.reset_at)} 重置"
                )
            if previous is not None:
                self._credits_notice(previous, record)
            self._calibrate(state, record, tokens)
            state.reading = record

    def _observe_estimate(self) -> None:
        """没有有效的读数时，按估算的百分比判断阈值，每个百分点 24 小时之内提示一次。"""
        with self._transaction() as state:
            if self._valid_reading(state) is not None:
                return
            used = self._snapshot(state).used_percent or 0.0
            moment = self._now()
            crossed = [
                percent
                for percent in NOTIFY_PERCENTS
                if used >= percent
                and moment - state.estimate_notified.get(percent, -math.inf)
                >= ESTIMATE_NOTICE_SECONDS
            ]
            if not crossed:
                return
            for percent in crossed:
                state.estimate_notified[percent] = moment
            self._notify(
                f"图像额度估算已用约 {used:.0f}%（估算，只计本工具发出的请求，"
                "通常偏低；读不到窗口的重置时刻）"
            )

    def _credits_notice(self, previous: QuotaRecord, current: QuotaRecord) -> None:
        """限额名变了或者 credits 余额变小时，记一条 credits 可能正在被扣的提示。"""
        old = _balance(previous.credits_balance)
        new = _balance(current.credits_balance)
        dropped = old is not None and new is not None and new < old
        if previous.active_limit != current.active_limit or dropped:
            balance = (
                f"读到的余额是 {current.credits_balance}"
                if current.credits_balance is not None
                else "读不到余额"
            )
            self._notify(
                f"credits 可能正在被扣：生效的限额是 {current.active_limit}，{balance}"
            )

    @staticmethod
    def _calibrate(state: _UsageState, record: QuotaRecord, tokens: int) -> None:
        """同一个窗口里百分比上升时，用其间的 token 增量更新校准值并移动锚点。"""
        same_window = state.anchor_reset_at == record.reset_at
        if (
            same_window
            and state.anchor_percent is not None
            and state.anchor_tokens is not None
        ):
            delta_percent = record.used_percent - state.anchor_percent
            delta_tokens = tokens - state.anchor_tokens
            if delta_percent <= 0:
                return
            if delta_tokens > 0:
                state.tokens_per_percent = delta_tokens / delta_percent
        state.anchor_reset_at = record.reset_at
        state.anchor_percent = record.used_percent
        state.anchor_tokens = tokens

    def take_notices(self) -> list[str]:
        """取走本实例记下的提示，取走之后清空。"""
        with self._notices_lock:
            notices, self._notices = self._notices, []
        return notices

    # -------------------------------------------------------------------------
    # 授权

    def _valid_grant(
        self, state: _UsageState, kind: GrantKind, images: int = 1
    ) -> Grant | None:
        """这一种类里还没有失效、张数不少于 `images` 的第一份授权；没有时为 None。"""
        moment = self._now()
        for grant in state.grants:
            if (
                grant.kind == kind
                and grant.expires_at > moment
                and grant.images >= images
            ):
                return grant
        return None

    def check_submission(self, images: int) -> Grant | None:
        """提交时的检查：大额与 credits 两条，不满足时整批拒绝；通过时占用大额的授权。

        参数
        ----------
        images : int
            这一批要发出的图的张数（候选展开之后）。

        返回
        ----------
        Grant | None
            这一批动用的大额授权；不是大额时为 None。检查与占用在同一个加锁的事务里
            完成，这份授权这时已经从用量文件里移出，并发的另一次提交看不到它。调用方在
            批次没能建立时以 `release` 归还，建立之后什么都不做。

        说明
        ----------
        预计的消耗是张数乘以近期每张图的平均输出 token，再按校准值折成百分比。超过窗口的
        十分之一时要有一份张数够用的大额授权；已用加预计达到 100 时要有一份还有张数的
        credits 授权。拒绝时不改动用量文件。

        异常
        ----------
        PixelgateError
            `approval_required`：说明里写明原因、已用与预计的百分比，判断出自估算时写明。
        """
        with self._transaction() as state:
            snapshot = self._snapshot(state)
            used = snapshot.used_percent or 0.0
            expected = images * self._average_tokens() / state.tokens_per_percent
            large = expected > FULL_PERCENT * LARGE_BATCH_FRACTION
            may_use_credits = used + expected >= FULL_PERCENT
            large_grant = self._valid_grant(state, "large", images) if large else None
            missing = []
            if large and large_grant is None:
                missing.append("这一批预计的消耗超过窗口的十分之一，需要大额授权")
            if may_use_credits and self._valid_grant(state, "credits") is None:
                missing.append(
                    "已用加这一批的预计达到 100%，可能动用 credits，需要 credits 授权"
                )
            if missing:
                source = "，判断出自估算" if snapshot.estimated else ""
                raise PixelgateError(
                    ErrorCategory.APPROVAL_REQUIRED,
                    detail=(
                        "；".join(missing)
                        + f"（已用 {used:.1f}%，这一批 {images} 张预计 {expected:.1f}%"
                        + f"{source}）"
                    ),
                )
            if large_grant is not None:
                state.grants = [
                    item for item in state.grants if item is not large_grant
                ]
            return large_grant

    def release(self, grant: Grant) -> None:
        """归还 `check_submission` 占用的一份授权，用于批次没能建立的情形。

        授权已经失效时不放回；这期间又发放了同一种类、还有效的授权时也不放回，因为新的
        授权按 `grant` 的约定取代旧的。两种情形各记一条日志。
        """
        with self._transaction() as state:
            if grant.expires_at <= self._now():
                logger.info("归还的 %s 授权已经失效，不放回", grant.kind)
                return
            if self._valid_grant(state, grant.kind, 0) is not None:
                logger.info("已有新发放的 %s 授权，归还的旧授权不放回", grant.kind)
                return
            state.grants = [*state.grants, grant]

    def check_request(self) -> bool:
        """每个请求发出之前的检查。

        返回
        ----------
        bool
            这个请求是否在 credits 的授权之下发出；是时已经核销一张。

        异常
        ----------
        PixelgateError
            `approval_required`：已用达到 100 而没有还有张数的 credits 授权。
        """
        with self._transaction() as state:
            snapshot = self._snapshot(state)
            used = snapshot.used_percent or 0.0
            if used < FULL_PERCENT:
                return False
            grant = self._valid_grant(state, "credits")
            if grant is None:
                source = "（估算）" if snapshot.estimated else ""
                raise PixelgateError(
                    ErrorCategory.APPROVAL_REQUIRED,
                    detail=f"已用 {used:.1f}%{source}，没有还有张数的 credits 授权",
                )
            state.grants = [
                replace(item, images=item.images - 1) if item is grant else item
                for item in state.grants
            ]
            return True

    def consume(self, images: int = 1) -> None:
        """核销 credits 的授权：减去给定的张数，至多减到零。

        没有有效的 credits 授权时记一条警告，不报错。大额的授权由 `check_submission`
        占用，不经本方法。
        """
        with self._transaction() as state:
            grant = self._valid_grant(state, "credits", 0)
            if grant is None:
                logger.warning("核销 credits 授权时没有有效的授权")
                return
            state.grants = [
                replace(item, images=max(0, item.images - images))
                if item is grant
                else item
                for item in state.grants
            ]

    def grant(self, kind: GrantKind, images: int, reason: str) -> Grant:
        """发放一份授权，替换同一种类的旧授权。

        参数
        ----------
        kind : {"large", "credits"}
            大额只对随后的一次提交有效，一小时之内没有用掉就失效；credits 到本窗口重置
            为止。
        images : int
            张数的上限，至少为 1。
        reason : str
            一句用途。

        返回
        ----------
        Grant
            发放的授权。

        异常
        ----------
        PixelgateError
            `request_invalid`：张数小于 1 或者用途为空。
        """
        if images < 1:
            raise PixelgateError(ErrorCategory.REQUEST_INVALID, detail="张数至少为 1")
        if not reason.strip():
            raise PixelgateError(ErrorCategory.REQUEST_INVALID, detail="用途不能为空")
        with self._transaction() as state:
            moment = int(self._now())
            if kind == "large":
                expires = moment + LARGE_GRANT_SECONDS
            else:
                reading = self._valid_reading(state)
                expires = (
                    reading.reset_at
                    if reading is not None
                    else moment + CREDITS_GRANT_FALLBACK_SECONDS
                )
            granted = Grant(kind=kind, images=images, reason=reason, expires_at=expires)
            state.grants = [
                *(item for item in state.grants if item.kind != kind),
                granted,
            ]
        return granted


def _timestamp(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def _latest_reset(reading: QuotaRecord, moment: float) -> float:
    """保存的读数已经过了重置时刻时，不晚于 `moment` 的最近一次重置。

    窗口按固定的长度接连重置，所以是 `reset_at + k × 窗口长度` 里不晚于 `moment` 的
    最大值；窗口长度不大于零时无从推算，取 `reset_at`。
    """
    window = reading.window_minutes * 60
    if window <= 0:
        return reading.reset_at
    periods = math.floor((moment - reading.reset_at) / window)
    return reading.reset_at + max(periods, 0) * window


def _balance(text: str | None) -> float | None:
    """credits 余额的响应头原文换成数值；没有或者不是数时为 None。"""
    if text is None:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def local_time(timestamp: int) -> str:
    """秒级时间戳写成本机时区的 ISO 时刻，例如 `2027-01-16T05:00:00+09:00`。

    阈值的提示、`pixelgate usage` 与授权的输出都用这一种写法。
    """
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")
