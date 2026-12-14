"""任务回合挂「以本人身份操作飞书文档」的工具（沿用 coreman_feishu_docs 这个 MCP 位置）。

只在任务会话（work:<编号>）里、这一轮以某人身份做、他在这件事里同意过、他的飞书授权还够用时挂。
环境变量名与群文档相同，地址换成任务授权的 MCP；另带 COREMAN_FEISHU_DOCS_SCOPE=work，
群外的任务回合（single）驱动才挂。节点要声明 feishu_work_docs_v1。
见 core/work_tasks/feishu_access.py。
"""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import User
from coreman.core.work_tasks import feishu_access as fa
from coreman.core.work_tasks.service import name_of
from coreman.runtime.worker.chat.feishu_docs import _runtime_supported
from coreman.runtime.worker.chat.models import Intake
from coreman.runtime.worker.context import TaskContext


async def configure(
    session: AsyncSession,
    ctx: TaskContext,
    intake: Intake,
    base_session_id: uuid.UUID,
    system_prompt: str,
    env: dict[str, str],
) -> tuple[str, dict[str, str]]:
    if any(key.startswith(fa.ENV_PREFIX) for key in env):
        # 群里真人发来的一轮已经挂了群文档工具：这一轮按群里的规则。
        return system_prompt, env
    if not intake.session_key.startswith("work:"):
        return system_prompt, env
    scope = await fa.usable(session, ctx.task)
    if scope is None or await fa.personal(session, ctx.cipher, scope.grant, ctx.task) is None:
        return system_prompt, env
    if not await _runtime_supported(session, intake, fa.RUNTIME_CAPABILITY):
        return system_prompt, env
    user = await session.get(User, scope.grant.user_id)
    base_url = ctx.public_base_url.rstrip("/")
    env = dict(env)
    env[fa.SCOPE_ENV] = "work"
    env[fa.ENV_PREFIX + "URL"] = base_url + "/api/runtime/work-feishu/mcp"
    env[fa.ENV_PREFIX + "TOKEN"] = fa.issue_capability(
        ctx.cipher,
        task_id=ctx.task.id,
        grant_id=scope.grant.id,
        session_id=base_session_id,
        ttl_seconds=intake.bot.sse_timeout_seconds + fa.CAPABILITY_GRACE,
    )
    return system_prompt + fa.RULES.format(who=name_of(user), code=scope.root.code or ""), env
