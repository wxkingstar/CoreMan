"""后端取值与管理台文案的对照：页面用后端返回的值拼出文案条目，少一条用户就看到内部代码。

新增或改名一个取值时，要在 web/src/i18n 的三种语言里都补上文案，否则这里失败。取值取自真正
产生它的地方：库里的取值约束、后端常量与类型；没有常量的，从产生它的那段代码里取出来。
确实不会显示在页面上的，写进该组的 `skip` 并注明原因。
"""

from __future__ import annotations

import ast
import importlib
import pkgutil
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field, fields
from functools import cache
from pathlib import Path
from typing import get_args, get_type_hints

import pytest
from sqlalchemy import CheckConstraint

from coreman.api import infra_auth
from coreman.core import pricing
from coreman.core.assistants import (
    access_log,
    board,
    eligibility,
    gaps,
    message_range,
    owner_feedback,
    owner_view,
)
from coreman.core.bots import auto_switch, evacuate, rebalance
from coreman.core.chat import dispatch
from coreman.core.contacts.sync import SyncStats
from coreman.core.db import models
from coreman.core.db.base import Base
from coreman.core.db.models import bus, kb
from coreman.core.db.models.platform import CAPABILITIES
from coreman.core.feishu_apps import management
from coreman.core.feishu_personal import permissions as feishu_permissions
from coreman.core.oauth import server as oauth_server
from coreman.core.prompting.defaults import DEFAULT_VERBOSITY
from coreman.core.relay import capacity, seat_switch
from coreman.core.runtime_nodes import common as runtime_common
from coreman.core.wecom_personal import service as wecom_personal
from coreman.core.work_tasks import aftercare, execute
from tests.unit.web_i18n_support import LOCALES, text_at

PACKAGE = Path(__file__).resolve().parents[2] / "coreman"


# ---- 取值从哪来 ------------------------------------------------------------------------------


def allowed(table: str, column: str) -> set[str]:
    """库里的取值约束允许这一列写哪些值。"""
    for info in pkgutil.iter_modules(models.__path__):
        importlib.import_module(f"{models.__name__}.{info.name}")
    found: set[str] = set()
    for constraint in Base.metadata.tables[table].constraints:
        if isinstance(constraint, CheckConstraint):
            for listed in re.findall(rf"\b{column} IN \(([^)]*)\)", str(constraint.sqltext)):
                found |= set(re.findall(r"'([^']*)'", listed))
    return found


def _texts(node: ast.AST | None) -> Iterator[str]:
    """表达式可能得到的固定取值；条件本身里的字符串不算。

    取值被挪进模块常量时直接失败：这里认不出它的内容，默默跳过就等于这一项没人核对了。
    """
    if isinstance(node, ast.Constant) and type(node.value) in (str, int):
        yield str(node.value)
    elif isinstance(node, ast.IfExp):
        yield from _texts(node.body)
        yield from _texts(node.orelse)
    elif isinstance(node, ast.BoolOp):
        for one in node.values:
            yield from _texts(one)
    elif isinstance(node, ast.Name | ast.Attribute):
        name = node.id if isinstance(node, ast.Name) else node.attr
        assert not name.isupper(), f"取值改用了常量 {name}，对照表要跟着改成从这个常量取"


def _pairs(target: ast.AST, value: ast.AST | None) -> Iterator[tuple[str, ast.AST | None]]:
    if isinstance(target, ast.Tuple) and isinstance(value, ast.Tuple):
        for one, other in zip(target.elts, value.elts, strict=True):
            yield from _pairs(one, other)
    elif isinstance(target, ast.Name | ast.Attribute):
        yield target.id if isinstance(target, ast.Name) else target.attr, value


@cache
def _tree(path: str) -> ast.Module:
    return ast.parse((PACKAGE / path).read_text(encoding="utf-8"))


def _nodes(path: str, function: str | None) -> Iterator[ast.AST]:
    root: ast.AST = _tree(path)
    if function:
        root = next(
            n
            for n in ast.walk(root)
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == function
        )
    return ast.walk(root)


def returned(path: str, function: str) -> set[str]:
    """这个函数会返回的固定字符串。"""
    return {
        text
        for node in _nodes(path, function)
        if isinstance(node, ast.Return)
        for text in _texts(node.value)
    }


def assigned(path: str, name: str, function: str | None = None) -> set[str]:
    """赋给某个变量或字段的固定字符串（空串表示「没有」，不算）。"""
    return {
        text
        for node in _nodes(path, function)
        if isinstance(node, ast.Assign | ast.AnnAssign)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        for found, value in _pairs(target, node.value)
        if found == name
        for text in _texts(value)
    } - {""}


def listed(path: str, key: str, function: str) -> set[str]:
    """这个函数拼的字典里，某个键的固定字符串。"""
    return {
        text
        for node in _nodes(path, function)
        if isinstance(node, ast.Dict)
        for name, value in zip(node.keys, node.values, strict=True)
        if isinstance(name, ast.Constant) and name.value == key
        for text in _texts(value)
    }


def passed(name: str, *paths: str, position: int = 0) -> set[str]:
    """调用某个函数或方法时，第 `position` 个参数给的固定字符串。"""
    return {
        text
        for path in paths
        for node in _nodes(path, None)
        if isinstance(node, ast.Call)
        and name == getattr(node.func, "attr", getattr(node.func, "id", None))
        and len(node.args) > position
        for text in _texts(node.args[position])
    }


def keyword(name: str) -> set[str]:
    """全部后端代码里，以这个参数名传出去的固定字符串。"""
    return {
        text
        for path in PACKAGE.rglob("*.py")
        if f"{name}=" in path.read_text(encoding="utf-8")
        for text in keyword_in(str(path.relative_to(PACKAGE)), name)
    }


def keyword_in(path: str, name: str) -> set[str]:
    return {
        text
        for node in _nodes(path, None)
        if isinstance(node, ast.keyword) and node.arg == name
        for text in _texts(node.value)
    }


def under(folder: str) -> list[str]:
    return [str(p.relative_to(PACKAGE)) for p in sorted((PACKAGE / folder).glob("*.py"))]


# ---- 对照表 ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Group:
    """一组文案：`keys` 里的 `{}` 换成取值就是条目路径；`skip` 是不要求有文案的取值与原因。"""

    keys: tuple[str, ...]
    values: Callable[[], Iterable[object]]
    skip: dict[str, str] = field(default_factory=dict)


REPORTED = "现在就没有文案，已单独报为缺陷；补上文案后从这里删掉"
BOARD = "assistant.board"
SUCCEEDED_VIEW = "成功有单独的画面，不拼这组文案"
WAITING_VIEW = "等待扫码有单独的画面，不拼这组文案"

GROUPS: dict[str, Group] = {
    # 人与员工
    "用户来源": Group(
        ("users.sources.{}",), lambda: allowed("users", "source"), {"service": REPORTED}
    ),
    "用户角色": Group(("users.roles.{}",), lambda: allowed("users", "role")),
    "用户状态": Group(("users.statuses.{}",), lambda: allowed("users", "status")),
    "平台": Group(
        ("platforms.{}", "login.platforms.{}", "login.accountHint.{}"),
        lambda: allowed("bots", "platform"),
    ),
    "底座": Group(("bots.backend.{}",), lambda: runtime_common.BACKENDS),
    "员工自己的自动切换档位": Group(
        ("bots.autoSwitchOptions.{}",), lambda: allowed("bots", "auto_switch")
    ),
    "回复详细度": Group(("bots.verbosityLevels.{}",), lambda: [*DEFAULT_VERBOSITY, 4]),
    "模型单价来源": Group(("statistics.source_{}",), lambda: get_args(pricing.Source)),
    "登录失败原因": Group(
        ("login.errors.{}",),
        lambda: passed(
            "_fail",
            "api/routers/auth_feishu.py",
            "api/routers/auth_oidc.py",
            "api/routers/auth_wecom.py",
        ),
    ),
    # 运行时
    "计算分配的原因": Group(("runtimeRebalance.reasons.{}",), lambda: get_args(rebalance.Reason)),
    "计算分配的额度来源": Group(
        ("runtimeRebalance.capacitySource.{}",),
        lambda: get_args(get_type_hints(rebalance.Pool)["capacity_source"]),
    ),
    "运行时不可用原因": Group(
        ("runtimeNodes.unavailable.{}",),
        lambda: returned("core/bots/relay_policy.py", "backend_unavailable_reason"),
    ),
    "运行时登录状态": Group(
        ("runtimeNodes.login.{}",),
        lambda: get_args(get_type_hints(seat_switch.SeatState)["login"]),
    ),
    "运行时健康": Group(("relays.health.{}",), lambda: allowed("relay_servers", "health_status")),
    "长连接状态": Group(("runtime.states.{}",), lambda: allowed("bot_leases", "connection_state")),
    "自动切换的触发原因": Group(
        ("autoSwitch.triggers.{}",), lambda: allowed("auto_switch_events", "trigger")
    ),
    "自动切换的结果": Group(
        ("autoSwitch.outcomes.{}",), lambda: allowed("auto_switch_events", "outcome")
    ),
    "自动切换的层级": Group(
        ("autoSwitch.tiers.{}",),
        lambda: (
            assigned("core/bots/auto_switch.py", "tier")
            | keyword_in("core/bots/auto_switch.py", "tier")
        ),
    ),
    "自动切换的额度状态": Group(("autoSwitch.capacity.{}",), lambda: get_args(capacity.State)),
    "自动切换开关": Group(
        ("settings.autoSwitchModes.{}", "autoSwitch.modeHint.{}"), lambda: auto_switch.MODES
    ),
    "节点迁出结果": Group(("autoSwitch.evacuate.status.{}",), lambda: get_args(evacuate.Status)),
    "工作目录容量提醒": Group(
        (
            "home.space.warnings.{}",
            "workspaceFiles.usageWarnings.{}",
            "workspaceFiles.usageShort.{}",
        ),
        lambda: passed("append", "core/bots/workspace_usage.py"),
    ),
    "旧副本阶段": Group(
        ("workspaceFiles.copyStages.{}",), lambda: allowed("workspace_copies", "stage")
    ),
    "旧副本的下一步": Group(
        ("workspaceFiles.copySteps.{}",),
        lambda: listed("core/bots/stale_copies.py", "next_step", "listing"),
    ),
    "排队中的自动切换": Group(
        ("autoSwitch.pending.state.{}", "autoSwitch.pending.stateHint.{}"),
        lambda: listed("api/routers/auto_switch.py", "state", "pending_out"),
    ),
    "进行中任务的类型": Group(
        ("bots.activeDialog.kinds.{}",),
        lambda: bus.TASK_KINDS,
        dict.fromkeys(
            (
                "choice_submit",
                "credential_resume",
                "credential_deliver",
                "approval_resume",
                "relay_switch",
                "escalation_media",
                "skill_install",
                "assistant_approval_execute",
                "assistant_approval_result",
                "assistant_handover",
                "assistant_job_result",
                "assistant_compile",
                "assistant_bot_help",
                "assistant_cold_start",
                "background_control",
                "background_handback",
            ),
            REPORTED,
        ),
    ),
    "进行中任务的会话类型": Group(
        ("bots.activeDialog.{}",), lambda: allowed("inbound_events", "chat_type")
    ),
    # 对话、旁听、定时
    "对话记录状态": Group(("chatLogs.statuses.{}",), lambda: allowed("chat_logs", "status")),
    "对话记录会话类型": Group(
        ("chatLogs.chatTypes.{}",), lambda: allowed("chat_logs", "chat_type")
    ),
    "旁听与调度结果": Group(
        ("groupObserve.outcomes.{}",),
        lambda: (
            set(dispatch.OUTCOMES.values())
            | assigned("runtime/worker/group_observe.py", "outcome")
            | assigned("runtime/worker/chat/finalize.py", "outcome")
            | assigned("core/chat/alert_sources.py", "outcome")
        ),
        dict.fromkeys(
            (
                "alert_intervene",
                "would_intervene",
                "alert_duplicate",
                "dispatch_stop",
                "dispatch_status",
            ),
            REPORTED,
        ),
    ),
    "旁听里说话人的类型": Group(
        ("groupObserve.kinds.{}",),
        lambda: (
            assigned("core/chat/group_observe.py", "kind")
            | passed("Line", "core/chat/group_observe.py", position=2)
        ),
    ),
    "旁听权限": Group(
        ("groupObserve.permission.{}",),
        lambda: returned("core/feishu_apps/management.py", "scope_permission"),
    ),
    "求助权限": Group(
        ("collaboration.permission.{}",),
        lambda: (
            returned("core/feishu_apps/management.py", "scope_permission")
            | assigned("api/routers/bot_collaboration_admin.py", "permission")
        ),
        {"granted": "已开通时页面不显示提示"},
    ),
    "定时执行的触发方式": Group(
        ("cron.{}",),
        lambda: keyword("trigger_kind"),
        {"approval": REPORTED, "collaboration": REPORTED},
    ),
    "定时执行状态": Group(
        ("cron.status.{}", "selfReminders.scheduleStatus.{}"),
        lambda: allowed("cron_runs", "status"),
    ),
    "投递状态": Group(
        ("notification.status.{}", "selfReminders.status.{}"), lambda: allowed("outbox", "status")
    ),
    "投递失败原因": Group(
        ("cronDeliveryErrors.{}",),
        lambda: {
            text
            for node in _nodes("core/cron/delivery.py", "private_destination")
            if isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple)
            for text in _texts(node.value.elts[-1])
        },
    ),
    # 任务
    "任务状态": Group(("workTasks.statuses.{}",), lambda: allowed("work_tasks", "status")),
    "任务来源": Group(("workTasks.sources.{}",), lambda: allowed("work_tasks", "source")),
    "任务优先级": Group(("workTasks.priorities.{}",), lambda: allowed("work_tasks", "priority")),
    "任务开工结果": Group(
        ("workTasks.runStatuses.{}",), lambda: allowed("work_task_runs", "status")
    ),
    "任务开工的触发原因": Group(
        ("workTasks.triggers.{}",),
        lambda: execute.TRIGGERS,
        dict.fromkeys(
            (
                "patrol",
                "ci",
                "github",
                "quota",
                "retry",
                "runtime",
                "credential",
                "approved",
                "approval",
                "feishu",
                "watch",
            ),
            REPORTED,
        ),
    ),
    "任务总览的状态": Group(
        ("workTasks.overview.states.{}",),
        lambda: (
            assigned("core/work_tasks/view.py", "state", "overview")
            | {"done", "cancelled", "shadow"}
        ),
    ),
    "任务没在动的原因": Group(
        ("workTasks.overview.stalled.{}",),
        lambda: assigned("core/work_tasks/view.py", "kind", "stalled_of"),
    ),
    "交付后的安排": Group(("workTasks.overview.aftercareKinds.{}",), lambda: aftercare.KINDS),
    "任务里的写操作确认": Group(
        ("workTasks.writes.statuses.{}",), lambda: allowed("interaction_states", "status")
    ),
    "仓库上线方式": Group(("repoGates.kinds.{}",), lambda: allowed("repo_gates", "kind")),
    # 技能、业务系统、接口
    "技能状态": Group(
        ("skill.status.{}",),
        lambda: allowed("bot_skills", "status") | allowed("skill_approvals", "status"),
    ),
    "技能开放级别": Group(("skill.{}",), lambda: allowed("skills", "security_level")),
    "批量任务的阶段": Group(
        ("systemBatches.phase.{}",),
        lambda: (
            returned("core/systems_catalog/batch.py", "phase")
            | (allowed("interaction_states", "status") - {"open", "submitted"})
        ),
    ),
    "批量任务的暂停原因": Group(
        ("systemBatches.pauseReason.{}",),
        lambda: (
            assigned("core/systems_catalog/batch.py", "PAUSE_TRIAL")
            | assigned("core/systems_catalog/batch.py", "PAUSE_FAILURES")
        ),
    ),
    "批量任务每一项的状态": Group(
        ("systemBatches.itemStatus.{}",), lambda: allowed("system_batch_items", "status")
    ),
    "业务系统权限申请": Group(
        ("systemAccess.statuses.{}",), lambda: allowed("system_access_requests", "status")
    ),
    "操作目录状态": Group(
        ("infra.catalogStatus.{}",), lambda: allowed("system_catalogs", "status")
    ),
    "业务系统环境": Group(("infra.environments.{}",), lambda: allowed("systems", "environment")),
    "接口组": Group(("infra.scopeNames.{}",), lambda: infra_auth.INFRA_SCOPES),
    "令牌授权范围": Group(("apiAccess.grants.scopes.{}",), lambda: oauth_server.SCOPES),
    "令牌状态": Group(
        ("apiAccess.tokens.statuses.{}",),
        lambda: assigned("api/routers/api_tasks.py", "status", "_token_out"),
    ),
    "公告范围": Group(("announcements.scopes.{}",), lambda: allowed("announcements", "scope")),
    "公告状态": Group(
        ("announcements.statuses.{}",),
        lambda: returned("api/routers/announcements.py", "time_status"),
    ),
    "平台应用能力": Group(("apps.caps.{}",), lambda: CAPABILITIES),
    "通讯录同步状态": Group(("apps.runStatus.{}",), lambda: allowed("contact_sync_runs", "status")),
    "通讯录同步统计": Group(("apps.stats.{}",), lambda: [f.name for f in fields(SyncStats)]),
    # 飞书、企业微信
    "飞书扫码建应用的状态": Group(
        ("feishuApp.registrationStatus.{}",),
        lambda: allowed("feishu_app_registrations", "status"),
        {"pending": WAITING_VIEW, "succeeded": SUCCEEDED_VIEW, "consumed": SUCCEEDED_VIEW},
    ),
    "飞书扫码建应用的错误": Group(
        ("feishuApp.registrationError.{}",),
        lambda: (
            passed("_clear", "core/feishu_apps/service.py", position=2)
            | passed("Poll", "core/feishu_apps/registration.py")
        ),
        {
            "pending": "还在等，不是错误",
            "slow_down": "还在等，不是错误",
            "succeeded": SUCCEEDED_VIEW,
        },
    ),
    "飞书菜单类型": Group(("feishuApp.menuKinds.{}",), lambda: management.MENU_TYPES),
    "飞书菜单类型的说明": Group(
        ("feishuApp.menuKindHints.{}",),
        lambda: management.MENU_TYPES,
        {"link": "显示的是网址输入框", "event": "显示的是事件标识输入框"},
    ),
    "企业微信扫码建机器人的状态": Group(
        ("wecomBot.provisionStatus.{}",),
        lambda: allowed("wecom_bot_provisions", "status"),
        {"pending": WAITING_VIEW, "succeeded": SUCCEEDED_VIEW, "consumed": SUCCEEDED_VIEW},
    ),
    "企业微信扫码建机器人的错误": Group(
        ("wecomBot.provisionError.{}",),
        lambda: (
            passed("_clear", "core/wecom_bots/service.py", position=2)
            | keyword_in("core/wecom_bots/service.py", "error")
            | passed("ScanError", "core/wecom_bots/scan.py")
            | {f"verify_{c}" for c in passed("VerifyError", "core/wecom_bots/verify.py")}
        ),
    ),
    "企业微信绑定失效的原因": Group(
        ("myWecom.errors.{}",),
        lambda: passed("unbind", "core/wecom_personal/service.py", position=1),
    ),
    "企业微信扫码绑定的错误": Group(
        ("myWecom.scan.error.{}",),
        lambda: (
            passed("_clear", "core/wecom_personal/binding.py", position=2)
            | assigned("core/wecom_personal/binding.py", "scan_error")
            | returned("core/wecom_personal/binding.py", "_adopt")
            | passed("ScanError", "core/wecom_bots/scan.py")
        ),
        {"bound": SUCCEEDED_VIEW, "retry": "还在重试，不是错误"},
    ),
    "企业微信能力状态": Group(
        ("myWecom.states.{}",), lambda: {"ok", *wecom_personal.STATE_BY_ERRCODE.values()}
    ),
    "企业微信授权档位": Group(
        ("myWecom.levels.{}", "myWecom.capabilityHints.{}"),
        lambda: allowed("wecom_personal_bindings", "authorization_level"),
    ),
    "企业微信服务": Group(("myWecom.services.{}",), lambda: wecom_personal.SERVICES),
    "飞书个人授权档位": Group(
        ("myFeishu.levels.{}", "myFeishu.capabilityHints.{}"),
        lambda: {"legacy_readonly", *feishu_permissions.LEVELS},
    ),
    "飞书个人授权状态": Group(
        ("myFeishu.status.{}",),
        lambda: (
            assigned("core/feishu_personal/service.py", "status")
            | passed("_clear", "core/feishu_personal/service.py", position=1)
            | keyword_in("core/feishu_personal/service.py", "status")
            | listed("api/routers/feishu_personal.py", "status", "authorizations")
        ),
    ),
    "凭证表单已关闭的原因": Group(
        ("credentialRequest.closed.{}",),
        lambda: allowed("credential_requests", "status"),
        {"open": "还能填，显示的是表单"},
    ),
    # 知识库
    "知识条目状态": Group(
        ("knowledge.items.statuses.{}",), lambda: allowed("knowledge_items", "status")
    ),
    "知识条目种类": Group(
        ("knowledge.items.kinds.{}",), lambda: allowed("knowledge_items", "kind")
    ),
    "知识条目来源": Group(
        ("knowledge.items.sources.{}",), lambda: allowed("knowledge_items", "source_kind")
    ),
    "知识整理方式": Group(("knowledge.runs.modes.{}",), lambda: allowed("knowledge_runs", "mode")),
    "知识整理结果": Group(
        ("knowledge.runs.statuses.{}",), lambda: allowed("knowledge_runs", "status")
    ),
    "知识库体检问题": Group(
        ("knowledge.runs.lintKinds.{}",), lambda: passed("Problem", *under("core/kb"))
    ),
    "知识整理提示": Group(
        ("knowledge.runs.noteKinds.{}",),
        lambda: (
            passed("note", *under("core/kb"))
            | {f"group_skipped_{reason}" for reason in kb.KNOWLEDGE_CHAT_SKIPS}
        ),
    ),
    "知识库群状态": Group(
        ("knowledge.chats.states.{}",),
        lambda: {"manual", "scanning", *kb.KNOWLEDGE_CHAT_SKIPS},
    ),
    # 个人助理
    "助理开通状态": Group(
        ("assistant.overview.states.{}",), lambda: allowed("bots", "assistant_state")
    ),
    "助理冷启动": Group(
        ("assistant.overview.coldStartStates.{}",),
        lambda: returned("core/assistants/settings.py", "cold_start_state"),
    ),
    "助理值守状态": Group(
        ("assistant.overview.watchStates.{}",), lambda: allowed("assistant_watch", "state")
    ),
    "助理开通不了的原因": Group(("assistant.empty.reasons.{}",), lambda: eligibility.REASONS),
    "助理怎么开通": Group(("assistant.empty.steps.{}",), lambda: owner_view.HOW_TO),
    "事项分组": Group(
        tuple(f"{BOARD}.{part}.{{}}" for part in ("groups", "empty", "gapsHeading", "decisions"))
        + tuple(f"{BOARD}.help.{{}}.{part}" for part in ("what", "when", "todo", "short")),
        lambda: board.GROUPS,
    ),
    "事项原因": Group((f"{BOARD}.reasons.{{}}", f"{BOARD}.reasonTips.{{}}"), lambda: board.REASONS),
    "事项由谁在办": Group(
        (f"{BOARD}.handler.{{}}",), lambda: allowed("assistant_followups", "handler")
    ),
    "缺口种类": Group((f"{BOARD}.gap.kinds.{{}}",), lambda: allowed("assistant_gaps", "kind")),
    "缺口怎么开通": Group((f"{BOARD}.gap.fixes.{{}}",), lambda: gaps.FIXES),
    "审批单的结果": Group(("assistant.recent.statuses.{}",), lambda: owner_view.SETTLED),
    "子任务状态": Group(
        ("assistant.jobs.statuses.{}",), lambda: allowed("assistant_jobs", "status")
    ),
    "跟进分类": Group(
        ("assistant.followups.categories.{}",),
        lambda: allowed("assistant_followups", "category"),
    ),
    "跟进关闭原因": Group(
        ("assistant.actions.close.reasons.{}", "assistant.actions.close.descriptions.{}"),
        lambda: owner_feedback.CLOSE_CODES,
    ),
    "笔记作者": Group(
        ("assistant.notes.authors.{}",), lambda: allowed("assistant_pages", "updated_by")
    ),
    "助理读消息的范围": Group(("assistant.settings.ranges.{}",), lambda: message_range.TITLES),
    "助理可用的扩展种类": Group(
        ("assistant.extensions.kind.{}",),
        lambda: listed("api/routers/assistant_extensions.py", "kind", "catalog"),
    ),
    "访问记录里的人": Group(
        ("assistant.settings.accessWho.{}",),
        lambda: allowed("assistant_access_log", "actor_kind"),
    ),
    "访问记录里的动作": Group(
        ("assistant.settings.accessActions.{}",),
        lambda: [action.replace(".", "_") for action in access_log.ACTIONS],
    ),
}


@pytest.mark.parametrize(
    "name", GROUPS, ids=[g.keys[0].replace(".{}", "") for g in GROUPS.values()]
)
def test_every_backend_value_has_text_in_all_languages(name: str) -> None:
    group = GROUPS[name]
    values = {str(value) for value in group.values()}
    assert values, f"「{name}」没有取到任何后端取值，取值来源可能改了位置"
    missing = [
        f"{locale}: {key.format(value)}"
        for value in sorted(values - group.skip.keys())
        for key in group.keys
        for locale in LOCALES
        if not text_at(locale, key.format(value))
    ]
    assert not missing, f"「{name}」有取值没有文案：{missing}"
