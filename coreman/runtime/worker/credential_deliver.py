"""credential_deliver：把用户在安全表单里提交的密钥直接投递给业务系统，再按需续接原对话。

分三步，各自一个事务：先取走值（同一事务擦掉密文、记下已开始投递，之后无论成败都不会再投第二次），
再在事务外以本人身份调用业务系统，最后记下结果（不含值）、更新卡片并续接。值只在这个处理器的
局部变量里，不进环境变量、日志、任务结果与续接消息；响应里出现的值在解析与截断之前就替换掉。
任务失联时由巡检（`service.lost_delivery`）按同样的规则收尾。
"""

from __future__ import annotations

import uuid
from typing import Any

from coreman.core.bus import tasks
from coreman.core.db.models import Bot, CredentialRequest, User
from coreman.core.personal_credentials import deliver, service
from coreman.core.systems_catalog import member
from coreman.runtime.worker.context import TaskContext

UNAVAILABLE = {
    "error": "member_unavailable",
    "maybe_sent": False,
    "message": "AI 员工已停用、账号不可用或在业务系统里没有身份，没有提交。",
}


class CredentialDeliverHandler:
    kind = service.DELIVER_KIND

    async def run(self, ctx: TaskContext) -> None:
        raw_id = ctx.task.payload.get("credential_request_id")
        try:
            request_id = uuid.UUID(str(raw_id))
        except ValueError:
            await self._finish(ctx, "cancelled", {"delivered": "ignored"})
            return
        async with ctx.session_factory() as session:
            row = await session.get(
                CredentialRequest, request_id, with_for_update=True, populate_existing=True
            )
            if (
                row is None
                or row.deliver is None
                or row.status != "submitted"
                or row.resume_task_id != ctx.task.id
                or "outcome" in row.deliver
            ):
                await session.rollback()
                await self._finish(ctx, "cancelled", {"delivered": "ignored"})
                return
            interrupted = "sending_at" in row.deliver
            taken = await service.take_for_delivery(session, ctx.cipher, row, task_id=ctx.task.id)
            await session.commit()
        if taken is None:
            # 上次投递中途断了（请求可能已发出），或值等太久已被清理任务删掉：都不再投递。
            outcome = service.interrupted_outcome(sending=interrupted)
        else:
            outcome = await self._deliver(ctx, request_id, taken)
        async with ctx.session_factory() as session:
            row = await session.get(
                CredentialRequest, request_id, with_for_update=True, populate_existing=True
            )
            bot = await session.get(Bot, ctx.task.bot_id)
            user = await session.get(User, row.user_id) if row is not None else None
            # 只在这个任务仍是这一份值的使用者、还没人记过结果时收尾（巡检可能已经收过）。
            if (
                row is not None
                and row.deliver is not None
                and row.resume_task_id == ctx.task.id
                and "outcome" not in row.deliver
                and bot is not None
                and user is not None
            ):
                await service.delivered(session, row, bot, user, outcome)
            code = "ok" if outcome.get("ok") else outcome.get("error") or "failed"
            await tasks.finish(
                session,
                ctx.task.id,
                status="succeeded",
                result={"delivered": code},
                bot_id=ctx.task.bot_id,
                only_active=True,
            )
            await session.commit()

    async def _deliver(
        self, ctx: TaskContext, request_id: uuid.UUID, taken: service.Taken
    ) -> dict[str, Any]:
        value = taken.value
        sending = False
        try:
            async with ctx.session_factory() as session:
                row = await session.get(CredentialRequest, request_id)
                bot = await session.get(Bot, ctx.task.bot_id)
                user = await session.get(User, row.user_id) if row is not None else None
                if (
                    bot is None
                    or not bot.enabled
                    or user is None
                    or user.status != "active"
                    or user.source == "bootstrap"
                ):
                    return deliver.outcome(UNAVAILABLE, value)
                caller_writes, owner_absent = deliver.limits(taken.target)
                issued = await member.issuance(
                    ctx.cipher,
                    ctx.settings_store,
                    external_key=ctx.external_jwt_key,
                    providers=ctx.business_token_providers,
                )
                pctx = await member.member_context(
                    session,
                    issued,
                    bot=bot,
                    user=user,
                    task_id=ctx.task.id,
                    caller_writes=caller_writes,
                    owner_absent=owner_absent,
                )
                if pctx is None:
                    return deliver.outcome(UNAVAILABLE, value)
                sending = True
                result = await deliver.run(pctx, taken.target, value)
                await session.commit()
        except Exception as exc:  # noqa: BLE001 平台自己出错
            # 只记异常类型：异常文本可能带着请求内容。
            ctx.log.warning("credential_deliver_failed", error=type(exc).__name__)
            name = type(exc).__name__
            result = {
                "error": "platform_error",
                "maybe_sent": sending,
                "message": (
                    f"平台投递时出错（{name}），不确定请求有没有发出。"
                    if sending
                    else f"平台准备投递时出错（{name}），没有提交。"
                ),
            }
        return deliver.outcome(result, value)

    async def _finish(self, ctx: TaskContext, status: str, result: dict[str, Any]) -> None:
        async with ctx.session_factory() as session:
            await tasks.finish(
                session,
                ctx.task.id,
                status=status,
                result=result,
                bot_id=ctx.task.bot_id,
                only_active=True,
            )
            await session.commit()
