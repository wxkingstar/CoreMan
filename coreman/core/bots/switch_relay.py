"""切换 relay 的领域逻辑（权限校验、清会话；限流自动切换复用同一逻辑）。API 与 worker 共用。

换机过程中持久化执行隔离状态和记忆快照；最终绑定、审计和 ready 状态由调用方提交。
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import runtime as assistant_runtime
from coreman.core.assistants.records import (
    ASSISTANT_NOT_ACTIVE_MESSAGE,
    inactive_assistant,
    is_assistant,
    unsupported,
    visible_to,
)
from coreman.core.audit import diff_dict, record_audit
from coreman.core.bots import rebind, workspace_env
from coreman.core.bots.events import notify_bot_changed
from coreman.core.bots.permissions import can_switch_relay, relay_allowed_for_bot
from coreman.core.bots.relay_policy import (
    member_can_use,
    relay_available,
    relay_visible,
    validate_backend_ready,
    validate_model_for_relay,
)
from coreman.core.bots.workspace import reserve_workspace
from coreman.core.bots.workspace_transfer import (
    WorkspaceMode,
    planned_path,
    prepare_switch,
    target_path,
)
from coreman.core.chat import sessions
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, BotSkill, RelayServer, RuntimeNode, User
from coreman.core.errors import VERSION_CONFLICT, ApiError
from coreman.core.knowledge import memory_transfer
from coreman.core.knowledge.installation import reinstall_after_switch
from coreman.core.relay.agent_client import waiting_for_nodes
from coreman.core.relay.custom_providers import is_ext_model, load_bindings_for_relay
from coreman.core.relay.models import (
    backend_of,
    effective_models,
    fit_effort,
    load_catalog,
    relay_default_model,
)
from coreman.core.timeutils import utcnow

if TYPE_CHECKING:
    from coreman.core.bots.workspace_restore import Place

LEFT_BEHIND_MESSAGE = (
    "他上次从这个目录换走时没有把文件带过去，没推送的改动可能只在那里，复制过去会盖掉。"
    "要接着用它请选「使用已有目录」；确定不要了，先到「留在各节点上的旧副本」里确认清理，"
    "或者换一个目标目录"
)


class SwitchError(Exception):
    """切换被规则挡下。`status` 直接就是 API 的 HTTP 码，worker 只看它区分 403 与其它。"""

    def __init__(self, status: int, message: str, code: int | None = None) -> None:
        super().__init__(message)
        # code 是 API 信封里的业务码，默认同 HTTP 码；版本冲突用 VERSION_CONFLICT。
        self.status, self.message, self.code = status, message, code or status


@dataclass(frozen=True)
class SwitchResult:
    old_relay_id: uuid.UUID | None
    new_relay_id: uuid.UUID
    old_model: str
    new_model: str
    effort_level: str | None
    memory_status: str = "unchanged"
    # 切换时这个员工的会话数，以及其中原生会话原样续用的：回执据此如实说明上下文。
    sessions_total: int = 0
    sessions_native: int = 0
    # 这次是只改绑定（见 core/bots/rebind.py）：没有隔离、没有等待，也没有搬任何东西。
    rebind: bool = False


async def validate_switch(
    session: AsyncSession,
    *,
    bot: Bot,
    target: RelayServer | None,
    model: str | None,
    actor: User,
    member_ids: set[uuid.UUID],
    workspace_mode: WorkspaceMode = "copy",
    target_directory: str | None = None,
    unattended: bool = False,
) -> str:
    """只做判定、不改任何东西：权限、目标可用、团队、后端就绪、模型；返回换过去用的模型。

    后台切换作业在入队前先用它把能当场拒绝的都拒绝掉，作业执行时 switch_relay 还会再判一次。
    `unattended=True` 是额度用完时平台自己换（`actor` 是员工创建人）：没有人在场确认，所以
    另外要求员工在用、创建人账号在用，并且把创建人当普通成员过可见性与团队策略。
    """
    if unattended and (not bot.enabled or actor.status != "active"):
        raise SwitchError(403, "员工已停用或创建人账号不可用，不自动切换")
    if not can_switch_relay(actor, bot, member_ids) or not visible_to(bot, actor):
        # 助理只有所有者能改绑：上线前由管理者排进队列的作业执行时也在这里挡下。
        raise SwitchError(403, "没有权限执行该操作")
    if inactive_assistant(bot):
        # 开通没完成、正在停用或已停用：换过去会在目标节点上建一个没人收拾的新目录。
        raise SwitchError(409, ASSISTANT_NOT_ACTIVE_MESSAGE)
    if is_assistant(bot) and (target_directory is not None or workspace_mode != "copy"):
        # 助理只换到平台分配的默认目录（全新的空目录或原目录本身），不能自选或接管已有目录。
        raise SwitchError(422, unsupported("自选工作目录或使用已有目录"))
    # 换到当前这台不做可见性/团队校验：同 relay 换模型走的也是这个入口，机器人本来就在上面
    # 跑着，PATCH model 同样不看 relay 可见性——对 visibility='admins' 的实例多这一道就成了
    # 「机器人管理员连自己的模型都改不了」。
    same_relay = target is not None and target.id == bot.relay_server_id
    if (
        target is None
        or not relay_available(target)
        or not (same_relay or relay_visible(actor, target))
    ):
        raise SwitchError(422, "目标运行时未注册或不可用")
    creator = await session.get(User, bot.created_by)
    if not same_relay and not relay_allowed_for_bot(
        actor, target, bot_team_id=bot.team_id, creator_team_id=creator.team_id if creator else None
    ):
        raise SwitchError(422, "目标运行时不属于本团队或公共池")
    if (
        unattended
        and not same_relay
        and not member_can_use(
            actor,
            target,
            bot_team_id=bot.team_id,
            creator_team_id=creator.team_id if creator else None,
        )
    ):
        raise SwitchError(422, "自动切换不去仅管理员可见或别的团队的运行时")
    if workspace_mode == "copy" and is_moving(bot, target, target_directory):
        from coreman.core.bots import stale_copies

        left = await stale_copies.uncopied(session, bot)
        if left:
            try:
                directory = await planned_path(session, bot, target, target_directory)
            except ApiError as exc:
                raise SwitchError(exc.status_code, exc.message) from exc
            if stale_copies.covering(left, target.runtime_node_id, directory):
                raise SwitchError(409, LEFT_BEHIND_MESSAGE)
    catalog = await load_catalog(session)
    target_bindings = await load_bindings_for_relay(session, target.id)
    target_node = (
        await session.get(RuntimeNode, target.runtime_node_id) if target.runtime_node_id else None
    )
    if not same_relay:
        try:
            await validate_backend_ready(session, target)
        except ApiError as exc:
            raise SwitchError(exc.status_code, exc.message) from exc
    if not same_relay and is_assistant(bot):
        # 个人助理只能改绑到助理池或所有者本人的私有运行时，且那台要能隔离运行助理。
        node = (
            await session.get(RuntimeNode, target.runtime_node_id)
            if target.runtime_node_id
            else None
        )
        problem = await assistant_runtime.switch_target_error(session, target, node, bot.owner_id)
        if problem is not None:
            raise SwitchError(422, problem)
    elif not same_relay:
        # 普通员工不能换到助理池的节点上：它不在沙箱里，会读到助理的明文。
        problem = await assistant_runtime.standard_bind_error(session, target)
        if problem is not None:
            raise SwitchError(422, problem)
    if model is not None:
        try:
            await validate_model_for_relay(session, target, model, bot.effort_level)
        except ApiError as exc:
            # 领域服务对外只抛 SwitchError：worker 不该认识 API 的异常类型。
            raise SwitchError(exc.status_code, exc.message) from exc
        new_model = model
    elif bot.model in effective_models(target, catalog, target_bindings, node=target_node):
        new_model = bot.model
    else:
        # 跨 provider 换机（claude ↔ codex）时原模型必然落空，退回目标 provider 的默认模型。
        # 订阅模型的自动切换（unattended）绝不改写成外部付费模型。
        picked = relay_default_model(
            target,
            catalog,
            target_bindings,
            node=target_node,
            include_external=is_ext_model(bot.model) or not unattended,
        )
        if picked is None:
            raise SwitchError(422, "目标运行时没有可用模型")
        new_model = picked
    return new_model


async def _may_target(
    session: AsyncSession,
    *,
    bot: Bot,
    target: RelayServer | None,
    actor: User,
    member_ids: set[uuid.UUID],
    unattended: bool,
) -> bool:
    """`validate_switch` 里不用连节点、马上就能拒绝的那几条：有权切换这位员工、看得到它，目标
    可用、看得到、允许给这个团队用（无人值守时还要普通成员能用）。只用来决定要不要先去连节点
    （只改绑定的现场确认）；说「行」不代表校验会过，最终仍以 `validate_switch` 为准。"""
    if not can_switch_relay(actor, bot, member_ids) or not visible_to(bot, actor):
        return False
    if target is None or not relay_available(target) or not relay_visible(actor, target):
        return False
    creator = await session.get(User, bot.created_by)
    creator_team_id = creator.team_id if creator else None
    if not relay_allowed_for_bot(
        actor, target, bot_team_id=bot.team_id, creator_team_id=creator_team_id
    ):
        return False
    return not unattended or member_can_use(
        actor, target, bot_team_id=bot.team_id, creator_team_id=creator_team_id
    )


def is_moving(bot: Bot, target: RelayServer, target_directory: str | None) -> bool:
    """换到另一个实例或另一个目录：要动工作目录，走后台作业；只换模型的当场完成。"""
    return target.id != bot.relay_server_id or bool(
        target_directory and target_directory != bot.working_dir
    )


async def rebind_bound(
    session: AsyncSession,
    *,
    bot: Bot,
    target: RelayServer,
    ready: rebind.Ready,
    new_model: str,
    actor: User,
    ip: str | None,
    automatic: bool = False,
) -> SwitchResult | None:
    """只改绑定（条件与效果见 core/bots/rebind.py）。

    调用方已经过了 `validate_switch`、锁住了员工这一行并做完自己的复查。这里在同一个事务里把
    `ready` 确认过的条件带锁再看一遍，然后改绑定、处理会话、记审计；不调任何节点，不改
    `workspace_state`。条件不再成立时返回 None，什么都没改，调用方照原来的流程换。提交由调用方做，
    所以要么整个改成，要么一点没改。
    """
    old = await session.get(RelayServer, ready.source_relay_id)
    if (
        old is None
        or bot.relay_server_id != ready.source_relay_id
        or bot.working_dir != ready.source_dir
        or bot.workspace_state != "ready"
        or not await rebind.qualifies(session, bot, old, target)
        # 技能安装在排队或进行中：原来的流程会等它装完（或拒绝），只改绑定不等，装到一半的
        # 会因为实例变了被标成失败。
        or await memory_transfer.install_pending(session, bot)
    ):
        return None
    try:
        await reserve_workspace(session, target.id, ready.directory, bot_id=bot.id)
    except ApiError:
        # 目录被别的员工占着、项目主目录正在改：原来的流程会报出同样的原因。
        return None
    catalog = await load_catalog(session)
    target_bindings = await load_bindings_for_relay(session, target.id)
    old_model, old_effort, old_directory = bot.model, bot.effort_level, bot.working_dir
    # 以下只改内存里的行，由调用方一次提交。
    bot.working_dir = ready.directory
    bot.relay_server_id, bot.model = target.id, new_model
    if bot.effort_level:
        bot.effort_level = fit_effort(new_model, bot.effort_level, catalog, target_bindings)
    # 还在后台阶段的会话不关：进程留在原实例上跑完，观察与控制按那一段自己记的实例走。
    total, kept = await rebind.carry_sessions(session, bot, old.model_provider, ready)
    await record_audit(
        session,
        action="bot.switch_relay",
        actor_id=None if automatic else actor.id,
        actor_login="auto-switch" if automatic else actor.login_name,
        target_type="bot",
        target_id=str(bot.id),
        diff=diff_dict(
            {
                "working_dir": old_directory,
                "relay_server_id": str(old.id),
                "model": old_model,
                "effort_level": old_effort,
                "rebind": None,
            },
            {
                "working_dir": ready.directory,
                "relay_server_id": str(target.id),
                "model": new_model,
                "effort_level": bot.effort_level,
                "rebind": True,
            },
        ),
        ip=ip,
    )
    await notify_bot_changed(session, bot.id)
    return SwitchResult(
        old.id,
        target.id,
        old_model,
        new_model,
        bot.effort_level,
        sessions_total=total,
        sessions_native=kept,
        rebind=True,
    )


async def switch_relay(
    session: AsyncSession,
    *,
    bot: Bot,
    target: RelayServer | None,
    model: str | None,
    actor: User,
    member_ids: set[uuid.UUID],
    ip: str | None,
    cipher: Cipher | None = None,
    workspace_mode: WorkspaceMode = "copy",
    target_directory: str | None = None,
    allow_stored_memory: bool = False,
    drain: bool = False,
    cancelled: asyncio.Event | None = None,
    automatic: bool = False,
    presync: bool = False,
    allow_rebind: bool = True,
    place: Place | None = None,
) -> SwitchResult:
    """把机器人换到 `target` 上（可同时指定模型），成功返回换前换后的快照。

    `presync=True`（管理台发起的后台切换）：要搬文件时，隔离之前先增量同步一遍，员工照常工作
    （见 workspace_delta.presync）；额度引发的切换不传。

    `drain=True` 用于后台切换作业：不要求员工空闲，隔离后等已在跑的这一轮结束再迁移。
    `automatic=True` 是额度用完时平台自己换的：校验按无人值守的规则过（`actor` 是员工创建人，
    见 `validate_switch` 的 `unattended`），审计里的操作人记成平台（auto-switch），不记到创建人
    头上。

    目标看得到同一份工作目录、会话状态又镜像在目录里时只改绑定（见 core/bots/rebind.py）：
    不隔离、不等手上这一轮、不调 `prepare_switch`。条件在取锁之前确认一次（要探测节点），锁住
    员工之后再看一遍；任何一条不成立就照下面原来的流程换。`allow_rebind=False`（迁出节点的作业）
    时不走这条路，也不为它去连节点：只改绑定会把手上的轮次、后台任务和没接过来的会话留在原节点
    上，迁出要的是换完之后原节点上不再有这位员工的东西。

    `place`：原节点断了、接着用目标上他现成的一份目录时给，见 `prepare_switch`。
    """
    ready = None
    if allow_rebind and await _may_target(
        session, bot=bot, target=target, actor=actor, member_ids=member_ids, unattended=automatic
    ):
        # 没有权限的人、去不了的目标，下面的校验会拒绝：不为它去连节点。
        ready = await rebind.ready(
            session, bot=bot, target=target, requested=target_directory, cipher=cipher
        )
    new_model = await validate_switch(
        session,
        bot=bot,
        target=target,
        model=model,
        actor=actor,
        member_ids=member_ids,
        workspace_mode=workspace_mode,
        target_directory=target_directory,
        unattended=automatic,
    )
    if target is None:  # validate_switch 已拒绝，这里只为收窄类型
        raise SwitchError(422, "目标运行时未注册或不可用")
    same_relay = target.id == bot.relay_server_id
    catalog = await load_catalog(session)
    target_bindings = await load_bindings_for_relay(session, target.id)
    expected_version = bot.version
    await session.refresh(bot, with_for_update=True)
    if bot.version != expected_version:
        raise SwitchError(409, "机器人已被其他操作修改，请刷新后重试", VERSION_CONFLICT)
    # workspace_delta 顶层导入了 workspace_transfer，这里在函数里导入。
    from coreman.core.bots.workspace_delta import presync_in_flight

    if presync_in_flight(bot):
        # 另一个切换正在预同步（还没隔离）：只改绑定、只换模型、别的切换都会让它把旧文件落进
        # 已经在用的目录，与隔离中的员工一样拒绝（先来的那个接着做完）。
        raise SwitchError(409, "工作目录操作正在进行，请等待完成")
    if ready is not None:
        rebound = await rebind_bound(
            session,
            bot=bot,
            target=target,
            ready=ready,
            new_model=new_model,
            actor=actor,
            ip=ip,
            automatic=automatic,
        )
        if rebound is not None:
            return rebound
    changing_directory = bool(target_directory and target_directory != bot.working_dir)
    if (
        bot.workspace_state in {"migrating", "initializing", "busy"}
        and same_relay
        and not changing_directory
    ):
        raise SwitchError(409, "工作目录操作正在进行，请完成后再切换模型")
    memory_status = "unchanged"
    # 会话文件已在目标运行时上的 relay 会话：原样续用。同一实例同一目录（只换模型）全部续用。
    listed = await sessions.list_for_bot(session, bot.id)
    carried = {row.relay_session_id for row in listed}
    # 只改绑定之后还没接过来的会话（原生记录在更早的实例上）：搬会话时从那里取。
    pending = {row.relay_session_id for row in listed if sessions.rebound_of(row) is not None}
    moved_skills: list[BotSkill] = []
    # 还是原来那个目录（同一节点同一路径，或共享盘上的同一份）：换完之后旧目录照常在用，不能删。
    reused = True
    # prepare_switch 往里记：换过去之后文件已经在目标目录里的技能（增量同步的开关开着时才有）。
    notes: dict[str, Any] = {}
    requested_directory = target_directory
    target_directory = bot.working_dir
    if not same_relay or changing_directory:
        try:
            target_directory = await target_path(session, bot, target, requested_directory)
            # 会话文件在 prepare_switch 里随最后一步搬完，搬不过去的下面改为文本续接。
            # 节点中途重启（升级）时等它回来接着做，不让整次切换作废。
            with waiting_for_nodes():
                memory_status, reused, carried = await prepare_switch(
                    session,
                    bot,
                    target,
                    cipher,
                    mode=workspace_mode,
                    directory=target_directory,
                    allow_stored_memory=allow_stored_memory,
                    drain=drain,
                    cancelled=cancelled,
                    rebound=pending,
                    notes=notes,
                    # 取锁之前的现场确认说过「目标看得到同一份目录」（ready）却没能只改绑定的：
                    # 目录是同一份，没有东西可预同步。
                    presync=presync and ready is None,
                    place=place,
                )
        except ApiError as exc:
            raise SwitchError(exc.status_code, exc.message) from exc
        # 装过的都重装，包括之前重装或升级失败、仍停在失败状态的。还是原来那个目录（共享盘、
        # 同一节点）时技能代码都在，不重装。
        if not reused:
            installed = await session.scalars(
                select(BotSkill).where(
                    BotSkill.bot_id == bot.id,
                    or_(
                        BotSkill.status == "installed",
                        (BotSkill.status == "failed") & BotSkill.installed_at.is_not(None),
                    ),
                )
            )
            present = notes.get("skills_present") or set()
            for item in installed:
                if item.status == "installed" and item.skill_id in present:
                    # 文件随这次复制到了目标目录，内容与源一致：不用重装。
                    continue
                item.status = "failed"
                item.error_message = "实例已切换，原授权仍保留，请重新安装以确认目标实例代码。"
                moved_skills.append(item)
            # 换了目录所在的节点，之前装不上的原因多半不在了：连续失败次数清零，全局技能的自动
            # 重试从头算间隔，不用等满上一台节点攒下的退避。
            for item in await session.scalars(
                select(BotSkill).where(BotSkill.bot_id == bot.id, BotSkill.install_failures > 0)
            ):
                item.install_failures = 0
    old_relay_id, old_model, old_effort = bot.relay_server_id, bot.model, bot.effort_level
    old_directory = bot.working_dir
    if memory_status != "unchanged":
        bot.workspace_state, bot.workspace_error, bot.workspace_phase = "ready", None, None
        bot.workspace_operation_id, bot.workspace_deadline = None, None
        bot.workspace_target_relay_id, bot.workspace_target_dir = None, None
    bot.working_dir = target_directory
    bot.relay_server_id, bot.model = target.id, new_model
    if "env" in notes:
        # 这次看过依赖目录：没带过去的随绑定一起记下，绑在换到的实例与目录上（都带到了是 None，
        # 顺便清掉上一次的）。没看过的切换（开关关着、同一份目录、只改绑定……）不动这一列。
        bot.workspace_env_note = workspace_env.bound_note(
            notes["env"], relay_id=target.id, directory=target_directory, now=utcnow()
        )
    elif workspace_mode == "existing" and not reused and old_relay_id is not None:
        # 没有复制文件：他得知道这份目录不是刚才那份，哪些东西没跟过来。
        bot.workspace_env_note = workspace_env.bound_note(
            workspace_env.NOT_COPIED,
            relay_id=target.id,
            directory=target_directory,
            now=utcnow(),
        )
    if is_assistant(bot) and old_relay_id is not None and not reused:
        from coreman.core.assistants import retired_dirs

        # 助理换走之后旧目录没人再用：登记下来由看护进程删掉（只删带本助理标记的目录）。
        await retired_dirs.retire(
            session, bot_id=bot.id, relay_id=old_relay_id, working_dir=old_directory
        )
    if not is_assistant(bot) and not reused:
        from coreman.core.bots import stale_copies

        # 换到的目录不再是旧副本；原目录登记成旧副本：「复制当前文件」的内容都已经带到了新目录，
        # 到期瘦身、删除；「使用已有目录」的没有复制，等管理员确认。
        old_relay = await session.get(RelayServer, old_relay_id) if old_relay_id else None
        await stale_copies.moved(
            session,
            bot,
            old_relay,
            old_directory,
            copied=workspace_mode == "copy",
            now=utcnow(),
        )
    if bot.effort_level:
        # 自动换来的模型不支持 xhigh / max 时降到它支持的最高档，否则下发给 relay 的就是非法档位。
        bot.effort_level = fit_effort(new_model, bot.effort_level, catalog, target_bindings)
    # 还在后台阶段的会话先关掉：进程在旧运行时上，带着旧模型与旧凭据。
    from coreman.core.chat import background_runs

    await background_runs.close_for_bot(session, bot.id, notice="background_switched_notice")
    # 会话键都保留：带过去的原样续用，带不过去的换新会话、首轮补上原会话最近的对话。
    new_backend = backend_of(new_model, target.model_provider)
    rows = await sessions.list_for_bot(session, bot.id)
    native = sum(
        1 for row in rows if row.relay_session_id in carried and row.backend == new_backend
    )
    await sessions.carry_over(session, bot.id, backend=new_backend, keep=carried)
    if moved_skills and cipher is not None:
        await reinstall_after_switch(session, cipher, bot=bot, rows=moved_skills, actor=actor)
    await record_audit(
        session,
        action="bot.switch_relay",
        actor_id=None if automatic else actor.id,
        actor_login="auto-switch" if automatic else actor.login_name,
        target_type="bot",
        target_id=str(bot.id),
        # effort_level 一起进去：自动降档也是这次操作改的，diff_dict 只列变化的键。
        diff=diff_dict(
            {
                "working_dir": old_directory,
                "relay_server_id": str(old_relay_id) if old_relay_id else None,
                "model": old_model,
                "effort_level": old_effort,
            },
            {
                "working_dir": target_directory,
                "relay_server_id": str(target.id),
                "model": new_model,
                "effort_level": bot.effort_level,
            },
        ),
        ip=ip,
    )
    await notify_bot_changed(session, bot.id)
    return SwitchResult(
        old_relay_id,
        target.id,
        old_model,
        new_model,
        bot.effort_level,
        memory_status,
        sessions_total=len(rows),
        sessions_native=native,
    )
