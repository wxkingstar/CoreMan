"""credential_deliver：把用户在安全表单里提交的密钥直接投递给业务系统，再按需续接原对话。

分三步，各自一个事务：先取走值（同一事务擦掉密文、记下已开始投递，之后无论成败都不会再投第二次），
再在事务外以本人身份调用业务系统，最后记下结果（不含值）、更新卡片并续接。值只在这个处理器的
局部变量里，不进环境变量、日志、任务结果与续接消息；响应里出现的值在保存前替换掉。
"""

from __future__ import annotations

import uuid
from typing import Any

from coreman.core.bus import tasks
from coreman.core.db.models import Bot, CredentialRequest, User
from coreman.core.personal_credentials import deliver, service
from coreman.core.systems_catalog import service as catalog
from coreman.runtime.worker.context import TaskContext

UNAVAILABLE = {
    "error": "member_unavailable",
    "message": "AI 员工已停用、账号不可用或在业务系统里没有身份，没有提交。",
}


async def _issuance(ctx: TaskContext) -> catalog.Issuance:
    return catalog.Issuance(
        cipher=ctx.cipher,
        issuer=str(await ctx.settings_store.get("jwt_issuer", default="coreman")),
        external_key=ctx.external_jwt_key,
        providers=ctx.business_token_providers,
    )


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
            outcome: dict[str, Any] = {
                "status": None,
                "ok": False,
                "error": "interrupted" if interrupted else "expired",
                "maybe_sent": interrupted,
                "brief": "",
                **({"unknown": True} if interrupted else {"not_sent": True}),
            }
        else:
            outcome = await self._deliver(ctx, request_id, taken)
        async with ctx.session_factory() as session:
            row = await session.get(
                CredentialRequest, request_id, with_for_update=True, populate_existing=True
            )
            bot = await session.get(Bot, ctx.task.bot_id)
            user = await session.get(User, row.user_id) if row is not None else None
            if row is not None and row.deliver is not None and bot is not None and user is not None:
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
                pctx = await deliver.member_context(
                    session, await _issuance(ctx), bot=bot, user=user, task_id=ctx.task.id
                )
                if pctx is None:
                    return deliver.outcome(UNAVAILABLE, value)
                result = await deliver.run(pctx, taken.spec, value)
                await session.commit()
        except Exception as exc:  # noqa: BLE001 平台自己出错：请求可能已经发出
            # 只记异常类型：异常文本可能带着请求内容。
            ctx.log.warning("credential_deliver_failed", error=type(exc).__name__)
            result = {
                "error": "platform_error",
                "maybe_sent": True,
                "message": f"平台投递时出错（{type(exc).__name__}），不确定请求有没有发出。",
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
