"""个人凭证的几条界线：哪些操作不收密钥、谁能要技能专属凭证、投出去之后怎么说、删一处不影响别处。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import keys, sealed
from coreman.core.assistants.kinds import APPROVAL_RESULT_KIND
from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import (
    ApiClient,
    ApiTask,
    CredentialRequest,
    OutboxItem,
    PersonalCredential,
    Task,
    User,
)
from coreman.core.db.session import make_session_factory
from coreman.core.personal_credentials import service, store
from coreman.core.systems_catalog import proxy
from coreman.core.timeutils import utcnow
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker.credential_deliver import CredentialDeliverHandler
from coreman.runtime.worker.credential_resume import CredentialResumeHandler
from tests.api.conftest import login_existing
from tests.api.test_credential_deliver import (  # noqa: F401 pytest 夹具
    BODY,
    DELIVER,
    SECRET,
    URL,
    delivered_request,
    fake,
    headers,
    notice_of,
    run_delivery,
    seed,
)
from tests.fakes.business_system import FakeBusinessSystem
from tests.fakes.fake_relay import FakeRelay
from tests.integration.assistant_helpers import into_assistant
from tests.integration.credential_helpers import cap_for, cron_cap, owner
from tests.integration.test_group_dispatch import another_bot
from tests.integration.worker_helpers import build_ctx, user_input

SET_SECRET = ("PUT", "/api/stock/secrets/42")


@pytest.fixture
def business(fake: FakeBusinessSystem) -> FakeBusinessSystem:  # noqa: F811 沿用直接投递的假业务系统
    return fake


async def requests_of(session: AsyncSession) -> list[CredentialRequest]:
    found = select(CredentialRequest).order_by(CredentialRequest.created_at)
    return list(await session.scalars(found.execution_options(populate_existing=True)))


# ---- 哪些操作、哪些轮次能要用户填密钥 ----------------------------------------


@pytest.mark.parametrize("risk", ["destructive", "financial"])
async def test_a_form_cannot_run_an_irreversible_or_money_operation(
    client: Any, app: Any, db_session: AsyncSession, business: FakeBusinessSystem, risk: str
) -> None:
    operation = business.spec["paths"]["/api/stock/secrets/{id}"]["put"]  # type: ignore[index]
    operation["x-agent"] = {"secret_fields": ["secret"], "risk": risk}
    bot, user, task = await seed(db_session)
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 422 and "risk_not_allowed" in r.text, r.text
    assert await requests_of(db_session) == []
    # 用户那边什么也没收到。
    assert await db_session.scalar(select(OutboxItem)) is None
    assert business.received == []  # type: ignore[attr-defined]


async def test_a_scheduled_run_cannot_ask_for_a_delivery(
    client: Any, app: Any, db_session: AsyncSession, business: FakeBusinessSystem
) -> None:
    bot, user, task = await seed(db_session)
    r = await client.post(URL, json=BODY, headers=headers(app, cron_cap(bot, user, task)))
    # 说清楚该去对话里发起，而不是让它改成保存再试。
    assert r.status_code == 422 and "请在对话里发起" in r.text
    assert await requests_of(db_session) == []


@pytest.mark.parametrize(
    ("allowed", "status"),
    [(["stock.setDemoSecret"], 202), (None, 202), ([], 422), (["stock.createDraft"], 422)],
    ids=["listed", "unlimited", "none", "another"],
)
async def test_a_task_from_a_business_system_only_delivers_to_the_writes_it_listed(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    business: FakeBusinessSystem,
    allowed: list[str] | None,
    status: int,
) -> None:
    from coreman.core.api_tasks.service import client_session_key

    bot, user, task = await seed(db_session)
    db_session.add(
        ApiClient(
            app_key="intake",
            name="资料录入",
            scopes=["tasks"],
            bot_ids=[bot.id],
            secret_enc=app.state.cipher.encrypt("client-secret", "api_clients.secret_enc"),
        )
    )
    await db_session.flush()
    row = ApiTask(
        id=uuid.uuid4(),
        client_key="intake",
        user_id=user.id,
        bot_id=bot.id,
        prompt="把密码设置到 Demo 系统",
        target="p2p",
        chat_id="oc_private",
        task_id=task.id,
        allowed_writes=allowed,
    )
    db_session.add(row)
    task.payload = {**task.payload, "api_task_id": str(row.id), "api_client": "intake"}
    task.session_key = client_session_key(row.id)
    await db_session.commit()
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == status, r.text
    found = await requests_of(db_session)
    if status == 422:
        assert proxy.CALLER_REFUSED in r.text and found == []
    else:
        # 投递时还要按同一份名单再核对一遍，所以跟着请求记下来。
        assert [row.deliver["caller_writes"] for row in found] == [allowed]


@pytest.mark.usefixtures("assistant_master")
async def test_an_assistant_turn_without_its_owner_cannot_ask_for_a_delivery(
    client: Any, app: Any, db_session: AsyncSession, business: FakeBusinessSystem
) -> None:
    bot, user, task = await seed(db_session)
    await into_assistant(db_session, bot, user)
    await keys.ensure_key(db_session, sealed.master(), user.id)
    # 审批有了结果，平台自己拉起的一轮：沿用原来那条消息，但所有者此刻不在。
    turn = await tasks.enqueue(
        db_session,
        NewTask(
            bot_id=bot.id,
            kind=APPROVAL_RESULT_KIND,
            user_id=user.id,
            session_key=task.session_key,
            inbound_event_id=task.inbound_event_id,
            payload={"message": task.payload["message"]},
        ),
    )
    assert turn is not None
    turn.status = "running"
    await db_session.commit()
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, turn)))
    assert r.status_code == 422 and "owner_turn_required" in r.text, r.text
    assert await requests_of(db_session) == []
    # 同一位助理，所有者自己在聊的那一轮可以。
    r = await client.post(URL, json=BODY, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == 202, r.text


# ---- 去向不同的表单不混用 ----------------------------------------------------


async def test_a_form_for_another_target_is_not_reused(
    client: Any, app: Any, db_session: AsyncSession, business: FakeBusinessSystem
) -> None:
    bot, user, task = await seed(db_session)
    auth = headers(app, cap_for(bot, user, task))
    elsewhere = {**BODY, "deliver": {**DELIVER, "path_params": {"id": "43"}}}
    once = {key: value for key, value in BODY.items() if key != "deliver"} | {"save": False}
    sent = []
    # 变量名都一样：交给 42 号、交给 43 号、只给这一轮用，是三件事。
    for body in (BODY, elsewhere, once):
        r = await client.post(URL, json=body, headers=auth)
        assert r.status_code == 202, r.text
        sent.append(r.json()["data"]["request_id"])
    assert len(set(sent)) == 3
    for body, request_id in ((elsewhere, sent[1]), (BODY, sent[0]), (once, sent[2])):
        again = await client.post(URL, json=body, headers=auth)
        assert again.status_code == 200, again.text
        data = again.json()["data"]
        assert (data["status"], data["request_id"]) == ("already_pending", request_id)


# ---- 投出去之后怎么说 --------------------------------------------------------


async def _shown_to_the_owner(session: AsyncSession, engine: Any, row: Any) -> str:
    """表单卡已经发到用户手里：投递后它换成的样子。"""
    form = await session.get(OutboxItem, row.request_outbox_id)
    assert form is not None
    form.status, form.payload = "sent", {**form.payload, "_feishu_message_id": "om_form"}
    await session.commit()
    await run_delivery(session, engine, row)
    card = await session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key == f"credential-request:{row.id}:card:done")
    )
    assert card is not None and card.target["message_id"] == "om_form"
    return json.dumps(card.payload["card"], ensure_ascii=False)


async def _told_to_the_agent(session: AsyncSession, engine: Any, origin: Task) -> str:
    """对话接着往下走的那一轮，AI 员工读到的话。"""
    await tasks.finish(session, origin.id, status="succeeded")
    await session.commit()
    resume = await tasks.claim(session, lane="normal", instance_id="worker-test")
    await session.commit()
    assert resume is not None and resume.kind == service.RESUME_KIND
    relay = FakeRelay("normal")
    ctx = build_ctx(engine, resume, relay_client_factory=lambda _: relay.client())
    await CredentialResumeHandler().run(ctx)
    await ctx.chat_logs.drain(5)
    [request] = relay.requests
    return str(user_input(request))


def _refused(request: httpx.Request) -> httpx.Response:
    return httpx.Response(400, json={"code": 40001, "message": "密码强度不够"})


def _silent(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("no answer", request=request)


def _torn(request: httpx.Request) -> httpx.Response:
    raise RuntimeError("socket torn down")


@pytest.mark.parametrize(
    ("answer", "to_owner", "to_agent", "not_to_agent"),
    [
        (
            _refused,
            "业务系统返回失败（HTTP 400）",
            ("需要重新提交时再发起一次直接投递", "密码强度不够"),
            "不要重做",
        ),
        (
            _silent,
            "没有等到结果，可能已经生效",
            ("先用读操作核对，不要重做",),
            "需要重新提交时",
        ),
        (
            _torn,
            "没有等到结果，可能已经生效",
            ("先用读操作核对，不要重做", "不确定请求有没有发出"),
            "需要重新提交时",
        ),
    ],
    ids=["refused", "no_answer", "broke_midway"],
)
async def test_an_unsuccessful_delivery_says_whether_it_may_have_happened(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: FakeBusinessSystem,
    answer: Any,
    to_owner: str,
    to_agent: tuple[str, ...],
    not_to_agent: str,
) -> None:
    received: list[Any] = []

    def handle(request: httpx.Request) -> httpx.Response:
        received.append(json.loads(request.content)["secret"])
        return answer(request)  # type: ignore[no-any-return]

    business.routes[SET_SECRET] = handle
    bot, user, task, row = await delivered_request(client, app, db_session)
    card = await _shown_to_the_owner(db_session, db_engine, row)
    assert to_owner in card and "提交未成功" in card
    said = await _told_to_the_agent(db_session, db_engine, task)
    assert "stock.setDemoSecret" in said and "未成功" in said
    assert [words for words in to_agent if words not in said] == []
    assert not_to_agent not in said
    assert SECRET not in card and SECRET not in said
    # 只提交了一次，值也没有留着等下一次。
    assert received == [SECRET]
    [found] = await requests_of(db_session)
    assert found.handoff_enc is None
    assert found.deliver["outcome"]["maybe_sent"] is (answer is not _refused)


async def test_a_worker_lost_while_the_business_system_is_working_leaves_the_result_unknown(
    client: Any,
    app: Any,
    db_session: AsyncSession,
    db_engine: Any,
    business: FakeBusinessSystem,
) -> None:
    factory = make_session_factory(db_engine)
    arrived = asyncio.Event()
    received: list[str] = []
    recorded: list[tuple[bool, bool]] = []

    async def working(request: httpx.Request) -> httpx.Response:
        received.append(json.loads(request.content)["secret"])
        # 业务系统收到请求的这一刻，库里已经记下开始投递、值也已经擦掉。
        async with factory() as session:
            [seen] = await requests_of(session)
            recorded.append(("sending_at" in seen.deliver, seen.handoff_enc is None))
        arrived.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    business.routes[SET_SECRET] = working
    bot, user, task, row = await delivered_request(client, app, db_session, session=False)
    job = await db_session.scalar(select(Task).where(Task.kind == service.DELIVER_KIND))
    assert job is not None
    job.status = "running"
    await db_session.commit()
    runner = asyncio.create_task(CredentialDeliverHandler().run(build_ctx(db_engine, job)))
    await asyncio.wait_for(arrived.wait(), 10)
    assert recorded == [(True, True)]
    # worker 进程就在这时没了：没有任何收尾。
    runner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await runner
    now = utcnow()
    job.claimed_at = job.heartbeat_at = now - timedelta(hours=1)
    await db_session.commit()
    assert await reaper.reap_lost_tasks(db_session, now, chat_logs_factory=factory) == 1
    await db_session.commit()
    [found] = await requests_of(db_session)
    assert found.deliver["outcome"]["unknown"] is True
    said = await notice_of(db_session, found)
    # 不能说成「没有提交」：他会再填一次，同一件事在业务系统里做两遍。
    assert "结果未知" in said and "先到业务系统里核对" in said
    assert received == [SECRET]


# ---- 技能专属凭证 ------------------------------------------------------------

SKILL_KEY = "SKILL_0123456789AB_USER_KEY"
SKILL_BODY = {
    "fields": [{"key": SKILL_KEY, "label": "报表密钥", "secret": True}],
    "purpose": "给报表技能用",
    "save": True,
}


@pytest.mark.usefixtures("assistant_master")
@pytest.mark.parametrize("extra", [[], [{"key": "DEMO_PIN", "label": "PIN", "secret": True}]])
@pytest.mark.parametrize(
    ("who", "status"), [("ordinary", 422), ("someone_elses", 422), ("own", 202)]
)
async def test_a_skill_credential_is_only_for_ones_own_assistant(
    client: Any, app: Any, db_session: AsyncSession, who: str, status: int, extra: list[Any]
) -> None:
    bot, user, task, _ = await owner(db_session)
    if who != "ordinary":
        boss = user
        if who == "someone_elses":
            boss = User(login_name="boss", display_name="别人", source="sync")
            db_session.add(boss)
            await db_session.flush()
        await into_assistant(db_session, bot, boss)
        await keys.ensure_key(db_session, sealed.master(), boss.id)
        await db_session.commit()
    # 和普通凭证写在同一张表单里也一样要核对。
    body = {**SKILL_BODY, "fields": [*SKILL_BODY["fields"], *extra]}  # type: ignore[misc]
    r = await client.post(URL, json=body, headers=headers(app, cap_for(bot, user, task)))
    assert r.status_code == status, r.text
    if status == 422:
        assert "只能由本人绑定到个人助理" in r.text
    assert len(await requests_of(db_session)) == (1 if status == 202 else 0)


# ---- 「我的凭证」 ------------------------------------------------------------


async def _pin(session: AsyncSession, bot: Any, user: Any, cipher: Any) -> PersonalCredential:
    await store.save(
        session,
        cipher,
        bot_id=bot.id,
        user_id=user.id,
        fields=[{"key": "DEMO_PIN", "label": "PIN", "secret": True}],
        values={"DEMO_PIN": "pin-778899"},
    )
    await session.commit()
    row = await session.scalar(select(PersonalCredential))
    assert row is not None
    return row


async def _env(session: AsyncSession, cipher: Any, bot: Any, user: Any) -> dict[str, str]:
    found = await store.injected(session, cipher, bot_id=bot.id, user_id=user.id)
    await session.commit()  # 取用时会记下使用时间，不提交就一直锁着这一行
    return dict(found.env)


@pytest.mark.parametrize("value", ["", "   ", "\n", "pin-1\npin-2"])
async def test_a_credential_cannot_be_changed_to_something_unusable(
    client: Any, db_session: AsyncSession, value: str
) -> None:
    bot, user, _, cipher = await owner(db_session)
    row = await _pin(db_session, bot, user, cipher)
    await login_existing(client, db_session, user)
    for path in (f"/api/me/credentials/{bot.id}/DEMO_PIN", f"/api/me/credential-items/{row.id}"):
        refused = await client.put(path, json={"value": value})
        assert refused.status_code == 422, path
        assert await _env(db_session, cipher, bot, user) == {"DEMO_PIN": "pin-778899"}
        # 前后多出来的空白不算数，正常的值照改。
        assert (await client.put(path, json={"value": " pin-778899 "})).status_code == 200
        assert await _env(db_session, cipher, bot, user) == {"DEMO_PIN": "pin-778899"}


async def test_removing_a_shared_credential_from_one_employee_keeps_it_for_the_other(
    client: Any, db_session: AsyncSession
) -> None:
    first, user, _, cipher = await owner(db_session)
    second = await another_bot(db_session, first, "second", "第二位员工")
    row = await _pin(db_session, first, user, cipher)
    await login_existing(client, db_session, user)
    shared = await client.put(
        f"/api/me/credential-items/{row.id}/bots",
        json={"bot_ids": [str(first.id), str(second.id)]},
    )
    assert shared.status_code == 200, shared.text

    async def bound_to() -> list[list[str]]:
        items = (await client.get("/api/me/credential-items")).json()["data"]
        return [[b["bot_id"] for b in item["bindings"]] for item in items]

    assert (await client.delete(f"/api/me/credentials/{first.id}/DEMO_PIN")).status_code == 200
    assert await _env(db_session, cipher, first, user) == {}
    assert await _env(db_session, cipher, second, user) == {"DEMO_PIN": "pin-778899"}
    assert await bound_to() == [[str(second.id)]]
    # 最后一个用它的员工也去掉，值才一并删除。
    assert (await client.delete(f"/api/me/credentials/{second.id}/DEMO_PIN")).status_code == 200
    assert await bound_to() == []
    assert await db_session.scalar(select(PersonalCredential.id)) is None
