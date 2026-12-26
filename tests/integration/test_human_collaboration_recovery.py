"""向真人同事求助走岔了的时候：查人在不在群、登记被拒、途中断掉、没人答复、权限变了、引用提醒作答。"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.bus import tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.chat import human_collaboration as human
from coreman.core.chat.collaboration_tools import invoke
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    BotAllowedUser,
    BotHumanPartner,
    CronJob,
    HumanCollaboration,
    InboundEvent,
    OutboxItem,
    Task,
    User,
    UserIdentity,
    UserReached,
)
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_bot_collaboration import setup as setup_bot_help
from tests.integration.test_chat_handler import run
from tests.integration.test_group_dispatch import another_bot
from tests.integration.test_human_collaboration import (
    final_text,
    handoff,
    inbound_task,
    register,
    setup,
)
from tests.integration.worker_helpers import MASTER

QUESTION = "A 仓的可用库存口径是什么？"
ANSWER = "口径=在库-锁定"


async def ask(session, task, origin, helper, question=QUESTION):
    """员工这一轮调用求助工具；同事在不在群照实去问（见 `members`）。"""
    result = await invoke(
        session,
        task_id=task.id,
        actor=str(origin.id),
        name="request_collaboration",
        arguments={"collaborator_id": f"human:{helper.id}", "question": question},
        cipher=Cipher(MASTER),
    )
    await session.commit()
    return result


async def sent(session, prefix):
    """去重键以 `prefix` 开头的待发消息，按键取。"""
    rows = await session.scalars(select(OutboxItem).where(OutboxItem.dedupe_key.like(f"{prefix}%")))
    return {row.dedupe_key.removeprefix(prefix): row for row in rows}


async def notices(session, row):
    return await sent(session, f"human-collaboration:{row.id}:")


async def asks_in(session):
    return await session.scalar(select(func.count()).select_from(HumanCollaboration))


async def waiting(session, engine, **kw):
    """已经问出去、正在等同事答复的一次求助。"""
    bot, origin, helper, partner, task = await setup(session, **kw)
    row = await register(session, task, origin, helper)
    await handoff(session, engine, task, row)
    await tasks.finish(session, task.id, status="succeeded")
    await session.commit()
    return SimpleNamespace(
        bot=bot, origin=origin, helper=helper, partner=partner, task=task, row=row
    )


async def answered(session, s, text=ANSWER):
    """同事的答复已经记下，续跑排好了。"""
    event = await session.get(InboundEvent, s.task.inbound_event_id)
    await human.record_reply(session, s.row, event=event, text=text)
    await session.commit()
    return await session.get(Task, s.row.resume_task_id)


async def cron_ask(session, *, config, busy=False):
    """定时任务里发出的求助；`busy`：同一个任务下一次执行正在跑，答复要排队等它。"""
    bot, origin, helper, _, _ = await setup(session)
    job = CronJob(
        bot_id=bot.id,
        name="每日库存",
        cron_expression="0 9 * * *",
        prompt="汇总库存异常",
        created_by=origin.id,
        running_task_id=999_999 if busy else None,
    )
    session.add(job)
    await session.flush()
    source = await tasks.enqueue(
        session,
        NewTask(
            bot_id=bot.id,
            kind="cron_run",
            user_id=origin.id,
            payload={"cron_job_id": str(job.id), "config": {"name": "每日库存", **config}},
        ),
    )
    row = await human.request_help(
        session,
        task=source,
        source=None,
        actor=origin.id,
        target_key=human.partner_key(helper.id),
        question="昨天盘点差异原因？",
        cipher=None,
    )
    await human.send_ask(session, row)
    await tasks.finish(session, source.id, status="succeeded")
    await session.commit()
    return SimpleNamespace(bot=bot, origin=origin, helper=helper, job=job, row=row)


async def cron_reply(session, s, text="盘点漏扫 3 箱"):
    event = InboundEvent(
        bot_id=s.bot.id,
        platform="feishu",
        platform_msg_id="m-reply",
        kind="message",
        chat_type="single",
        chat_id="p2p-expert",
        sender_platform_user_id="expert-id",
        payload={"parts": []},
        reply_context={},
    )
    session.add(event)
    await session.flush()
    await human.record_reply(session, s.row, event=event, text=text)
    await session.commit()


# ---------------------------------------------------------------- 同事在不在群里


@pytest.fixture
def members(monkeypatch):
    """假的飞书群成员接口：`pages` 是逐页应答；记下每次查询的参数和开过的连接。"""
    state = SimpleNamespace(pages=[], queries=[], opened=[])

    async def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/internal"):
            return httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": 7200})
        assert request.method == "GET"
        assert request.url.path == "/open-apis/im/v1/chats/group/members"
        state.queries.append(dict(request.url.params))
        page = state.pages[min(len(state.queries), len(state.pages)) - 1]
        if callable(page):
            return await page(request)
        return httpx.Response(200, json=page)

    real = httpx.AsyncClient

    def client(**kw):
        state.opened.append(real(**kw, transport=httpx.MockTransport(answer)))
        return state.opened[-1]

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return state


def page(*ids, cursor="", more=None):
    items = [{"member_id": pid, "name": pid, "member_id_type": "user_id"} for pid in ids]
    has_more = bool(cursor) if more is None else more
    return {"code": 0, "data": {"items": items, "has_more": has_more, "page_token": cursor}}


async def _refused(request):
    raise httpx.ReadTimeout("slow", request=request)


async def _hangs(request):
    await asyncio.Event().wait()


@pytest.mark.parametrize(
    ("pages", "channel", "cursors"),
    [
        ([page("asker-id", "expert-id")], "group", [None]),
        ([page("asker-id", cursor="p2"), page("expert-id")], "group", [None, "p2"]),
        ([page("asker-id", cursor="p2"), page("other-id")], "direct", [None, "p2"]),
        ([page("asker-id", cursor="next")], "direct", [None] + ["next"] * 19),
        # 最后一页也可能带着翻页标记，说了没有更多就不再翻。
        ([page("asker-id", cursor="p2", more=False), page("expert-id")], "direct", [None]),
        ([page("asker-id", more=True)], "direct", [None]),
        ([{"code": 232011, "msg": "operator not in chat"}], "direct", [None]),
        ([_refused], "direct", [None]),
        ([_hangs], "direct", [None]),
    ],
    ids=[
        "first_page",
        "second_page",
        "absent",
        "endless",
        "last_page",
        "no_cursor",
        "api_error",
        "network",
        "hangs",
    ],
)
async def test_colleague_is_mentioned_only_when_feishu_lists_him_in_the_group(
    db_session, monkeypatch, members, pages, channel, cursors
):
    """在群里就 @，不在或查不清就私聊：查的是企业内的 user_id，人多的群要翻页。"""
    if pages == [_hangs]:
        monkeypatch.setattr(
            human, "asyncio", SimpleNamespace(timeout=lambda _s: asyncio.timeout(0.3))
        )
    bot, origin, helper, _, task = await setup(db_session)
    bot.credentials_enc = Cipher(MASTER).encrypt(
        json.dumps({"app_id": "cli_demo", "app_secret": "s"}), CREDENTIALS_AAD
    )
    await db_session.commit()
    members.pages = pages
    result = await ask(db_session, task, origin, helper)
    assert result["channel"] == channel, result
    assert [q.get("page_token") for q in members.queries] == cursors
    assert {q["member_id_type"] for q in members.queries} == {"user_id"}
    assert len(members.opened) == 1 and members.opened[0].is_closed


async def test_unreadable_app_credentials_fall_back_to_a_direct_message(db_session, members):
    _, origin, helper, _, task = await setup(db_session)  # 夹具里的凭证没有 app_id
    assert (await ask(db_session, task, origin, helper))["channel"] == "direct"
    assert members.queries == []


# ---------------------------------------------------------------- 登记时的拒绝


async def test_registering_the_same_ask_twice_returns_the_first_one(db_session, members):
    _, origin, helper, partner, task = await setup(db_session)
    other = User(login_name="other", display_name="另一位同事")
    db_session.add(other)
    await db_session.commit()
    first = await ask(db_session, task, origin, helper)
    again = await ask(db_session, task, origin, helper)
    assert again["collaboration_id"] == first["collaboration_id"] and again["stop"] is True
    # 一轮只能问一次：换问题、换人都不行。
    for who, question in ((helper, "B 仓呢？"), (other, QUESTION)):
        refused = await ask(db_session, task, origin, who, question)
        assert refused["error"] == "one help request per task"
    assert await asks_in(db_session) == 1


async def test_each_turn_has_its_own_one_question_limit(db_session, members):
    """一轮一问：上一轮问过同事或别的员工，不妨碍下一轮再问。"""
    bot, _, origin, _, task, _ = await setup_bot_help(db_session)
    helper = await colleague_of(db_session, bot)
    for question in ("B 仓呢？", "C 仓呢？"):
        turn = await inbound_task(
            db_session, bot, question, sender="human-id", chat_type="group", chat_id="group"
        )
        result = await ask(db_session, turn, origin, helper, question)
        assert "error" not in result and result["stop"] is True, result
    assert set(await db_session.scalars(select(HumanCollaboration.question))) == {
        "B 仓呢？",
        "C 仓呢？",
    }


async def test_a_turn_that_asked_another_employee_cannot_also_ask_a_colleague(db_session, members):
    bot, _, origin, _, task, _ = await setup_bot_help(db_session)
    helper = await colleague_of(db_session, bot)
    refused = await ask(db_session, task, origin, helper)
    assert refused["error"] == "one help request per task" and refused["stop"] is True
    assert await asks_in(db_session) == 0


async def colleague_of(session, bot):
    helper = User(login_name="expert", display_name="库存专家")
    session.add(helper)
    await session.flush()
    session.add_all(
        [
            UserIdentity(user_id=helper.id, platform="feishu", platform_user_id="expert-id"),
            BotHumanPartner(source_bot_id=bot.id, user_id=helper.id),
        ]
    )
    await session.commit()
    return helper


@pytest.mark.parametrize(
    "case",
    [
        "someone_else_listed",
        "listed_for_another_employee",
        "paused",
        "archived",
        "account_disabled",
    ],
)
async def test_only_listed_active_colleagues_can_be_asked(db_session, members, case):
    bot, origin, helper, partner, task = await setup(db_session)
    if case == "someone_else_listed":
        other = User(login_name="other", display_name="另一位同事")
        db_session.add(other)
        await db_session.flush()
        db_session.add(
            UserIdentity(user_id=other.id, platform="feishu", platform_user_id="other-id")
        )
        partner.user_id = other.id
    elif case == "listed_for_another_employee":
        partner.source_bot_id = (await another_bot(db_session, bot, "ops_bot", "运维助手")).id
    elif case == "paused":
        partner.enabled = False
    elif case == "archived":
        partner.archived = True
    else:
        helper.status = "disabled"
    await db_session.commit()
    refused = await ask(db_session, task, origin, helper)
    assert refused["error"] == "collaborator unavailable or unauthorized"
    assert await asks_in(db_session) == 0 and members.queries == []


# ---------------------------------------------------------------- 途中断掉


async def test_an_ask_left_unsent_by_a_crash_is_sent_by_the_next_round(db_session):
    """登记之后、发出之前进程没了，来源那一轮记成功：下一轮巡检补发，只发一次。"""
    _, origin, helper, _, task = await setup(db_session)
    row = await register(db_session, task, origin, helper)
    # 那一轮还没结束：不抢着发。
    assert await human.tick(db_session, datetime.now(UTC)) == 0 and row.status == "pending"
    await tasks.finish(db_session, task.id, status="succeeded")
    await db_session.commit()
    await human.tick(db_session, datetime.now(UTC))
    await db_session.commit()
    assert row.status == "waiting"
    (item,) = (await notices(db_session, row)).values()
    assert item.id == row.request_outbox_id and QUESTION in item.payload["markdown"]
    assert item.payload["_mention_user_id"] == "expert-id"
    assert await human.tick(db_session, datetime.now(UTC)) == 0
    assert len(await notices(db_session, row)) == 1


@pytest.mark.parametrize("status", ["failed", "cancelled", "timed_out"])
async def test_an_ask_whose_turn_died_is_withdrawn_without_disturbing_anyone(db_session, status):
    _, origin, helper, _, task = await setup(db_session)
    row = await register(db_session, task, origin, helper)
    await tasks.finish(db_session, task.id, status=status)
    await db_session.commit()
    await human.tick(db_session, datetime.now(UTC))
    assert (row.status, row.error) == ("cancelled", "发起任务已中断")
    assert await db_session.scalar(select(func.count()).select_from(OutboxItem)) == 0


@pytest.mark.parametrize("status", ["failed", "cancelled", "timed_out"])
async def test_the_answer_reaches_the_requester_when_the_continuation_dies(
    db_session, db_engine, status
):
    """续跑那一轮连着进程一起没了：答复原文交回发起人，单子收掉，不再占同事的名额。"""
    s = await waiting(db_session, db_engine)
    resumed = await answered(db_session, s)
    # 还在跑：接着等。
    assert await human.tick(db_session, datetime.now(UTC)) == 0 and s.row.status == "resuming"
    await tasks.finish(db_session, resumed.id, status=status)
    await db_session.commit()
    await human.tick(db_session, datetime.now(UTC))
    assert (s.row.status, s.row.error) == ("failed", "续跑任务中断")
    notice = (await notices(db_session, s.row))["origin:failed"]
    origin_event = await db_session.get(InboundEvent, s.task.inbound_event_id)
    assert notice.target == {"chat_id": "group", "message_id": origin_event.platform_msg_id}
    assert ANSWER in notice.payload["text"] and "库存专家" in notice.payload["text"]


async def test_a_cron_answer_reaches_the_jobs_recipients_when_the_continuation_dies(db_session):
    """定时任务没有原消息可回：答复原文按任务的接收配置发。"""
    s = await cron_ask(db_session, config={"target_chats": ["oc_report"]})
    await cron_reply(db_session, s)
    assert s.row.status == "resuming"
    await tasks.finish(db_session, s.row.resume_task_id, status="failed")
    await db_session.commit()
    await human.tick(db_session, datetime.now(UTC), Cipher(MASTER))
    assert s.row.status == "failed"
    (notice,) = (await sent(db_session, "cron:")).values()
    assert notice.target == {"chat_id": "oc_report"}
    assert "盘点漏扫 3 箱" in notice.payload["markdown"]


async def test_a_finished_continuation_closes_the_ask_quietly(db_session, db_engine):
    s = await waiting(db_session, db_engine)
    resumed = await answered(db_session, s)
    await tasks.finish(db_session, resumed.id, status="succeeded")
    await db_session.commit()
    await human.tick(db_session, datetime.now(UTC))
    assert (s.row.status, s.row.error) == ("completed", None)
    assert set(await notices(db_session, s.row)) == {"ask"}


# ---------------------------------------------------------------- 定时任务的求助没有结果


async def test_an_unanswered_cron_ask_is_reported_to_the_jobs_recipients(db_session):
    s = await cron_ask(db_session, config={"target_chats": ["oc_report"]})
    now = datetime.now(UTC)
    await human.tick(db_session, now, Cipher(MASTER))
    assert s.row.status == "waiting" and await sent(db_session, "cron:") == {}
    await human.tick(db_session, now + timedelta(hours=25), Cipher(MASTER))
    assert s.row.status == "timed_out"
    (item,) = (await sent(db_session, "cron:")).values()
    assert item.bot_id == s.bot.id and item.target == {"chat_id": "oc_report"}
    text = item.payload["markdown"]
    assert text.startswith("定时任务「每日库存」：") and "库存专家" in text
    assert "24 小时内未收到答复" in text and "未获得同事答复" in text


async def test_a_cron_ask_that_cannot_be_delivered_tells_the_jobs_owner(db_session):
    """任务没配接收人：私聊建任务的人，说清楚为什么没问成。"""
    s = await cron_ask(db_session, config={})
    db_session.add(UserReached(bot_id=s.bot.id, user_id=s.origin.id, platform_chat_id="p2p-asker"))
    item = await db_session.get(OutboxItem, s.row.request_outbox_id)
    item.status, item.last_error = "failed", "Feishu 230013: Bot has NO availability"
    await db_session.commit()
    await human.tick(db_session, datetime.now(UTC), Cipher(MASTER))
    assert s.row.status == "failed"
    (notice,) = (await sent(db_session, "cron:")).values()
    assert notice.target["chat_id"] == "p2p-asker"
    assert "定时任务「每日库存」" in notice.payload["markdown"]
    assert "应用可用范围" in notice.payload["markdown"]


@pytest.mark.parametrize(
    ("config", "chat"),
    [({"target_chats": ["oc_report"]}, "oc_report"), ({}, "p2p-asker")],
    ids=["recipients", "nobody_set"],
)
async def test_an_answer_for_a_deleted_job_is_not_dropped_silently(db_session, config, chat):
    """答复在等下一次执行让位时任务被删：按当时的配置告诉接收人，没配的私聊当时的发起人。"""
    s = await cron_ask(db_session, config=config, busy=True)
    db_session.add(UserReached(bot_id=s.bot.id, user_id=s.origin.id, platform_chat_id="p2p-asker"))
    await cron_reply(db_session, s)
    assert s.row.status == "answered"
    await db_session.delete(s.job)
    await db_session.commit()
    await human.tick(db_session, datetime.now(UTC), Cipher(MASTER))
    await db_session.refresh(s.row)
    assert s.row.status == "failed" and s.row.resume_task_id is None
    (notice,) = (await sent(db_session, "cron:")).values()
    assert notice.target["chat_id"] == chat
    text = notice.payload["markdown"]
    # 任务名从快照里取。
    assert text.startswith("定时任务「每日库存」：") and "定时任务已删除，无法继续" in text


# ---------------------------------------------------------------- 等待期间权限变了

CHANGES = {
    "bot_disabled": "AI 员工已停用",
    "origin_disabled": "相关人员账号已停用",
    "origin_not_allowed": "发起人已无权使用此 AI 员工",
}


async def change(session, s, what):
    """等待期间管理台上的一次改动。"""
    if what == "bot_disabled":
        (await session.get(Bot, s.bot.id)).enabled = False
    elif what == "origin_disabled":
        s.origin.status = "disabled"
    elif what == "helper_disabled":
        s.helper.status = "disabled"
    else:
        # 名单里换成了别人，发起人不在了。
        session.add(BotAllowedUser(bot_id=s.bot.id, user_id=s.helper.id))
    await session.commit()


@pytest.mark.parametrize("what", [*CHANGES, "helper_disabled"])
async def test_an_open_ask_is_withdrawn_once_it_is_no_longer_authorized(
    db_session, db_engine, what
):
    s = await waiting(db_session, db_engine)
    # 别的员工设了名单，与这一位无关。
    other = await another_bot(db_session, s.bot, "ops_bot", "运维助手")
    db_session.add(BotAllowedUser(bot_id=other.id, user_id=s.helper.id))
    await db_session.commit()
    await human.tick(db_session, datetime.now(UTC))
    assert s.row.status == "waiting"
    await change(db_session, s, what)
    await human.tick(db_session, datetime.now(UTC))
    reason = CHANGES.get(what, "相关人员账号已停用")
    assert (s.row.status, s.row.error) == ("cancelled", reason)
    assert s.row.resume_task_id is None
    if what == "bot_disabled":
        return  # 停用的员工没有网关在跑，通知怎么送达不在这里定。
    out = await notices(db_session, s.row)
    # 同事知道不用再答，发起人知道为什么没下文。
    assert reason in out["closed"].payload["markdown"]
    assert reason in out["origin:cancelled"].payload["text"]


@pytest.mark.parametrize("what", CHANGES)
async def test_an_answer_waiting_its_turn_is_not_continued_without_permission(db_session, what):
    s = await cron_ask(db_session, config={"target_chats": ["oc_report"]}, busy=True)
    await cron_reply(db_session, s)
    await change(db_session, s, what)
    s.job.running_task_id = None
    await db_session.commit()
    await human.tick(db_session, datetime.now(UTC), Cipher(MASTER))
    assert (s.row.status, s.row.error) == ("cancelled", CHANGES[what])
    assert s.row.resume_task_id is None and s.job.running_task_id is None
    if what == "bot_disabled":
        return  # 同上：群里那条要靠它自己的网关发。
    (notice,) = (await sent(db_session, "cron:")).values()
    assert CHANGES[what] in notice.payload["markdown"]


async def test_a_colleague_leaving_after_answering_does_not_undo_the_answer(db_session):
    s = await cron_ask(db_session, config={}, busy=True)
    await cron_reply(db_session, s)
    # 已经答了就不再算超时，任务一直在忙也接着等。
    await human.tick(db_session, datetime.now(UTC) + timedelta(hours=25), Cipher(MASTER))
    assert s.row.status == "answered"
    await change(db_session, s, "helper_disabled")
    s.job.running_task_id = None
    await db_session.commit()
    await human.tick(db_session, datetime.now(UTC), Cipher(MASTER))
    assert s.row.status == "resuming" and s.job.running_task_id == s.row.resume_task_id


async def test_a_reply_does_not_run_as_someone_who_lost_access(db_session, db_engine):
    """两次巡检之间同事就答了：续跑开轮时再核对一次，不以被移出名单的人的身份做。"""
    s = await waiting(db_session, db_engine)
    await change(db_session, s, "origin_not_allowed")
    reply = await inbound_task(
        db_session,
        s.bot,
        ANSWER,
        sender="expert-id",
        chat_type="group",
        chat_id="group",
        parent="om_ask",
    )
    await run(db_engine, reply, FakeRelay("normal"))
    resumed = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()
    fake = FakeRelay("normal")
    await run(db_engine, resumed, fake)
    assert fake.requests == []
    done = await db_session.get(Task, resumed.id, populate_existing=True)
    assert (done.status, done.error_code) == ("cancelled", "collaboration_permission_changed")
    await db_session.refresh(s.row)
    assert (s.row.status, s.row.error) == ("cancelled", CHANGES["origin_not_allowed"])
    notice = (await notices(db_session, s.row))["origin:cancelled"]
    assert CHANGES["origin_not_allowed"] in notice.payload["text"]


# ---------------------------------------------------------------- 引用提醒作答


@pytest.mark.parametrize("recorded", [True, False], ids=["reported", "backfilled"])
async def test_quoting_the_reminder_counts_as_the_answer(db_session, db_engine, recorded):
    """提醒里写着「请回复这条消息」：引用它作答，和引用原来那条一样算数。

    群里提醒挂在发起人的消息下面，根消息是发起人的原话，只能靠提醒自己的编号认出来。编号通常
    由网关发完时报回；没报回的（进程刚好没了），下一轮巡检从发送记录里补上。
    """
    s = await waiting(db_session, db_engine)
    now = datetime.now(UTC)
    await human.tick(db_session, now + timedelta(hours=3))
    remind = (await notices(db_session, s.row))["remind"]
    remind.status = "sent"
    remind.payload = {**remind.payload, "_feishu_message_id": "om_remind"}
    await db_session.commit()
    if recorded:
        # 网关照消息里带的单号和阶段报回。
        row_id = uuid.UUID(remind.payload["_human_collaboration_id"])
        await human.record_delivery(db_session, row_id, remind.payload["_human_phase"], "om_remind")
    else:
        await human.tick(db_session, now + timedelta(hours=4))
    await db_session.commit()

    origin_event = await db_session.get(InboundEvent, s.task.inbound_event_id)
    context = {"parent_id": "om_remind", "root_id": origin_event.platform_msg_id}
    assert await human.is_helper_reply(db_session, s.bot.id, context, "expert-id")
    # 别人引用这条提醒，或发给别的员工的，都不算。
    assert not await human.is_helper_reply(db_session, s.bot.id, context, "asker-id")
    other = await another_bot(db_session, s.bot, "ops_bot", "运维助手")
    assert not await human.is_helper_reply(db_session, other.id, context, "expert-id")
    reply = await inbound_task(
        db_session,
        s.bot,
        ANSWER,
        sender="expert-id",
        chat_type="group",
        chat_id="group",
        parent="om_remind",
    )
    fake = FakeRelay("normal")
    await run(db_engine, reply, fake)
    # 当作答复交回，不当成同事自己在提问。
    assert fake.requests == [] and "已转交" in await final_text(db_session, reply.id)
    await db_session.refresh(s.row)
    assert (s.row.status, s.row.response) == ("resuming", ANSWER)
    assert (await db_session.get(Task, s.row.resume_task_id)).user_id == s.origin.id
