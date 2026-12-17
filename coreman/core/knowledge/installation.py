"""技能安装的审批快照、任务入队与合并提示词。"""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import sealed
from coreman.core.assistants.records import is_assistant, unsupported
from coreman.core.bots.permissions import is_bot_admin
from coreman.core.bots.secrets import decrypt_json, merge_secret_dict
from coreman.core.bus import outbox, tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    BotMember,
    BotSkill,
    EnvPreset,
    PlatformApp,
    Skill,
    SkillApproval,
    SkillSource,
    Task,
    User,
    UserIdentity,
)
from coreman.core.errors import ApiError
from coreman.core.knowledge.skill_policy import env_vars, selected_groups, user_inputs
from coreman.core.timeutils import utcnow

INPUTS_AAD = "skill_install.inputs"
USER_ENV_AAD = "bot_skills.user_env_vars_enc"
PRESET_AAD = "env_presets.vars_enc"
EFFECTIVE_AAD = "bot_skills.effective_env_enc"
MCP_AAD = "skills.mcp_config_enc"
ASSISTANT_FEATURE = "安装技能"


async def preset_values(session: AsyncSession, cipher: Cipher, groups: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for key in groups:
        preset = await session.get(EnvPreset, key)
        if preset is None:
            raise ValueError("installation_preset_missing")
        for name, value in env_vars(decrypt_json(cipher, preset.vars_enc, PRESET_AAD)).items():
            if name in values and values[name] != value:
                raise ValueError("installation_preset_conflict")
            values[name] = value
    return values


async def bot_admin(session: AsyncSession, bot: Bot, actor: User) -> bool:
    members = list(
        await session.scalars(select(BotMember.user_id).where(BotMember.bot_id == bot.id))
    )
    return actor.status == "active" and is_bot_admin(actor, bot, members)


async def rebuild_prompt(session: AsyncSession, bot: Bot) -> None:
    rows = list(
        await session.scalars(
            select(BotSkill)
            .where(
                BotSkill.bot_id == bot.id,
                BotSkill.status != "uninstalled",
                BotSkill.installed_at.is_not(None),
            )
            .order_by(BotSkill.skill_id)
        )
    )
    policies = [row.security_prompt for row in rows if row.security_prompt]
    bot.merged_system_prompt = bot.system_prompt + (
        "\n\n# 已批准技能的安全约束\n\n" + "\n\n".join(policies) if policies else ""
    )


async def input_snapshot(
    session: AsyncSession,
    cipher: Cipher,
    bot: Bot,
    skill: Skill,
    *,
    selected: list[str],
    source: str | None,
    values: dict[str, str] | None,
    requester: User,
) -> dict[str, Any]:
    if not skill.enabled:
        raise ApiError(409, 409, "技能已停用")
    catalog_source = await session.get(SkillSource, skill.source_id)
    if catalog_source is None:
        raise ApiError(409, 409, "技能来源不存在")
    previous = await session.get(BotSkill, (bot.id, skill.id))
    if previous and previous.install_task_id:
        task = await session.get(Task, previous.install_task_id)
        if task and task.status in tasks.OPEN:
            raise ApiError(409, 409, "技能安装仍在进行，请先等待或取消")
    current = (
        decrypt_json(cipher, previous.user_env_vars_enc, USER_ENV_AAD)
        if previous and previous.user_env_vars_enc
        else {}
    )
    current = {key: value for key, value in current.items() if key in skill.user_env_vars}
    try:
        entered = user_inputs(
            skill, current if values is None else merge_secret_dict(current, values)
        )
        selected_groups(skill, selected, source)
    except ValueError as exc:
        raise ApiError(422, 422, str(exc)) from None
    return {
        "selected_env_groups": selected,
        "data_source": source or skill.default_data_source,
        "user_env_vars": entered,
        "requester_id": str(requester.id),
        "source_id": str(catalog_source.id),
        "source_version": catalog_source.version,
        "relay_id": str(bot.relay_server_id) if bot.relay_server_id else None,
        "working_dir": bot.working_dir,
    }


async def queue(
    session: AsyncSession,
    cipher: Cipher,
    *,
    bot: Bot,
    skill: Skill,
    actor: User,
    inputs: dict[str, Any],
    approval: SkillApproval | None = None,
    identity: str | None = None,
) -> Task:
    # 节点在员工工作目录里、沙箱外执行安装：助理不排（升级、审批、配套技能、换机重装都经这里）。
    if is_assistant(bot):
        raise ApiError(422, 422, unsupported(ASSISTANT_FEATURE))
    if not bot.relay_server_id:
        raise ApiError(409, 409, "机器人尚未分配实例")
    row = await session.get(BotSkill, (bot.id, skill.id))
    if skill.mcp_sso and row:
        # 升级不能把原先仅有说明的安装转成授权，换机也不能接受新的令牌接收地址。
        if inputs.get("upgrade") and not row.mcp_sso:
            raise ApiError(409, 409, "尚未授权 SSO 委托，请在员工技能中手动安装")
        if inputs.get("migrate") and row.mcp_sso != skill.mcp_sso:
            raise ApiError(409, 409, "SSO 委托配置已变化，请手动安装")
    if row is None:
        row = BotSkill(bot_id=bot.id, skill_id=skill.id, status="installing")
        session.add(row)
    if row.install_task_id:
        existing = await session.get(Task, row.install_task_id)
        if existing and existing.status in tasks.OPEN:
            raise ApiError(409, 409, "已有安装任务在进行")
    identity = identity or (str(approval.id) if approval else str(uuid.uuid4()))
    task = await tasks.enqueue(
        session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="skill_install",
            user_id=actor.id,
            dedupe_key=f"skill-install:{identity}",
            payload={
                "skill_id": str(skill.id),
                "skill_revision": skill.revision,
                "approval_id": str(approval.id) if approval else None,
                "inputs_enc": cipher.encrypt(json.dumps(inputs, ensure_ascii=False), INPUTS_AAD),
            },
        ),
    )
    if task is None:
        raise ApiError(409, 409, "此审批已提交安装")
    row.status, row.install_task_id, row.error_message = "installing", task.id, None
    await session.flush()
    return task


async def uninstall(session: AsyncSession, bot: Bot, row: BotSkill, actor: User) -> None:
    """取消在途安装、撤回待审申请并标记卸载；调用方负责通知与审计。"""
    if row.install_task_id:
        await tasks.request_cancel(session, row.install_task_id, "skill_uninstalled")
    pending = list(
        await session.scalars(
            select(SkillApproval)
            .where(
                SkillApproval.bot_id == bot.id,
                SkillApproval.skill_id == row.skill_id,
                SkillApproval.status == "pending",
            )
            .with_for_update()
        )
    )
    for approval in pending:
        approval.status, approval.reviewed_by, approval.reviewed_at = (
            "withdrawn",
            actor.id,
            utcnow(),
        )
    row.status, row.install_task_id, row.security_prompt = "uninstalled", None, None
    row.mcp_sso = None
    row.approved_databases, row.approved_by, row.approved_at = [], None, None
    await session.flush()
    await rebuild_prompt(session, bot)


def companion_problem(skill: Skill | None) -> str | None:
    """能否作为业务系统的配套技能：授权时要能不经审批、不填输入直接装上。"""
    if skill is None or skill.deleted_at is not None:
        return "配套技能不存在"
    if not skill.enabled:
        return "配套技能已停用"
    if skill.mcp_sso:
        return "SSO 委托 MCP 需要独立安装"
    if skill.security_level == "internal":
        return "配套技能需要审批，不能随系统自动安装"
    try:
        user_inputs(skill, {})
        selected_groups(skill, [], None)
    except ValueError:
        return "配套技能需要填写安装参数，不能随系统自动安装"
    return None


async def install_companion(
    session: AsyncSession, cipher: Cipher, *, bot: Bot, skill: Skill, actor: User, system_key: str
) -> bool:
    """授权业务系统时装上它的配套技能。已装、正在装或待审的不动，返回是否排了安装。"""
    row = await session.get(BotSkill, (bot.id, skill.id))
    if row is not None and row.status in ("installed", "installing", "pending_approval"):
        # 随全局技能装上的，记上系统来源：之后取消全局时，系统仍授权着就不卸。
        if row.installed_globally and row.installed_by_system is None:
            row.installed_by_system = system_key
        return False
    problem = companion_problem(skill)
    if problem:
        raise ApiError(409, 409, problem)
    inputs = await input_snapshot(
        session, cipher, bot, skill, selected=[], source=None, values=None, requester=actor
    )
    inputs.update(reinstall_code=True, approved_databases=[], security_prompt=None)
    await queue(session, cipher, bot=bot, skill=skill, actor=actor, inputs=inputs)
    row = await session.get(BotSkill, (bot.id, skill.id))
    assert row is not None
    row.installed_by_system = system_key
    return True


async def last_data_source(
    session: AsyncSession, cipher: Cipher, bot_id: uuid.UUID, skill_id: uuid.UUID
) -> str | None:
    """安装行不存数据源，取最近一次成功安装任务的输入；任务已被清理时回落到目录默认值。"""
    task = await session.scalar(
        select(Task)
        .where(
            Task.bot_id == bot_id,
            Task.kind == "skill_install",
            Task.status == "succeeded",
            Task.payload["skill_id"].astext == str(skill_id),
        )
        .order_by(Task.id.desc())
        .limit(1)
    )
    if task is None:
        return None
    source: str | None = json.loads(cipher.decrypt(task.payload["inputs_enc"], INPUTS_AAD)).get(
        "data_source"
    )
    return source


async def reinstall_after_switch(
    session: AsyncSession, cipher: Cipher, *, bot: Bot, rows: list[BotSkill], actor: User
) -> None:
    """换机后按原配置重装技能代码：技能不进 Git，靠重装在新目录里复原。

    内部技能沿用当前生效的那次批准，不重新走审批；排不上队的保持失败，提示手动重装。
    """
    for row in rows:
        skill = await session.get(Skill, row.skill_id)
        if skill is None or skill.deleted_at is not None:
            continue
        try:
            async with session.begin_nested():
                approval = None
                if skill.security_level == "internal":
                    approval = await session.scalar(
                        select(SkillApproval).where(
                            SkillApproval.bot_id == bot.id,
                            SkillApproval.skill_id == skill.id,
                            SkillApproval.status == "approved",
                            SkillApproval.reviewed_by == row.approved_by,
                            SkillApproval.reviewed_at == row.approved_at,
                        )
                    )
                    if approval is None:
                        continue
                inputs = await input_snapshot(
                    session,
                    cipher,
                    bot,
                    skill,
                    selected=list(row.selected_env_groups),
                    source=await last_data_source(session, cipher, bot.id, skill.id),
                    values=None,
                    requester=actor,
                )
                inputs.update(
                    reinstall_code=True,
                    migrate=True,
                    approved_databases=list(row.approved_databases or []) if approval else [],
                    security_prompt=row.security_prompt if approval else None,
                )
                await queue(
                    session,
                    cipher,
                    bot=bot,
                    skill=skill,
                    actor=actor,
                    inputs=inputs,
                    approval=approval,
                    identity=f"migrate:{uuid.uuid4()}",
                )
        except ApiError:
            continue


async def notify_approvers(
    session: AsyncSession, bot: Bot, skill: Skill, approval: SkillApproval
) -> int:
    apps = list(
        await session.scalars(
            select(PlatformApp).where(
                PlatformApp.platform == bot.platform,
                PlatformApp.enabled,
                PlatformApp.capabilities.contains(["notify"]),
            )
        )
    )
    if len(apps) != 1:
        return 0
    recipients = list(
        (
            await session.execute(
                select(User, UserIdentity)
                .join(UserIdentity, UserIdentity.user_id == User.id)
                .where(
                    User.status == "active",
                    User.role == "ai_committee",
                    UserIdentity.platform == bot.platform,
                )
            )
        ).all()
    )
    for actor, identity in recipients:
        await outbox.add(
            session,
            bot_id=None,
            platform=bot.platform,
            kind="notify",
            dedupe_key=f"skill-approval:{approval.id}:{actor.id}",
            target={
                "platform_app_id": str(apps[0].id),
                "user_id": str(actor.id),
                "platform_user_id": identity.platform_user_id,
                "skill_approval_id": str(approval.id),
            },
            payload={
                "msgtype": "text",
                "content": (
                    f"技能授权待审核\n机器人：{bot.name}\n技能：{skill.name}\n"
                    "请在 CoreMan 审批页查看申请。"
                ),
            },
        )
    return len(recipients)


async def effective_env(session: AsyncSession, cipher: Cipher, bot: Bot) -> dict[str, str]:
    """技能凭据仅随有效安装下发；用户手工配置优先，卸载无需猜测字典归属。"""
    from coreman.core.bots.secrets import ENV_AAD

    values: dict[str, str] = {}
    rows = await session.scalars(
        select(BotSkill)
        .where(
            BotSkill.bot_id == bot.id,
            BotSkill.status != "uninstalled",
            BotSkill.installed_at.is_not(None),
            BotSkill.effective_env_enc.is_not(None),
        )
        .order_by(BotSkill.skill_id)
    )
    for row in rows:
        incoming = decrypt_json(cipher, row.effective_env_enc or "", EFFECTIVE_AAD)
        for key, value in incoming.items():
            if key in values and values[key] != value:
                raise ValueError("skill_environment_conflict")
            values[key] = value
    values.update(decrypt_json(cipher, bot.env_vars_enc, ENV_AAD))
    return values


async def recover_installations(session: AsyncSession, now: Any) -> int:
    """任务已终结但安装行未收尾时，仅标记未知失败，不重放外部安装。"""
    # 跨机器人的一批，且只看任务状态：一条任务的内容解不开不影响判断，也不能卡住整批。
    sealed.tolerate_undecryptable(session)
    candidates = list(
        await session.scalars(
            select(BotSkill.bot_id)
            .outerjoin(Task, Task.id == BotSkill.install_task_id)
            .where(
                BotSkill.status == "installing",
                (Task.id.is_(None) | Task.status.not_in(tasks.OPEN)),
            )
            .distinct()
            .order_by(BotSkill.bot_id)
            .limit(500)
        )
    )
    count = 0
    for identity in candidates:
        bot = await session.scalar(
            select(Bot).where(Bot.id == identity).with_for_update(skip_locked=True)
        )
        if bot is None:
            continue
        rows = await session.scalars(
            select(BotSkill).where(BotSkill.bot_id == identity, BotSkill.status == "installing")
        )
        for row in rows:
            task = await session.get(Task, row.install_task_id) if row.install_task_id else None
            if task is not None and task.status in tasks.OPEN:
                continue
            row.status, row.install_task_id = "failed", None
            row.install_failures += 1
            row.error_message = "安装任务已中断，请检查实例状态后重新提交；不会自动重试。"
            count += 1
    return count
