"""业务系统管自己发起的任务：按员工、AI 员工、群筛选和取消，看群忙不忙，停掉确认后的续接轮，
以及引用群消息前向飞书核对那条消息。"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks import groups
from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    ApiTask,
    AuditLog,
    Bot,
    OutboxItem,
    Task,
    User,
    UserReached,
)
from tests.api.test_api_task_client_groups_api import _routed, _start
from tests.api.test_api_task_clients_api import _setup as _member_setup
from tests.api.test_escalations import Signed
from tests.integration.worker_helpers import MASTER

RUN = "/api/infra/tasks/run"
CANCEL = "/api/infra/tasks/run/cancel"


async def _second_bot(session: AsyncSession, first: Bot, client_key: str) -> Bot:
    """再配一个 AI 员工，并允许这个业务系统驱动它。"""
    bot = Bot(
        bot_key="stock_bot",
        platform="feishu",
        name="库存",
        created_by=first.created_by,
        relay_server_id=first.relay_server_id,
        model=first.model,
        working_dir="/data/skills/stock_bot",
        credentials_enc=first.credentials_enc,
        env_vars_enc=first.env_vars_enc,
        api_access=True,
    )
    session.add(bot)
    await session.flush()
    caller = await session.get(ApiClient, client_key)
    assert caller is not None
    caller.bot_ids = [first.id, bot.id]
    await session.commit()
    return bot


async def _cancelled(session: AsyncSession) -> set[str]:
    """库里真的被要求停下的 API 任务。"""
    rows = await session.scalars(
        select(ApiTask.id)
        .join(Task, Task.id == ApiTask.task_id)
        .where(Task.cancel_requested_at.is_not(None))
    )
    return {str(i) for i in rows}


# ---- 按员工、AI 员工、群筛选 ----


async def _run_for(client: Any, user: str, bot_key: str, prompt: str) -> str:
    created = await client.post(RUN, json={"user": user, "bot_key": bot_key, "prompt": prompt})
    assert created.status_code == 202, created.text
    return str(created.json()["data"]["id"])


async def _listed(client: Any, **params: str) -> list[str]:
    got = await client.get(RUN, params=params)
    assert got.status_code == 200, got.text
    return [t["id"] for t in got.json()["data"]["items"]]


async def _two_members_two_bots(client: Any, session: AsyncSession) -> dict[str, str]:
    """替两位员工各发起一条，另让其中一位再交给第二个 AI 员工一条。"""
    first = await _member_setup(client, session)
    second = await _second_bot(session, first, "intake")
    alice = await session.scalar(select(User.id).where(User.login_name == "u-alice"))
    session.add(UserReached(bot_id=second.id, user_id=alice, platform_chat_id="p2p-alice-2"))
    await session.commit()
    return {
        "alice": await _run_for(client, "alice", "sales_bot", "识别截图"),
        "bob": await _run_for(client, "bob", "sales_bot", "识别截图"),
        "alice_stock": await _run_for(client, "alice", "stock_bot", "查库存"),
    }


async def test_cancelling_for_one_member_leaves_the_others_running(client, db_session):
    ids = await _two_members_two_bots(client, db_session)
    assert await _listed(client, user="bob") == [ids["bob"]]
    done = await client.post(CANCEL, json={"user": "bob"})
    assert done.status_code == 200 and done.json()["data"]["cancelled"] == [ids["bob"]]
    assert await _cancelled(db_session) == {ids["bob"]}
    assert await _listed(client) == [ids["alice"], ids["alice_stock"]]


async def test_cancelling_for_one_bot_leaves_the_others_running(client, db_session):
    ids = await _two_members_two_bots(client, db_session)
    assert await _listed(client, bot_key="stock_bot") == [ids["alice_stock"]]
    # 条件一起给就要都符合：这位员工没有交给它的任务，一条也不停。
    both = await client.post(CANCEL, json={"bot_key": "stock_bot", "user": "bob"})
    assert both.status_code == 200 and both.json()["data"]["cancelled"] == []
    assert await _cancelled(db_session) == set()
    done = await client.post(CANCEL, json={"bot_key": "stock_bot"})
    assert done.status_code == 200 and done.json()["data"]["cancelled"] == [ids["alice_stock"]]
    assert await _cancelled(db_session) == {ids["alice_stock"]}


@pytest.mark.parametrize(
    ("who", "status", "why"),
    [({"bot_key": "nobody"}, 404, "AI 员工不存在"), ({"user": "nobody"}, 403, "邮箱前缀")],
    ids=["bot", "member"],
)
async def test_unknown_filter_is_an_error_not_everything(client, db_session, who, status, why):
    """写错了名字不能当成「不筛」：那会把所有任务都停掉。"""
    await _two_members_two_bots(client, db_session)
    listed = await client.get(RUN, params=who)
    assert listed.status_code == status and why in listed.json()["message"]
    refused = await client.post(CANCEL, json=who)
    assert refused.status_code == status and why in refused.json()["message"]
    assert await _cancelled(db_session) == set()


async def _two_groups(client: Any, session: AsyncSession) -> tuple[Bot, dict[str, str]]:
    """同一个 AI 员工在两个群里各承接一条。"""
    bot = await _routed(client, session)
    session.add(
        ApiClientGroupRoute(
            client_key="monitor",
            bot_id=bot.id,
            chat_id="oc_orders",
            service_user_id=await session.scalar(
                select(User.id).where(User.login_name == "svc-ops")
            ),
        )
    )
    await session.commit()
    ids = {}
    for chat_id in ("oc_alerts", "oc_orders"):
        body = {"bot_key": "sales_bot", "prompt": "告警", "chat_id": chat_id}
        created = await client.post(RUN, json=body)
        assert created.status_code == 202, created.text
        ids[chat_id] = created.json()["data"]["id"]
    return bot, ids


async def test_cancelling_for_one_group_leaves_the_other_running(client, db_session):
    _, ids = await _two_groups(client, db_session)
    assert await _listed(client, chat_id="oc_orders") == [ids["oc_orders"]]
    # 同时指定 AI 员工时，群的条件照样算数。
    done = await client.post(CANCEL, json={"bot_key": "sales_bot", "chat_id": "oc_orders"})
    assert done.status_code == 200 and done.json()["data"]["cancelled"] == [ids["oc_orders"]]
    assert await _cancelled(db_session) == {ids["oc_orders"]}
    said = await db_session.scalars(
        select(OutboxItem.target).where(OutboxItem.dedupe_key.like("api-task:%:cancelled"))
    )
    assert said.all() == [{"chat_id": "oc_orders"}]


async def test_group_filter_never_matches_a_members_private_chat(client, db_session):
    """群筛选只看群承接的任务：代员工发起的那条记着私聊会话号，不能被它碰到。"""
    await _member_setup(client, db_session)
    await _run_for(client, "alice", "sales_bot", "识别截图")
    assert await _listed(client, chat_id="p2p-ou_alice") == []
    done = await client.post(CANCEL, json={"chat_id": "p2p-ou_alice"})
    assert done.status_code == 200 and done.json()["data"]["cancelled"] == []
    assert await _cancelled(db_session) == set()


# ---- 群忙不忙 ----


async def _group_states(client: Any, **params: str) -> list[dict[str, Any]]:
    got = await client.get(RUN, params=params)
    assert got.status_code == 200, got.text
    return list(got.json()["data"]["groups"])


async def _running(session: AsyncSession, bot: Bot, chat_id: str) -> Task:
    """群里的人 @ 它提的问题正在处理。"""
    task = await tasks.enqueue(
        session, tasks.NewTask(bot_id=bot.id, kind="chat", session_key=chat_id)
    )
    assert task is not None
    task.status = "running"
    await session.commit()
    return task


async def test_someone_elses_turn_makes_the_group_busy_but_is_not_mine(client, db_session):
    bot, ids = await _two_groups(client, db_session)
    await _running(db_session, bot, "oc_alerts")
    alerts, orders = await _group_states(client)
    assert (alerts["chat_id"], alerts["busy"], alerts["running_mine"]) == (
        "oc_alerts",
        True,
        False,
    )
    # 自己那条还在排队；另一个群不受影响。
    assert alerts["queued"] == 1
    assert (orders["chat_id"], orders["busy"], orders["running_mine"]) == (
        "oc_orders",
        False,
        False,
    )
    # 换成自己的任务在跑，才算自己的。
    row = await db_session.get(ApiTask, uuid.UUID(ids["oc_orders"]))
    (await db_session.get(Task, row.task_id)).status = "running"
    await db_session.commit()
    (orders,) = await _group_states(client, chat_id="oc_orders")
    assert (orders["busy"], orders["running_mine"], orders["queued"]) == (True, True, 0)


async def test_busy_is_told_per_bot_and_counts_a_turn_just_claimed(client, db_session):
    """同一个群里别的 AI 员工在忙不算它忙；刚被认领、还没开跑的那轮已经占着它了。"""
    first = await _routed(client, db_session)
    second = await _second_bot(db_session, first, "monitor")
    await _running(db_session, second, "oc_alerts")
    (seen,) = await _group_states(client)
    assert (seen["bot_key"], seen["busy"], seen["running_mine"]) == ("sales_bot", False, False)
    claimed = await _running(db_session, first, "oc_alerts")
    claimed.status = "claimed"
    await db_session.commit()
    (seen,) = await _group_states(client)
    assert (seen["busy"], seen["running_mine"]) == (True, False)


async def test_another_systems_task_in_the_group_is_not_mine(client, db_session):
    bot = await _routed(client, db_session)
    monitor = await db_session.get(ApiClient, "monitor")
    db_session.add(
        ApiClient(
            app_key="other",
            name="别的系统",
            scopes=["tasks"],
            bot_ids=[bot.id],
            secret_enc=monitor.secret_enc,
        )
    )
    await db_session.flush()
    svc = await db_session.scalar(select(User.id).where(User.login_name == "svc-ops"))
    db_session.add(
        ApiClientGroupRoute(
            client_key="other", bot_id=bot.id, chat_id="oc_alerts", service_user_id=svc
        )
    )
    await db_session.commit()
    row = await db_session.get(ApiTask, uuid.UUID(await _start(client, "告警 1")))
    (await db_session.get(Task, row.task_id)).status = "running"
    await db_session.commit()
    client.auth = Signed("other", "client-secret")
    (seen,) = await _group_states(client)
    assert (seen["busy"], seen["running_mine"]) == (True, False)


async def test_group_states_follow_the_bot_and_group_filters(client, db_session):
    first, _ = await _two_groups(client, db_session)
    second = await _second_bot(db_session, first, "monitor")
    svc = await db_session.scalar(select(User.id).where(User.login_name == "svc-ops"))
    db_session.add(
        ApiClientGroupRoute(
            client_key="monitor", bot_id=second.id, chat_id="oc_stock", service_user_id=svc
        )
    )
    await db_session.commit()

    async def shown(**params: str) -> list[tuple[str, str]]:
        return [(g["bot_key"], g["chat_id"]) for g in await _group_states(client, **params)]

    alerts, orders = ("sales_bot", "oc_alerts"), ("sales_bot", "oc_orders")
    assert await shown() == [alerts, orders, ("stock_bot", "oc_stock")]
    assert await shown(bot_key="stock_bot") == [("stock_bot", "oc_stock")]
    assert await shown(bot_key="sales_bot") == [alerts, orders]
    assert await shown(chat_id="oc_orders") == [orders]
    assert await shown(bot_key="stock_bot", chat_id="oc_orders") == []


# ---- 确认之后的续接轮 ----


async def _follow_up(session: AsyncSession, origin: Task, key: str) -> int:
    """有人点完确认卡，平台按原任务续接的那一轮（同 `confirm.resume`）。"""
    task = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=origin.bot_id,
            kind="chat",
            user_id=origin.user_id,
            session_key=origin.session_key,
            inbound_event_id=origin.inbound_event_id,
            dedupe_key=f"systems-write:{key}:resume",
            payload={**origin.payload, "systems_write_result": "用户已确认"},
        ),
    )
    assert task is not None
    return task.id


async def test_cancelling_a_group_task_also_stops_its_confirmed_follow_up(client, db_session):
    bot = await _routed(client, db_session)
    mine, other = await _start(client, "告警 1"), await _start(client, "告警 2")
    follow_ups = {}
    for task_id in (mine, other):
        row = await db_session.get(ApiTask, uuid.UUID(task_id))
        await tasks.finish(db_session, row.task_id, status="succeeded")
        origin = await db_session.get(Task, row.task_id, populate_existing=True)
        follow_ups[task_id] = await _follow_up(db_session, origin, task_id)
    await _running(db_session, bot, "oc_alerts")
    running = await db_session.get(Task, follow_ups[mine])
    running.status = "running"
    await db_session.commit()

    done = await client.post(f"{RUN}/{mine}/cancel", json={})
    assert done.status_code == 200, done.text
    # 只停这条任务的续接轮：另一条任务的、群里人自己提的都照常。
    stopped = await db_session.execute(
        select(Task.id, Task.cancel_reason).where(Task.cancel_requested_at.is_not(None))
    )
    assert [tuple(r) for r in stopped] == [(follow_ups[mine], "api_cancel")]
    # 再取消一次什么也不做，群里只说一次。
    again = await client.post(f"{RUN}/{mine}/cancel", json={})
    assert again.status_code == 200
    said = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("api-task:%:cancelled"))
    )
    assert [(s.target, s.payload["markdown"]) for s in said] == [
        ({"chat_id": "oc_alerts"}, "「监控系统」取消了这条任务。")
    ]


async def test_follow_up_of_a_task_in_its_own_session_is_stopped_too(client, db_session):
    """要求新会话的群任务不在群的主会话里跑，续接轮也在它自己的会话里。"""
    await _routed(client, db_session)
    created = await client.post(
        RUN, json={"bot_key": "sales_bot", "prompt": "告警 1", "new_session": True}
    )
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["id"]
    row = await db_session.get(ApiTask, uuid.UUID(task_id))
    await tasks.finish(db_session, row.task_id, status="succeeded")
    origin = await db_session.get(Task, row.task_id, populate_existing=True)
    assert origin.session_key != "oc_alerts"
    follow_up = await _follow_up(db_session, origin, task_id)
    await db_session.commit()

    done = await client.post(f"{RUN}/{task_id}/cancel", json={})
    assert done.status_code == 200, done.text
    stopped = await db_session.scalars(select(Task.id).where(Task.cancel_requested_at.is_not(None)))
    assert stopped.all() == [follow_up]


# ---- 引用群里的消息 ----

ALERT = {"message_id": "om_alert", "chat_id": "oc_alerts", "msg_type": "text"}


class FakeFeishu:
    """只替换到飞书的网络：令牌照发，读消息按 `answer` 回；`paths` 记下真正发出去的请求。"""

    def __init__(self, answer: Callable[[], httpx.Response]) -> None:
        self.answer = answer
        self.paths: list[str] = []
        self.tokens: list[dict[str, Any]] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "open.feishu.cn"
        await request.aread()
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            self.tokens.append(json.loads(request.content))
            body = {"code": 0, "tenant_access_token": "t-1", "expire": 7200}
            return httpx.Response(200, json=body, request=request)
        assert request.method == "GET" and request.headers["Authorization"] == "Bearer t-1"
        self.paths.append(request.url.path)
        found = self.answer()
        found.request = request
        return found


def _items(*items: dict[str, Any]) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(200, json={"code": 0, "data": {"items": list(items)}})


def _broken() -> httpx.Response:
    raise httpx.ConnectError("unreachable")


async def _quoting(client, session, monkeypatch, answer, *, credentials=True):  # type: ignore[no-untyped-def]
    """在群里发起一条引用 om_alert 的任务，返回 (假飞书, 应答)。"""
    bot = await _routed(client, session)
    if credentials:
        bot.credentials_enc = Cipher(MASTER).encrypt(
            json.dumps({"app_id": "cli_demo", "app_secret": "app-secret"}), CREDENTIALS_AAD
        )
        await session.commit()
    feishu = FakeFeishu(answer)

    async def handle(transport: Any, request: httpx.Request) -> httpx.Response:
        return await feishu.handle(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    body = {"bot_key": "sales_bot", "prompt": "排查", "reply_to_message_id": "om_alert"}
    return feishu, await client.post(RUN, json=body)


async def test_quoted_message_is_looked_up_as_the_bot_and_answered_under_it(
    client, db_session, monkeypatch
):
    # 飞书把合并转发的子消息也放在 items 里：认的是编号对得上的那条，不是第一条。
    child = {"message_id": "om_child", "chat_id": "oc_elsewhere"}
    feishu, created = await _quoting(client, db_session, monkeypatch, _items(child, ALERT))
    assert created.status_code == 202, created.text
    assert created.json()["data"]["conversation"]["reply_to_message_id"] == "om_alert"
    assert feishu.tokens == [{"app_id": "cli_demo", "app_secret": "app-secret"}]
    assert feishu.paths == ["/open-apis/im/v1/messages/om_alert"]
    trigger = await db_session.scalar(select(OutboxItem))
    assert trigger.target == {"chat_id": "oc_alerts", "message_id": "om_alert"}


@pytest.mark.parametrize(
    "answer",
    [
        _items({**ALERT, "chat_id": "oc_elsewhere"}),
        _items({**ALERT, "deleted": True}),
        _items({**ALERT, "message_id": "om_another"}),
        _items(),
        lambda: httpx.Response(200, json={"code": 0}),
        lambda: httpx.Response(400, json={"code": 230002, "msg": "bot not in chat"}),
        _broken,
    ],
    ids=["other_group", "deleted", "other_message", "empty", "no_data", "api_error", "network"],
)
async def test_message_that_cannot_be_confirmed_starts_nothing(
    client, db_session, monkeypatch, answer
):
    feishu, refused = await _quoting(client, db_session, monkeypatch, answer)
    assert feishu.paths == ["/open-apis/im/v1/messages/om_alert"]
    assert refused.status_code == 422, refused.text
    assert refused.json()["errors"] == [{"type": groups.REPLY_TARGET_INVALID}]
    assert "reply_to_message_id 不是承接群里的消息" in refused.json()["message"]
    # 群里什么都没说，任务也没建。
    for model in (ApiTask, OutboxItem, Task, AuditLog):
        assert await db_session.scalar(select(model)) is None


async def test_bot_without_app_credentials_cannot_quote(client, db_session, monkeypatch):
    feishu, refused = await _quoting(
        client, db_session, monkeypatch, _items(ALERT), credentials=False
    )
    assert refused.status_code == 422, refused.text
    assert refused.json()["errors"] == [{"type": groups.REPLY_TARGET_INVALID}]
    assert feishu.tokens == [] and feishu.paths == []
    assert await db_session.scalar(select(ApiTask.id)) is None
