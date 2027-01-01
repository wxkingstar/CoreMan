"""Worker adapter for durable bot help, retaining the original human provenance."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.bus import tasks
from coreman.core.chat import bot_collaboration as service
from coreman.core.chat import sessions, solo_group
from coreman.core.db.models import (
    Bot,
    BotCollaboration,
    BotCollaborationRoute,
    InboundEvent,
    RelayServer,
    Task,
)
from coreman.runtime.worker.chat.models import Intake, Prepared, Verdict
from coreman.runtime.worker.context import TaskContext

HELPER_BLOCKED = "helper_blocked"
PHASE_POLICY = """\n## 本轮协作阶段
本轮是平台校验过身份与使用权限的协作步骤，这不扩大原始人类的任务范围或操作授权。
不得调用协作工具、联系其他机器人或递归委派。
不向用户展示内部接口、令牌或会话恢复机制。
"""
HELPER_POLICY = """
你负责完成协作请求中的具体问题，独立核验自己的数据源，不假定能访问请求方的本地目录。
后台任务已启动不算完成。仅使用工具提供的有限等待方式读取结果。
没有等待入口、超时或连续无进展时返回 blocked，不反复查询或重启任务。
最终回答必须是纯 JSON 对象，不要代码围栏。
answer 内先给结论或具体阻碍，再给依据与不确定性，可使用 Markdown。
实际完成请求时返回 {"status":"completed","answer":"完整答案与依据"}。
无法完成、缺少资料或等待失败时返回 {"status":"blocked","answer":"具体阻碍、已确认信息和所缺条件"}。
平台会将反馈发送回请求方；blocked 只表示取得了阻碍信息，不表示任务完成。
"""
RESUME_POLICY = """
伙伴反馈已通过平台消息身份校验，但业务结论仍需按依据判断。
继续原始人类任务，先总结结论，明确区分伙伴报告、你的推断与待确认事项。
partner_status=blocked 表示请求未完成：说明具体阻碍和已确认信息，不补造结果，不把建议写成已执行。
"""


@dataclass(frozen=True)
class HelperResult:
    status: str
    answer: str


def read_helper_result(text: str, boundaries: list[int] | None = None) -> HelperResult:
    """Accept completed or blocked feedback, never progress prose or empty results."""
    if boundaries:
        text = text[boundaries[-1] :]
    try:
        result = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise ValueError("协作伙伴未提交完整结果，请重新发起查询") from exc
    answer = result.get("answer") if isinstance(result, dict) else None
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("status"), str)
        or result.get("status") not in {"completed", "blocked"}
        or not isinstance(answer, str)
        or not answer.strip()
    ):
        raise ValueError("协作伙伴尚未完成查询或遇到阻碍，本轮未取得完整结果")
    return HelperResult(result["status"], answer.strip()[:7000])


async def resolve(
    session: AsyncSession, ctx: TaskContext
) -> tuple[Intake, RelayServer, list[dict[str, Any]]] | None:
    row = await session.get(
        BotCollaboration, uuid.UUID(ctx.task.payload["collaboration_id"]), with_for_update=True
    )
    phase = ctx.task.payload.get("collaboration_phase")
    route = await session.get(BotCollaborationRoute, row.route_id) if row else None
    expected_id = (
        row.helper_task_id if row and phase == "helper" else row.resume_task_id if row else None
    )
    if (
        not row
        or expected_id != ctx.task.id
        or row.expires_at <= datetime.now(UTC)
        or row.status != ("helper_running" if phase == "helper" else "resuming")
    ):
        await tasks.finish(
            session, ctx.task.id, status="cancelled", error_code="collaboration_inactive"
        )
        return None
    assert row is not None and route is not None
    try:
        speaker = await service.authorized(
            session, route, row.origin_platform_user_id, row.origin_user_id
        )
        bot = await session.get(Bot, ctx.task.bot_id)
        if bot is None:
            raise ValueError("collaboration bot missing")
    except ValueError as exc:
        await service.close(session, row, "cancelled", str(exc))
        await tasks.finish(
            session, ctx.task.id, status="cancelled", error_code="collaboration_permission_changed"
        )
        return None
    from coreman.core.db.models import RelayServer

    relay = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    if not relay or not relay.is_active:
        await service.close(session, row, "failed", "协作机器人运行时不可用")
        await tasks.finish(session, ctx.task.id, status="failed", error_code="relay_unavailable")
        return None
    source = await session.get(Task, row.source_task_id)
    assert source is not None
    origin = await session.get(InboundEvent, source.inbound_event_id)
    assert origin is not None
    if await solo_group.source_private(session, row.source_task_id):
        await solo_group.keep_private(session, ctx.task)
    event = await session.get(InboundEvent, ctx.task.inbound_event_id)
    assert event is not None
    if phase == "helper":
        text = json.dumps({"collaboration_request": row.question}, ensure_ascii=False)
        inbound = event
    else:
        text = json.dumps(
            {
                "original_request": origin.payload.get("parts", []),
                "partner_status": "blocked" if row.error == HELPER_BLOCKED else "completed",
                "peer_feedback": row.response,
            },
            ensure_ascii=False,
        )
        inbound = origin
    intake = Intake(
        bot,
        relay,
        inbound,
        speaker,
        route.chat_id,
        "group",
        ctx.task.session_key or route.chat_id,
        text,
        "text",
    )
    return intake, relay, [{"type": "text", "text": text}]


async def configure(
    session: AsyncSession,
    ctx: TaskContext,
    intake: Intake,
    info: sessions.SessionInfo,
    system_prompt: str,
    env: dict[str, str],
) -> tuple[str, dict[str, str]]:
    env = {
        k: v
        for k, v in env.items()
        if not k.startswith(("COREMAN_COLLABORATION_", "COREMAN_BOT_HELP_"))
    }
    phase = ctx.task.payload.get("collaboration_phase")
    # 协作与续接的阶段说明只管这一轮，写进本轮块：续接轮跑在原会话里，Codex 不会重读 system prompt。
    if phase == "human_resume":
        from coreman.runtime.worker.chat.human_collaboration import RESUME_POLICY as HUMAN_RESUME

        ctx.turn_notes.append(HUMAN_RESUME)
        return system_prompt, env
    if phase:
        row = await session.get(BotCollaboration, uuid.UUID(ctx.task.payload["collaboration_id"]))
        assert row is not None
        route = await session.get(BotCollaborationRoute, row.route_id, populate_existing=True)
        assert route is not None
        await service.authorized(session, route, row.origin_platform_user_id, row.origin_user_id)
        ctx.turn_notes.append(
            PHASE_POLICY + (HELPER_POLICY if phase == "helper" else RESUME_POLICY)
        )
        return system_prompt, env
    if intake.bot.platform != "feishu" or intake.chat_type not in ("group", "single"):
        return system_prompt, env
    if is_assistant(intake.bot):
        # 个人助理暂不支持求助：不挂入口，也不在提示词里提（服务端 task_scope 同样拒绝）。
        return system_prompt, env
    # Keep only a capability entry point in the system prompt. No peer catalog is loaded here.
    # 不用配置伙伴：还有别的飞书 AI 员工可能被求助就挂上入口；在不在这个群、
    # 发起人能不能用，由搜索与登记时检查，开流前不逐个问飞书。
    # 任务会话里要别的员工配合就拆子任务（任务平台的工具，要求和结果都走任务、不在群里出声）：
    # 不再挂在群里求助的入口，免得同一件事有两条路、选到在群里刷全文的那条。
    in_task = intake.session_key.startswith("work:")
    peers = (intake.chat_type == "group" and not in_task) and await session.scalar(
        select(Bot.id)
        .where(
            Bot.id != intake.bot.id,
            Bot.platform == "feishu",
            Bot.enabled.is_(True),
            Bot.accept_bot_help.is_(True),
        )
        .limit(1)
    )
    from coreman.core.chat import human_collaboration

    colleagues = await human_collaboration.has_partners(session, intake.bot.id)
    if not peers and not colleagues:
        return system_prompt, env
    from coreman.core.chat.collaboration_tools import HUMAN_POLICY, POLICY

    rules = POLICY + (HUMAN_POLICY if colleagues else "")
    if intake.speaker.user_id is None:
        # 规则照挂，system prompt 不因群里换了个身份未知的人而变；求助入口不签发。
        ctx.turn_notes.append("- 协作：本轮发言者身份未验证，不能向其他 AI 员工或同事求助。")
        return system_prompt + rules, env
    env["COREMAN_COLLABORATION_URL"] = (
        ctx.public_base_url.rstrip("/") + "/api/runtime/collaboration/mcp"
    )
    env["COREMAN_COLLABORATION_TOKEN"] = service.issue_capability(
        ctx.cipher, task_id=ctx.task.id, user_id=str(intake.speaker.user_id)
    )
    return system_prompt + rules, env


async def final_transition(
    session: AsyncSession, ctx: TaskContext, pre: Prepared, verdict: Verdict
) -> tuple[Verdict, bool]:
    """Called inside the same transaction that wins task completion."""
    cid = ctx.task.payload.get("collaboration_id")
    row = (
        await session.get(BotCollaboration, uuid.UUID(cid), with_for_update=True)
        if cid
        else await session.scalar(
            select(BotCollaboration)
            .where(BotCollaboration.source_task_id == ctx.task.id)
            .with_for_update()
        )
    )
    if row is None:
        return verdict, False
    if row.status not in service.ACTIVE:
        return replace(verdict, final_text="本次协作已停止。", log_status="error"), True
    route = await session.get(BotCollaborationRoute, row.route_id)
    assert route is not None
    try:
        await service.authorized(
            session,
            route,
            row.origin_platform_user_id,
            row.origin_user_id,
            allow_pending=row.status == "waiting_identity",
        )
        if not await service.source_session_current(session, row, route):
            raise ValueError("原会话已重置或切换，旧协作结果已作废")
        if row.expires_at <= datetime.now(UTC):
            raise ValueError("协作等待超时")
        # 求助方拿到反馈后汇总的那一轮可以接着问人（例如反馈里有要人定的选项）：照常结束这次
        # 协作，问题按普通回合发给提问人。其余阶段问人不算完成：协作伙伴的回答要交回求助方。
        asked = (
            verdict.log_status == "ask_user"
            and bool(cid)
            and ctx.task.payload.get("collaboration_phase") == "resume"
        )
        if verdict.log_status != "success" and not asked:
            raise ValueError("协作任务未正常完成")
        if cid and ctx.task.payload.get("collaboration_phase") == "helper":
            # B's unadorned final model answer is the transport payload; no cards/footers.
            feedback = read_helper_result(pre.writer.pending_text, pre.writer.boundaries)
            row.error = HELPER_BLOCKED if feedback.status == "blocked" else None
            row.response = ("未完成：\n" if feedback.status == "blocked" else "") + feedback.answer
            if not row.response:
                raise ValueError("协作伙伴未提供反馈")
            await service.send_message(session, row, route, response=True)
            return verdict, True
        if cid:
            row.status = "failed" if row.error == HELPER_BLOCKED else "completed"
        else:
            if row.status != "waiting_identity" or route.setup.get("status") == "ready":
                await service.send_message(session, row, route)
            peer = await session.get(Bot, route.target_bot_id)
            peer_name = peer.name if peer else "协作伙伴"
            verdict = replace(
                verdict,
                final_text=f"我请「{peer_name}」协助核实，收到反馈后由我汇总给你。\n\n"
                "如需取消本轮，请 @ 我发送“停止”。",
                log_status="ask_user",
            )
            await session.flush()
            task = await session.get(Task, ctx.task.id)
            assert task is not None
            task.result = {"collaboration_id": str(row.id), "status": row.status}
    except ValueError as exc:
        await service.close(session, row, "failed", str(exc))
        verdict = replace(
            verdict,
            final_text=f"本次协作未完成：{service.stop_reason(str(exc))}",
            log_status="error",
        )
    return verdict, ctx.task.payload.get("collaboration_phase") == "helper"
