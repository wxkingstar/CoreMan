"""credential_deliver：把用户在安全表单里提交的密钥直接投递给业务系统，再按需续接原对话。

分三步，各自一个事务：先取走值（同一事务擦掉密文、记下已开始投递，之后无论成败都不会再投第二次），
再在事务外以本人身份调用业务系统，最后记下结果（不含值）、更新卡片并续接。值只在这个处理器的
局部变量里，不进环境变量、日志、任务结果与续接消息；响应里出现的值在解析与截断之前就替换掉。
任务失联时由巡检（`service.lost_delivery`）按同样的规则收尾。

浏览器取到的密钥（请求行上有 `deliver.source`）没有暂存的值：第一步只记下「开始兑换」，
第二步先按本人当前的授权核对目标（不行就作废票据、不兑换），再以本人身份向桥接服务兑换一次，
记下「开始投递」后照常投递。兑换出的值同样只在局部变量里。载荷带 `discard` 的任务只负责
尽力作废没用上的票据（本人取消、过期、核对不通过）。
"""

from __future__ import annotations

import uuid
from typing import Any

from coreman.core.auth.system_access import SubjectUnavailable, token_subject
from coreman.core.bus import tasks
from coreman.core.db.models import Bot, CredentialRequest, User
from coreman.core.personal_credentials import browser_secret, deliver, service
from coreman.core.systems_catalog import member
from coreman.core.timeutils import utcnow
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
        if ctx.task.payload.get("discard"):
            await self._discard(ctx, request_id)
            return
        browser_target: dict[str, Any] | None = None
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
            taken = None
            if service.is_browser(row):
                # 票据只兑换一次：记下「开始兑换」，被放回再跑时不再兑换。
                if "redeeming_at" not in row.deliver:
                    row.deliver = {**row.deliver, "redeeming_at": utcnow().isoformat()}
                    browser_target = dict(row.deliver)
            else:
                taken = await service.take_for_delivery(
                    session, ctx.cipher, row, task_id=ctx.task.id
                )
            await session.commit()
        if browser_target is not None:
            outcome = await self._deliver(ctx, request_id, browser_target, None)
        elif taken is None:
            # 上次投递中途断了（请求可能已发出），或值等太久已被清理任务删掉：都不再投递。
            outcome = service.interrupted_outcome(sending=interrupted)
        else:
            outcome = await self._deliver(ctx, request_id, taken.target, taken.value)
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
                and row.status == "submitted"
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
        self,
        ctx: TaskContext,
        request_id: uuid.UUID,
        target: dict[str, Any],
        value: str | None,
    ) -> dict[str, Any]:
        """`value` 为 None 时值来自浏览器取到的密钥：核对通过后才兑换。"""
        sending = False
        try:
            async with ctx.session_factory() as session:
                row = await session.get(CredentialRequest, request_id)
                bot = await session.get(Bot, ctx.task.bot_id)
                user = await session.get(User, row.user_id) if row is not None else None
                if (
                    row is None
                    or bot is None
                    or not bot.enabled
                    or user is None
                    or user.status != "active"
                    or user.source == "bootstrap"
                ):
                    return deliver.outcome(UNAVAILABLE, value or "")
                caller_writes, owner_absent = deliver.limits(target)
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
                    return deliver.outcome(UNAVAILABLE, value or "")
                if value is None:
                    redeemed = await self._redeem(ctx, session, pctx, issued, bot, user, target)
                    if isinstance(redeemed, dict):
                        return deliver.outcome(redeemed, "")
                    value = redeemed
                    if len(value) < deliver.MIN_VALUE:
                        return deliver.outcome(
                            {
                                "error": "browser_secret_short",
                                "maybe_sent": False,
                                "message": "取到的内容太短，不像是密钥，没有提交。",
                            },
                            value,
                        )
                    # 兑换期间请求可能已被巡检收尾或换了处理任务：锁住重读，不是自己的就不发。
                    row = await session.get(
                        CredentialRequest,
                        request_id,
                        with_for_update=True,
                        populate_existing=True,
                    )
                    if (
                        row is None
                        or row.status != "submitted"
                        or row.resume_task_id != ctx.task.id
                        or "outcome" in (row.deliver or {})
                    ):
                        await session.rollback()
                        return deliver.outcome(
                            _refused(
                                "browser_secret_superseded",
                                "这次确认已经由别处收尾",
                            ),
                            "",
                        )
                    # 值已兑换出来：从这里起结果可能是「已发出」，被放回再跑时不再投递。
                    row.deliver = {**(row.deliver or {}), "sending_at": utcnow().isoformat()}
                    await session.commit()
                sending = True
                result = await deliver.run(pctx, target, value)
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
        return deliver.outcome(result, value or "")

    async def _redeem(
        self,
        ctx: TaskContext,
        session: Any,
        pctx: Any,
        issued: Any,
        bot: Bot,
        user: User,
        target: dict[str, Any],
    ) -> str | dict[str, Any]:
        """先按当前授权核对目标，通过才以本人身份兑换票据；返回值，或不发的原因。"""
        source = target.get("source") or {}
        assert pctx.operator is not None
        caller = browser_secret.Caller(
            issuance=issued,
            user=user,
            subject=pctx.operator.subject,
            bot_id=bot.id,
            task_id=ctx.task.id,
        )
        try:
            endpoint = await browser_secret.endpoint(
                session, ctx.cipher, bot.id, str(source.get("system") or "")
            )
        except browser_secret.BrowserSecretError as exc:
            return _refused("browser_secret_" + exc.code, exc.message)
        checked = await deliver.check(pctx, target)
        if isinstance(checked, dict):
            # 核对不通过就不兑换；收尾时票据一并作废。
            return {**checked, "maybe_sent": False}
        try:
            redeemed = await browser_secret.redeem(
                session, endpoint, caller, str(source.get("browser_secret") or "")
            )
        except browser_secret.BrowserSecretError as exc:
            ctx.log.warning("browser_secret_redeem_failed", code=exc.code)
            return _refused("browser_secret_" + exc.code, exc.message)
        await session.commit()
        return redeemed.value

    async def _discard(self, ctx: TaskContext, request_id: uuid.UUID) -> None:
        """作废没用上的票据（尽力而为）：本人取消、过期、核对不通过或投递没能开始。"""
        result = "ignored"
        async with ctx.session_factory() as session:
            row = await session.get(CredentialRequest, request_id)
            bot = await session.get(Bot, ctx.task.bot_id)
            user = await session.get(User, row.user_id) if row is not None else None
            if row is not None and service.is_browser(row) and bot is not None and user is not None:
                source = (row.deliver or {}).get("source") or {}
                try:
                    endpoint = await browser_secret.endpoint(
                        session, ctx.cipher, bot.id, str(source.get("system") or "")
                    )
                    caller = browser_secret.Caller(
                        issuance=await member.issuance(
                            ctx.cipher,
                            ctx.settings_store,
                            external_key=ctx.external_jwt_key,
                            providers=ctx.business_token_providers,
                        ),
                        user=user,
                        subject=await token_subject(session, user),
                        bot_id=bot.id,
                        task_id=ctx.task.id,
                    )
                    done = await browser_secret.discard(
                        session, endpoint, caller, str(source.get("browser_secret") or "")
                    )
                    result = "discarded" if done else "failed"
                except (browser_secret.BrowserSecretError, SubjectUnavailable) as exc:
                    result = "failed"
                    ctx.log.warning("browser_secret_discard_failed", error=type(exc).__name__)
                except Exception as exc:  # noqa: BLE001 作废是尽力而为，票据到期也会自己失效
                    result = "failed"
                    ctx.log.warning("browser_secret_discard_failed", error=type(exc).__name__)
            await tasks.finish(
                session,
                ctx.task.id,
                status="succeeded",
                result={"discarded": result},
                bot_id=ctx.task.bot_id,
                only_active=True,
            )
            await session.commit()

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


def _refused(code: str, message: str) -> dict[str, Any]:
    return {"error": code, "maybe_sent": False, "message": message + "，没有提交。"}
