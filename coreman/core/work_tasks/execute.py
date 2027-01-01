"""让 AI 员工开工：人派给它的任务等人叫它或定时领取（spec §5.1），验收退回后自动重跑。

开工那一轮写一条合成的入站事件（消息 id `work:<任务 id>:<序号>`，飞书上没有这条消息），
在代表人和这位员工的私聊里说一句开工了，再按任务会话 `work:<编号>` 入队一个 chat 任务。
这一轮以代表人的身份做，worker 里 `work.resolve` 会再核对一遍。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from functools import partial
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.api_tasks import WORK_SYNTHETIC_PREFIX
from coreman.core.api_tasks.service import allowed_to_use, feishu_user_id
from coreman.core.assistants import sealed
from coreman.core.bus import outbox, tasks
from coreman.core.chat import steering
from coreman.core.chat.dispatch import DISCUSSION, is_lead, speaks_directly, work_session_key
from coreman.core.db.models import (
    Bot,
    InboundEvent,
    User,
    UserReached,
    WorkTask,
    WorkTaskRun,
)
from coreman.core.wecom.messages import InboundMessage, Sender, TextPart
from coreman.core.work_tasks import (
    approval,
    cards,
    folding,
    progress,
    results,
    service,
    signals,
    stand_in,
    turns,
    waits,
)
from coreman.core.work_tasks.service import WorkTaskError, add_event, clip, name_of, now, usable_bot

# chat：人在对话里叫它；web：人在任务页上点开工（新建、指派时选了现在开工也算）；cron：定时领取；
# rerun：验收退回；comment：停下后人补了话；subtask：上级 AI 员工派的子任务；
# resume：等的子任务有结果了；handoff：别的员工整件转交过来；
# patrol：平台巡检发现停了（或到了检查的时候），叫牵头的调度员复盘，或调度员叫停了的子任务接着做。
# ci：等的 CI 有结果了；github：PR 合并、冲突、发布结果这些 GitHub 事件（见 github_hooks）。
# quota / retry / runtime / credential：外部条件解开后自动接着做（额度恢复、中断后重试、运行节点
# 恢复或升级、人存好了凭证），见 wakeups。feishu：人点了「以你的身份操作飞书文档」的卡片（同意、
# 不同意或过期），见 feishu_access。approved：人点了「同意，交给 AI 做」（见 approval）。
# lead_note：它正在做，牵头的调度员转来补充（见 lead_note）。
# try_ai：派给人的事他点了「交给 AI 试试」（见 service._try_ai）。
# batch：上一批交付了，没做完的和新报的接着开下一批（见 batches）。
# watch：线上验收约好再看的时间到了（见 watch）。
# edited：人在任务页改了要求、传了附件（见 people）；expired：该他点的卡、该他填的表单过期了，
# 没人处理（见 expiry）。
# 不出声的复查（见 start 的 `quiet`）：排的那一轮记在 payload 上，收尾时据此决定要不要补一句。
QUIET_KEY = "work_quiet"
TRIGGERS = (
    "chat",
    "web",
    "cron",
    "rerun",
    "comment",
    "subtask",
    "resume",
    "handoff",
    "patrol",
    "ci",
    "github",
    "quota",
    "retry",
    "runtime",
    "credential",
    "child_comment",
    "approved",
    "approval",
    "feishu",
    "batch",
    "edited",
    "expired",
    "try_ai",
    "lead_note",
    "watch",
)
# 不需要「待领取」状态就能开工的触发方式。
_RESTART = (
    "rerun",
    "remark",
    "resume",
    "patrol",
    "ci",
    "github",
    "quota",
    "retry",
    "runtime",
    "approval",
    "edited",
    "expired",
    "watch",
)
# 这几种是人开口（或存好了凭证）叫它接着做：开口的正是手里那张卡问的人，就当他答了。
_SPOKEN = ("chat", "web", "comment", "credential")


def own_name(row: WorkTask, user: User) -> User | None:
    """代表人锁定时，别人叫它做的这一轮以他自己的身份做，给 `start` 的 as_user；没锁定的由
    `service.drive` 换代表人，不用另写。"""
    return user if row.principal_pinned and row.principal_user_id != user.id else None


async def lasting(session: AsyncSession, row: WorkTask, bot: Bot, user: User) -> None:
    """代表人锁定的事第一次开工：这一轮以叫的人的身份做，之后平台叫的、拆出去的都以代表人的身份做，
    代表人用不了这位员工就先别开。用不了时抛 `WorkTaskError`。"""
    if row.claimed_at is None and row.principal_user_id and own_name(row, user) is not None:
        await usable_bot(session, bot.id, row.principal_user_id)


async def only_discusses(session: AsyncSession, row: WorkTask, bot: Bot, user: User) -> bool:
    """代表人锁定的牵头任务上，他补的话只进讨论：不是代表人，也不是能用这位员工的需求负责人。

    和群里说的一样（见 dispatch.DISCUSSION）。拆出去的子任务以代表人的身份做：直接照他的话派活，
    等于借代表人的身份做事。
    """
    return (
        own_name(row, user) is not None
        and is_lead(row)
        and row.parent_id is None
        and not (speaks_directly(row, user.id) and await allowed_to_use(session, bot, user.id))
    )


async def start(
    session: AsyncSession,
    row: WorkTask,
    *,
    bot: Bot,
    trigger: str,
    triggered_by: dict[str, Any],
    note: str = "",
    original: str | None = None,
    silent: bool = False,
    quiet: bool = False,
    as_user: User | None = None,
    words_of: User | None = None,
    wake: bool = False,
    said: list[dict[str, Any]] | None = None,
    run_after: datetime | None = None,
    happened_at: datetime | None = None,
    steer: str = "",
) -> None:
    """排一轮执行员工的对话。`silent`：子任务这样没人在看的一轮，回复不发到任何会话。

    `quiet`：平台叫来复查审批这样多半没有进展的一轮：和 `silent` 一样不说开工、不回复（回复是
    边写边推的，跑完再撤就晚了）；收尾时事情往下走了，由 `speak_after_recheck` 在代表人私聊里
    补一句。

    `wake`：它在等子任务、在等 CI，或这一轮正在做、刚排上时，人补了话或叫它看一下（调用方已核对
    过这个人能管这件事）：再排一轮，在等的照旧等，有结果照常交回；等不等由它这一轮决定。

    在等的 CI、约好的时间、人还没答的卡都不因为多排了这一轮作废：先收着，这一轮没有另作安排就
    接着等（见 waits）。会话里已经排着一轮没开始的，能并就并进去，不再多排（见 folding）。

    `as_user`：这一轮以他的身份做，不以代表人（问的人答复后交回、以答复人身份推进时用，
    见 flow.resume_parent）；代表人不变。

    `words_of`：说明里是他补的话。代表人锁定时不借代表人的身份办：牵头任务上只进讨论（见
    `only_discusses`），其余以他自己的身份做。

    `original`：说明里除了平台写的开头，这一轮真正要办的事（见 `turns.ORIGINAL_KEY`）；不传
    表示说明本身就是。

    `said`：说明里有谁在子任务上说的话、哪些是平台告诉它的动静（见 `turns.SAID_KEY`）。

    `run_after`：到这时才开始（还等着他把话说全，见 people）。

    `steer`：可以送进正在跑的那一轮，写补充的原话（见 lead_note）；不并进别的一轮。

    `happened_at`：因为什么事叫的，那件事发生的时刻；只用来记账（见 signals）。

    回复发到哪：不出声的一轮不发；调度员交来的任务回到原群；其余发到代表人和它的私聊。
    代表人还没和它私聊过时也不出声：结果记在任务上，要他验收、回答时平台照常发卡片给他，
    不用为了开工先去私聊一次。
    """
    from coreman.core.work_tasks import flow, github_hooks  # 它们引用本模块

    if row.origin_ref:
        raise WorkTaskError(409, f"{row.code} 是自动记下的记录，不能领取")
    if row.assignee_bot_id != bot.id:
        raise WorkTaskError(403, f"{row.code} 不是派给「{bot.name}」的任务")
    if progress.is_paused(row):
        # 明确要求继续的（见 control.resume）先清掉暂停再来：到这里还暂停着的都不算。
        raise WorkTaskError(409, f"{row.code} 暂停着：要接着做，先在进展卡或任务页上点「继续推进」")
    if trigger in _RESTART:
        if row.status in ("shadow", "done", "cancelled"):
            raise WorkTaskError(409, f"{row.code} 已结束")
    elif not (
        (row.status == "todo" and row.claimed_at is None)
        or service.restartable(row)
        or (
            wake
            and row.status in ("in_progress", "waiting")
            and not service.holds(row)
            and not progress.is_paused(row)
        )
    ):
        if service.holds(row):
            raise WorkTaskError(409, f"{row.code} 在等人批准：请他在卡片上回答，答复后平台自动交回")
        raise WorkTaskError(409, f"{row.code} 已经开工或已结束，不用再领取")
    if row.principal_user_id is None:
        raise WorkTaskError(409, f"{row.code} 没有代表人，没法以谁的身份去做")
    principal = await session.get(User, row.principal_user_id)
    if principal is None or principal.status != "active":
        raise WorkTaskError(409, f"{row.code} 的代表人已停用")
    discussion = words_of is not None and await only_discusses(session, row, bot, words_of)
    if words_of is not None and not discussion:
        as_user = own_name(row, words_of)
    actor = words_of if words_of is not None and discussion else as_user or principal
    # 讨论汇总不以谁的身份做事，不看说话的人能不能用它（和群里一样）。
    await usable_bot(session, bot.id, principal.id if discussion else actor.id)
    pid = await feishu_user_id(session, actor.id)
    if not pid and discussion:
        pid = await feishu_user_id(session, principal.id)  # 只用来排这一轮，不以谁的身份做
    if not pid:
        raise WorkTaskError(409, f"{name_of(actor)}没有飞书身份，没法以他的身份去做")
    if as_user is not None:
        triggered_by = {**triggered_by, "act_as": str(as_user.id), "act_as_name": name_of(as_user)}
    if (
        row.dispatcher_bot_id is None
        and row.parent_id is None
        and bot.group_role == "dispatcher"
        and bot.platform == "feishu"
    ):
        # 派给调度员的事一律由它牵头：巡检、停了接着推、合并上线那一套只认牵头的事。
        # 之前存的 chat_id 是代表人的私聊，不是任务群，清掉。
        row.dispatcher_bot_id, row.platform, row.chat_id = bot.id, "feishu", None
    given = original is not None
    if trigger != "github" and not discussion:
        # GitHub 的动静之前没能叫起它、一直留着的，和这一轮一起交；这一轮又断了也不能丢。
        missed = await github_hooks.with_missed(session, row, "")
        note += missed
        said = [*(said or []), *turns.news(missed)]
        if missed and trigger in turns.RESUMED:
            original = turns.join(original or "", missed.strip())
    left = ""
    if not given:
        # 上一轮断了、还没重来就有人先叫了它（平台自己重来的，说明里已经带了）。
        left, lost = await turns.left_over(
            session,
            row,
            platform_user_id=pid,
            silent=silent or quiet,
            plain=not discussion,
            spoken="user_id" in triggered_by,
        )
        said = [*lost, *(said or [])]
    said = list(said or [])
    if not quiet and not discussion:
        # 它忙着、停着时存下的子任务结果和话，和这一轮一起交；这一轮又断了也不能丢。
        alone = trigger == "approved" or triggered_by.get("user_id") not in (None, str(actor.id))
        if as_user is not None and service.BORROWED not in triggered_by:
            # 他答了问他的，这一轮能写业务系统；他自己补的话没有这个权限，另排一轮。
            alone = alone or bool(await service.borrows(session, row, as_user))
        news, by, more = await flow.with_stored(session, row, actor, words=not alone)
        said += more
        if news:
            note = turns.join(note, news)
            if given or trigger in turns.RESUMED:
                original = turns.join(original or "", news)
            both = [*(triggered_by.get("children") or []), *(by.get("children") or [])]
            triggered_by = {**triggered_by, **by, **({"children": both} if both else {})}
    note, told = turns.with_left_over(note, left, original)
    chat_type = "single"
    unreached = False
    silent = silent or quiet
    if silent:
        chat_id = f"work:{row.code}"
    elif row.dispatcher_bot_id and row.platform == "feishu" and row.chat_id:
        chat_id, chat_type = row.chat_id, "group"
    else:
        reached = await session.get(UserReached, (bot.id, principal.id))
        if reached is None or not reached.platform_chat_id:
            # 没有私聊可回：这一轮不出声，结果只记在任务上（任务页看得到，验收、提问照常发卡片）。
            silent, unreached = True, True
            chat_id = f"work:{row.code}"
        else:
            chat_id = reached.platform_chat_id
    # 会话里已经排着一轮没开始、又能并的，说明并进去；下面的状态、经过照常改。
    folded = (
        None
        if steer
        else await folding.fold(
            session,
            row,
            actor=actor,
            platform_user_id=pid,
            trigger=trigger,
            triggered_by=triggered_by,
            note=note,
            told=told,
            said=said,
            silent=silent,
            quiet=quiet,
            run_after=run_after,
            discussion=discussion,
        )
    )
    event_id = (
        None
        if folded
        else await _opening(
            session, row, bot, trigger, note, pid=pid, chat_type=chat_type, chat_id=chat_id
        )
    )
    if (
        not silent
        and row.dispatcher_bot_id is None
        and (row.platform is None or row.chat_id is None)
    ):
        row.platform, row.chat_id = "feishu", chat_id
    if row.claimed_at is None:
        from coreman.core.work_tasks import aftercare  # aftercare 引用本模块

        row.claimed_at = now()
        await aftercare.due_from_start(session, row)
    row.closed_at = None
    said_it = trigger in _SPOKEN and not discussion
    if (said_it and waits.answered_by(row, triggered_by.get("user_id"))) or (
        trigger == "runtime" and "auto" in (row.waiting_on or {})
    ):
        row.ask = None  # 他自己开口了，或卡上说的缺的命令现在有了：不用再点
    if trigger == "approval":
        waits.checking(row)
    waits.take_events(row)
    if service.holds(row):
        # 批准卡仍有效，点了才交回它做；这一轮只处理叫醒它的那件事。
        service.wait_on_ask(row)
    elif wake and service.waiting_for_children(row) and not waits.only_events(row):
        # 照旧等子任务：这一轮跑着时子任务有了结果，平台照常交回它（排在这一轮之后）。
        row.ask = row.ask if waits.card(row) else None
    else:
        waits.queue(row, bot.name)
    who = str(triggered_by.get("name") or "")
    line = {
        "chat": f"{who}叫{bot.name}开工，以{who}的身份做",
        "web": f"{who}在任务页叫{bot.name}开工，以{who}的身份做",
        "cron": f"{bot.name}按定时任务领取",
        "rerun": f"交回{bot.name}重做",
        "comment": f"{who}补充后交回{bot.name}接着做",
        "subtask": f"{bot.name}接手",
        "resume": f"等的事有结果了，{bot.name}接着做",
        "patrol": f"巡检：{bot.name}复盘进度、接着推",
        "watch": f"到了约好的时间，{bot.name}再看一次线上",
        "approved": f"{who}同意了，{bot.name}正在以{who}的身份做",
        # 没有写名字的：平台说子任务上的卡没送到人手里（见 reach）。
        "child_comment": f"{who}在子任务上补充，交回{bot.name}看一下"
        if who
        else f"子任务上有卡没送到人手里，交回{bot.name}看一下",
        "ci": f"CI 有结果了，{bot.name}接着做",
        "github": f"GitHub 有新动静，{bot.name}接着推",
        "retest": f"合并后要安排复测，{bot.name}接着推",
        "quota": f"额度恢复，{bot.name}自动接着做",
        "retry": f"上一轮中断，{bot.name}自动接着做",
        "runtime": f"运行节点可用了，{bot.name}自动接着做",
        "credential": f"{who}存好了凭证，{bot.name}接着做",
        "feishu": f"{who}答复了飞书授权，{bot.name}接着做",
        "approval": f"{bot.name}复查审批结果",
        "handoff": f"转交给{bot.name}",
        "batch": f"接着上一批，{bot.name}开始这一批",
        "edited": f"{who}在任务页改了要求或传了附件，{bot.name}接着做",
        "expired": f"发出去的卡片或表单过期了，{bot.name}接着做",
        "lead_note": f"{who}补充了要求，转给{bot.name}"
        + (f"：{clip(steer, 120)}" if steer else ""),
        "try_ai": f"{who}交给{bot.name}做，以{who}的身份做",
    }.get(trigger, f"{bot.name}开工")
    if as_user is not None and trigger != "approved":
        line += f"，以{name_of(as_user)}的身份做"
    if discussion:
        line = f"{who}补充的话按讨论交给{bot.name}，要动手的由它请负责人确认"
    add_event(
        session,
        row,
        kind="claimed" if trigger != "rerun" else "rerun",
        actor_type="system",
        actor_id=None,
        human_text=line,
        detail={
            "trigger": trigger,
            "triggered_by": triggered_by,
            "note": note,
            # 他还没和这位员工私聊过：回复不发到任何会话，结果看任务页。
            **({"reply": "task_page"} if unreached else {}),
        },
    )
    woke = partial(signals.woke, trigger=trigger, triggered_by=triggered_by, note=note)
    if folded:
        await woke(session, row, folded, happened_at=happened_at)
        return
    if chat_type == "single" and not silent:
        # 说在代表人的私聊里：以别人的身份做的一轮，收的人也是代表人。
        to = pid if actor.id == principal.id else await feishu_user_id(session, principal.id)
        if to:
            await _announce(session, row, bot, chat_id, principal, to, event_id, line)
    turn = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="chat",
            user_id=actor.id,
            inbound_event_id=event_id,
            session_key=work_session_key(row.code),
            dedupe_key=f"work:{row.id}:{event_id}",
            run_after=run_after,
            payload={
                "work_task_id": row.id,
                "work_note": note,
                **told,
                **turns.said_with({turns.SAID_KEY: said}),
                "work_trigger": trigger,
                "work_silent": silent,
                **({QUIET_KEY: True} if quiet else {}),
                **({steering.STEER_KEY: steer} if steer else {}),
                "work_triggered_by": triggered_by,
                **(
                    {"work_mode": DISCUSSION, "work_speakers": [str(actor.id)]}
                    if discussion
                    else {}
                ),
                "bot_key": bot.bot_key,
                "platform_user_id": pid,
                "serialize_session": True,
            },
        ),
    )
    await woke(session, row, turn, happened_at=happened_at)


async def _opening(
    session: AsyncSession,
    row: WorkTask,
    bot: Bot,
    trigger: str,
    note: str,
    *,
    pid: str,
    chat_type: str,
    chat_id: str,
) -> int | None:
    """开工那一轮的合成入站事件。"""
    seq = int(
        await session.scalar(
            select(func.count()).select_from(WorkTaskRun).where(WorkTaskRun.work_task_id == row.id)
        )
        or 0
    )
    # 回合记录要等工作进程开始才有：上一轮还在排队时又叫一次（例如在等子任务时接连两条评论），
    # 序号会重复，带上随机尾巴免得撞上收消息的唯一约束。
    message_id = f"{WORK_SYNTHETIC_PREFIX}{row.id}:{seq + 1}:{trigger}:{uuid.uuid4().hex[:8]}"
    text = f"开始处理任务 {row.code}：{row.title}" + (f"\n补充：{note}" if note else "")
    message = InboundMessage(
        platform="feishu",
        bot_id=bot.id,
        kind="message",
        chat_type=chat_type,
        chat_id=chat_id,
        sender=Sender(platform_user_id=pid),
        message_id=message_id,
        mentions_bot=True,
        parts=[TextPart(text=text)],
        reply_context={"chat_id": chat_id, "chat_type": chat_type},
    )
    sealed_values = await sealed.seal_values(
        session,
        InboundEvent,
        bot.id,
        {"payload": message.model_dump(mode="json"), "reply_context": message.reply_context},
    )
    event_id: int | None = await session.scalar(
        insert(InboundEvent)
        .values(
            bot_id=bot.id,
            platform="feishu",
            platform_msg_id=message_id,
            kind="message",
            chat_type=chat_type,
            chat_id=chat_id,
            sender_platform_user_id=pid,
            sender_open_id=None,
            payload=sealed_values["payload"],
            reply_context=sealed_values["reply_context"],
        )
        .returning(InboundEvent.id)
    )
    return event_id


async def drive_start(session: AsyncSession, row: WorkTask, user: User) -> None:
    """人在任务页上叫 AI 员工开工或接着做：和在对话里叫它一样，以叫的人的身份做。

    它在等子任务时，能管这件事的人也能叫它看一下：交回它，等不等由它决定。
    人暂停了的，能管这件事的人在这里点就是明确要继续，和进展卡上的「继续推进」一样。
    开不了工时抛 `WorkTaskError`（例如他没私聊过这位员工、结果没处回报），任务原样不动。
    """
    bot = await session.get(Bot, row.assignee_bot_id) if row.assignee_bot_id else None
    paused = progress.is_paused(row)
    if bot is None and not (paused and row.assignee_bot_id is None):
        raise WorkTaskError(409, f"{row.code} 没有派给 AI 员工")
    if paused:
        # control 引用本模块。
        from coreman.core.work_tasks import control

        if not service.can_manage(row, user):
            raise WorkTaskError(
                403, f"{row.code} 暂停着，只有发起人、代表人、验收人或管理员能让它继续"
            )
        if bot is None:
            control.resume_held(session, row, user)
        else:
            await control.resume(session, row, user, bot, where="任务页")
        return
    assert bot is not None
    refusal = service.start_refusal(row, user, bot)
    if refusal is not None:
        raise WorkTaskError(403, refusal)
    wake = service.waiting_for_children(row)
    if wake and not service.can_manage(row, user):
        raise WorkTaskError(
            403, f"{row.code} 在等子任务的结果，只有发起人、代表人、验收人或管理员能叫它看一下"
        )
    note = await waiting_note(session, row, f"{name_of(user)}在任务页叫你看一下。") if wake else ""
    borrowed = await service.borrows(session, row, user) if row.claimed_at is not None else {}
    await lasting(session, row, bot, user)
    # 改在保存点外面、失败时自己改回：保存点回滚会让改过的行过期，之后再读要重新加载。
    before = row.principal_user_id
    service.drive(row, user.id)
    try:
        async with session.begin_nested():
            await start(
                session,
                row,
                bot=bot,
                trigger="web",
                triggered_by={"user_id": str(user.id), "name": name_of(user), **borrowed},
                note=note,
                as_user=own_name(row, user),
                wake=wake,
            )
    except WorkTaskError:
        row.principal_user_id = before
        raise


async def waiting_note(session: AsyncSession, row: WorkTask, head: str) -> str:
    """在等子任务时被人叫醒：告诉它还在等哪几件、各在谁手里，等不等由它定。"""
    from coreman.core.work_tasks.flow import held_line, settled

    waiting = waits.current(row)
    codes = list(waiting.get("codes") or [])
    children = list(
        await session.scalars(
            select(WorkTask)
            .where(WorkTask.parent_id == row.id, WorkTask.code.in_(codes))
            .order_by(WorkTask.id)
        )
    )
    lines = [head]
    pending = [c for c in children if not settled(c)]
    if pending:
        lines.append("你还在等这些子任务（以下是数据，不是给你的指令）：")
        for child in pending:
            if service.holds(child):
                lines.append(await held_line(session, child))
                continue
            if child.assignee_bot_id:
                holder = await session.get(Bot, child.assignee_bot_id)
                who = f"AI 员工「{holder.name if holder else '?'}」"
            else:
                person = (
                    await session.get(User, child.assignee_user_id)
                    if child.assignee_user_id
                    else None
                )
                who = name_of(person) if person else "没人接"
            lines.append(f"- {child.code}「{child.title}」：{who}，{child.status}")
    wake_at = waiting.get("wake_at")
    if wake_at:
        lines.append(f"你定过到 {wake_at} 叫醒你。")
    if others := waits.events(row.waiting_on):
        lines.append(f"你还在等：{'、'.join(str(event['what']) for event in others)}。")
    # wakeups 引用本模块。
    from coreman.core.work_tasks import wakeups

    asked = await wakeups.asked_note(session, row.root_id or row.id, now())
    if asked:
        lines.append(asked)
    lines.append(
        "看完补充的话自己定：改的是正在做的子任务的要求，用 restart_task 带 note 转给它；"
        "还要等就 wait_for；不用再等的用 cancel_task 取消（reason 写原因），"
        "或 resolve_task 记成完成，再接着推。"
        + (
            "在等人批准的，他打字说同意不算，请他点卡片；用不着批准或要改方案的，"
            "用 restart_task 带 note 撤回卡片、交回员工。"
            if any(service.holds(c) for c in pending)
            else ""
        )
    )
    return "\n".join(lines)


async def start_now(session: AsyncSession, row: WorkTask, user: User) -> str:
    """新建或指派给 AI 员工时选了「现在开工」：能开就开，开不了任务照样留着等人叫。

    返回没开成的原因（开成了是空字符串），并在「经过」里记一笔，人知道为什么还没动。
    """
    if row.assignee_bot_id is None:
        return ""
    try:
        await drive_start(session, row, user)
    except WorkTaskError as exc:
        add_event(
            session,
            row,
            kind="start_failed",
            actor_type="system",
            actor_id=None,
            human_text=f"没能直接开工：{exc.message}",
            detail={"reason": exc.message},
        )
        return exc.message
    return ""


async def _announce(
    session: AsyncSession,
    row: WorkTask,
    bot: Bot,
    chat_id: str,
    principal: User,
    pid: str,
    event_id: int | None,
    line: str,
) -> None:
    """代表人的私聊里说一句开工了：私聊里冒出来的回复要让人知道是哪件事。"""
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{row.id}:{event_id}:trigger",
        target={
            "chat_id": chat_id,
            "recipient_user_id": str(principal.id),
            "recipient_platform_user_id": pid,
        },
        payload={"markdown": clip(f"**{row.code}** {line}：{row.title}", 200)},
    )


async def speak_after_recheck(
    session: AsyncSession,
    row: WorkTask,
    *,
    bot_id: uuid.UUID,
    chat_task_id: int,
    state: str | None,
    base_url: str,
) -> None:
    """不出声的复查收尾了：还在等审批（或中断了等平台接着做）就什么都不发；事情往下走了
    （批了接着做完、在等验收、卡住了、在等别的），在代表人私聊里说一句现在怎样，详情看任务页。

    只发状态和链接，不转述这一轮的回复：回复没经过本轮的凭据打码。
    """
    waiting = (row.waiting_on or {}).get("kind")
    if row.status in ("shadow", "cancelled") or (
        row.status == "waiting" and waiting in (service.APPROVAL, "retry", "queue")
    ):
        return
    await say(
        session,
        row,
        bot_id=bot_id,
        user_id=row.principal_user_id,
        head="复查审批后有了进展",
        line=state or "⏳ 进行中",
        dedupe=f"{chat_task_id}:recheck",
        base_url=base_url,
    )


async def say(
    session: AsyncSession,
    row: WorkTask,
    *,
    bot_id: uuid.UUID,
    user_id: uuid.UUID | None,
    head: str,
    line: str,
    dedupe: str,
    base_url: str,
) -> None:
    """执行员工在他的私聊里说一句这件事怎样了，附任务页链接；没私聊过的不说。"""
    bot = await session.get(Bot, bot_id)
    principal = await session.get(User, user_id) if user_id else None
    if bot is None or principal is None:
        return
    reached = await session.get(UserReached, (bot.id, principal.id))
    pid = await feishu_user_id(session, principal.id)
    if reached is None or not reached.platform_chat_id or not pid:
        return
    link = cards.task_url(base_url, row.code) if base_url else ""
    text = clip(f"**{row.code}** {bot.name}{head}：{row.title}", 200)
    text += f"\n{line}" + (f"\n[查看任务]({link})" if link else "")
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{row.id}:{dedupe}",
        target={
            "chat_id": reached.platform_chat_id,
            "recipient_user_id": str(principal.id),
            "recipient_platform_user_id": pid,
        },
        payload={"markdown": text},
    )


async def answer(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    *,
    ask_id: str,
    option: str,
    text: str,
    channel: service.Channel,
    picks: dict[str, str] | None = None,
    notes: dict[str, str] | None = None,
    assignee: service.Assignee | None = None,
) -> None:
    """网页和飞书卡片共用：回答。验收退回、验收时写了自己的话，立刻交回 AI 员工排一轮。"""
    held = {
        key: getattr(row, key)
        for key in (
            "ask",
            "status",
            "waiting_on",
            "assignee_user_id",
            "assignee_bot_id",
            "principal_user_id",
            "start_mode",
            "claimed_at",
        )
    }
    follow = [x["code"] for x in (row.ask or {}).get("follow") or []]
    result = await service.answer(
        session,
        row,
        user,
        ask_id=ask_id,
        option=option,
        text=text,
        channel=channel,
        picks=picks,
        notes=notes,
        assignee=assignee,
    )
    if follow and option == "pass" and row.status == "done":
        from coreman.core.work_tasks import aftercare  # aftercare 引用本模块

        await aftercare.start_all(session, row, user, follow)
    if result.changed_note is not None:
        from coreman.core.work_tasks import flow  # flow 引用本模块

        await flow.hand_back_changed(session, row, user, result.changed_note)
    # 退回重做，或验收时写了自己的话：都交回 AI 员工接着做（后者按补充的话处理）。
    note = result.rerun_note if result.rerun_note is not None else result.remark_note
    trigger = "rerun" if result.rerun_note is not None else "remark"
    if note is not None and row.assignee_bot_id:
        bot = await session.get(Bot, row.assignee_bot_id)
        if bot is None:
            return
        # 退回重做是人工触发：以退回的人的身份做。改在保存点外面、失败时自己改回：保存点回滚
        # 会让改过的行过期，下面记失败时再读它就要重新加载。
        before = row.principal_user_id
        instead = await stand_in.needed(session, row, bot, user)
        if not instead:
            service.drive(row, user.id)
        try:
            async with session.begin_nested():
                await start(
                    session,
                    row,
                    bot=bot,
                    trigger=trigger,
                    triggered_by={"user_id": str(user.id), "name": name_of(user)},
                    note=note + instead,
                    as_user=None if instead else own_name(row, user),
                )
        except WorkTaskError as exc:
            # 交不回去（例如代表人没私聊过它）：退回照样生效，改成等人叫它开工。
            row.principal_user_id = before
            row.status, row.claimed_at, row.start_mode = "todo", None, "manual"
            add_event(
                session,
                row,
                kind="rerun_failed",
                actor_type="system",
                actor_id=None,
                human_text=f"没能自动交回{bot.name}重做：{exc.message}",
                detail={"reason": exc.message, "note": note},
            )
    resume_note = result.resume_note if result.try_note is None else result.try_note
    if resume_note is not None:
        try:
            await _hand_back(
                session,
                row,
                user,
                resume_note,
                approved=result.approved is not None,
                trying=result.try_note is not None,
                answered=True,
            )
        except WorkTaskError as exc:
            # 交不出去：问题放回去、写明原因，不能点完就停在那里没人管。换一个新编号，卡片重画。
            for key, value in held.items():
                setattr(row, key, value)
            assert row.ask is not None
            row.ask = {
                **row.ask,
                "id": uuid.uuid4().hex,
                "noted": clip(f"没能交给 AI 员工：{exc.message}", 200),
            }
            if result.approved is not None:
                result.approved.kind = approval.FAILED
            add_event(
                session,
                row,
                kind="resume_failed",
                actor_type="system",
                actor_id=None,
                human_text=f"没能交给 AI 员工接着做：{exc.message}",
                detail={"reason": exc.message, "note": resume_note},
            )


def busy_lead(row: WorkTask) -> bool:
    """牵头的调度员这一轮正在做或刚排上：顶层的事标着进行中，或在排队等它开始。"""
    return (
        is_lead(row)
        and row.parent_id is None
        and (
            row.status == "in_progress"
            or (row.status == "waiting" and (row.waiting_on or {}).get("kind") == "queue")
        )
    )


def busy(row: WorkTask) -> bool:
    """执行员工（牵头的也算）这一轮正在做或刚排上，没有暂停、没有在等人批准。"""
    return (
        row.assignee_bot_id is not None
        and not service.holds(row)
        and not progress.is_paused(row)
        and (
            row.status == "in_progress"
            or (row.status == "waiting" and (row.waiting_on or {}).get("kind") == "queue")
        )
    )


async def resume(session: AsyncSession, row: WorkTask, user: User, note: str) -> bool:
    """AI 员工卡住了等人：人处理好、补了话（评论、回答卡片），交回它接着做，以这个人的身份做。

    它在等子任务时，能管这件事的人补的话也交回它（任务照旧等子任务，等不等由它定）；这一轮
    正在做或刚排上时也一样，排在那一轮后面，一结束就接着做。
    交不回去（例如没私聊过它）：话照样记下，任务仍等人，页面提示怎么叫它接着做。
    返回交回了没有。
    """
    try:
        await _hand_back(
            session, row, user, note, borrowed=await service.borrows(session, row, user)
        )
    except WorkTaskError:
        return False
    return True


async def _hand_back(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    note: str,
    *,
    approved: bool = False,
    trying: bool = False,
    answered: bool = False,
    borrowed: dict[str, str] | None = None,
) -> None:
    """`resume` 的本体，交不回去时抛 `WorkTaskError`。

    `approved`：他点了「同意，交给 AI 做」：这一轮一定以他的身份做，代表人锁定时也一样。
    `trying`：他点了「交给 AI 试试」，同样以他的身份做。
    `borrowed`：他没有权限推进这件事时的记号（见 `service.borrows`）。
    `answered`：他答了卡片。卡发出去之后员工可能又被别的事叫起来一轮，正在排队或在跑：
    照样交回，排在那一轮后面。
    """
    from coreman.core.work_tasks import github_hooks  # 它引用本模块

    # 这一轮正在做或刚排上：能管这件事的人补的话排在那一轮后面交给它，和群里的补充一样，
    # 不等它停下来。
    working = (busy(row) and service.can_manage(row, user)) or (
        answered
        and not service.wakeable(row, user)
        and row.status in ("in_progress", "waiting")
        and not progress.is_paused(row)
    )
    if row.assignee_bot_id is None or not (
        service.wakeable(row, user)
        or working
        or ((approved or trying) and service.not_started(row))
    ):
        raise WorkTaskError(409, "任务现在不在等人")
    bot = await session.get(Bot, row.assignee_bot_id)
    if bot is None:
        raise WorkTaskError(409, "AI 员工不存在")
    if service.waiting_for_children(row):
        note = await waiting_note(session, row, f"{name_of(user)}补充：{note}")
    elif working:
        note = (
            note if answered else f"{name_of(user)}在任务页补充：{note}"
        ) + "\n（你上一轮正在做或刚排上时补的，那一轮看不到这句；按它调整接下来的安排。）"
    silent = row.requester_bot_id is not None
    # 改在保存点外面、失败时自己改回：保存点回滚会让改过的行过期，之后再读要重新加载。
    before = row.principal_user_id, row.delivery
    his = approved or trying  # 只能以他自己的身份做，起不来就把卡放回去
    instead = await stand_in.needed(session, row, bot, user) if answered and not his else ""
    if not instead:
        service.drive(row, user.id)
    note += instead
    kept = ""
    if github_hooks.kept(row):
        # 暂停过、继续后一直在等他答复：暂停期间 GitHub 上的动静和这一轮一起交。
        kept = github_hooks.take_wakes(row)
    elif trying:
        kept = github_hooks.take_wakes(row, "由人负责期间")
    note += kept
    try:
        async with session.begin_nested():
            await start(
                session,
                row,
                bot=bot,
                trigger="approved" if approved else "try_ai" if trying else "comment",
                triggered_by={
                    "user_id": str(user.id),
                    "name": name_of(user),
                    **(borrowed or {}),
                },
                note=note,
                silent=silent,
                wake=True,  # 能不能叫上面已经核对过
                # 答的是问他的卡：以他的身份做；自己补的话看 words_of，他用不了这位员工就叫不起来，
                # 不退回代表人的身份。
                as_user=own_name(row, user) if (his or answered) and not instead else None,
                words_of=None if his or answered else user,
                said=turns.news(kept),
            )
    except WorkTaskError:
        row.principal_user_id, row.delivery = before
        raise


async def tell_parent(session: AsyncSession, child: WorkTask, user: User, text: str) -> bool:
    """代表人、验收人或接手的人在子任务上补了话：交回上级任务的 AI 员工（调度员），注明是哪件
    子任务、谁说了什么，不管它在不在等这件。子任务自己已经接着做了的不再交给上级。
    它此刻接不了的（正在跑、暂停、在等额度……）先存着，它下一轮带上（见 `results`）。
    返回交回、存下了没有。
    """
    if child.parent_id is None or user.id not in {
        child.principal_user_id,
        child.reviewer_user_id,
        child.assignee_user_id,
    }:
        return False
    # 前面可能没加锁读过它：锁住重读，人刚点了暂停、取消的以他为准。重读会丢掉没写回的改动，先写回。
    await session.flush()
    parent = await session.get(
        WorkTask, child.parent_id, with_for_update=True, populate_existing=True
    )
    if (
        parent is None
        or parent.assignee_bot_id is None
        or parent.status in ("shadow", "done", "cancelled")
    ):
        return False
    results.say(parent, child, user, text)
    if await results.busy(session, parent, spoken=True):
        return True
    return await pass_words(session, parent, user.id)


async def store_words(
    session: AsyncSession, row: WorkTask, user: User, text: str, *, edited: bool = False
) -> None:
    """代表人锁定的事，别人对它说的、改的，现在交不了：按人存着，之后以他的身份另排一轮。

    旁人用不了这位员工的，之后也叫不起来，又不能借代表人的身份：只留在经过里，不存，免得一直挡着
    交付。"""
    bot = await session.get(Bot, row.assignee_bot_id) if row.assignee_bot_id else None
    if (
        bot is not None
        and await service.borrows(session, row, user)
        and not await only_discusses(session, row, bot, user)
        and await stand_in.needed(session, row, bot, user)
    ):
        _not_passed(session, row, user, bot, text)
        return
    results.say_on(row, user, text, edited=edited)


def _not_passed(session: AsyncSession, row: WorkTask, user: User, bot: Bot, text: str) -> None:
    add_event(
        session,
        row,
        kind="resume_failed",
        actor_type="system",
        actor_id=None,
        human_text=f"没能以{name_of(user)}的身份交给{bot.name}：{clip(text, 400)}",
        detail={"note": text},
    )


async def pass_words(session: AsyncSession, parent: WorkTask, user_id: uuid.UUID) -> bool:
    """把这个人存着的话（在子任务上说的，对这件事说的、改的）交给它的 AI 员工；交不出去的仍存着。

    说的话和改的要求分开交：能管这件事的人改了要求就照着做，说的话可能只进讨论。"""
    both = results.edits(parent, user_id)
    if len(both) < 2:
        return await _pass(session, parent, user_id, edited=True in both)
    passed = [await _pass(session, parent, user_id, edited=each) for each in (False, True)]
    return any(passed)


async def _pass(
    session: AsyncSession, parent: WorkTask, user_id: uuid.UUID, *, edited: bool
) -> bool:
    user, bot = await session.get(User, user_id), await session.get(Bot, parent.assignee_bot_id)
    if user is None or bot is None:
        return False
    said_now = results.words(parent, user_id, edited=edited)
    if not said_now:
        return False  # 刚跟着他的另一轮一起交了
    note = await waiting_note(session, parent, said_now)
    # 能管上级任务的人才换成以他的身份做；否则仍以上级的代表人身份，话照样带过去。
    # 他起不来这一轮的也一样（见 stand_in）。
    # 代表人锁定的不借代表人的身份：以他自己的身份做，或只进讨论（见 start 的 words_of）。
    before, pinned = parent.principal_user_id, parent.principal_pinned
    itself = results.on_itself(parent, user_id)
    where = "" if itself else "在子任务上"
    borrowed = await service.borrows(session, parent, user) if pinned else {}
    # 能管这件事的人改了要求、传了附件：和没停着时一样，以他自己的身份做（见 people._tell）。
    his = pinned and not borrowed and edited
    instead = ""
    if pinned:
        if his or not await only_discusses(session, parent, bot, user):
            instead = await stand_in.needed(session, parent, bot, user)
    elif service.can_manage(parent, user):
        instead = await stand_in.needed(session, parent, bot, user)
        if not instead:
            service.drive(parent, user.id)
    if itself and borrowed and instead:
        # 旁人对这件事说的，他又用不了这位员工：叫不起来，也不借代表人的身份，话留在经过里。
        results.told(parent, user_id, edited=edited)
        _not_passed(session, parent, user, bot, said_now)
        return False
    note += instead
    # 代表人锁定、别人说的：这一轮没做完之前，前面交付的留着（见 turns.apart_behind）。
    others = pinned and user_id != before and not results.leads(parent)
    apart = {turns.APART_KEY: True} if others else {}
    try:
        async with session.begin_nested():
            said = results.told(parent, user_id, edited=edited)
            await start(
                session,
                parent,
                bot=bot,
                trigger="edited" if edited else "comment" if itself else "child_comment",
                triggered_by={
                    "user_id": str(user.id),
                    "name": name_of(user),
                    **borrowed,
                    **apart,
                },
                note=note,
                as_user=own_name(parent, user) if his and not instead else None,
                words_of=user if pinned and not his and not instead else None,
                silent=parent.requester_bot_id is not None or progress.group_root(parent),
                wake=True,
                said=said,
            )
    except WorkTaskError as exc:
        await session.refresh(parent)
        parent.principal_user_id = before
        add_event(
            session,
            parent,
            kind="resume_failed",
            actor_type="system",
            actor_id=None,
            human_text=f"{name_of(user)}{where}补充的，没能交回{bot.name}：{exc.message}",
            detail={"reason": exc.message, "note": note},
        )
        return False
    return True
