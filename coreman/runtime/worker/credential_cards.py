"""飞书个人凭证表单的提交：解封网关封存的值、交给 service.submit()，并擦掉封存副本。

调用方（CardActionHandler）已经证明这张卡是我们发到这个会话的；这里只认点击人是不是发起人。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed as content_seal
from coreman.core.chat.identity import resolve_speaker
from coreman.core.crypto import DecryptError
from coreman.core.db.models import Bot, InboundEvent, Task
from coreman.core.personal_credentials import policy, service
from coreman.core.personal_credentials.policy import CredentialError
from coreman.runtime.worker.context import TaskContext

_ERRORS = {"forbidden": "not_owner", "not_found": "ignored"}


async def wipe(session: AsyncSession, task_id: int, event_id: int | None) -> None:
    """封存副本用完即删：任务与入站事件按 90 天保留，不留这份密文。"""
    await session.execute(
        text("UPDATE tasks SET payload = payload #- '{card_action,sealed}' WHERE id = :id"),
        {"id": task_id},
    )
    if event_id is not None:
        await session.execute(
            text(
                "UPDATE inbound_events SET payload = payload #- '{card_action,sealed}' "
                "WHERE id = :id"
            ),
            {"id": event_id},
        )
    # 个人助理的载荷整体加密，上面两条语句碰不到里面的副本：还原后删掉，落库时重新封存。
    rows: list[Task | InboundEvent | None] = [await session.get(Task, task_id)]
    if event_id is not None:
        rows.append(await session.get(InboundEvent, event_id))
    for row in rows:
        if row is None or not content_seal.is_opened(row):
            continue
        action = row.payload.get("card_action")
        if isinstance(action, dict) and "sealed" in action:
            kept = {k: v for k, v in action.items() if k != "sealed"}
            row.payload = {**row.payload, "card_action": kept}
    await session.flush()


async def wipe_detached(ctx: TaskContext) -> None:
    """兜底：另开会话和事务擦本任务的封存副本。

    主流程里的擦除与提交同一事务，处理器一抛异常这个事务连它一起回滚，副本就会留在失败的
    任务和入站事件里。所以不管怎么退出，最后都在全新的事务里再擦一遍；这一步自己出错只记日志，
    不盖掉原来的异常。
    """
    try:
        async with ctx.session_factory() as session:
            await wipe(session, ctx.task.id, ctx.task.inbound_event_id)
            await session.commit()
    except Exception:  # noqa: BLE001 擦不掉也不能盖住处理器原本的异常
        ctx.log.exception("credential_wipe_failed")


async def _submit(
    session: AsyncSession, ctx: TaskContext, inbound: InboundEvent, action: dict[str, Any]
) -> str:
    request_id = policy.parse_card_task_id(str(action.get("task_id") or ""))
    sealed = action.get("sealed")
    if request_id is None or not isinstance(sealed, str):
        return "ignored"
    speaker = await resolve_speaker(
        session, platform="feishu", platform_user_id=inbound.sender_platform_user_id or ""
    )
    if speaker.user_id is None:
        return "not_owner"
    decision = action.get("decision")
    if decision in ("confirm", "decline"):
        # 浏览器取到的密钥的确认卡：点的是「确认提交」还是「取消」。
        try:
            if decision == "confirm":
                # 飞书回调里的点击人由平台给出：卡片按钮是确认的信任锚点。
                decided = await service.confirm(
                    session, request_id, actor_id=speaker.user_id, via_card=True
                )
            else:
                decided = await service.decline(session, request_id, actor_id=speaker.user_id)
        except CredentialError as exc:
            return _ERRORS.get(exc.code, exc.code)
        return decided.status
    try:
        values = json.loads(ctx.cipher.decrypt(sealed, policy.sealed_aad(request_id)))
    except (DecryptError, ValueError):
        return "ignored"
    if not isinstance(values, dict):
        return "ignored"
    # 「选已有凭证」下拉框和输入框在同一张表单里，按名字前缀分开。
    picks = {
        key[len(policy.PICK_PREFIX) :]: value
        for key, value in values.items()
        if key.startswith(policy.PICK_PREFIX) and value
    }
    try:
        result = await service.submit(
            session,
            ctx.cipher,
            request_id,
            actor_id=speaker.user_id,
            values=values,
            picks=picks,
            limit=policy.FEISHU_MAX_VALUE,
        )
    except CredentialError as exc:
        return _ERRORS.get(exc.code, exc.code)
    if result.status == "invalid":
        # 卡片上的表单不能原地改错：取消这次请求，agent 再发起会得到一张新表单。
        await service.cancel(session, request_id, result.message)
    return result.status


async def handle(
    session: AsyncSession,
    ctx: TaskContext,
    bot: Bot,
    inbound: InboundEvent,
    action: dict[str, Any],
) -> str:
    result = await _submit(session, ctx, inbound, action)
    # 与 submit 同一事务：提交成功时副本一并消失。抛异常的路径由调用方的 wipe_detached 兜底。
    await wipe(session, ctx.task.id, inbound.id)
    return result
