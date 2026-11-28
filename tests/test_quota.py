"""用量：读数的保存、阈值提示、估算与校准、大额与 credits 的授权。时钟经参数注入。"""

import io
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from pixelgate.config import Config, Roots
from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.gateway import QuotaReading
from pixelgate.library import (
    BatchRequest,
    ImageRecord,
    Library,
    PromptRecord,
    TaskSpec,
)
from pixelgate.quota import (
    DEFAULT_TOKENS_PER_PERCENT,
    LARGE_BATCH_FRACTION,
    NOTIFY_PERCENTS,
    Quota,
)

#: 测试的起始时刻，窗口在它之后 12 小时重置。
T0 = 1_800_000_000.0
RESET = int(T0) + 12 * 3600
WINDOW_MINUTES = 1440


class Clock:
    """可以拨动的时钟。"""

    def __init__(self) -> None:
        self.value = T0

    def __call__(self) -> float:
        return self.value


def iso(timestamp: float) -> str:
    moment = datetime.fromtimestamp(timestamp, UTC)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def reading(
    used: int,
    *,
    reset: int = RESET,
    limit: str | None = "imagegen_premium",
    balance: str | None = None,
) -> QuotaReading:
    return QuotaReading(
        used_percent=used,
        window_minutes=WINDOW_MINUTES,
        reset_at=reset,
        active_limit=limit,
        has_credits=balance is not None,
        credits_balance=balance,
        observed_at=iso(T0),
    )


def png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def quota(roots: Roots, config: Config, library: Library, clock: Clock) -> Quota:
    return Quota(roots.state_dir, config, library, now=clock)


@pytest.fixture
def add_images(library: Library) -> Callable[[int, int, float], None]:
    """在生成库里写下几张已经完成的图，每张带给定的输出 token 与开始的时刻。"""
    batch = library.create_batch(BatchRequest(tasks=[TaskSpec(name="t", prompt="猫")]))
    counter = iter(range(1, 1000))

    def _add(count: int, tokens: int, started: float) -> None:
        for _ in range(count):
            number = next(counter)
            record = ImageRecord(
                id=f"{batch.id}/{number:02d}",
                batch_id=batch.id,
                number=number,
                task_name="t",
                intent=None,
                candidate=1,
                prompt=PromptRecord(
                    full="猫",
                    style=None,
                    task="猫",
                    aspect=None,
                    transparent=None,
                    preset=None,
                ),
                operation="generate",
                aspect=None,
                transparent=False,
                pid=os.getpid(),
                started_at=iso(started),
            )
            library.start_image(batch.id, record)
            library.finish_image(
                record.model_copy(
                    update={"state": "completed", "output_tokens": tokens}
                ),
                png(),
            )

    return _add


def category_of(action: Callable[[], object]) -> PixelgateError:
    with pytest.raises(PixelgateError) as caught:
        action()
    assert caught.value.category is ErrorCategory.APPROVAL_REQUIRED
    return caught.value


# -----------------------------------------------------------------------------
# 常量


def test_constants() -> None:
    assert NOTIFY_PERCENTS == (50, 80, 100)
    assert LARGE_BATCH_FRACTION == 0.1


# -----------------------------------------------------------------------------
# 阈值提示


def test_each_threshold_noticed_once(quota: Quota) -> None:
    quota.observe(reading(10))
    assert quota.take_notices() == []
    quota.observe(reading(55))
    first = quota.take_notices()
    assert len(first) == 1
    assert "55%" in first[0]
    quota.observe(reading(60))
    assert quota.take_notices() == []
    quota.observe(reading(81))
    assert len(quota.take_notices()) == 1
    quota.observe(reading(100))
    assert len(quota.take_notices()) == 1
    quota.observe(reading(100))
    assert quota.take_notices() == []


def test_jump_over_two_thresholds_gives_one_line(quota: Quota) -> None:
    quota.observe(reading(85))
    assert len(quota.take_notices()) == 1
    quota.observe(reading(90))
    assert quota.take_notices() == []


def test_notice_mentions_reset_time_in_local_zone(
    quota: Quota, monkeypatch: pytest.MonkeyPatch
) -> None:
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", "Asia/Tokyo")
            time.tzset()
            quota.observe(reading(50))
            [notice] = quota.take_notices()
    finally:
        time.tzset()
    tokyo = datetime.fromtimestamp(RESET, ZoneInfo("Asia/Tokyo"))
    assert tokyo.isoformat(timespec="seconds") in notice
    assert tokyo.isoformat(timespec="seconds").endswith("+09:00")


def test_window_reset_notices_again(quota: Quota) -> None:
    quota.observe(reading(55))
    quota.take_notices()
    quota.observe(reading(55, reset=RESET + 86400))
    assert len(quota.take_notices()) == 1


def test_take_notices_clears(quota: Quota) -> None:
    quota.observe(reading(55))
    assert quota.take_notices()
    assert quota.take_notices() == []


def test_two_instances_share_dedup(
    roots: Roots, config: Config, library: Library, clock: Clock
) -> None:
    first = Quota(roots.state_dir, config, library, now=clock)
    second = Quota(roots.state_dir, config, library, now=clock)
    first.observe(reading(55))
    second.observe(reading(56))
    assert len(first.take_notices()) == 1
    assert second.take_notices() == []


def test_state_file_permissions(quota: Quota, roots: Roots, loose_umask: None) -> None:
    quota.observe(reading(10))
    assert roots.state_dir.stat().st_mode & 0o777 == 0o700
    for path in roots.state_dir.iterdir():
        assert path.stat().st_mode & 0o777 == 0o600


# -----------------------------------------------------------------------------
# 读数、估算与校准


def test_snapshot_from_reading(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(3, 600, T0 - 3600)
    quota.observe(reading(8))
    snapshot = quota.snapshot()
    assert snapshot.used_percent == 8
    assert snapshot.estimated is False
    assert snapshot.reset_at == RESET
    assert snapshot.images_in_window == 3
    assert snapshot.tokens_in_window == 1800


def test_estimate_without_reading(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(2, 4800, T0 - 3600)
    add_images(5, 4800, T0 - 30 * 3600)
    snapshot = quota.snapshot()
    assert snapshot.estimated is True
    assert snapshot.reset_at is None
    assert snapshot.images_in_window == 2
    assert snapshot.used_percent == pytest.approx(2 * 4800 / DEFAULT_TOKENS_PER_PERCENT)


def test_reading_after_reset_falls_back_to_estimate(quota: Quota, clock: Clock) -> None:
    quota.observe(reading(40))
    clock.value = RESET + 1
    assert quota.snapshot().estimated is True


def test_estimate_after_reset_skips_images_before_reset(
    quota: Quota, clock: Clock, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(90, PERCENT_TOKENS, T0 - 3600)
    quota.observe(reading(90))
    clock.value = RESET + 60
    snapshot = quota.snapshot()
    assert snapshot.estimated is True
    assert snapshot.images_in_window == 0
    assert snapshot.used_percent == 0


def test_estimate_after_reset_counts_images_after_reset(
    quota: Quota, clock: Clock, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(90, PERCENT_TOKENS, T0 - 3600)
    quota.observe(reading(90))
    clock.value = RESET + 600
    add_images(3, PERCENT_TOKENS, RESET + 60)
    snapshot = quota.snapshot()
    assert snapshot.images_in_window == 3
    assert snapshot.used_percent == pytest.approx(3.0)


def test_batch_after_reset_needs_no_credits(
    quota: Quota, clock: Clock, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(90, PERCENT_TOKENS, T0 - 3600)  # 每张约 1%
    quota.observe(reading(90))
    clock.value = RESET + 60
    quota.grant("large", 15, "重置之后的一批")
    # 预计 15%：要大额的授权，不要 credits 的授权。
    assert quota.check_submission(15) is not None


def test_estimate_starts_at_latest_reset(
    quota: Quota, clock: Clock, add_images: Callable[[int, int, float], None]
) -> None:
    quota.observe(reading(40))
    day = WINDOW_MINUTES * 60
    clock.value = RESET + 2 * day + 3600  # 保存的重置时刻之后又重置过一次
    add_images(5, PERCENT_TOKENS, RESET + day + 7200)  # 24 小时之内、最近一次重置之前
    add_images(2, PERCENT_TOKENS, RESET + 2 * day + 60)
    snapshot = quota.snapshot()
    assert snapshot.images_in_window == 2
    assert snapshot.used_percent == pytest.approx(2.0)


def test_calibration_updates_from_two_readings(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(2, 1000, T0 - 3600)
    quota.observe(reading(2))
    add_images(5, 2000, T0 - 1800)
    quota.observe(reading(4))
    assert quota.tokens_per_percent() == pytest.approx(5000.0)
    add_images(1, 3000, T0 - 600)
    quota.observe(reading(5))
    assert quota.tokens_per_percent() == pytest.approx(3000.0)


def test_calibration_default_without_readings(quota: Quota) -> None:
    assert quota.tokens_per_percent() == DEFAULT_TOKENS_PER_PERCENT


def test_calibration_not_changed_by_unchanged_percent(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(1, 1000, T0 - 3600)
    quota.observe(reading(2))
    add_images(1, 1000, T0 - 1800)
    quota.observe(reading(2))
    assert quota.tokens_per_percent() == DEFAULT_TOKENS_PER_PERCENT


# -----------------------------------------------------------------------------
# 大额的授权


def test_large_submission_rejected_without_grant(quota: Quota) -> None:
    quota.observe(reading(10))
    # 缺省的每张 600 个 token、每 1% 4800 个 token：100 张约 12.5%。
    error = category_of(lambda: quota.check_submission(100))
    assert "十分之一" in error.message_safe


def test_small_submission_passes(quota: Quota) -> None:
    quota.observe(reading(10))
    quota.check_submission(10)


def test_large_grant_lets_one_submission_through(quota: Quota) -> None:
    quota.observe(reading(10))
    granted = quota.grant("large", 100, "一套配图")
    assert granted.expires_at == int(T0) + 3600
    assert quota.check_submission(100) == granted
    category_of(lambda: quota.check_submission(100))


def test_small_submission_holds_no_grant(quota: Quota) -> None:
    quota.observe(reading(10))
    granted = quota.grant("large", 100, "一套配图")
    assert quota.check_submission(10) is None
    assert quota.check_submission(100) == granted


def test_rejected_submission_leaves_grants_alone(quota: Quota) -> None:
    quota.observe(reading(10))
    granted = quota.grant("large", 90, "一套配图")
    category_of(lambda: quota.check_submission(100))
    assert quota.check_submission(90) == granted  # 90 张约 11%，仍是大额


def test_released_grant_is_usable_again(quota: Quota) -> None:
    quota.observe(reading(10))
    granted = quota.grant("large", 100, "一套配图")
    held = quota.check_submission(100)
    assert held is not None
    quota.release(held)
    assert quota.check_submission(100) == granted


def test_expired_grant_not_released(quota: Quota, clock: Clock) -> None:
    quota.observe(reading(10))
    quota.grant("large", 100, "一套配图")
    held = quota.check_submission(100)
    assert held is not None
    clock.value = T0 + 3601
    quota.release(held)
    clock.value = T0
    category_of(lambda: quota.check_submission(100))


def test_large_grant_expires(quota: Quota, clock: Clock) -> None:
    quota.observe(reading(10))
    quota.grant("large", 100, "一套配图")
    clock.value = T0 + 3601
    category_of(lambda: quota.check_submission(100))


def test_large_grant_too_small(quota: Quota) -> None:
    quota.observe(reading(10))
    quota.grant("large", 50, "一套配图")
    category_of(lambda: quota.check_submission(100))


def test_estimated_judgement_is_labelled(quota: Quota) -> None:
    error = category_of(lambda: quota.check_submission(100))
    assert "估算" in error.message_safe


# -----------------------------------------------------------------------------
# credits 的授权


def test_credits_needed_when_batch_would_cross_full(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(4, 4800, T0 - 3600)  # 近期每张 4800 个 token，即每张约 1%
    quota.observe(reading(95))
    error = category_of(lambda: quota.check_submission(9))
    assert "credits" in error.message_safe


def test_credits_grant_lets_submission_through(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(4, 4800, T0 - 3600)
    quota.observe(reading(95))
    quota.grant("credits", 9, "赶一套图")
    quota.check_submission(9)


def test_check_request_below_full(quota: Quota) -> None:
    quota.observe(reading(99))
    assert quota.check_request() is False


def test_check_request_at_full_without_grant(quota: Quota) -> None:
    quota.observe(reading(100))
    category_of(quota.check_request)


def test_check_request_counts_down_grant(quota: Quota) -> None:
    quota.observe(reading(100))
    quota.grant("credits", 2, "赶一套图")
    assert quota.check_request() is True
    assert quota.check_request() is True
    category_of(quota.check_request)


def test_credits_grant_lapses_at_window_reset(quota: Quota) -> None:
    quota.observe(reading(100))
    granted = quota.grant("credits", 5, "赶一套图")
    assert granted.expires_at == RESET
    quota.observe(reading(100, reset=RESET + 86400))
    category_of(quota.check_request)


def test_credits_grant_expires_by_clock(quota: Quota, clock: Clock) -> None:
    quota.observe(reading(100))
    quota.grant("credits", 5, "赶一套图")
    clock.value = RESET + 1
    quota.observe(reading(100, reset=RESET + 86400))
    category_of(quota.check_request)


def test_consume_credits(quota: Quota) -> None:
    quota.observe(reading(100))
    quota.grant("credits", 3, "赶一套图")
    quota.consume(3)
    category_of(quota.check_request)


@pytest.mark.parametrize(("images", "reason"), [(0, "x"), (2, "  ")])
def test_grant_rejects_bad_input(quota: Quota, images: int, reason: str) -> None:
    with pytest.raises(PixelgateError) as caught:
        quota.grant("credits", images, reason)
    assert caught.value.category is ErrorCategory.REQUEST_INVALID


def test_grant_survives_new_instance(
    roots: Roots, config: Config, library: Library, clock: Clock
) -> None:
    first = Quota(roots.state_dir, config, library, now=clock)
    first.observe(reading(100))
    first.grant("credits", 1, "赶一套图")
    second = Quota(roots.state_dir, config, library, now=clock)
    assert second.check_request() is True


# -----------------------------------------------------------------------------
# credits 是否在扣


def test_limit_name_change_noticed(quota: Quota) -> None:
    quota.observe(reading(100, limit="imagegen_premium"))
    quota.take_notices()
    quota.observe(reading(100, limit="credits"))
    notices = quota.take_notices()
    assert any("credits" in notice for notice in notices)


def test_balance_drop_noticed(quota: Quota) -> None:
    quota.observe(reading(100, balance="20.5"))
    quota.take_notices()
    quota.observe(reading(100, balance="19.0"))
    [notice] = quota.take_notices()
    assert "19.0" in notice


def test_balance_steady_not_noticed(quota: Quota) -> None:
    quota.observe(reading(100, balance="20.5"))
    quota.take_notices()
    quota.observe(reading(100, balance="20.5"))
    assert quota.take_notices() == []


def test_observe_none_keeps_state(quota: Quota) -> None:
    quota.observe(reading(30))
    quota.observe(None)
    assert quota.snapshot().used_percent == 30


def test_state_file_in_state_dir(quota: Quota, roots: Roots) -> None:
    quota.observe(reading(30))
    assert any(path.suffix == ".json" for path in roots.state_dir.iterdir())
    assert Path(roots.state_dir).is_dir()


# -----------------------------------------------------------------------------
# 只有估算时的阈值提示

#: 缺省的校准值下，一张 4800 个 token 的图约合 1%。
PERCENT_TOKENS = int(DEFAULT_TOKENS_PER_PERCENT)


def test_estimate_crossing_noticed(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(52, PERCENT_TOKENS, T0 - 3600)
    quota.observe(None)
    [notice] = quota.take_notices()
    assert "估算" in notice
    assert "通常偏低" in notice
    assert "52" in notice


def test_estimate_below_threshold_not_noticed(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(49, PERCENT_TOKENS, T0 - 3600)
    quota.observe(None)
    assert quota.take_notices() == []


def test_estimate_threshold_once_within_a_day(
    quota: Quota, clock: Clock, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(52, PERCENT_TOKENS, T0 - 3600)
    quota.observe(None)
    quota.take_notices()
    clock.value = T0 + 6 * 3600
    quota.observe(None)
    assert quota.take_notices() == []


def test_estimate_threshold_again_after_a_day(
    quota: Quota, clock: Clock, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(52, PERCENT_TOKENS, T0 - 3600)
    quota.observe(None)
    quota.take_notices()
    clock.value = T0 + 24 * 3600 + 1
    add_images(52, PERCENT_TOKENS, clock.value - 600)
    quota.observe(None)
    [notice] = quota.take_notices()
    assert "估算" in notice


def test_estimate_next_threshold_noticed(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(52, PERCENT_TOKENS, T0 - 3600)
    quota.observe(None)
    quota.take_notices()
    add_images(30, PERCENT_TOKENS, T0 - 1800)
    quota.observe(None)
    assert len(quota.take_notices()) == 1
    quota.observe(None)
    assert quota.take_notices() == []


def test_estimate_jump_gives_one_line(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(101, PERCENT_TOKENS, T0 - 3600)
    quota.observe(None)
    assert len(quota.take_notices()) == 1


def test_estimate_dedup_shared_between_instances(
    roots: Roots,
    config: Config,
    library: Library,
    clock: Clock,
    add_images: Callable[[int, int, float], None],
) -> None:
    add_images(52, PERCENT_TOKENS, T0 - 3600)
    first = Quota(roots.state_dir, config, library, now=clock)
    second = Quota(roots.state_dir, config, library, now=clock)
    first.observe(None)
    second.observe(None)
    assert len(first.take_notices()) == 1
    assert second.take_notices() == []


def test_no_estimate_notice_while_reading_valid(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    quota.observe(reading(10))
    add_images(60, PERCENT_TOKENS, T0 - 3600)
    quota.observe(None)
    assert quota.take_notices() == []


def test_estimate_dedup_does_not_block_reading_notice(
    quota: Quota, add_images: Callable[[int, int, float], None]
) -> None:
    add_images(52, PERCENT_TOKENS, T0 - 3600)
    quota.observe(None)
    assert len(quota.take_notices()) == 1
    quota.observe(reading(55))
    [notice] = quota.take_notices()
    assert "估算" not in notice


def test_reading_dedup_does_not_block_estimate_notice(
    quota: Quota, clock: Clock, add_images: Callable[[int, int, float], None]
) -> None:
    quota.observe(reading(55))
    quota.take_notices()
    clock.value = RESET + 601
    add_images(52, PERCENT_TOKENS, RESET + 1)  # 重置之后发出，计入估算
    quota.observe(None)
    [notice] = quota.take_notices()
    assert "估算" in notice
