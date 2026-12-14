"""席位 → 账号的解析：额度按账号记，平台靠它知道一条上报属于哪个账号。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from coreman.core.relay.accounts import SeatRef, clear_if_recovered, exhausted_until, seat_ref

SEAT = "aaaaaaaaaaaa"


def node(cap: dict, *, provider: str = "claude", node_id: str = "node-1") -> SimpleNamespace:
    return SimpleNamespace(id=node_id, capabilities={provider: cap})


SEATS = {
    "account": "A@Example.com",
    "seats": [
        {"id": "default", "account": "A@Example.com", "active": True},
        {"id": SEAT, "account": " b@example.com ", "active": False},
    ],
}


@pytest.mark.parametrize(
    "cap,seat_id,expected",
    [
        # 不带席位号（旧节点的上报）与当前席位：当前席位的账号，小写。
        (SEATS, None, SeatRef("a@example.com", True, "a@example.com")),
        (SEATS, "default", SeatRef("a@example.com", True, "a@example.com")),
        # 备用席位：它自己的账号，不是当前席位。
        (SEATS, SEAT, SeatRef("b@example.com", False, "b@example.com")),
        # 清单里没有的席位（已移除）：解析不出账号。
        (SEATS, "bbbbbbbbbbbb", SeatRef("", False, "")),
        # 旧节点不报席位清单：只有一个席位，账号取顶层那一项。
        (
            {"account": "Solo@Example.com"},
            None,
            SeatRef("solo@example.com", True, "solo@example.com"),
        ),
        (
            {"account": "Solo@Example.com"},
            "default",
            SeatRef("solo@example.com", True, "solo@example.com"),
        ),
        # 连账号都没报。
        ({}, None, SeatRef("", True, "")),
    ],
)
def test_seat_ref_resolves_the_account_of_a_seat(cap, seat_id, expected):
    assert seat_ref(node(cap), "claude", seat_id) == expected


def test_seat_ref_without_a_node_or_provider_entry():
    assert seat_ref(None, "claude", None) == SeatRef("", True, "")
    assert seat_ref(node(SEATS), "codex", SEAT) == SeatRef("", True, "")
    assert seat_ref(None, "opencode", None) == SeatRef("", True, "")


OPENCODE = {
    "account": "OpenCode-Go",
    "seats": [
        {"id": "default", "account": "OpenCode-Go", "active": True},
        {"id": SEAT, "account": "OpenCode-Go", "active": False},
        {"id": "cccccccccccc", "account": "", "active": False},
    ],
}


def test_opencode_seats_are_separate_accounts_that_show_the_same_provider_name():
    """OpenCode 只报服务商名，同名的席位各用各的 API Key：键按节点和席位区分，给人看的不变。"""
    one = node(OPENCODE, provider="opencode", node_id="node-1")
    other = node(OPENCODE, provider="opencode", node_id="node-2")
    default = seat_ref(one, "opencode", "default")
    standby = seat_ref(one, "opencode", SEAT)
    elsewhere = seat_ref(other, "opencode", "default")
    assert default == SeatRef("opencode-go#node-1:default", True, "OpenCode-Go")
    assert standby == SeatRef(f"opencode-go#node-1:{SEAT}", False, "OpenCode-Go")
    assert elsewhere == SeatRef("opencode-go#node-2:default", True, "OpenCode-Go")
    # 同一台节点的两个席位、两台节点上的同名席位：三个不同的键，显示的是同一个名字。
    assert len({default.account, standby.account, elsewhere.account}) == 3
    assert {default.name, standby.name, elsewhere.name} == {"OpenCode-Go"}
    # 不带席位号按当前席位算，和点名当前席位是同一个键。
    assert seat_ref(one, "opencode", None) == default
    # 没登录（没报服务商名）的席位解析不出账号。
    assert seat_ref(one, "opencode", "cccccccccccc") == SeatRef("", False, "")
    # 旧节点不报席位清单：只有默认席位。
    legacy = node({"account": "opencode-go"}, provider="opencode", node_id="node-3")
    assert seat_ref(legacy, "opencode", None) == SeatRef(
        "opencode-go#node-3:default", True, "opencode-go"
    )


NOW = datetime(2026, 11, 1, 12, tzinfo=UTC)
FALLBACK = exhausted_until(
    SimpleNamespace(
        **dict.fromkeys(
            (
                "five_hour_used_pct",
                "five_hour_resets_at",
                "seven_day_used_pct",
                "seven_day_resets_at",
            )
        )
    ),
    NOW,
)


def usage(five=None, five_reset=None, seven=None, seven_reset=None) -> SimpleNamespace:
    return SimpleNamespace(
        five_hour_used_pct=None if five is None else Decimal(five),
        five_hour_resets_at=five_reset,
        seven_day_used_pct=None if seven is None else Decimal(seven),
        seven_day_resets_at=seven_reset,
    )


@pytest.mark.parametrize(
    "row,expected",
    [
        # 用量刚好 90% 算用完：取它的重置时间。
        (usage("90", NOW + timedelta(hours=2)), NOW + timedelta(hours=2)),
        # 89.99% 还不算：没有可用的重置时间，退回半小时后再试。
        (usage("89.99", NOW + timedelta(hours=2)), FALLBACK),
        # 重置时间就是现在、或已经过去：不是未来的恢复时间，退回半小时后再试。
        (usage("100", NOW), FALLBACK),
        (usage("100", NOW - timedelta(minutes=1)), FALLBACK),
        # 两个窗口都到了：取最早的未来重置时间。
        (
            usage("95", NOW + timedelta(hours=5), "100", NOW + timedelta(days=2)),
            NOW + timedelta(hours=5),
        ),
    ],
)
def test_exhausted_until(row, expected):
    assert exhausted_until(row, NOW) == expected


def recovered_row(five: str, seven: str, *, observed: datetime, hit: datetime):
    return SimpleNamespace(
        exhausted_until=NOW + timedelta(hours=1),
        last_limit_hit_at=hit,
        observation={},
        five_hour_used_pct=Decimal(five),
        five_hour_observed_at=observed,
        seven_day_used_pct=Decimal(seven),
        seven_day_observed_at=observed,
    )


@pytest.mark.parametrize(
    "five,seven,observed_after,clears",
    [
        ("89.99", "10", 1, True),
        # 刚好 90% 不算恢复。
        ("90", "10", 1, False),
        ("10", "90", 1, False),
        # 观测时间等于撞限时间：不比撞限晚，不能证明已恢复。
        ("10", "10", 0, False),
        ("10", "10", -1, False),
    ],
)
def test_clear_if_recovered(five, seven, observed_after, clears):
    hit = NOW - timedelta(minutes=10)
    row = recovered_row(five, seven, observed=hit + timedelta(seconds=observed_after), hit=hit)
    clear_if_recovered(row)
    assert (row.exhausted_until is None) is clears


@pytest.mark.parametrize(
    "until_after_hit,seven,observed_after,clears",
    [
        # 恢复时间取自 7 天窗口的重置时间（撞的是它），它撞限后降到 90% 以下：清。
        (timedelta(hours=20), "0", 1, True),
        # 还在 90% 以上、或观测不比撞限晚：不清。
        (timedelta(hours=20), "95", 1, False),
        (timedelta(hours=20), "0", 0, False),
        # 恢复时间是半小时兜底（撞的是看不见的限额）：没数的窗口照旧拦着。
        (timedelta(minutes=30), "0", 1, False),
    ],
)
def test_clear_if_recovered_without_a_five_hour_window(
    until_after_hit, seven, observed_after, clears
):
    """Codex 不报 5 小时窗口：7 天窗口恢复（如用了重置券）后不该一直等到原来的恢复时间。"""
    hit = NOW - timedelta(minutes=10)
    row = SimpleNamespace(
        exhausted_until=hit + until_after_hit,
        last_limit_hit_at=hit,
        observation={},
        five_hour_used_pct=None,
        five_hour_observed_at=None,
        seven_day_used_pct=Decimal(seven),
        seven_day_observed_at=hit + timedelta(seconds=observed_after),
    )
    clear_if_recovered(row)
    assert (row.exhausted_until is None) is clears


def test_clear_if_recovered_needs_at_least_one_window_with_data():
    hit = NOW - timedelta(minutes=10)
    row = SimpleNamespace(
        exhausted_until=hit + timedelta(hours=20),
        last_limit_hit_at=hit,
        observation={},
        five_hour_used_pct=None,
        five_hour_observed_at=None,
        seven_day_used_pct=None,
        seven_day_observed_at=None,
    )
    clear_if_recovered(row)
    assert row.exhausted_until is not None


def test_active_seat_is_the_one_marked_active_or_default() -> None:
    from coreman.core.relay.accounts import active_seat

    assert active_seat(node(SEATS), "claude") == "default"
    switched = {
        "seats": [
            {"id": "default", "account": "a@example.com", "active": False},
            {"id": SEAT, "account": "b@example.com", "active": True},
        ]
    }
    assert active_seat(node(switched), "claude") == SEAT
    # 旧节点不报席位清单、别的 AI、没有节点：都只有默认席位。
    assert active_seat(node({"account": "solo@example.com"}), "claude") == "default"
    assert active_seat(node(SEATS), "codex") == "default"
    assert active_seat(None, "claude") == "default"


def test_claude_token_seats_are_keyed_by_seat_and_show_the_label():
    """长期令牌登录的 Claude 席位读不到邮箱：键按节点和席位区分，给人看席位名。"""
    cap = {
        "account": "",
        "seats": [
            {"id": "default", "account": "", "active": True, "auth": "token", "label": ""},
            {"id": SEAT, "account": "", "active": False, "auth": "token", "label": "张三"},
            {"id": "cccccccccccc", "account": "", "active": False, "label": "未登录"},
        ],
    }
    one = node(cap, node_id="node-1")
    assert seat_ref(one, "claude", None) == SeatRef("token#node-1:default", True, "")
    assert seat_ref(one, "claude", SEAT) == SeatRef(f"token#node-1:{SEAT}", False, "张三")
    assert seat_ref(one, "claude", "cccccccccccc") == SeatRef("", False, "")
    assert seat_ref(node(cap, node_id="node-2"), "claude", SEAT).account == f"token#node-2:{SEAT}"
    # 节点报了邮箱就按邮箱。
    cap["seats"][1]["account"] = "B@example.com"
    assert seat_ref(one, "claude", SEAT) == SeatRef("b@example.com", False, "b@example.com")
