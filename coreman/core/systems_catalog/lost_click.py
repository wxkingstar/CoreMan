"""点了确认卡之后，执行这次点击的任务丢了（进程被杀）：由看护收口，什么都不重新执行。

点确认时先在状态里记下哪个任务在执行（`confirm.RUN_TASK`），每一项发出前后各记一次做到哪
（`confirm.RUN`）。任务丢了就照这份记录改卡片、告诉 AI：发出去了没有结论的写明「可能已经生效，
先核对」，一项都没发出的写明「没有执行」。收口之后，被误判失联、其实还活着的那个进程也不会再
往下发（`confirm.mark` 返回 False）。
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.approvals import batch as assistant_writes
from coreman.core.bus import outbox, tasks
from coreman.core.cloud_proxy import confirm as cloud_writes
from coreman.core.crypto import Cipher
from coreman.core.db.models import InboundEvent, InteractionState, Task
from coreman.core.feishu_docs import confirm as group_writes
from coreman.core.feishu_docs import resume as docs_resume
from coreman.core.feishu_personal import browser_files
from coreman.core.systems_catalog import batch as systems_batch
from coreman.core.systems_catalog import confirm, member_writes
from coreman.core.systems_catalog.context import carried

# 逐项记进度的几种卡：续接那一轮放结果的载荷键、不带过去的键、去重键前缀。
_RESUME = {
    cloud_writes.CARD_EVENT: (cloud_writes.RESULT_KEY, cloud_writes.RESULT_KEY, "cloud-write"),
    group_writes.CARD_EVENT: (
        group_writes.RESULT_KEY,
        docs_resume.PAYLOAD_KEY,
        "feishu-group-write",
    ),
    assistant_writes.CARD_EVENT: (
        assistant_writes.RESULT_KEY,
        assistant_writes.RESULT_KEY,
        "assistant-write",
    ),
}
_KINDS = (
    *_RESUME,
    systems_batch.CARD_EVENT,
    member_writes.CARD_EVENT,
    browser_files.CARD_EVENT,
)
NOT_RUN = "执行前平台进程重启，没有执行，也不会自动执行。需要的话重新提出。"
INTERRUPTED = (
    "执行中途被打断（平台进程重启）。上面是打断时每一项的状态；没有执行的不会再自动执行，"
    "结果未知的可能已经生效，请先核对，不要直接重做。"
)


def _state_id(event: str, level: str) -> uuid.UUID | None:
    head, _, tail = level.partition(":")
    try:
        return uuid.UUID(head if event == browser_files.CARD_EVENT else tail)
    except ValueError:
        return None


async def settle(
    session: AsyncSession, cipher: Cipher, task: Task, payload: dict[str, Any]
) -> str | None:
    """收口一次丢了的点击。返回该对用户说的话（`messages` 的键）；None 表示这次点击没有开始
    执行任何东西（没点成、不是这些卡），照普通的失联处理。不提交。"""
    action = payload.get("card_action")
    if not isinstance(action, dict):
        return None
    event = str(action.get("event_key") or "")
    if event == confirm.CARD_EVENT:
        return await confirm.lost_click(session, cipher, action, task.id)
    state_id = _state_id(event, str(action.get("level") or "")) if event in _KINDS else None
    if state_id is None:
        return None
    state = await session.get(
        InteractionState, state_id, with_for_update=True, populate_existing=True
    )
    if (
        state is None
        or state.kind != event
        # 调度员代发的卡，点击归调度员。
        or confirm.card_bot(state) != task.bot_id
        or state.state.get(confirm.RUN_TASK) != task.id
    ):
        return None
    inbound = await session.get(InboundEvent, task.inbound_event_id)
    if inbound is None:
        return None
    if event == browser_files.CARD_EVENT:
        text = "授权结果未确认，请到 MCP「我的权限」核对。"
        await _update(session, state, inbound, confirm.result_card("个人空间", "blue", text))
        return confirm.LOST_UNKNOWN
    if state.status != "submitted":
        return None
    if event == member_writes.CARD_EVENT:
        return await _member(session, cipher, state, inbound)
    origin = await session.get(Task, int(state.state["origin_task_id"]))
    if event == systems_batch.CARD_EVENT:
        if "chunk" in state.state:
            return None
        # 还没开跑：作废，之后活过来的进程也不会再开跑。
        state.status = "cancelled"
        await _update(session, state, inbound, confirm.result_card("没有执行", "grey", NOT_RUN))
        if origin is not None:
            note = (
                "用户已确认，但执行前平台进程重启，这批写操作都没有执行。不要自行重试，先告诉用户。"
            )
            await systems_batch.resume(session, origin, state, note)
        return confirm.LOST_NOT_RUN
    return await _items(session, state, origin, inbound)


async def _items(
    session: AsyncSession, state: InteractionState, origin: Task | None, inbound: InboundEvent
) -> str | None:
    run = state.state.get(confirm.RUN)
    if not isinstance(run, dict) or run.get("finished"):
        return None
    progress = confirm.settled([str(status) for status in run["progress"]])
    labels = [str(label) for label in run["labels"]]
    said = confirm.lost_message(progress)
    title, template, tail = {
        confirm.LOST_DONE: ("已完成", "green", ""),
        confirm.LOST_NOT_RUN: ("没有执行", "grey", NOT_RUN),
        confirm.LOST_UNKNOWN: ("没有全部完成", "orange", INTERRUPTED),
    }[said]
    lines = [
        f"{confirm.MARKS[status][0]} {label}：{confirm.MARKS[status][1]}"
        for label, status in zip(labels, progress, strict=True)
    ]
    text = "\n".join([*lines, "", tail] if tail else lines)
    await _update(session, state, inbound, confirm.result_card(title, template, text))
    if origin is not None:
        notes = [
            f"{label}：{confirm.MARKS[status][2]}"
            for label, status in zip(labels, progress, strict=True)
        ]
        await _resume(
            session,
            origin,
            state,
            "用户已确认，平台按确认内容执行的结果：\n"
            + "\n".join(notes)
            + "\n"
            + confirm.lost_advice(progress),
        )
    state.state = {**state.state, confirm.RUN: {**run, "progress": progress, "finished": True}}
    return said


async def _member(
    session: AsyncSession, cipher: Cipher, state: InteractionState, inbound: InboundEvent
) -> str | None:
    if "result" in state.state:
        return None
    sent = "sending_at" in state.state
    outcome = member_writes.CUT_SHORT if sent else member_writes.NOT_STARTED
    [item] = member_writes.unseal(cipher, state)
    mark = confirm.MARKS["unknown" if sent else "pending"]
    text = f"{mark[0]} {confirm.headline(1, item, numbered=False)}：{mark[1]}"
    text += "" if sent else f"\n{NOT_RUN}"
    card = confirm.result_card(
        "结果未知" if sent else "没有执行", "orange" if sent else "grey", text
    )
    state.state = {**state.state, "result": dict(outcome)}
    await _update(session, state, inbound, card)
    return confirm.LOST_UNKNOWN if sent else confirm.LOST_NOT_RUN


async def _update(
    session: AsyncSession, state: InteractionState, inbound: InboundEvent, card: dict[str, Any]
) -> None:
    # 不与处理器用同一个去重键：被误判失联的进程事后有了确切结果，还能把卡片改过来。
    await outbox.add(
        session,
        bot_id=confirm.card_bot(state),
        platform="feishu",
        kind="card_update",
        dedupe_key=f"{inbound.id}:card_update:interrupted",
        target={"chat_id": inbound.chat_id, "message_id": inbound.reply_context.get("message_id")},
        payload={"card": card},
    )


async def _resume(session: AsyncSession, origin: Task, state: InteractionState, note: str) -> None:
    result_key, dropped, prefix = _RESUME[state.kind]
    await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=origin.bot_id,
            kind="chat",
            user_id=origin.user_id,
            session_key=origin.session_key,
            inbound_event_id=origin.inbound_event_id,
            dedupe_key=f"{prefix}:{state.id}:resume",
            payload={
                **carried(origin.payload, dropped),
                result_key: note,
                "serialize_session": True,
                "stale_confirmed": True,
            },
        ),
    )
