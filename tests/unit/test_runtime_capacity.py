"""账号余量判断：自动切换挑目标、判断当前账号要不要换，都看这一个结论。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from coreman.core.relay.capacity import Capacity, capacity, of_account

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
SOON = NOW + timedelta(hours=2)
LATER = NOW + timedelta(days=3)
PAST = NOW - timedelta(minutes=5)


def state(p5=None, r5=None, p7=None, r7=None) -> dict:  # type: ignore[no-untyped-def]
    return {
        "rate_limit_5h_used_pct": Decimal(str(p5)) if p5 is not None else None,
        "rate_limit_5h_resets_at": r5,
        "rate_limit_7d_used_pct": Decimal(str(p7)) if p7 is not None else None,
        "rate_limit_7d_resets_at": r7,
    }


@pytest.mark.parametrize(
    "values,exhausted_until,expected",
    [
        # 两个窗口都低于预警线：可用，used 取较高的那个。
        (state(40, SOON, 62.5, LATER), None, Capacity("ok", None, 62.5)),
        # 只有一个窗口有数也算有观测。
        (state(p7=10, r7=LATER), None, Capacity("ok", None, 10.0)),
        # 5 小时到 90% 或 7 天到 95%：紧张。
        (state(90, SOON, 10, LATER), None, Capacity("tight", None, 90.0)),
        (state(10, SOON, 95, LATER), None, Capacity("tight", None, 95.0)),
        (state(89.9, SOON, 94.9, LATER), None, Capacity("ok", None, 94.9)),
        # 窗口到 100% 且重置时间在未来：不用等撞限，本身就算用完。
        (state(100, SOON, 30, LATER), None, Capacity("exhausted", SOON, 100.0)),
        # 两个窗口都满：两个都恢复才可用，取最晚的。
        (state(100, SOON, 100, LATER), None, Capacity("exhausted", LATER, 100.0)),
        # 撞限记下的恢复时间还没到：用完；和窗口的重置时间一起取最晚的。
        (state(40, SOON, 30, LATER), SOON, Capacity("exhausted", SOON, 40.0)),
        (state(100, LATER, 30, LATER), SOON, Capacity("exhausted", LATER, 100.0)),
        # 撞限记下的恢复时间已过：不再算用完。
        (state(40, SOON, 30, LATER), PAST, Capacity("ok", None, 40.0)),
        # 边界：恢复时间正好到了就不再算用完（等到这个时间再认领的任务必须能跑）。
        (state(40, SOON, 30, LATER), NOW, Capacity("ok", None, 40.0)),
        # 边界：重置时间正好到了的窗口按 0% 算。
        (state(100, NOW, 30, LATER), None, Capacity("ok", None, 30.0)),
        # 只有 7 天窗口到 100%：用完，到它重置为止。
        (state(40, SOON, 100, LATER), None, Capacity("exhausted", LATER, 100.0)),
        # 重置时间已过的窗口是上一个周期的读数，按 0% 算。
        (state(100, PAST, 30, LATER), None, Capacity("ok", None, 30.0)),
        (state(96, PAST, 97, PAST), None, Capacity("ok", None, 0.0)),
        # 到了 100% 但不知道什么时候重置：算紧张，同一层没有别的可选时才用它。
        (state(100, None, 30, LATER), None, Capacity("tight", None, 100.0)),
        # 没有任何观测：不知道。
        (state(), None, Capacity("unknown")),
        (None, None, Capacity("unknown")),
        # 没有数但撞过限：用完。
        (None, SOON, Capacity("exhausted", SOON, None)),
    ],
)
def test_capacity_states(values, exhausted_until, expected) -> None:  # type: ignore[no-untyped-def]
    assert capacity(values, exhausted_until, NOW) == expected


def test_unmetered_provider_without_numbers_counts_as_ok() -> None:
    # OpenCode 没有额度数据：没撞过限就按可用算，撞过限照样算用完。
    assert capacity(None, None, NOW, metered=False) == Capacity("ok")
    assert capacity(None, SOON, NOW, metered=False) == Capacity("exhausted", SOON, None)


def account(**kw):  # type: ignore[no-untyped-def]
    base = {
        "five_hour_used_pct": None,
        "five_hour_resets_at": None,
        "seven_day_used_pct": None,
        "seven_day_resets_at": None,
        "probed_at": None,
        "observation": None,
        "exhausted_until": None,
    }
    return SimpleNamespace(**{**base, **kw})


def relay(**kw):  # type: ignore[no-untyped-def]
    base = {
        "rate_limit_5h_used_pct": None,
        "rate_limit_5h_resets_at": None,
        "rate_limit_7d_used_pct": None,
        "rate_limit_7d_resets_at": None,
        "rate_limit_probed_at": None,
        "quota_observation": None,
    }
    return SimpleNamespace(**{**base, **kw})


def test_of_account_reads_the_account_row_when_it_has_an_observation() -> None:
    row = account(
        five_hour_used_pct=Decimal("95"), five_hour_resets_at=SOON, observation={"windows": {}}
    )
    # 实例列上的旧数不看。
    stale = relay(rate_limit_5h_used_pct=Decimal("1"), rate_limit_5h_resets_at=SOON)
    assert of_account(row, "claude", NOW, relay=stale) == Capacity("tight", None, 95.0)


def test_of_account_falls_back_to_the_instance_columns() -> None:
    # 账号行没有观测（单席位节点、刚升级）：用实例额度列上的数。
    current = relay(rate_limit_7d_used_pct=Decimal("5"), rate_limit_7d_resets_at=LATER)
    assert of_account(None, "claude", NOW, relay=current) == Capacity("ok", None, 5.0)
    assert of_account(account(), "claude", NOW, relay=current) == Capacity("ok", None, 5.0)
    # 账号行上撞限记下的恢复时间照样生效。
    hit = account(exhausted_until=SOON)
    assert of_account(hit, "claude", NOW, relay=current) == Capacity("exhausted", SOON, 5.0)
    # 备用席位没有实例列可用：不知道。
    assert of_account(None, "claude", NOW) == Capacity("unknown")
    assert of_account(None, "opencode", NOW) == Capacity("ok")
