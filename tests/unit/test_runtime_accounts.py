"""席位 → 账号的解析：额度按账号记，平台靠它知道一条上报属于哪个账号。"""

from types import SimpleNamespace

import pytest

from coreman.core.relay.accounts import SeatRef, seat_ref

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
