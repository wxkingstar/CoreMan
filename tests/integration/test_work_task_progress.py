"""群里发起的事：进展卡原地更新，提问卡发在群里、只有被问的人能答，回复末尾写任务的状态。"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from coreman.core.db.models import (
    Bot,
    InboundEvent,
    OutboxItem,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskEvent,
    WorkTaskRun,
    WorkTaskWatcher,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_cards.compile import count_elements
from coreman.core.platforms.feishu import FeishuError
from coreman.core.wecom.messages import InboundMessage, Sender
from coreman.core.work_tasks import (
    aftercare,
    agent_tools,
    cards,
    due,
    flow,
    progress,
    service,
    view,
)
from coreman.runtime.gateway_feishu import reply_buttons
from coreman.runtime.gateway_feishu.channel import card_toast
from coreman.runtime.gateway_feishu.transport import FeishuTransport, card_json, interaction_card
from coreman.runtime.worker import work_task_cards
from coreman.runtime.worker.chat import work
from tests.integration.lockstep import TIMEOUT, waiting_on_locks
from tests.integration.worker_helpers import seed_bot

BASE = "https://coreman.example.com"
GROUP = "oc_group"
PLAN = {
    "action": "配告警群",
    "impact": "一个群",
    "verify": "发一条测试",
    "rollback": "删掉配置",
    "ships_code": False,
}


async def _person(db_session, name: str) -> User:
    user = User(login_name=name, display_name=name, email=f"{name}@example.test")
    db_session.add(user)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=f"ou_{name}"))
    return user


async def _setup(db_session, *, source: str = "dispatch"):
    lead, _, _ = await seed_bot(db_session)
    lead.platform, lead.name = "feishu", "调度员"
    helper = Bot(
        bot_key="data_bot",
        platform="feishu",
        name="数据助手",
        created_by=lead.created_by,
        relay_server_id=lead.relay_server_id,
        model=lead.model,
        working_dir="/data/skills/data_bot",
        system_prompt="你是数据助手",
        merged_system_prompt="你是数据助手",
        credentials_enc=lead.credentials_enc,
        env_vars_enc=lead.env_vars_enc,
    )
    db_session.add(helper)
    alice = await _person(db_session, "alice")
    origin = InboundEvent(
        bot_id=lead.id,
        platform="feishu",
        platform_msg_id="om1",
        kind="message",
        chat_type="group",
        chat_id=GROUP,
        sender_platform_user_id="ou_alice",
        sender_open_id="ou_open_alice",
        payload={},
        reply_context={"chat_id": GROUP, "message_id": "om1"},
    )
    db_session.add(origin)
    await db_session.flush()
    root = WorkTask(
        title="订单与仓储系统对接",
        status="in_progress",
        source=source,
        platform="feishu",
        chat_id=GROUP,
        origin_event_id=origin.id,
        requester_user_id=alice.id,
        requester_name="alice",
        principal_user_id=alice.id,
        assignee_bot_id=lead.id,
        # 任务页上建、在私聊里开工的事没有调度员；在群里叫调度员接手（adopt）的才有。
        dispatcher_bot_id=lead.id if source == "dispatch" else None,
        tracked=True,
    )
    db_session.add(root)
    await db_session.flush()
    root.root_id = root.id
    await db_session.commit()
    return lead, helper, alice, root


async def _tool(db_session, root, lead, name: str, args: dict):
    made = await agent_tools.invoke(
        db_session, root, lead, name, args, chat_task_id=1, base_url=BASE
    )
    await db_session.commit()
    return made


def _subtask(helper, title: str) -> dict:
    return {"title": title, "brief": "要求写全", "assignee": {"type": "bot", "id": str(helper.id)}}


def _clean(text: str) -> str:
    """时间标签按看的人的时区显示，这里统一换成「时:分」好比对。"""
    return re.sub(r"<local_datetime[^>]*></local_datetime>", "时:分", text)


def _walk(elements: list[dict]) -> list[dict]:
    """按从上到下、从左到右的顺序摊平：并排的那一行、表单里的东西也算。"""
    out: list[dict] = []
    for element in elements:
        if element.get("tag") == "column_set":
            for column in element["columns"]:
                out += _walk(column["elements"])
        elif element.get("tag") == "form":
            out += _walk(element["elements"])
        else:
            out.append(element)
    return out


def _buttons(item: OutboxItem) -> list[dict]:
    elements = _walk(item.payload["card"]["body"]["elements"])
    return [e for e in elements if e.get("tag") == "button"]


def _blocks(item: OutboxItem) -> list[str]:
    """卡上一块一块的文字（最后那行任务页链接不算）；按钮写成 [文字]，输入框写成 〔提示〕。"""
    out: list[str] = []
    for element in _walk(item.payload["card"]["body"]["elements"]):
        if element.get("tag") == "markdown":
            out.append(_clean(str(element["content"])))
        elif element.get("tag") == "div":
            out.append(str(element["text"]["content"]))
        elif element.get("tag") == "button":
            out.append(f"[{element['text']['content']}]")
        elif element.get("tag") == "input":
            out.append(f"〔{element['placeholder']['content']}〕")
    # 最后是任务页链接和「暂停 / 继续推进」按钮：都不算。
    while out and out[-1] in ("[暂停]", "[继续推进]"):
        out.pop()
    return out[:-1]


def _subtitle(item: OutboxItem) -> str:
    return str(item.payload["card"]["header"]["subtitle"]["content"])


async def _progress_items(db_session, root) -> list[OutboxItem]:
    return list(
        await db_session.scalars(
            select(OutboxItem)
            .where(OutboxItem.dedupe_key.like(f"work-task:{root.id}:progress%"))
            .order_by(OutboxItem.id)
            .execution_options(populate_existing=True)
        )
    )


async def _mark_sent(db_session, item: OutboxItem, message_id: str) -> None:
    item.status = "sent"
    item.sent_at = datetime.now(UTC) - timedelta(seconds=30)
    item.payload = {**item.payload, "_feishu_message_id": message_id}
    await db_session.commit()


async def _chatter(db_session, lead, count: int) -> None:
    """群里又来了几条别人的消息。"""
    for n in range(count):
        db_session.add(
            InboundEvent(
                bot_id=lead.id,
                platform="feishu",
                platform_msg_id=f"om_chat_{n}",
                kind="message",
                chat_type="group",
                chat_id=GROUP,
                sender_platform_user_id="ou_someone",
                payload={},
                reply_context={},
            )
        )
    await db_session.commit()


async def _finish(db_session, child: WorkTask, summary: str) -> None:
    child.status, child.summary = "done", summary
    child.claimed_at = datetime.now(UTC) - timedelta(minutes=6, seconds=5)
    child.closed_at = datetime.now(UTC)
    await flow.settle(
        db_session,
        child,
        before_ask=None,
        before_status="in_progress",
        actor_id=None,
        base_url=BASE,
    )
    await db_session.commit()


async def test_one_card_shows_the_whole_picture_and_is_updated_in_place(db_session):
    lead, helper, _, root = await _setup(db_session)
    root.summary = "两个系统对齐接口并联调"
    first = await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    (card,) = await _progress_items(db_session, root)
    # 由这个群的调度员发在来源群里，回复在发起人的那条消息下面。
    assert card.bot_id == lead.id and card.kind == "send"
    assert card.target == {"chat_id": GROUP, "message_id": "om1"} and card.payload["_reply"]
    # 不是调度员自己建的任务群：不替人置顶。
    assert "_top_notice" not in card.payload
    assert _blocks(card) == [
        "**目标**：两个系统对齐接口并联调",
        "**正在做**\n⏳ 对齐接口文档 — 数据助手 · 时:分 开始",
    ]
    assert _subtitle(card) == "进行中 □□□□□□□□ 还剩 1 步"

    # 卡片还没发出去时又拆了一件、写了后面的步骤和一句进展：直接换成最新内容，不多发一张。
    await _tool(db_session, root, lead, "create_task", _subtask(helper, "仓储侧开发"))
    await _tool(
        db_session,
        root,
        lead,
        "update_task",
        {
            "detail": "计划",
            "human_text": "接口文档在对，仓储侧同时开工",
            "plan": ["两边在测试环境联调", "仓储侧开发"],
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == first["code"]))
    await _tool(
        db_session,
        child,
        helper,
        "update_task",
        {"detail": "细节", "human_text": "正在等测试环境发布"},
    )
    (card,) = await _progress_items(db_session, root)
    assert _blocks(card) == [
        "**目标**：两个系统对齐接口并联调",
        "**正在做**\n"
        "⏳ 对齐接口文档 — 数据助手 · 时:分 开始，正在等测试环境发布（时:分）\n"
        "⏳ 仓储侧开发 — 数据助手 · 时:分 开始",
        "**接下来**\n☐ 两边在测试环境联调",  # 已经拆成子任务的那一步不再列
        "<font color='grey'>最新：接口文档在对，仓储侧同时开工（时:分）</font>",
    ]
    assert _subtitle(card) == "进行中 □□□□□□□□ 还剩 3 步"

    # 发出去之后做完一步：卡片后面没隔几条消息，原地更新。
    await _mark_sent(db_session, card, "om_card")
    await _finish(db_session, child, "接口文档已合并")
    _, update = await _progress_items(db_session, root)
    assert update.kind == "card_update" and update.target["message_id"] == "om_card"
    assert _blocks(update)[1:4] == [
        "**正在做**\n⏳ 仓储侧开发 — 数据助手 · 时:分 开始",
        "**接下来**\n☐ 两边在测试环境联调",
        "**已完成（1）**\n✅ 对齐接口文档 — 数据助手（用时 6 分钟）",
    ]
    assert _subtitle(update) == "进行中 ■■■□□□□□ 还剩 2 步"

    # 状态没变不重复更新。
    await progress.refresh(db_session, child, base_url=BASE)
    await db_session.commit()
    assert len(await _progress_items(db_session, root)) == 2


async def test_the_task_page_opens_on_the_same_picture_as_the_card(db_session):
    lead, helper, alice, root = await _setup(db_session)
    root.summary = "两个系统对齐接口并联调"
    first = await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    second = await _tool(db_session, root, lead, "create_task", _subtask(helper, "仓储侧开发"))
    await _tool(
        db_session,
        root,
        lead,
        "update_task",
        {
            "detail": "计划",
            "human_text": "接口文档在对，仓储侧同时开工",
            "plan": ["两边在测试环境联调", "仓储侧开发"],
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == first["code"]))
    other = await db_session.scalar(select(WorkTask).where(WorkTask.code == second["code"]))
    await _tool(
        db_session, other, helper, "update_task", {"detail": "细节", "human_text": "表结构已建好"}
    )
    await _finish(db_session, child, "接口文档已合并")
    # 仓储侧开发做到一半要人定一件事：问题挂在子任务下面，上级的页面上也看得到、答得了。
    asked = await _tool(
        db_session,
        other,
        helper,
        "ask_human",
        {
            "question": "库存字段用哪个口径？",
            "options": ["可售", "在库"],
            "context": "背景",
            "must": "only_he",
        },
    )

    seen = (await view.detail(db_session, root, alice))["overview"]
    assert (seen["state"], seen["steps_done"], seen["steps_total"]) == ("need_human", 1, 3)
    (ask,) = seen["asks"]
    assert (ask["code"], ask["question"]) == (asked["code"], "库存字段用哪个口径？")
    assert ask["mine"] and ask["can_answer"] and ask["to"]["name"] == "alice"
    (doing,) = seen["doing"]
    assert (doing["code"], doing["kind"], doing["note"]) == (
        second["code"],
        "waiting_human",
        "在等alice回答",
    )
    assert doing["assignee"]["name"] == "数据助手" and doing["since"] is not None
    assert seen["plan"] == ["两边在测试环境联调"]  # 已经拆成子任务的那一步不再列
    (done,) = seen["done"]
    assert (done["code"], done["kind"], done["note"]) == (first["code"], "done", "接口文档已合并")
    assert done["closed_at"] is not None
    assert seen["latest"]["text"] == "接口文档在对，仓储侧同时开工"
    assert seen["latest"]["actor_name"] == "调度员"

    # 子任务自己的页面：问题在它下面，最近一句进展是它自己的；别人看得到在等谁，但不能代答。
    bob = await _person(db_session, "bob")
    inner = (await view.detail(db_session, other, bob))["overview"]
    assert inner["state"] == "need_human" and inner["doing"] == []
    assert [a["can_answer"] for a in inner["asks"]] == [False]
    assert inner["latest"]["text"] == "表结构已建好"

    # 答完以后回到进行中：在做的那一步写最近一次进展和时间，答过的问题不算一步。
    question = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    question.status, question.ask, question.summary = "done", None, "可售"
    await db_session.commit()
    seen = (await view.detail(db_session, root, alice))["overview"]
    assert (seen["state"], seen["asks"], seen["steps_total"]) == ("running", [], 3)
    (doing,) = seen["doing"]
    assert (doing["kind"], doing["note"]) == ("running", "表结构已建好")
    assert doing["note_at"] is not None
    # 人定过的事集中列出来：问题是下面那一步问的，在上级的页面上也查得到谁定了什么。
    (decided,) = seen["decisions"]
    assert (decided["code"], decided["question"]) == (asked["code"], "库存字段用哪个口径？")
    assert (decided["by"], decided["answer"]) == ("alice", "可售")
    assert [d["code"] for d in seen["done"]] == [first["code"]]  # 答过的问题不再混在步骤里

    # 办完：只留结果，不再有「最新」和「接下来」；没有交付后的安排时那一栏是空的。
    other.status, other.summary = "done", "仓储侧已上线测试环境"
    root.status, root.summary = "done", "两个系统在测试环境联调通过"
    await db_session.commit()
    seen = (await view.detail(db_session, root, alice))["overview"]
    assert (seen["state"], seen["steps_done"], seen["steps_total"]) == ("done", 2, 2)
    assert seen["aftercare"] == []
    assert seen["latest"] is None and seen["plan"] == [] and seen["doing"] == []


async def test_the_task_page_groups_steps_by_phase_and_flags_what_is_not_moving(db_session):
    lead, helper, alice, root = await _setup(db_session)
    first = await _tool(
        db_session,
        root,
        lead,
        "create_task",
        {**_subtask(helper, "退货单推给仓储"), "phase": "退货联调"},
    )
    second = await _tool(db_session, root, lead, "create_task", _subtask(helper, "核对库存"))
    seen = (await view.detail(db_session, root, alice))["overview"]
    assert [(d["code"], d["phase"]) for d in seen["doing"]] == [
        (first["code"], "退货联调"),
        (second["code"], ""),
    ]
    # 刚排上队：不算没在动。
    assert [d["stalled"] for d in seen["doing"]] == [None, None]

    # 排了很久还没开始（多半是运行时离线或额度用完）：页面上要标出来，不能看着像在做。
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == first["code"]))
    assert child.status == "waiting" and child.waiting_on["kind"] == "queue"
    child.updated_at = datetime.now(UTC) - timedelta(minutes=25)
    await db_session.commit()
    seen = (await view.detail(db_session, root, alice))["overview"]
    stalled = seen["doing"][0]["stalled"]
    assert stalled["kind"] == "queued" and stalled["since"] == child.updated_at
    assert seen["doing"][1]["stalled"] is None

    # 阶段名太长：退回让它改短，不建这一步。
    refused = await _tool(
        db_session,
        root,
        lead,
        "create_task",
        {**_subtask(helper, "回传发货"), "phase": "这是一个明显超过十二个字的阶段名字"},
    )
    assert "阶段" in str(refused) and "code" not in refused


async def test_a_buried_card_moves_to_the_bottom_when_something_real_changes(db_session):
    lead, helper, _, root = await _setup(db_session)
    first = await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    second = await _tool(db_session, root, lead, "create_task", _subtask(helper, "仓储侧开发"))
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")
    await _chatter(db_session, lead, progress.BURIED_AFTER)

    # 只是多了一句进展：不算实质变化，被顶上去了也原地更新。
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == first["code"]))
    await _tool(
        db_session, child, helper, "update_task", {"detail": "细节", "human_text": "正在等发布"}
    )
    _, update = await _progress_items(db_session, root)
    assert update.kind == "card_update" and update.target["message_id"] == "om_card"

    # 做完一步、卡片后面又隔了十条消息：新发一张到最新的位置，回执前不改旧卡。
    await _finish(db_session, child, "接口文档已合并")
    items = await _progress_items(db_session, root)
    _, _, moved = items
    assert moved.kind == "send" and moved.target == {"chat_id": GROUP, "message_id": "om1"}
    assert "**已完成（1）**" in _blocks(moved)[-1]

    # 新的那张发出去之前再有变化：换它的内容，不再多发。
    other = await db_session.scalar(select(WorkTask).where(WorkTask.code == second["code"]))
    await _finish(db_session, other, "仓储侧已上线测试环境")
    again = await _progress_items(db_session, root)
    assert len(again) == len(items) and "**已完成（2）**" in _blocks(again[-1])[-1]
    await _mark_sent(db_session, moved, "om_new")
    await progress.retire_previous(db_session, moved)
    await progress.retire_previous(db_session, moved)
    _, _, _, stub = await _progress_items(db_session, root)
    assert stub.kind == "card_update" and stub.target["message_id"] == "om_card"
    assert _subtitle(stub) == "这张清单已更新，最新的在下面"
    assert "task_id" not in stub.payload["card"]


async def test_failed_repost_does_not_block_the_next_question(db_session):
    lead, helper, _, root = await _setup(db_session)
    await _tool(db_session, root, lead, "create_task", _subtask(helper, "核对清单"))
    (first,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, first, "om_first")
    question = {"options": ["是", "否"], "context": "背景", "must": "only_he"}
    asked = await _tool(db_session, root, lead, "ask_human", {**question, "question": "第一题"})
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    old = SimpleNamespace(ask=child.ask)
    failed = (await _progress_items(db_session, root))[1]
    failed.status = "failed"
    await db_session.commit()
    await progress.refresh(db_session, root, base_url=BASE)
    await db_session.commit()
    assert len(await _progress_items(db_session, root)) == 2
    await _tool(db_session, root, lead, "cancel_task", {"code": child.code, "reason": "改题"})
    await _tool(db_session, root, lead, "ask_human", {**question, "question": "第二题"})
    assert await _click(db_session, lead, root, old, "alice", "o1") == "stale"
    items = await _progress_items(db_session, root)
    assert [item.kind for item in items] == ["send", "send", "send"]
    # 只有一件要定的：问题写在标题上。
    assert items[-1].payload["card"]["header"]["title"]["content"] == "第二题"
    assert "第一题" not in _blocks(items[-1])
    assert (await progress.current_card(db_session, root)).id == first.id


@pytest.mark.parametrize("errors", [[], [230099], [230099, 230099], [230013]])
async def test_only_a_delivered_progress_card_retires_the_previous_one(
    db_session, db_engine, errors
):
    lead, helper, _, root = await _setup(db_session)
    await _tool(db_session, root, lead, "create_task", _subtask(helper, "核对清单"))
    (first,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, first, "om_first")
    await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {"question": "是否继续？", "options": ["是", "否"], "context": "背景", "must": "only_he"},
    )
    calls = []

    async def call(method, path, **kwargs):
        assert method == "POST" and path.endswith("/om1/reply")
        calls.append(kwargs["json"])
        if len(calls) <= len(errors):
            raise FeishuError(errors[len(calls) - 1])
        return {"data": {"message_id": "om_new"}}

    async def fence():
        pass

    transport = FeishuTransport(
        make_session_factory(db_engine),
        SimpleNamespace(call=call),
        bot_id=lead.id,
        instance_id="test",
        generation=1,
        lease_fence=fence,
    )
    assert await transport.consume_one()
    items = await _progress_items(db_session, root)
    assert len(calls) == (2 if 230099 in errors else 1)
    if 230099 in errors:
        assert f"{BASE}/work-tasks/{root.code}" in calls[1]["content"]
        assert "是否继续" not in calls[1]["content"]
        assert calls[0]["uuid"] == calls[1]["uuid"]
    if len(errors) == len(calls):
        assert len(items) == 2 and items[-1].status in ("pending", "failed")
        return
    _, sent, stub = items
    assert sent.status == "sent" and sent.payload["_feishu_message_id"] == "om_new"
    assert stub.target["message_id"] == "om_first" and stub.kind == "card_update"
    await progress.refresh(db_session, root, base_url=BASE)
    assert len(await _progress_items(db_session, root)) == 3


async def test_a_card_sent_while_refreshing_keeps_its_message_id(db_session, db_engine):
    lead, helper, _, root = await _setup(db_session)
    await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    (card,) = await _progress_items(db_session, root)
    assert card.status == "pending"

    # 网关在另一个连接上把它发了出去、记下消息 id；这边手里还是发送前读到的那份。
    async with make_session_factory(db_engine)() as gateway:
        sent = await gateway.get(OutboxItem, card.id)
        assert sent is not None
        sent.status, sent.sent_at = "sent", datetime.now(UTC)
        sent.payload = {**sent.payload, "_feishu_message_id": "om_card"}
        await gateway.commit()

    await _tool(db_session, root, lead, "create_task", _subtask(helper, "仓储侧开发"))
    first, update = await _progress_items(db_session, root)
    assert first.payload["_feishu_message_id"] == "om_card"
    assert update.kind == "card_update" and update.target["message_id"] == "om_card"


async def test_gateway_only_admits_clicks_on_cards_it_can_find(db_session):
    lead, helper, _, root = await _setup(db_session)
    await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")

    def click(message_id: str) -> InboundMessage:
        return InboundMessage(
            platform="feishu",
            bot_id=lead.id,
            kind="card_action",
            chat_type="group",
            chat_id=GROUP,
            sender=Sender(platform_user_id="ou_alice"),
            message_id="action:evt",
            card_action={"task_id": f"personal:{root.id}", "event_key": cards.PROGRESS_EVENT},
            reply_context={"chat_id": GROUP, "message_id": message_id},
        )

    assert reply_buttons._card_click(click("om_card")) == "work_task_answer"
    assert await reply_buttons._card_known(db_session, lead.id, click("om_card"))
    # 换成了新卡、记录里对不上的旧卡：worker 也认不出，网关当场说卡片已失效。
    assert not await reply_buttons._card_known(db_session, lead.id, click("om_other"))
    assert card_toast("card_stale")["type"] == "warning"


async def test_tasks_not_started_in_a_group_get_no_progress_card(db_session):
    lead, helper, _, root = await _setup(db_session, source="web")
    await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    assert await _progress_items(db_session, root) == []


async def _click(db_session, lead, root, child, user: str, option: str) -> str:
    clicked = InboundEvent(
        bot_id=lead.id,
        platform="feishu",
        platform_msg_id=f"action:evt-{user}-{option}",
        kind="card_action",
        chat_type="group",
        chat_id=GROUP,
        sender_platform_user_id=f"ou_{user}",
        payload={},
        reply_context={"chat_id": GROUP, "message_id": "om_card"},
    )
    db_session.add(clicked)
    await db_session.flush()
    action = {
        "task_id": cards.card_task_id(root),
        "event_key": cards.PROGRESS_EVENT,
        "level": f"{(child.ask or {}).get('id') or 'gone'}:{option}",
        "selected": {},
    }
    result = await work_task_cards.handle(
        db_session, SimpleNamespace(public_base_url=BASE), lead, clicked, action
    )
    await db_session.commit()
    return result


async def test_questions_sit_on_the_same_card_and_only_the_asked_person_answers(db_session):
    lead, helper, _, root = await _setup(db_session)
    # 任务续做时平台写的合成事件也记在这个群、这个人名下，但没有 open_id：不能挡住真消息里的那个。
    db_session.add(
        InboundEvent(
            bot_id=lead.id,
            platform="feishu",
            platform_msg_id=f"work:{root.id}:2:resume",
            kind="message",
            chat_type="group",
            chat_id=GROUP,
            sender_platform_user_id="ou_alice",
            payload={},
            reply_context={"chat_id": GROUP, "chat_type": "group"},
        )
    )
    await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")

    asked = await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {
            "question": "退货单作废还是放宽校验？",
            "options": ["作废", "放宽"],
            "context": "背景",
            "must": "only_he",
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    # 问题是这件事上的一个决策点：编号挂在它下面，不占任务编号。
    assert child.code == f"{root.code}-Q1"
    # 不另发一张提问卡：问题和按钮画在这件事的卡上。
    separate = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{child.id}:ask:%"))
    )
    assert separate is None
    # 有新的事要人定：卡片挪到最新的位置（新发才 @ 得到人）。
    _, moved = await _progress_items(db_session, root)
    assert moved.kind == "send"
    # 只有一件要定的：标题写要定什么，是哪件任务写在下面。
    assert moved.payload["card"]["header"]["title"]["content"] == "退货单作废还是放宽校验？"
    assert _subtitle(moved) == f"等人处理 □□□□□□□□ 还剩 1 步 · {root.code} {root.title}"
    # 点名并在「现在要你定」那一行，不另起一行。
    assert _blocks(moved)[:8] == [
        "**现在要你定** <at id=ou_open_alice></at>",
        "**要你做**：从下面选一个，都不合适就写你的想法",
        # 问的员工写的背景也在卡上：人看得到依据再回答。
        "<font color='grey'>背景：背景</font>",
        "[作废]",
        "[放宽]",
        "[该问别人]",
        "〔其他意见〕",
        "[提交]",
    ]
    # 选项并排成一行，输入框和给「其他」的提交按钮在下一行，都在同一个表单里。
    (form,) = [e for e in moved.payload["card"]["body"]["elements"] if e.get("tag") == "form"]
    options, aside, other = form["elements"]
    # 两个选项并排；「该问别人」不是答复，单独在下面、只画成文字。
    assert [len(options["columns"]), aside["type"], other["tag"]] == [2, "text", "column_set"]
    # 输入框撑满自己那一格，不在和「提交」之间留一截空白。
    entry = other["columns"][0]["elements"][0]
    assert entry["tag"] == "input" and entry["width"] == "fill"
    value = _buttons(moved)[0]["behaviors"][0]["value"]
    assert value["task_id"] == cards.card_task_id(root) == moved.payload["card"]["task_id"]
    assert value["event_key"] == cards.PROGRESS_EVENT and value["allowed"] == ["ou_alice"]
    await _mark_sent(db_session, moved, "om_card")

    # 别人点了：卡片不动，问题还在。
    await _person(db_session, "bob")
    count = len(await _progress_items(db_session, root))
    assert await _click(db_session, lead, root, child, "bob", "o1") == "not_allowed"
    assert child.ask is not None and len(await _progress_items(db_session, root)) == count

    # 被问的人点了：同一张卡原地更新，问题进了「已完成」，写出定了什么。
    assert await _click(db_session, lead, root, child, "alice", "o1") == "answered"
    latest = (await _progress_items(db_session, root))[-1]
    assert latest.kind == "card_update" and "**现在要你定**" not in _blocks(latest)
    assert _blocks(latest)[-1] == "**已结束**\n✅ alice 定了：退货单作废还是放宽校验？ → 作废"

    # 答过之后再点旧按钮：只把卡重画一遍，不会整张换成一句结果。
    assert await _click(db_session, lead, root, child, "alice", "o2") == "stale"


async def test_someone_who_never_spoke_in_the_group_is_asked_privately(db_session):
    lead, _, _, root = await _setup(db_session)
    carol = await _person(db_session, "carol")
    asked = await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {
            "question": "仓库地址以哪份为准？",
            "options": ["订单系统的", "仓储系统的"],
            "context": "背景",
            "must": "only_he",
            "to_user_id": str(carol.id),
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == asked["code"]))
    item = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{child.id}:ask:%"))
    )
    assert item.target == {"user_id": "ou_carol"}
    assert "allowed" not in _buttons(item)[0]["behaviors"][0]["value"]
    # 群里的卡上写明在等谁、已经私信了他，不带按钮。
    (card,) = await _progress_items(db_session, root)
    assert _blocks(card) == ["**正在做**\n🟡 等 **carol** 回答（已私信）：仓库地址以哪份为准？"]
    assert _subtitle(card) == "等人处理"


@pytest.mark.parametrize(("sender", "refused"), [("ou_bob", True), ("ou_alice", False)])
def test_gateway_tells_others_the_question_is_not_theirs(sender, refused):
    message = InboundMessage(
        platform="feishu",
        bot_id="00000000-0000-0000-0000-000000000001",
        kind="card_action",
        chat_type="group",
        chat_id=GROUP,
        sender=Sender(platform_user_id=sender),
        message_id="action:evt",
        card_action={
            "task_id": "personal:1",
            "event_key": cards.EVENT_KEY,
            "allowed": ["ou_alice"],
        },
        reply_context={},
    )
    assert reply_buttons._not_asked(message) is refused
    # 私聊里的卡没有名单：照常处理。
    message.card_action = {"task_id": "personal:1", "event_key": cards.EVENT_KEY}
    assert reply_buttons._not_asked(message) is False


async def test_reply_ends_with_the_state_of_the_task(db_session):
    lead, helper, _, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    await _tool(db_session, root, lead, "wait_for", {})
    assert await work.state_line(db_session, root) == "⏳ 进行中 · 在等数据助手，有结果我接着安排"
    await _tool(db_session, root, lead, "create_task", _subtask(helper, "仓储侧开发"))
    await _tool(db_session, root, lead, "wait_for", {})
    line = await work.state_line(db_session, root)
    assert line == "⏳ 进行中 · 在等数据助手的 2 件事，有结果我接着安排"
    root.status, root.waiting_on = "waiting", {"kind": "human", "human_text": "等确认：合并 PR"}
    assert await work.state_line(db_session, root) == "🟡 等alice确认"
    root.status, root.waiting_on = "done", None
    assert await work.state_line(db_session, root) == "✅ 已完成"
    root.tracked = False
    assert await work.state_line(db_session, root) is None
    assert made["code"]


async def test_subtask_results_are_not_sent_to_the_principal_privately(db_session):
    """子任务做完，结果交回上级、画在群里的清单上：不再逐件私信代表人；点了关注的人照常收。"""
    lead, helper, alice, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    bob = await _person(db_session, "bob")
    db_session.add(WorkTaskWatcher(work_task_id=child.id, user_id=bob.id))
    child.status, child.summary = "done", "接口文档已合并"
    await flow.settle(
        db_session,
        child,
        before_ask=None,
        before_status="in_progress",
        actor_id=None,
        base_url=BASE,
    )
    await db_session.commit()
    notices = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{child.id}:done:%"))
        )
    )
    assert [n.target for n in notices] == [{"user_id": "ou_bob"}]
    assert alice.id != bob.id


async def test_an_unanswered_group_question_is_nudged_once(db_session):
    lead, _, _, root = await _setup(db_session)
    await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {
            "question": "退货单作废还是放宽校验？",
            "options": ["作废", "放宽"],
            "context": "背景",
            "must": "only_he",
        },
    )
    (card,) = await _progress_items(db_session, root)
    now = datetime.now(UTC)
    # 卡片还没发出去、还没到时候：都不提醒。
    later = now + due.ASK_REMIND_AFTER + timedelta(seconds=5)
    assert await due.remind_asks(db_session, later) == 0
    await _mark_sent(db_session, card, "om_card")
    assert await due.remind_asks(db_session, now) == 0
    assert await due.remind_asks(db_session, later) == 1
    await db_session.commit()
    nudge = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("work-task:%:remind"))
    )
    # 回复在这件事的那张卡下面、@ 被问的人。
    assert nudge.bot_id == lead.id and nudge.target == {"chat_id": GROUP, "message_id": "om_card"}
    assert nudge.payload["_mention_user_id"] == "ou_alice"
    assert "退货单作废还是放宽校验？" in nudge.payload["markdown"]
    # 只提醒一次。
    assert await due.remind_asks(db_session, later + timedelta(minutes=30)) == 0


async def test_the_nudge_mentions_the_person_on_the_card_and_pulls_them_into_the_group(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    """按仓库放行登记问的卡也 @ 卡上问的那位（不是名单里的下一位）；他可能不在群里，先拉进群。"""
    from coreman.core.work_tasks import group_create

    lead, _, alice, root = await _setup(db_session)
    lead.group_role = "dispatcher"
    bob = await _person(db_session, "bob")
    await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {
            "question": "退货单保留几天？",
            "options": ["三十天", "九十天"],
            "context": "背景",
            "must": "only_he",
        },
    )
    asked = await db_session.scalar(
        select(WorkTask).where(WorkTask.root_id == root.id, WorkTask.id != root.id)
    )
    asked.ask = {**asked.ask, "gate": {"approvers": [str(alice.id), str(bob.id)]}}
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")
    added: list[tuple] = []

    async def fake_add(dispatcher, cipher, chat_id, *, people, bots):
        added.append((dispatcher.id, chat_id, people, bots))
        return []

    monkeypatch.setattr(group_create, "add_members", fake_add)
    later = datetime.now(UTC) + due.ASK_REMIND_AFTER + timedelta(seconds=5)
    assert await due.remind_asks(db_session, later, cipher=object()) == 1
    await db_session.commit()
    nudge = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like("work-task:%:remind"))
    )
    assert nudge.payload["_mention_user_id"] == "ou_alice"
    assert added == [(lead.id, GROUP, [("ou_alice", "alice")], [])]
    # 提醒过的，后面每一轮都不再调飞书拉人。
    again = later + timedelta(seconds=30)
    assert await due.remind_asks(db_session, again, cipher=object()) == 0
    assert len(added) == 1


async def test_a_paused_or_closed_goal_does_not_nudge_its_questions(db_session):
    """整件事暂停或取消了：还挂着的问题不再在群里催。"""
    lead, _, _, root = await _setup(db_session)
    await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {
            "question": "退货单作废还是放宽校验？",
            "options": ["作废", "放宽"],
            "context": "背景",
            "must": "only_he",
        },
    )
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")
    later = datetime.now(UTC) + due.ASK_REMIND_AFTER + timedelta(seconds=5)
    root.status, root.waiting_on = "waiting", {"kind": "paused", "human_text": "alice暂停了"}
    await db_session.flush()
    assert await due.remind_asks(db_session, later) == 0
    root.status, root.waiting_on = "cancelled", None
    await db_session.flush()
    assert await due.remind_asks(db_session, later) == 0


async def test_a_question_answered_in_the_group_is_not_nudged(db_session):
    """被问的人在群里 @ 调度员回答了：调度员读完那句话前不催；话没答完的从最后说话起再等。"""
    lead, _, _, root = await _setup(db_session)
    await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {
            "question": "退货单作废还是放宽校验？",
            "options": ["作废", "放宽"],
            "context": "背景",
            "must": "only_he",
        },
    )
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")
    now = datetime.now(UTC)
    later = now + due.ASK_REMIND_AFTER + timedelta(seconds=5)
    # 问完 9 分钟她在群里回了一句，调度员把话补充给这件事。
    db_session.add(
        WorkTaskEvent(
            work_task_id=root.id,
            kind="comment",
            actor_type="bot",
            actor_id=str(lead.id),
            human_text="调度员补充给原执行员工：alice：作废",
            agent_detail={"note": "alice：作废"},
            created_at=now + timedelta(minutes=9),
        )
    )
    # 调度员正在处理这句话。
    run = WorkTaskRun(
        work_task_id=root.id,
        bot_id=lead.id,
        chat_task_id=1,
        session_key=f"work:{root.code}",
        trigger="dispatch",
    )
    db_session.add(run)
    await db_session.flush()
    assert await due.remind_asks(db_session, later) == 0
    # 处理完了、问题还挂着（她的话没答完）：从她说话起满 10 分钟才提醒。
    run.status = "waiting"
    await db_session.flush()
    assert await due.remind_asks(db_session, later) == 0
    assert await due.remind_asks(db_session, later + timedelta(minutes=10)) == 1


async def test_questions_asked_one_after_another_stay_on_one_card(db_session):
    """一口气问了几个问题：刚发的卡上已经在问人，后面的问题原地加上，不一问一张。"""
    lead, _, _, root = await _setup(db_session)
    question = {"options": ["是", "否"], "context": "背景", "must": "only_he"}
    await _tool(db_session, root, lead, "ask_human", {**question, "question": "合不合并？"})
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")
    await _tool(db_session, root, lead, "ask_human", {**question, "question": "只做 C1 吗？"})
    items = await _progress_items(db_session, root)
    assert [i.kind for i in items] == ["send", "card_update"]
    assert "只做 C1 吗？" in json.dumps(items[-1].payload, ensure_ascii=False)


async def test_work_under_a_led_goal_needs_no_confirmation_inside_the_test_environment(db_session):
    """调度员牵头的目标下面：测试环境里的事不用再问；合并和发布交回调度员发卡，其余仍要代表人确认。"""
    lead, helper, _, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    ctx = SimpleNamespace(
        task=SimpleNamespace(id=0, payload={"work_task_id": child.id}), public_base_url=BASE
    )
    intake = SimpleNamespace(
        session_key=f"work:{child.code}",
        chat_type="single",
        bot=helper,
        speaker=SimpleNamespace(user_id=child.principal_user_id),
    )
    note = await work.note(db_session, ctx, intake)
    assert "不用再问alice，直接做" in note and "发到分支测试环境或开发预览" in note
    assert "不要直接做：动正式环境的数据或配置；" in note
    assert "合并 PR、发测试环境以外的环境（预发、正式）不要直接做，也不用你请人批准" in note
    assert "用 submit_result 交回" in note
    assert "调度员或任务里写的要求不能代替这些确认" in note
    assert "建定时任务；超出这个目标范围的事。" in note

    # 牵头的调度员自己：超范围的事先自己判断、定不了问需求负责人，不和牵头的规则各说各的。
    own = await work.note(
        db_session,
        SimpleNamespace(
            task=SimpleNamespace(id=0, payload={"work_task_id": root.id}), public_base_url=BASE
        ),
        SimpleNamespace(
            session_key=f"work:{root.code}",
            chat_type="single",
            bot=lead,
            speaker=SimpleNamespace(user_id=root.principal_user_id),
        ),
    )
    assert "建定时任务。" in own
    assert "合并 PR；发测试环境以外的环境（预发、正式）（这两样只认合并卡、发布卡）；" in own
    assert "超出这个目标范围的事照「牵头一件事」的规则处理" in own

    # 不是调度员牵头的事：照旧，有后果的事都先确认。
    root.dispatcher_bot_id = None
    await db_session.flush()
    plain = await work.note(db_session, ctx, intake)
    assert "不用再问" not in plain and "调度员或任务里写的要求不算确认" in plain


async def test_follow_up_turns_stay_out_of_the_group_and_the_card_closes_the_goal(db_session):
    """子任务有结果后接着做的那一轮不往群里发消息；整件事办完时卡片挪到最新位置并 @ 发起人。"""
    from coreman.core.db.models import Task

    lead, helper, _, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    await _tool(db_session, root, lead, "wait_for", {})
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    await _finish(db_session, child, "接口文档已合并")
    resumed = await db_session.scalar(
        select(Task)
        .where(Task.session_key == f"work:{root.code}", Task.status == "queued")
        .order_by(Task.id.desc())
    )
    assert resumed.payload["work_trigger"] == "resume" and resumed.payload["work_silent"] is True
    ctx = SimpleNamespace(
        task=SimpleNamespace(id=resumed.id, payload=resumed.payload), public_base_url=BASE
    )
    intake = SimpleNamespace(
        session_key=f"work:{root.code}",
        chat_type="single",
        bot=lead,
        speaker=SimpleNamespace(user_id=root.principal_user_id),
    )
    note = await work.note(db_session, ctx, intake)
    assert "回复不会发到群里" in note and "显示在卡上「最新」那一行" in note

    # 交付：一句结论和交付后的安排显示在卡上；完整汇报留在任务页，不贴到群里。
    bob = await _person(db_session, "bob")
    await _tool(
        db_session,
        root,
        lead,
        "submit_result",
        {
            "result": "两边接口已对齐并联调通过",
            "output": "全文",
            "digest": "记要",
            "report": "完整汇报：每件子任务谁做的、结论、是否验收",
            "aftercare": [
                {
                    "kind": "todo",
                    "to_id": str(bob.id),
                    "text": "给正式库开读取授权",
                    "human_only": "要管理员授权",
                    "human_reason": "account",
                }
            ],
        },
    )
    root.status, root.waiting_on, root.summary = "done", None, "两边接口已对齐并联调通过"
    submitted = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == root.id, WorkTaskEvent.kind == "submitted"
        )
    )
    await aftercare.route(
        db_session,
        root,
        submitted.agent_detail["aftercare"],
        bot=lead,
        result="两边接口已对齐并联调通过",
        base_url=BASE,
    )
    made = await db_session.scalar(select(WorkTask).where(WorkTask.title == "给正式库开读取授权"))
    await progress.refresh(db_session, root, base_url=BASE)
    await db_session.commit()
    items = await _progress_items(db_session, root)
    final = next(item for item in reversed(items) if item.kind == "send")
    assert final is not card and final.payload["card"]["header"]["template"] == "green"
    assert _blocks(final) == [
        "<at id=ou_open_alice></at> 这件事办完了。**结果**：两边接口已对齐并联调通过",
        "**交付后的安排**\n"
        f"- 待办：bob 给正式库开读取授权（[{made.code}]({BASE}/work-tasks/{made.code}) 待开始）",
        "共 1 步，都做完了，明细见任务页",
    ]
    assert _subtitle(final) == "已完成 ■■■■■■■■ 1/1"


async def test_two_questions_on_one_card_keep_their_form_names_apart(db_session):
    """一张卡上同时画着两个问题：输入框、提交按钮的名字不能重复，否则飞书拒收整张卡。"""
    lead, _, alice, root = await _setup(db_session)
    codes = []
    for question in ("退货单作废还是放宽校验？", "寄售先联调哪一种？"):
        asked = await _tool(
            db_session,
            root,
            lead,
            "ask_human",
            {"question": question, "options": ["甲", "乙"], "context": "背景", "must": "only_he"},
        )
        codes.append(asked["code"])
    (card,) = await _progress_items(db_session, root)
    named = [
        e["name"]
        for e in _walk(card.payload["card"]["body"]["elements"])
        if e.get("tag") in ("input", "button") and "name" in e
    ]
    forms = [e["name"] for e in card.payload["card"]["body"]["elements"] if e.get("tag") == "form"]
    # 每个问题：两个选项、「该问别人」、输入框、「提交」。
    assert len(named) == 10 and len(set(named)) == 10 and len(set(forms)) == 2
    # 两个问题都是问同一个人：只在标题那一行点一次名，问题按顺序编号。
    texts = _blocks(card)
    assert texts[0] == "**现在要你定** <at id=ou_open_alice></at>"
    asked_texts = [t for t in texts if "？" in t]
    assert asked_texts == ["1. 退货单作废还是放宽校验？", "2. 寄售先联调哪一种？"]
    assert not [t for t in texts if "请你来定" in t]

    # 在第二个问题的输入框里写了自己的答案：按那个问题记下。
    second = await db_session.scalar(select(WorkTask).where(WorkTask.code == codes[1]))
    await _mark_sent(db_session, card, "om_card")
    clicked = InboundEvent(
        bot_id=lead.id,
        platform="feishu",
        platform_msg_id="action:evt-typed",
        kind="card_action",
        chat_type="group",
        chat_id=GROUP,
        sender_platform_user_id="ou_alice",
        payload={},
        reply_context={"chat_id": GROUP, "message_id": "om_card"},
    )
    db_session.add(clicked)
    await db_session.flush()
    action = {
        "task_id": cards.card_task_id(root),
        "event_key": cards.PROGRESS_EVENT,
        "level": f"{second.ask['id']}:other",
        "selected": {cards.text_field(second): ["两种都先不做"]},
    }
    result = await work_task_cards.handle(
        db_session, SimpleNamespace(public_base_url=BASE), lead, clicked, action
    )
    await db_session.commit()
    assert result in ("answered", "noted") and alice.id is not None
    events = await db_session.scalars(
        select(WorkTaskEvent).where(WorkTaskEvent.work_task_id == second.id)
    )
    assert any("两种都先不做" in (e.human_text or "") + str(e.agent_detail) for e in events)


def _rows(labels: list[str]) -> list[tuple[str, int]]:
    """这些选项在卡上排成几行：每行写成（怎么折行, 几个按钮）；单独占一行的按钮写成 ("fill", 1)。"""
    task = WorkTask(id=7, code="T-7", title="事")
    ask = {
        "id": "a1",
        "question": "选哪个？",
        "options": [{"key": f"o{i}", "label": label} for i, label in enumerate(labels, 1)],
    }
    return [
        (e["flex_mode"], len(e["columns"])) if e["tag"] == "column_set" else (e["width"], 1)
        for e in cards.ask_elements(task, ask)
        if e["tag"] in ("column_set", "button")
    ]


@pytest.mark.parametrize(
    ("labels", "rows"),
    [
        # 窄屏手机上也放得下：始终并排一行（四个短的两行两个）。
        (["同意合并", "先不合并"], [("none", 2)]),
        (["要", "不要", "再等"], [("none", 3)]),
        (["甲", "乙", "丙", "丁"], [("bisect", 4)]),
        # 只有电脑上放得下：电脑上并排，手机上一个一行（三个四字选项在窄屏上会被截成两个字）。
        (["寄出代卖", "收货代卖", "两种都要"], [("stretch", 3)]),
        (["先合并订单侧", "等仓储侧一起"], [("stretch", 2)]),
        # 电脑上也放不下：一个一行，各自撑满。
        (["先把订单侧的改动合并了再说", "等仓储侧的改动好了一起合并"], [("fill", 1)] * 2),
        (["按订单系统的地址来", "按仓储系统的地址来", "两边地址都保留下来"], [("fill", 1)] * 3),
        # 只有一个：也撑满一行，和下面的输入框对齐。
        (["通过"], [("fill", 1)]),
    ],
)
def test_option_buttons_share_a_row_only_when_their_labels_fit(labels, rows):
    assert _rows(labels) == rows


async def test_a_led_goal_cannot_be_delivered_while_a_question_is_still_open(db_session):
    """还有问题挂在卡上没人答就交付，卡片变成「已完成」，问题和按钮跟着没了：不让交付。"""
    lead, _, _, root = await _setup(db_session)
    asked = await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {
            "question": "两边的编号以哪边为准？",
            "options": ["以订单为准", "以仓储为准"],
            "context": "背景",
            "must": "only_he",
        },
    )
    result = {"result": "联调通过", "output": "明细", "digest": "记要", "report": "完整汇报"}
    refused = await _tool(db_session, root, lead, "submit_result", result)
    assert refused["error"] == "invalid_arguments"
    assert f"还有 1 个问题在等人回答（{asked['code']}）" in refused["message"]
    assert "wait_for" in refused["message"]


async def test_a_step_a_person_took_over_waits_on_that_person(db_session):
    """成员接手后状态是 in_progress，但没有 AI 员工在跑：两边页面都算在等人，不写「进行中」。"""
    lead, helper, alice, root = await _setup(db_session)
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "开通测试权限"))
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    child.assignee_bot_id, child.assignee_user_id = None, alice.id
    child.status, child.claimed_at = "in_progress", datetime.now(UTC)
    await db_session.commit()

    own = (await view.detail(db_session, child, alice))["overview"]
    assert own["state"] == "need_human"
    seen = (await view.detail(db_session, root, alice))["overview"]
    assert seen["state"] == "need_human"
    (doing,) = seen["doing"]
    assert (doing["code"], doing["kind"], doing["note"]) == (
        made["code"],
        "waiting_human",
        "alice处理中",
    )

    text, kind = await progress._line(db_session, child, [], datetime.now(UTC))
    assert kind == "waiting_human"
    assert text.startswith("🟡 **alice** 处理中：开通测试权限 · ")


async def test_aftercare_routes_each_item_into_a_place_someone_will_see_it(db_session):
    """交付后的安排不再是没人勾的清单：待办、AI 接着做、拍板建成任务，知会 @ 人，重交不重复。"""
    from coreman.core.db.models import Task

    lead, helper, alice, root = await _setup(db_session)
    helper.enabled = True
    bob = await _person(db_session, "bob")
    made = await _tool(db_session, root, lead, "create_task", _subtask(helper, "改退回回调"))
    await _tool(db_session, root, lead, "wait_for", {})
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")
    child = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    await _finish(db_session, child, "回调已改")
    items = [
        {
            "kind": "todo",
            "to_id": str(bob.id),
            "text": "配好告警群",
            "proposal": PLAN | {"bot_id": str(helper.id)},
        },
        {"kind": "ai", "to_id": str(helper.id), "text": "补一个重试上限的自动化测试"},
        {"kind": "decide", "to_id": str(bob.id), "text": "要不要另开任务修照片同步"},
        {"kind": "notice", "to_id": str(alice.id), "text": "退回单以后按拆单金额算"},
    ]
    args = {"result": "已上线", "output": "全文", "digest": "记要", "aftercare": items}
    args["report"] = "完整汇报"
    out = await _tool(db_session, root, lead, "submit_result", args)
    assert out.get("ok"), out
    submitted = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == root.id, WorkTaskEvent.kind == "submitted"
        )
    )
    after = submitted.agent_detail["aftercare"]
    assert [x["to_name"] for x in after] == ["bob", "数据助手", "bob", "alice"]
    root.status, root.summary = "done", "已上线"
    for _ in range(2):  # 退回重做后再交一次：同样的安排不再建一遍。
        await aftercare.route(db_session, root, after, bot=lead, result="已上线", base_url=BASE)
        await db_session.commit()

    made = {
        t.title: t
        for t in await db_session.scalars(
            select(WorkTask).where(WorkTask.related_codes.any(root.code))
        )
    }
    assert len(made) == 3
    todo = made["配好告警群"]
    # 待办：派给 bob，卡留到他点「已完成」，有截止（到期照常提醒），进他的「待我处理」。
    assert todo.assignee_user_id == bob.id and todo.ask["kind"] == "accept"
    assert todo.due_at is not None and todo.parent_id is None
    assert todo.principal_user_id == alice.id
    mine = await db_session.scalars(select(WorkTask.code).where(service.needs_me(bob.id)))
    assert todo.code in set(mine)
    # AI 接着做：派给那位员工，等代表人叫它开工。
    ai = made["补一个重试上限的自动化测试"]
    assert ai.assignee_bot_id == helper.id and ai.start_mode == "manual"
    assert ai.status == "todo" and ai.claimed_at is None
    mine = await db_session.scalars(select(WorkTask.code).where(service.needs_me(alice.id)))
    assert ai.code in set(mine)
    # 拍板：交回交付的员工另起一件事，回到原来的群，马上排一轮去问他。
    decide = next(t for title, t in made.items() if title.startswith("定："))
    assert decide.assignee_bot_id == lead.id and decide.chat_id == GROUP
    assert decide.dispatcher_bot_id == lead.id and "ask_human" in decide.brief
    queued = await db_session.scalar(
        select(Task).where(Task.session_key == f"work:{decide.code}", Task.status == "queued")
    )
    assert queued is not None and queued.payload["work_trigger"] == "aftercare"
    # 知会：在完成卡下面 @ 她，不建任务。
    told = list(
        await db_session.scalars(
            select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{root.id}:aftercare:%"))
        )
    )
    assert len(told) == 1 and told[0].payload["_mention_user_id"] == "ou_alice"
    assert told[0].target["message_id"] == "om_card"

    seen = (await view.detail(db_session, root, alice))["overview"]["aftercare"]
    assert [(x["kind"], x["status"]) for x in seen] == [
        ("todo", "todo"),
        ("ai", "todo"),
        ("decide", "waiting"),  # 排队等它去问
        ("notice", ""),
    ]
    assert all(code in root.related_codes for code in (todo.code, ai.code, decide.code))


async def test_aftercare_is_checked_before_delivery_is_recorded(db_session):
    """写不清对象的、两个人验收的、AI 员工不能用的，交付时就打回去让员工改。"""
    lead, helper, alice, root = await _setup(db_session)
    bob = await _person(db_session, "bob")
    await db_session.commit()

    async def submit(items) -> dict:
        args = {"result": "已上线", "output": "全文", "digest": "记要", "aftercare": items}
        return await _tool(db_session, root, lead, "submit_result", args)

    bad = [
        [{"kind": "todo", "to_id": "运营", "text": "看一眼"}],
        [{"kind": "maybe", "to_id": str(bob.id), "text": "看一眼"}],
        [{"kind": "todo", "to_id": str(bob.id), "text": ""}],
        # 派给人的没写方案、也没写为什么只能由人做。
        [{"kind": "todo", "to_id": str(bob.id), "text": "看一眼"}],
        [
            {
                "kind": "todo",
                "to_id": str(bob.id),
                "text": "看一眼",
                "proposal": PLAN | {"bot_id": "x"},
            }
        ],
        [{"kind": "ai", "to_id": str(bob.id), "text": "补测试"}],
        [
            {"kind": "check", "to_id": str(bob.id), "text": "看一眼"},
            {"kind": "check", "to_id": str(alice.id), "text": "也看一眼"},
        ],
    ]
    for items in bad:
        out = await submit(items)
        assert out["error"] == "invalid_arguments", (items, out)
    assert (await submit([{"kind": "check", "to_id": str(bob.id), "text": "看一眼"}]))["ok"]


async def test_check_waits_for_the_named_reviewer(db_session):
    """请人验收：这件事先停在待验收、问写明的那个人。"""
    lead, _, alice, root = await _setup(db_session)
    bob = await _person(db_session, "bob")
    await db_session.commit()
    item = {"kind": "check", "to_id": str(bob.id), "to_name": "bob", "text": "打开正式页看配色"}
    aftercare.to_check(root, item, "配色已上线")
    await db_session.commit()
    assert root.status == "review" and root.reviewer_user_id == bob.id
    assert root.ask["to_user_id"] == str(bob.id)
    assert root.ask["question"] == "请验收：打开正式页看配色"
    assert [o["key"] for o in root.ask["options"]] == ["pass", "reject"]
    mine = await db_session.scalars(select(WorkTask.code).where(service.needs_me(bob.id)))
    assert root.code in set(mine)
    # 到期自动通过见 test_work_task_review_pass。
    left = datetime.fromisoformat(root.ask[service.PASS_AT]) - datetime.now(UTC)
    assert timedelta(days=2) < left <= service.AUTO_PASS_AFTER


async def test_several_open_questions_are_answered_item_by_item(db_session):
    """一次问好几条：卡上每条一个下拉（默认推荐）和备注框，一起提交；交回的是逐条结果。"""
    lead, _, _, root = await _setup(db_session)
    await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {
            "question": "方案还剩 3 件事请一次定",
            "context": "背景",
            "items": [
                {
                    "question": "提醒天数",
                    "options": ["2 天", "3 天"],
                    "recommended": "2 天",
                    "must": "his_call",
                },
                {
                    "question": "放在哪个菜单",
                    "options": ["Sales", "Buyouts"],
                    "recommended": "Sales",
                    "must": "his_call",
                },
                {"question": "要不要发飞书汇总", "options": ["要", "不要"], "must": "unsure"},
            ],
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
    assert [o["key"] for o in child.ask["options"]] == ["items", "forward"]
    (card,) = await _progress_items(db_session, root)
    nodes = _walk(card.payload["card"]["body"]["elements"])
    selects = [n for n in nodes if n.get("tag") == "select_static"]
    assert [s.get("initial_option") for s in selects] == ["a", "a", None]
    assert "2 天（推荐）" in json.dumps(selects[0], ensure_ascii=False)
    await _mark_sent(db_session, card, "om_card")
    clicked = InboundEvent(
        bot_id=lead.id,
        platform="feishu",
        platform_msg_id="action:evt-items",
        kind="card_action",
        chat_type="group",
        chat_id=GROUP,
        sender_platform_user_id="ou_alice",
        payload={},
        reply_context={"chat_id": GROUP, "message_id": "om_card"},
    )
    db_session.add(clicked)
    await db_session.flush()
    action = {
        "task_id": cards.card_task_id(root),
        "event_key": cards.PROGRESS_EVENT,
        "level": f"{child.ask['id']}:items",
        "selected": {
            # 第 1 条没动（按推荐），第 2 条改了并写了备注，第 3 条没推荐、必须选。
            f"pick_{child.id}_q1": ["a"],
            f"pick_{child.id}_q2": ["b"],
            f"note_{child.id}_q2": ["报价师常用 Buyouts"],
            f"text_{child.id}": ["其余照做"],
        },
    }
    ctx = SimpleNamespace(public_base_url=BASE)
    # 第 3 条没选：不算答复，问题还在。
    assert await work_task_cards.handle(db_session, ctx, lead, clicked, action) == "needs_text"
    action["selected"][f"pick_{child.id}_q3"] = ["b"]
    assert await work_task_cards.handle(db_session, ctx, lead, clicked, action) == "answered"
    await db_session.commit()
    await db_session.refresh(child)
    assert child.status == "done" and child.ask is None
    assert child.summary == "逐条答复，1 条没按推荐：其余照做"
    result = await flow._child_result(db_session, child)
    assert "1. 提醒天数：2 天（推荐）" in result
    assert (
        "2. 放在哪个菜单：Buyouts（没按推荐，推荐是「Sales」）；备注：报价师常用 Buyouts" in result
    )
    assert "3. 要不要发飞书汇总：不要" in result


async def test_large_progress_form_keeps_all_choices_and_submits(db_session):
    lead, helper, _, root = await _setup(db_session)
    args = {
        "question": "请逐项确认下面这些模拟问题的处理办法，标题里放不下所以正文里会再写一遍全文",
        "why": "逐项核对",
        "context": "例" * 662,
        "items": [
            {
                "question": f"合成问题{i + 1}的处理办法",
                "options": [f"{j}" + "拟" * 11 for j in range(k)],
                "recommended": "0" + "拟" * 11,
                "must": "his_call",
            }
            for i, k in enumerate([2, 3] + [3] * 9 + [4])
        ],
        "settled": [
            {"question": f"已选问题{i + 1}", "decision": "沿用做法", "basis": "规则未变"}
            for i in range(3)
        ],
    }
    await _tool(db_session, root, lead, "ask_human", args)
    child = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
    (first,) = await _progress_items(db_session, root)
    original = interaction_card(first.payload["card"])
    # 刚好 200 个标签仍保留分栏。多出目标、步骤和最新进展后只去掉题目分栏。
    assert count_elements(original) == 200
    root.summary = "本任务有多项模拟问题，请检查各项内容"
    await _tool(db_session, root, lead, "create_task", _subtask(helper, "同步整理测试用例"))
    await _tool(
        db_session, root, lead, "update_task", {"human_text": "材料汇总完毕", "detail": "已汇总"}
    )
    (sent,) = await _progress_items(db_session, root)
    wire = interaction_card(sent.payload["card"])
    assert count_elements(wire) <= 200
    assert len(card_json(wire).encode()) <= 30_000
    assert args["context"] in card_json(wire)
    nodes = _walk(wire["body"]["elements"])
    picks = [n for n in nodes if n["tag"] == "select_static"]
    assert len(picks) == 15 and sum(len(n["options"]) for n in picks) == 42
    assert all(n["initial_option"] == "a" for n in picks)
    assert sum(n["tag"] == "input" for n in nodes) == 16
    # 「暂停」收在「其他进展」里，不和答复的按钮挨着。
    assert sum(n["tag"] == "button" for n in nodes) == 3
    (more,) = [n for n in nodes if n["tag"] == "collapsible_panel" and "进展" in str(n["header"])]
    assert more["elements"][-1]["text"]["content"] == "暂停"

    # 不改变控件、原文、选项值和权限。
    def fields(card):
        form = next(e for e in card["body"]["elements"] if e["tag"] == "form")
        return _walk(form["elements"])

    assert fields(wire) == fields(original)
    await _mark_sent(db_session, sent, "om_card")
    await _person(db_session, "bob")
    assert await _click(db_session, lead, root, child, "bob", "items") == "not_allowed"
    submit = next(b for b in nodes if b.get("name") == f"items_{child.id}")
    value = submit["behaviors"][0]["value"]
    selected = {p["name"]: [p["initial_option"]] for p in picks}
    selected[picks[-1]["name"]] = ["b"]
    selected[f"note_{child.id}_q15"] = ["调整最后一项"]
    selected[f"text_{child.id}"] = ["其他照旧"]
    clicked = InboundEvent(
        bot_id=lead.id,
        platform="feishu",
        platform_msg_id="action:large-form",
        kind="card_action",
        chat_type="group",
        chat_id=GROUP,
        sender_platform_user_id="ou_alice",
        payload={},
        reply_context={"chat_id": GROUP, "message_id": "om_card"},
    )
    db_session.add(clicked)
    await db_session.flush()
    ctx = SimpleNamespace(public_base_url=BASE)
    action = {**value, "selected": selected}
    assert await work_task_cards.handle(db_session, ctx, lead, clicked, action) == "answered"
    assert child.summary == "逐条答复，1 条没按推荐：其他照旧"
    assert "备注：调整最后一项" in await flow._child_result(db_session, child)
    assert await work_task_cards.handle(db_session, ctx, lead, clicked, action) == "stale"


@pytest.mark.parametrize("n", [13, 15])
async def test_progress_form_fits_bytes_or_links_to_the_whole_form(db_session, n):
    lead, _, _, root = await _setup(db_session)
    options = [k + "🌟" * 39 for k in "abcd"]
    args = {
        "question": "请逐项确认",
        "context": "例" * 2000,
        "items": [
            {
                "question": "🌟" * 80,
                "options": options,
                "recommended": options[0],
                "must": "his_call",
            }
            for _ in range(n)
        ],
    }
    await _tool(db_session, root, lead, "ask_human", args)
    (sent,) = await _progress_items(db_session, root)
    wire = interaction_card(sent.payload["card"])
    assert len(json.dumps(wire, ensure_ascii=False).encode()) <= 30_000
    assert count_elements(wire) <= 200
    nodes = _walk(wire["body"]["elements"])
    assert sum(e["tag"] == "select_static" for e in nodes) == n
    if n == 13:
        assert args["context"] in card_json(wire)
    else:
        # 群里那张卡是根任务的：链接直达这一题。
        assert f"[背景全文见任务页]({BASE}/work-tasks/{root.code}-Q1)" in card_json(wire)
        # 两份完整表单放不下时不能只留一部分题。
        await _tool(db_session, root, lead, "ask_human", {**args, "question": "还有这些"})
        (updated,) = await _progress_items(db_session, root)
        _assert_overflow(updated.payload["card"], root.code, "还有这些（共 15 项）")
        assert "<at id=ou_open_alice></at> 请你来定" in card_json(updated.payload["card"])


def _assert_overflow(card: dict, code: str, question: str) -> None:
    """放不下的卡：写明有什么事、为什么去任务页，按钮直达任务页，不留残缺的表单。"""
    nodes = _walk(card["body"]["elements"])
    assert not [n for n in nodes if n["tag"] in ("form", "select_static", "input")]
    assert question in card_json(card)
    assert "内容较多，飞书卡片放不下，请打开任务页作答" in card_json(card)
    (button,) = [n for n in nodes if n["tag"] == "button"]
    assert button["behaviors"] == [{"type": "open_url", "default_url": f"{BASE}/work-tasks/{code}"}]


async def test_too_many_plain_questions_link_to_the_task_page(db_session):
    lead, _, _, root = await _setup(db_session)
    for i in range(6):
        ask = {
            "question": f"第{i}件事",
            "options": ["是", "否"],
            "context": "例" * 2000,
            "must": "only_he",
        }
        await _tool(db_session, root, lead, "ask_human", ask)
    # 员工问人有次数上限，其余的问题直接复制到同一件事下面。
    child = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
    for i in range(12):
        db_session.add(
            WorkTask(
                title="补充问题",
                status=child.status,
                source=child.source,
                parent_id=root.id,
                root_id=root.id,
                brief=child.brief,
                ask={**child.ask, "id": f"{i:032x}", "question": f"补充{i}"},
            )
        )
    await db_session.flush()
    rendered = await progress.render(db_session, root, BASE)
    _assert_overflow(rendered.card, root.code, "补充11")
    assert card_json(rendered.card).count("请你来定") == 1


async def _with_ships(db_session, root: WorkTask, contexts: list[str]) -> list[str]:
    """照第一题的样子再加几张合并卡、发布卡，说明各是 `contexts`；返回它们的编号。"""
    child = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
    pr = {"pr_url": "https://github.com/o/r/pull/7", "preview_url": "https://preview.example.com"}
    release = {"repo_url": "https://github.com/o/r", "owner": "o", "repo": "r", "env": "prod"}
    codes = [f"{root.code}-Q{n}" for n in range(10, 10 + len(contexts))]
    for n, (code, context) in enumerate(zip(codes, contexts, strict=True)):
        ask = {**child.ask, "id": f"{n:032x}", "question": f"第{n}张，同意吗", "context": "略"}
        ask |= {"release": release} if n % 2 else {"merge": pr}
        db_session.add(
            WorkTask(
                code=code,
                title="问同不同意",
                status=child.status,
                source=child.source,
                parent_id=root.id,
                root_id=root.id,
                brief=f"[问题]\n{context}",
                ask=ask,
            )
        )
    await db_session.flush()
    return codes


async def test_merge_and_release_words_make_room_first(db_session):
    """放不下时先把合并卡、发布卡上的说明换成直达那一题的链接，别的问题的背景还写在卡上。"""
    lead, _, _, root = await _setup(db_session)
    ask = {"options": ["是", "否"], "context": "例" * 2000, "must": "only_he"}
    for i in range(2):
        await _tool(db_session, root, lead, "ask_human", {**ask, "question": f"第{i}件事"})
    codes = await _with_ships(db_session, root, ["合" * 1000, "发" * 1500])
    shown = card_json((await progress.render(db_session, root, BASE)).card)
    assert shown.count(ask["context"]) == 2
    # 两张里先换长的，放得下就停。
    assert f"[背景全文见任务页]({BASE}/work-tasks/{codes[1]})" in shown
    assert "合" * 1000 in shown and shown.count("背景全文见任务页") == 1


async def test_short_merge_words_make_room_too(db_session):
    """说明都不长、没有折叠面板的，放不下时也能收：不为它把整张卡换成去任务页操作。"""
    lead, _, _, root = await _setup(db_session)
    first = {"question": "先问这个", "options": ["是", "否"], "context": "略", "must": "only_he"}
    await _tool(db_session, root, lead, "ask_human", first)
    root.summary = "目" * 1800
    codes = await _with_ships(db_session, root, ["说" * 300] * 6)
    shown = card_json((await progress.render(db_session, root, BASE)).card)
    assert "内容较多，飞书卡片放不下" not in shown
    moved = [code for code in codes if f"[背景全文见任务页]({BASE}/work-tasks/{code})" in shown]
    assert moved and shown.count("说" * 300) == len(codes) - len(moved)


@pytest.mark.parametrize("rejected", [False, True])
async def test_private_form_fits_or_links_to_the_task_page(db_session, db_engine, rejected):
    lead, _, alice, root = await _setup(db_session)
    root.chat_id = None  # 不是群里的事：问题私聊发给他
    options = ["甲", "乙", "丙", "丁"]
    args = {
        "question": "请逐项确认",
        "context": "例" * 600,
        "items": [
            {"question": f"第{i}项", "options": options, "must": "unsure"} for i in range(15)
        ],
    }
    await _tool(db_session, root, lead, "ask_human", args)
    child = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
    item = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{child.id}:ask:%"))
    )
    assert item.target == {"user_id": "ou_alice"}
    wire = interaction_card(item.payload["card"])
    assert count_elements(wire) <= 200
    assert sum(n["tag"] == "select_static" for n in _walk(wire["body"]["elements"])) == 15

    # 排版精简后仍放不下：换成提醒。
    ask = {**child.ask, "items": child.ask["items"] * 2}
    _assert_overflow(cards.ask_card(child, ask, BASE), child.code, "请逐项确认（共 30 项）")

    calls = []

    async def call(method, path, **kwargs):
        calls.append(kwargs["json"])
        if rejected and len(calls) == 1:
            raise FeishuError(230099)
        return {"data": {"message_id": "om_private"}}

    async def fence():
        pass

    transport = FeishuTransport(
        make_session_factory(db_engine),
        SimpleNamespace(call=call),
        bot_id=lead.id,
        instance_id="test",
        generation=1,
        lease_fence=fence,
    )
    assert await transport.consume_one()
    await db_session.refresh(item)
    assert item.status == "sent" and item.payload["_feishu_message_id"] == "om_private"
    assert len(calls) == (2 if rejected else 1)
    if rejected:
        assert f"{BASE}/work-tasks/{child.code}" in calls[1]["content"]
        assert "请打开任务页查看和作答" in calls[1]["content"]


async def test_items_are_checked_when_asked(db_session):
    lead, _, _, root = await _setup(db_session)
    bad = [
        {"items": [{"question": "只有一条", "options": ["是"], "must": "unsure"}]},
        {
            "items": [
                {
                    "question": "一",
                    "options": ["是", "否"],
                    "recommended": "也许",
                    "must": "his_call",
                },
                {"question": "二", "options": ["是"], "must": "unsure"},
            ]
        },
        {
            "options": ["都按建议的做"],
            "items": [
                {"question": "一", "options": ["是"], "must": "unsure"},
                {"question": "二", "options": ["是"], "must": "unsure"},
            ],
        },
    ]
    for extra in bad:
        made = await _tool(
            db_session, root, lead, "ask_human", {"question": "定", "context": "背景", **extra}
        )
        assert made.get("error"), extra


async def test_what_was_decided_for_him_shows_on_the_card_and_can_be_changed(db_session):
    """替他定了的事（settled）在卡上逐条显示定成什么、依据什么，他能逐条改（T-4927）。"""
    lead, _, _, root = await _setup(db_session)
    await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {
            "question": "还剩几件事请定",
            "context": "两份报告的待定问题都在下面",
            "items": [
                {
                    "question": "[方案 Q1] 哪些步骤算完成",
                    "options": ["K1+K2+K3", "只算 K2"],
                    "recommended": "K1+K2+K3",
                    "must": "his_call",
                }
            ],
            "settled": [
                {
                    "question": "[方案 Q4] 列表怎么展示调整后的数",
                    "decision": "主列显示调整后的数",
                    "basis": "报告推荐 A",
                },
                {
                    "question": "[测试报告 #2] 计数方式",
                    "decision": "按日去重后相加",
                    "basis": "你说口径和总览一致",
                },
            ],
        },
    )
    child = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
    items = child.ask["items"]
    assert [i["key"] for i in items] == ["q1", "q2", "q3"]
    assert items[1]["settled"] and items[1]["recommended"] == "a"
    assert "已按「主列显示调整后的数」定，依据：报告推荐 A" in items[1]["question"]
    (card,) = await _progress_items(db_session, root)
    shown = json.dumps(card.payload["card"], ensure_ascii=False)
    assert "[方案 Q4]" in shown and "同意这样定（推荐）" in shown
    text, _, changed = service.items_answer(child.ask, {"q3": "b"}, {"q3": "按提交日"})
    assert changed == 1
    assert "2. [方案 Q4] 列表怎么展示调整后的数" in text and "同意这样定（推荐）" in text
    assert "不同意，备注里写怎么定（没按推荐" in text and "备注：按提交日" in text


async def test_saying_he_need_not_choose_is_refused(db_session):
    """context 里写「不用你选」等于替他定了又不让他改：拒绝，要求改用 settled。"""
    lead, _, _, root = await _setup(db_session)
    items = [
        {"question": "一", "options": ["是", "否"]},
        {"question": "二", "options": ["是", "否"]},
    ]
    made = await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {"question": "定", "context": "以下几处按和总览一致处理，不用你选", "items": items},
    )
    assert made["error"] and "settled" in made["message"]
    bad = [
        {"settled": [{"question": "一", "decision": "A", "basis": ""}]},
        {"settled": [{"question": "一", "decision": "A" * 41, "basis": "推荐"}]},
        {
            "items": [
                {"question": str(n), "options": ["是"], "must": "his_call"} for n in range(10)
            ],
            "settled": [{"question": str(n), "decision": "A", "basis": "推荐"} for n in range(6)],
        },
    ]
    for extra in bad:
        made = await _tool(
            db_session, root, lead, "ask_human", {"question": "定", "context": "背景", **extra}
        )
        assert made.get("error"), extra
    assert "合计最多 15 条" in made["message"]


async def test_a_deadline_without_a_time_zone_is_sent_back(db_session):
    lead, helper, _, root = await _setup(db_session)
    work = {**_subtask(helper, "核对退货单"), "due_at": "2026-12-30T18:00:00"}
    refused = await _tool(db_session, root, lead, "create_task", work)
    assert refused["error"] == "invalid_arguments" and "时区" in refused["message"]
    work["due_at"] += "+08:00"
    made = await _tool(db_session, root, lead, "create_task", work)
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == made["code"]))
    assert row.due_at == datetime(2026, 12, 30, 10, tzinfo=UTC)


@pytest.mark.parametrize("card", ["sent", "pending", "none"])
async def test_two_subtasks_moving_at_once_both_show_on_the_card(db_engine, db_session, card: str):
    """两件子任务几乎同时有进展：最后那张卡（或那次更新）上两件的进展都在。"""
    lead, helper, _, root = await _setup(db_session)
    for title in ("接口", "页面"):
        await _tool(db_session, root, lead, "create_task", _subtask(helper, title))
    (first,) = await _progress_items(db_session, root)
    if card == "sent":
        await _mark_sent(db_session, first, "om_1")
    elif card == "none":
        await db_session.delete(first)
    rows = list(
        await db_session.scalars(
            select(WorkTask).where(WorkTask.parent_id == root.id).order_by(WorkTask.id)
        )
    )
    for row in rows:
        row.status = "in_progress"
    ids, helper_id = [row.id for row in rows], helper.id
    await db_session.commit()
    factory = make_session_factory(db_engine)

    async def says(session, row_id: int, words: str) -> None:
        row = await session.get(WorkTask, row_id, with_for_update=True)
        bot = await session.get(Bot, helper_id)
        args = {"human_text": words, "detail": "写到哪了"}
        made = await agent_tools.invoke(
            session, row, bot, "update_task", args, chat_task_id=1, base_url=BASE
        )
        assert "error" not in made, made

    async def later() -> None:
        async with factory() as session:
            await says(session, ids[1], "页面画好了")
            await session.commit()

    async with asyncio.timeout(TIMEOUT), factory() as session:
        await says(session, ids[0], "接口写完一半")
        running = asyncio.create_task(later())
        try:
            await waiting_on_locks(db_engine, [running])
            await session.commit()
            await running
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)

    last = (await _progress_items(db_session, root))[-1]
    shown = "\n".join(_blocks(last))
    assert "接口写完一半" in shown and "页面画好了" in shown


async def test_refreshing_a_long_running_card_reads_only_the_latest_rows(db_session, db_engine):
    """大的事更新过几千次、每条都带着整张卡片：刷新时不能全读进内存。"""
    lead, helper, _, root = await _setup(db_session)
    first = await _tool(db_session, root, lead, "create_task", _subtask(helper, "对齐接口文档"))
    (card,) = await _progress_items(db_session, root)
    await _mark_sent(db_session, card, "om_card")
    db_session.add_all(
        OutboxItem(
            bot_id=lead.id,
            platform="feishu",
            kind="card_update",
            dedupe_key=f"work-task:{root.id}:progress:u:old{n}",
            target={"chat_id": "", "message_id": "om_card"},
            payload=card.payload,
            status="sent",
        )
        for n in range(50)
    )
    await db_session.commit()
    *older, last = [item.id for item in await _progress_items(db_session, root)][1:]

    read: list[int] = []

    def loaded(item: OutboxItem, *_: object) -> None:
        read.append(item.id)

    async with make_session_factory(db_engine)() as session:
        child = await session.scalar(select(WorkTask).where(WorkTask.code == first["code"]))
        event.listen(OutboxItem, "load", loaded)
        try:
            await _finish(session, child, "接口文档已合并")
        finally:
            event.remove(OutboxItem, "load", loaded)

    # 以前的更新一条都不读；新的更新照常接在最后一条后面。
    assert set(read).isdisjoint(older)
    update = (await _progress_items(db_session, root))[-1]
    assert update.dedupe_key == f"work-task:{root.id}:progress:u:{last}"
    assert "**已完成（1）**" in _blocks(update)[-1]
