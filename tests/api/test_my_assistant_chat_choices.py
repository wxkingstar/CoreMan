"""挑托管范围用的会话清单：最近活跃的、按名字搜的；已经不托管的也在里面，能勾回来。

替身接在飞书的 HTTP 出口，授权、名单拦截、限频识别与令牌刷新都走真的代码。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import chat_choices, settings
from coreman.core.db.models import FeishuPersonalGrant
from coreman.core.feishu_personal import service as personal
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_existing
from tests.api.my_assistant_helpers import URL, code
from tests.integration.shift_helpers import last_sent, say
from tests.integration.watch_helpers import FakeFeishuApi, Hit, Watched, assistant, tokens

pytestmark = pytest.mark.usefixtures("assistant_master")
CHATS, SEARCH = "/im/v1/chats", "/im/v1/chats/search"
MEMBERS = "im:chat.members:read"


@dataclass
class Directory(FakeFeishuApi):
    """列会话之外，再加上搜会话、会话成员；`refuse` 是列会话时飞书回的错误码。

    成员接口与飞书一样：按要的那种编号给，一次只给要的那么多个。
    """

    found: list[dict[str, Any]] = field(default_factory=list)
    members: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    refuse: int | None = None

    async def http(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        path = url.removeprefix(personal.BASE)
        if path == CHATS and self.refuse is not None:
            self.hits.append(Hit(path, dict(kwargs.get("params") or {}), ""))
            return {"code": self.refuse, "msg": "upstream text that must not travel"}
        if path != SEARCH and not path.endswith("/members"):
            return await super().http(method, url, **kwargs)
        params = dict(kwargs.get("params") or {})
        self.hits.append(Hit(path, params, ""))
        if path == SEARCH:
            return {"code": 0, "data": {"items": list(self.found)}}
        people = self.members.get(path.split("/")[-2], [])[: int(params.get("page_size", 20))]
        if params.get("member_id_type", "open_id") != "open_id":
            people = [{**one, "member_id": f"other-{one['member_id']}"} for one in people]
        return {"code": 0, "data": {"items": people}}


def group(chat_id: str, name: str) -> dict[str, Any]:
    return {"chat_id": chat_id, "name": name, "chat_mode": "group"}


def direct(chat_id: str) -> dict[str, Any]:
    """单聊在会话列表里没有名字。"""
    return {"chat_id": chat_id, "name": "", "chat_mode": "p2p"}


async def owner(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    expired: bool = False,
    members: bool = True,
) -> tuple[Watched, Directory]:
    """登录着的所有者；`members` 为假时他的授权里没有读群成员这一项。"""
    api = Directory()
    monkeypatch.setattr(personal, "_http", api.http)
    who = await assistant(db_session, expired=expired)
    if members:
        grant = await grant_of(db_session, who)
        grant.scopes = [*grant.scopes, MEMBERS]
        grant.requested_scopes = [*(grant.requested_scopes or []), MEMBERS]
        await db_session.commit()
    await login_existing(client, db_session, who.owner)
    return who, api


async def grant_of(session: AsyncSession, who: Watched) -> FeishuPersonalGrant:
    found = await session.get(
        FeishuPersonalGrant, (who.bot.id, who.owner.id), populate_existing=True
    )
    assert found is not None
    return found


async def listed(client: httpx.AsyncClient, **params: str) -> list[dict[str, str]]:
    response = await client.get(f"{URL}/settings/chats", params=params)
    assert response.status_code == 200, response.text
    items: list[dict[str, str]] = response.json()["data"]["items"]
    return items


async def test_chats_that_were_taken_out_can_be_ticked_back(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who, api = await owner(client, db_session, monkeypatch)
    await settings.update(
        db_session, who.bot.id, now=utcnow(), ignored_chats=["oc_noisy", "oc_boss"]
    )
    await db_session.commit()
    api.chats = [
        group("oc_team", "报价群"),
        direct(who.chat_id),
        direct("oc_boss"),
        group("oc_noisy", "闲聊群"),
        group("oc_team", "报价群"),
        {"name": "没有编号的"},
        group("", "编号是空的"),
    ]
    api.members["oc_boss"] = [
        {"member_id": who.open_id, "name": "张三"},
        {"member_id": "ou_boss", "name": "李四"},
    ]
    # 按最近活跃的先后：不托管的群与单聊都在；所有者与助理的私聊不在；重复的只留一次；
    # 单聊的名字是对方的，不是所有者自己的。
    assert await listed(client) == [
        {"chat_id": "oc_team", "name": "报价群", "kind": "group"},
        {"chat_id": "oc_boss", "name": "李四", "kind": "p2p"},
        {"chat_id": "oc_noisy", "name": "闲聊群", "kind": "group"},
    ]
    asked = api.hits[0]
    assert asked.path == CHATS
    assert asked.params["types"] == "p2p,group"
    assert asked.params["sort_type"] == "ByActiveTimeDesc"
    # 不说要多少个，飞书只给前 20 个：后面的会话就挑不到了。
    assert int(asked.params["page_size"]) == chat_choices.LIMIT
    # 只列名字：没有读任何会话的消息。
    assert not [path for path in api.paths() if "messages" in path]


async def test_searching_asks_feishu_to_search(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    who, api = await owner(client, db_session, monkeypatch)
    api.chats = [group("oc_team", "报价群")]
    api.found = [
        direct(who.chat_id),
        group("oc_old", "去年的报价群"),
        {**direct("oc_wang"), "name": "王五（报价）"},
    ]
    assert await listed(client, query="报价") == [
        {"chat_id": "oc_old", "name": "去年的报价群", "kind": "group"},
        {"chat_id": "oc_wang", "name": "王五（报价）", "kind": "p2p"},
    ]
    # 单聊已经带着名字时用它，不再多调一次成员接口。
    [asked] = api.hits
    assert asked.path == SEARCH and asked.params["query"] == "报价"
    assert int(asked.params["page_size"]) == chat_choices.LIMIT


async def test_a_direct_chat_whose_peer_cannot_be_read_is_still_listed(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """授权里没有读成员这一项：名字补不出来，但会话照样列出来，别的会话不受影响。"""
    _who, api = await owner(client, db_session, monkeypatch, members=False)
    api.chats = [direct("oc_li"), group("oc_team", "报价群")]
    assert await listed(client) == [
        {"chat_id": "oc_li", "name": "", "kind": "p2p"},
        {"chat_id": "oc_team", "name": "报价群", "kind": "group"},
    ]


async def test_a_long_list_is_bounded(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _who, api = await owner(client, db_session, monkeypatch)
    people = chat_choices.P2P_NAMES + 2
    api.chats = [direct(f"oc_p{n}") for n in range(people)]
    api.chats += [group(f"oc_g{n}", "长" * 80) for n in range(chat_choices.LIMIT)]
    api.members = {f"oc_p{n}": [{"member_id": f"ou_{n}", "name": "李四"}] for n in range(people)}
    items = await listed(client)
    assert len(items) == chat_choices.LIMIT
    # 每补一个名字要多调一次飞书：补到上限为止，其余的留空。
    named = [item for item in items[:people] if item["name"]]
    assert len(named) == chat_choices.P2P_NAMES
    assert len([path for path in api.paths() if path.endswith("/members")]) == len(named)
    assert items[-1]["name"] == "长" * chat_choices.MAX_NAME


@pytest.mark.parametrize(
    ("trouble", "status", "reason"),
    [
        (None, 200, None),
        ("limited", 429, "feishu_busy"),
        (230001, 502, "feishu_unavailable"),
        (99991668, 409, "authorization_required"),
    ],
)
async def test_what_feishu_answers_is_told_and_the_new_token_is_kept(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    trouble: str | int | None,
    status: int,
    reason: str | None,
) -> None:
    """访问令牌过期、这一次里刚刷新过：刷新令牌只能用一次，列不成也要把结果落库。"""
    who, api = await owner(client, db_session, monkeypatch, expired=True)
    api.chats = [group("oc_team", "报价群")]
    if trouble == "limited":
        api.limited[CHATS] = 30
    elif isinstance(trouble, int):
        api.refuse = trouble
    response = await client.get(f"{URL}/settings/chats")
    assert response.status_code == status and "upstream" not in response.text
    if reason is not None:
        assert code(response) == reason
    assert api.refreshes == 1
    if reason == "authorization_required":
        # 飞书说这份授权已经失效：记下来，之后不再拿它去试。
        grant = await grant_of(db_session, who)
        assert grant.status == "expired" and grant.token_enc is None
    else:
        assert (await tokens(db_session, who))["access_token"] == "u-access-r1"


@pytest.mark.parametrize(
    ("setup", "reason"),
    [("not_authorized", "authorization_required"), ("stopping", "assistant_unavailable")],
)
async def test_without_a_usable_authorization_feishu_is_not_asked(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    setup: str,
    reason: str,
) -> None:
    who, api = await owner(client, db_session, monkeypatch)
    if setup == "not_authorized":
        (await grant_of(db_session, who)).status = "expired"
    else:
        who.bot.assistant_state = "deprovisioning"
    await db_session.commit()
    refused = await client.get(f"{URL}/settings/chats")
    assert refused.status_code == 409 and code(refused) == reason
    assert api.hits == []


async def test_the_private_chat_card_offers_the_same_chats_as_the_page(
    client: httpx.AsyncClient,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    who, api = await owner(client, db_session, monkeypatch)
    await settings.update(db_session, who.bot.id, now=utcnow(), ignored_chats=["oc_boss"])
    await db_session.commit()
    api.chats = [direct(who.chat_id), direct("oc_boss"), group("oc_team", "报价群")]
    api.members["oc_boss"] = [
        {"member_id": who.open_id, "name": "张三"},
        {"member_id": "ou_boss", "name": "李四"},
    ]
    page = await listed(client)
    done, relay = await say(
        db_engine, db_session, who.bot, "托管设置", sender=who.pid, chat_id=who.chat_id
    )
    assert done.result == {"assistant": "scope_offered"} and relay.requests == []
    sent = await last_sent(db_session, who.bot)
    assert sent is not None
    box = sent.payload["card"]["body"]["elements"][1]["elements"][0]
    assert [one["value"] for one in box["options"]] == [item["chat_id"] for item in page]
    assert [one["text"]["content"] for one in box["options"]] == ["单聊：李四", "群：报价群"]
    assert box["selected_values"] == ["oc_boss"]
