"""后端会给页面的取值，与 `tests/fixtures/web_labels.json` 逐组对照。

页面用后端返回的取值拼出文案的键（`cron.status.` + 状态）。后端多一种取值、页面没跟着加文案时，
页面上显示的是英文代码或键名，两边都不会报错。这里从模型、常量和写入的地方取出真实取值，与清单
对上；`web/tests/labelContract.spec.ts` 用同一份清单确认每个取值在三种语言里都有文案。

后端改了取值这里会变红：先改清单，再按前端用例的提示补文案。清单里 `not_shown` 是页面不拿来拼
这组文案的取值；`untranslated` 是已知还没有文案、页面上显示英文代码的取值，补上后挪进 `values`。
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import sys
import textwrap
from collections.abc import Callable, Iterator
from dataclasses import fields
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, get_args, get_origin, get_type_hints

import pytest
from sqlalchemy import CheckConstraint

from coreman.api.infra_auth import INFRA_SCOPES
from coreman.api.routers import (
    announcements,
    api_tasks,
    auto_switch,
    bot_collaboration_admin,
    bots_extra,
    feishu_apps,
    infra_relay,
    knowledge,
    knowledge_edit,
    self_reminders,
    system_batches,
)
from coreman.core import pricing, usage_advice
from coreman.core.assistants import access_log, board, eligibility, gaps, owner_feedback, owner_view
from coreman.core.assistants import dispatch as assistant_dispatch
from coreman.core.assistants import settings as assistant_settings
from coreman.core.assistants.approvals import catalog as approval_catalog
from coreman.core.bots import auto_switch as switching
from coreman.core.bots import (
    evacuate,
    rebalance,
    relay_policy,
    stale_copies,
    switch_outlook,
    switch_relay,
    workspace_transfer,
    workspace_usage,
)
from coreman.core.chat import (
    alert_sources,
    dispatch,
    group_history,
    group_observe,
    human_collaboration,
)
from coreman.core.cloud_proxy import resume as cloud_resume
from coreman.core.contacts.sync import SyncStats
from coreman.core.cron import delivery as cron_delivery
from coreman.core.db import models as m
from coreman.core.db.models import WorkTask
from coreman.core.db.models.bus import TASK_KINDS
from coreman.core.db.models.platform import CAPABILITIES
from coreman.core.feishu_apps import management, registration
from coreman.core.feishu_apps import service as feishu_registration
from coreman.core.feishu_personal import permissions as feishu_permissions
from coreman.core.feishu_personal import service as feishu_personal
from coreman.core.kb import activity, chats, runner, sources, wiki
from coreman.core.oauth.server import SCOPES
from coreman.core.relay import quota
from coreman.core.runtime_nodes import common as runtime_common
from coreman.core.settings_schema import PROMPT_SETTING_KEYS, SettingsPatch
from coreman.core.systems_catalog import approved_writes, batch, work_writes
from coreman.core.wecom_bots import scan as wecom_scan
from coreman.core.wecom_bots import service as wecom_registration
from coreman.core.wecom_bots import verify as wecom_verify
from coreman.core.wecom_personal import binding as wecom_binding
from coreman.core.wecom_personal import service as wecom_personal
from coreman.core.work_tasks import (
    aftercare,
    agent_tools,
    batches,
    cascade,
    control,
    delivery,
    due,
    execute,
    expiry,
    feishu_access,
    flow,
    github_hooks,
    handover,
    lead_note,
    ledger,
    local_dev,
    patrol,
    people,
    reach,
    recover,
    retest,
    service,
    takeover,
    tiers,
    tools,
    trial_env,
    view,
    wakeups,
    watch,
)
from coreman.runtime.scheduler import cron as cron_scheduler
from coreman.runtime.scheduler import reaper
from coreman.runtime.worker import group_observe as observe_worker
from coreman.runtime.worker import relay_switch
from coreman.runtime.worker import service as worker_service
from coreman.runtime.worker.chat import finalize
from coreman.runtime.worker.chat import work as work_turn
from runtime_daemon import usage as node_usage

LABELS = Path(__file__).parents[1] / "fixtures" / "web_labels.json"
CONTRACT: dict[str, Any] = json.loads(LABELS.read_text(encoding="utf-8"))
GROUPS: dict[str, dict[str, Any]] = CONTRACT["groups"]


# ------------------------------------------------------------------ 从代码里取真实取值


def _check(model: Any, column: str) -> set[str]:
    """表上这一列的 CHECK 允许的取值：库里存得进去的就是页面可能拿到的。"""
    texts = [str(c.sqltext) for c in model.__table__.constraints if isinstance(c, CheckConstraint)]
    found = [
        listed.group(1)
        for text in texts
        if (listed := re.search(rf"\b{column} IN \(([^)]*)\)", text))
    ]
    assert len(found) == 1, f"{model.__name__}.{column} 的 CHECK 找到 {len(found)} 条"
    return set(re.findall(r"'([^']*)'", found[0]))


def _literal(owner: Any, name: str) -> set[str]:
    """字段声明的 Literal 取值（容器里、可空的都算）。"""

    def walk(hint: Any) -> Iterator[str]:
        if get_origin(hint) is Literal:
            yield from (str(v) for v in get_args(hint))
        else:
            for part in get_args(hint):
                yield from walk(part)

    return set(walk(get_type_hints(owner)[name]))


@lru_cache
def _calls(source: Any) -> tuple[tuple[str, ast.Call, ast.AST], ...]:
    """一个模块或函数里的全部调用：（被调用的名字, 调用, 所在的最外层函数）。

    有些取值没有集中声明，只在写入的地方写死。取它们就看写入时传了什么，不看行号和写法。
    """
    if isinstance(source, ModuleType):
        tree = ast.parse(Path(str(source.__file__)).read_text(encoding="utf-8"))
    else:
        tree = ast.parse(textwrap.dedent(inspect.getsource(source)))
    found = []
    for top in tree.body:
        for node in ast.walk(top):
            if isinstance(node, ast.Call):
                called = node.func
                name = called.attr if isinstance(called, ast.Attribute) else ""
                name = called.id if isinstance(called, ast.Name) else name
                found.append((name, node, top))
    return tuple(found)


def _namespace(source: Any) -> dict[str, Any]:
    return vars(source if isinstance(source, ModuleType) else sys.modules[source.__module__])


def _texts(node: ast.AST | None, names: dict[str, Any], scope: ast.AST) -> set[str]:
    """一个表达式可能是哪些写死的取值；运行时才知道的部分（参数、查询结果）不算。"""
    if isinstance(node, ast.Constant):
        return {str(node.value)} if type(node.value) in (str, int) else set()
    if isinstance(node, ast.Tuple):
        return {text for part in node.elts for text in _texts(part, names, scope)}
    if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "str":
        return {text for part in node.args for text in _texts(part, names, scope)}
    if isinstance(node, ast.IfExp):
        return _texts(node.body, names, scope) | _texts(node.orelse, names, scope)
    if isinstance(node, ast.BoolOp):
        return {text for value in node.values for text in _texts(value, names, scope)}
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        value = getattr(names.get(node.value.id), node.attr, None)
        return {value} if isinstance(value, str) else set()
    if isinstance(node, ast.Name):
        if isinstance(names.get(node.id), str):
            return {names[node.id]}
        # 先算好再传的局部变量：看它在这个函数里赋过哪些值。
        return {
            text
            for part in ast.walk(scope)
            if isinstance(part, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == node.id for t in part.targets)
            and not isinstance(part.value, ast.Name)
            for text in _texts(part.value, names, scope)
        }
    return set()


def _passed(called: str, at: int | str, *places: Any) -> set[str]:
    """这些模块或函数里调用 `called` 时，第几个（或哪个名字的）参数传过哪些字符串。"""
    found: set[str] = set()
    for place in places:
        names = _namespace(place)
        for name, call, scope in _calls(place):
            if name != called:
                continue
            if isinstance(at, int):
                node = call.args[at] if len(call.args) > at else None
            else:
                node = next((k.value for k in call.keywords if k.arg == at), None)
            found |= _texts(node, names, scope)
    return found


def _returned(function: Any) -> set[str]:
    """一个函数直接返回的字符串。"""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    names = _namespace(function)
    return {
        text
        for node in ast.walk(tree)
        if isinstance(node, ast.Return)
        for text in _texts(node.value, names, tree)
    }


def _assigned(name: str, *places: Any) -> set[str]:
    """给变量或属性 `name` 赋过的字符串（`row.outcome = "busy"`、`state = …`）。"""
    found: set[str] = set()
    for place in places:
        tree = ast.parse(textwrap.dedent(inspect.getsource(place)))
        names = _namespace(place)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                pairs = [(target, node.value)]
                if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                    pairs = list(zip(target.elts, node.value.elts, strict=True))
                for to, value in pairs:
                    if getattr(to, "attr", getattr(to, "id", None)) == name:
                        found |= _texts(value, names, tree)
    return found


def _stored(key: str, place: Any) -> set[str]:
    """返回给页面的字典里 `key` 这一项写死的字符串。"""
    tree = ast.parse(textwrap.dedent(inspect.getsource(place)))
    names = _namespace(place)
    return {
        text
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for k, value in zip(node.keys, node.values, strict=True)
        if isinstance(k, ast.Constant) and k.value == key
        for text in _texts(value, names, tree)
    }


def _one_of(function: Any) -> set[str]:
    """函数里 `x in ("a", "b")` 认的那几种取值：别的一律当作不认识。"""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    return {
        text
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare) and isinstance(node.ops[0], ast.In)
        for text in _texts(node.comparators[0], {}, tree)
    }


def _indexed(name: str, place: Any) -> set[str]:
    """`name["…"]` 用过的键。"""
    tree = ast.parse(textwrap.dedent(inspect.getsource(place)))
    return {
        text
        for node in ast.walk(tree)
        if isinstance(node, ast.Subscript) and getattr(node.value, "id", None) == name
        for text in _texts(node.slice, {}, tree)
    }


def _range(model: Any, name: str) -> set[str]:
    """整数字段允许的每一个值。"""
    schema = next(
        part for part in model.model_json_schema()["properties"][name]["anyOf"] if "maximum" in part
    )
    return {str(value) for value in range(schema["minimum"], schema["maximum"] + 1)}


def _pr_states() -> set[str]:
    url = "https://github.com/acme/shop/pull/{}"
    history = [{"stage": "pr_open", "url": url.format(n)} for n in (1, 2, 3)]
    history.append({"stage": "merged", "url": url.format(1)})
    root = WorkTask(delivery={"history": history, "closed": ["acme/shop#2"]})
    return {pr["state"] for pr in delivery.prs(root)}


SCHEDULES = (cron_scheduler, cloud_resume, human_collaboration)
STARTERS = (
    aftercare,
    agent_tools,
    batches,
    control,
    execute,
    expiry,
    feishu_access,
    flow,
    lead_note,
    patrol,
    people,
    reach,
    recover,
    retest,
    tools,
    wakeups,
    watch,
    work_turn,
)
Values = Callable[[], set[str]]

SOURCES: dict[str, Values] = {
    # 定时任务与投递
    "cron.status": lambda: _check(m.CronRun, "status"),
    "cron.trigger": lambda: _passed("CronRun", "trigger_kind", *SCHEDULES),
    "cron.delivery_error": lambda: _returned(cron_delivery.private_destination),
    "delivery.status": lambda: (
        _check(m.OutboxItem, "status") | _returned(cron_delivery.delivery_summary)
    ),
    "reminder.status": lambda: (
        _stored("status", self_reminders._out) - {"paused"}
        | _check(m.CronRun, "status") - {"failed_precheck", "incomplete"}
        | _check(m.OutboxItem, "status")
    ),
    "schedule.status": lambda: (
        _stored("status", self_reminders._out) - {"cancelled"} | _check(m.CronRun, "status")
    ),
    # 旁听、调度与协作
    "observe.speaker": lambda: _passed("Line", 2, group_observe, group_history),
    "observe.outcome": lambda: (
        set(dispatch.OUTCOMES.values())
        | _assigned("outcome", alert_sources, observe_worker, finalize)
    ),
    "observe.permission": lambda: _returned(management.scope_permission),
    "bot_help.permission": lambda: (
        _returned(management.scope_permission)
        | _assigned("permission", bot_collaboration_admin.bot_help_output)
    ),
    # 技能
    "skill.level": lambda: _check(m.Skill, "security_level"),
    "skill.status": lambda: _check(m.BotSkill, "status") | _check(m.SkillApproval, "status"),
    # 运行时、额度与切换
    "relay.health": lambda: _check(m.RelayServer, "health_status"),
    "relay.unavailable": lambda: _returned(relay_policy.backend_unavailable_reason),
    "relay.login": lambda: _one_of(infra_relay.client_metadata),
    "gateway.connection": lambda: _check(m.BotLease, "connection_state"),
    "quota.read_status": lambda: _literal(quota.Quota, "read_status"),
    "switch.tier": lambda: _passed("Candidate", "tier", switching),
    "switch.preview_tier": lambda: _returned(switch_outlook.tier_of),
    "switch.capacity": lambda: set(switching._RANK),
    "switch.trigger": lambda: _check(m.AutoSwitchEvent, "trigger"),
    "switch.outcome": lambda: _check(m.AutoSwitchEvent, "outcome"),
    "switch.pending_state": lambda: _stored("state", auto_switch.pending_out),
    "switch.mode": lambda: _literal(SettingsPatch, "auto_switch_mode"),
    "switch.sessions": lambda: _indexed("counts", switch_outlook),
    "switch.gate": lambda: {*auto_switch.GATE_KEYS, "handoff_summary"},
    "switch.bot_setting": lambda: _check(m.Bot, "auto_switch"),
    "evacuate.status": lambda: set(get_args(evacuate.Status)),
    "rebalance.reason": lambda: set(get_args(rebalance.Reason)),
    "rebalance.capacity_source": lambda: _literal(rebalance.Pool, "capacity_source"),
    # 工作目录
    "workspace.state": lambda: _assigned("workspace_state", workspace_transfer, switch_relay),
    "workspace.warning": lambda: _passed("append", 0, workspace_usage.warnings),
    "workspace.part": lambda: set(node_usage.PARTS),
    "workspace_copy.stage": lambda: _check(m.WorkspaceCopy, "stage"),
    "workspace_copy.next_step": lambda: _stored("next_step", stale_copies.listing),
    "workspace_copy.held": lambda: {*stale_copies.HELD, stale_copies.UNCOPIED},
    # 平台应用与扫码建机器人
    "app.capability": lambda: set(CAPABILITIES),
    "contact_sync.status": lambda: _check(m.ContactSyncRun, "status"),
    "contact_sync.stat": lambda: {field.name for field in fields(SyncStats)},
    "feishu_app.token_type": lambda: _one_of(management.overview),
    "feishu_app.menu_kind": lambda: _literal(feishu_apps.MenuIn, "kind"),
    "feishu_app.menu_strategy": lambda: _literal(feishu_apps.BotAbilityIn, "menu_display_strategy"),
    "feishu_app.registration_status": lambda: _check(m.FeishuAppRegistration, "status"),
    "feishu_app.registration_error": lambda: (
        _passed("_clear", 2, feishu_registration)
        | _passed("Poll", 0, registration) - {"pending", "slow_down", "succeeded"}
    ),
    "wecom_bot.provision_status": lambda: _check(m.WecomBotProvision, "status"),
    "wecom_bot.provision_error": lambda: (
        _passed("_clear", 2, wecom_registration)
        | _passed("values", "error", wecom_registration)
        | _passed("ScanError", 0, wecom_scan)
        | {f"verify_{code}" for code in _passed("VerifyError", 0, wecom_verify)}
    ),
    # 个人助理
    "assistant.accessor": lambda: _check(m.AssistantAccessLog, "actor_kind"),
    "assistant.access_action": lambda: set(access_log.ACTIONS),
    "assistant.board_group": lambda: set(board.GROUPS),
    "assistant.board_reason": lambda: set(board.REASONS),
    "assistant.board_handler": lambda: _check(m.AssistantFollowup, "handler"),
    "assistant.gap_kind": lambda: _check(m.AssistantGap, "kind"),
    "assistant.gap_fix": lambda: set(gaps.FIXES),
    "assistant.followup_category": lambda: _check(m.AssistantFollowup, "category"),
    "assistant.close_reason": lambda: set(owner_feedback.CLOSE_CODES),
    "assistant.page_author": lambda: _check(m.AssistantPage, "updated_by"),
    "assistant.message_range": lambda: _check(m.FeishuPersonalGrant, "message_range"),
    "assistant.settled_status": lambda: set(owner_view.SETTLED),
    "assistant.proxied_tool": lambda: {
        approval_catalog.SYSTEM_CALL,
        approval_catalog.CLOUD_CALL,
    },
    "assistant.dispatch_tool": lambda: {assistant_dispatch.TOOL},
    "assistant.job_status": lambda: _check(m.AssistantJob, "status"),
    "assistant.job_kind": lambda: _check(m.AssistantJob, "kind"),
    "assistant.state": lambda: _check(m.Bot, "assistant_state"),
    "assistant.cold_start": lambda: _returned(assistant_settings.cold_start_state),
    "assistant.watch_state": lambda: _check(m.AssistantWatch, "state"),
    "assistant.refusal": lambda: _returned(eligibility.refusal),
    "assistant.how_to": lambda: set(owner_view.HOW_TO),
    # 任务
    "task.status": lambda: _check(m.WorkTask, "status"),
    "task.source": lambda: _check(m.WorkTask, "source"),
    "task.priority": lambda: _check(m.WorkTask, "priority"),
    "task.run_status": lambda: _check(m.WorkTaskRun, "status"),
    "task.trigger": lambda: (
        (
            set(execute.TRIGGERS)
            | _passed("start", "trigger", *STARTERS)
            | _assigned("trigger", execute, wakeups, work_turn)
            # 叫醒、重启都先经过各自的一道转手，再传给 start。
            | _passed("_restart", "trigger", expiry, feishu_access, wakeups)
            | _passed("_redo_lost", "trigger", wakeups)
            | _passed("_wake", 3, github_hooks)
            | _passed("WorkTaskRun", "trigger", *STARTERS)
        )
        - {""}
    ),
    "task.overview_state": lambda: _assigned("state", view.overview) | _one_of(view.overview),
    "task.stalled": lambda: _assigned("kind", view.stalled_of) - {""},
    "task.aftercare": lambda: set(aftercare.KINDS),
    "task.pr_states": lambda: _pr_states(),
    "task.local_dev": lambda: {local_dev.WORKING, local_dev.READY},
    "task.follow_pick": lambda: set(aftercare.CHOICES),
    "task.follow_choice": lambda: set(aftercare.CHOICE_TEXT),
    "task.tier": lambda: set(tiers.TIERS),
    "task.model_note": lambda: {
        tiers.OBSERVED,
        tiers.PINNED,
        tiers.FLOOR,
        tiers.NO_MODEL,
        tiers.CACHE_WARM,
        tiers.BACKEND_CHANGED,
        tiers.MODEL_GONE,
        tiers.KEPT,
    },
    "task.write_status": lambda: _check(m.InteractionState, "status"),
    "task.queue_kind": lambda: set(TASK_KINDS),
    # 对话、公告、凭证与接口
    "chat.type": lambda: _check(m.InboundEvent, "chat_type"),
    "chat_log.type": lambda: _check(m.ChatLog, "chat_type"),
    "chat_log.status": lambda: _check(m.ChatLog, "status"),
    "announcement.scope": lambda: _check(m.Announcement, "scope"),
    "announcement.status": lambda: _returned(announcements.time_status),
    "credential_request.status": lambda: _check(m.CredentialRequest, "status"),
    "api_token.status": lambda: _assigned("status", api_tasks._token_out),
    "oauth.scope": lambda: set(SCOPES),
    "price.source": lambda: set(get_args(pricing.Source)),
    "prompt.segment": lambda: {key.removeprefix("prompt_") for key in PROMPT_SETTING_KEYS},
    "advice.error": lambda: _passed("AdviceError", 0, usage_advice),
    # 知识库
    "kb.chat_state": lambda: _returned(runner.chat_state) | _check(m.KnowledgeChat, "skip_reason"),
    "kb.chat_filter": lambda: _literal(knowledge.list_chats, "state"),
    "kb.item_source": lambda: _check(m.KnowledgeItem, "source_kind"),
    "kb.item_kind": lambda: _check(m.KnowledgeItem, "kind"),
    "kb.item_status": lambda: _check(m.KnowledgeItem, "status"),
    "kb.page_topic": lambda: _check(m.KnowledgePage, "topic"),
    "kb.page_visibility": lambda: _check(m.KnowledgePage, "visibility"),
    "kb.sentence_status": lambda: _check(m.KnowledgeStatement, "status"),
    "kb.sentence_action": lambda: _literal(knowledge_edit.ChangeIn, "action"),
    "kb.source": lambda: _literal(knowledge_edit.SourceIn, "to"),
    "kb.run_mode": lambda: _check(m.KnowledgeRun, "mode"),
    "kb.run_status": lambda: _check(m.KnowledgeRun, "status"),
    "kb.lint": lambda: _passed("Problem", 0, wiki, runner),
    "kb.note": lambda: (
        _passed("note", 0, activity, chats, runner, sources)
        | {f"group_skipped_{why}" for why in _check(m.KnowledgeChat, "skip_reason") | {"manual"}}
    ),
    "kb.reader_mode": lambda: _literal(knowledge.SettingsIn, "readers"),
    "kb.feedback_status": lambda: _check(m.KnowledgeFeedback, "status"),
    "kb.review": lambda: _literal(knowledge.SettingsIn, "review"),
    # 我的飞书、我的企业微信
    "my_feishu.status": lambda: (
        _passed("_clear", 1, feishu_personal)
        | _assigned("status", feishu_personal)
        | {inspect.signature(feishu_personal._clear).parameters["status"].default}
    ),
    "my_feishu.level": lambda: set(feishu_permissions.LEVELS),
    "my_wecom.level": lambda: _check(m.WecomPersonalBinding, "authorization_level"),
    "my_wecom.service": lambda: set(wecom_personal.SERVICES),
    "my_wecom.capability": lambda: {"ok", *wecom_personal.STATE_BY_ERRCODE.values()},
    "my_wecom.error": lambda: _passed("unbind", 1, wecom_personal),
    "my_wecom.scan_status": lambda: _check(m.WecomPersonalBinding, "scan_status"),
    "my_wecom.scan_error": lambda: (
        _passed("_clear", 2, wecom_binding)
        | _returned(wecom_binding._adopt) - {"bound", "retry"}
        | _assigned("scan_error", wecom_binding)
        | _passed("ScanError", 0, wecom_scan)
    ),
    # 业务系统
    "system.environment": lambda: _check(m.BusinessSystem, "environment"),
    "system.catalog_status": lambda: _check(m.SystemCatalog, "status"),
    "system.access_status": lambda: _check(m.SystemAccessRequest, "status"),
    "system.batch_phase": lambda: (
        _returned(batch.phase) | _check(m.InteractionState, "status") - {"open", "submitted"}
    ),
    "system.batch_pause": lambda: {batch.PAUSE_TRIAL, batch.PAUSE_FAILURES},
    "system.batch_item": lambda: _check(m.SystemBatchItem, "status"),
    "system.batch_filter": lambda: set(system_batches.ITEM_FILTERS),
    "system.client_scope": lambda: set(INFRA_SCOPES),
    # 成员、员工与仓库
    "user.role": lambda: _check(m.User, "role"),
    "user.status": lambda: _check(m.User, "status"),
    "user.source": lambda: _check(m.User, "source"),
    "bot.platform": lambda: _check(m.Bot, "platform"),
    "bot.verbosity": lambda: _range(SettingsPatch, "default_verbosity_level"),
    "bot.backend": lambda: set(runtime_common.BACKENDS),
    "repo_gate.kind": lambda: _check(m.RepoGate, "kind"),
}


# ------------------------------------------------------------------ 对照


def test_every_group_is_listed() -> None:
    assert set(GROUPS) == set(SOURCES)


@pytest.mark.parametrize("group", SOURCES)
def test_values_match_the_shared_list(group: str) -> None:
    listed = GROUPS[group]
    parts = [listed["values"], listed.get("not_shown", []), listed.get("untranslated", [])]
    merged = [value for part in parts for value in part]
    assert len(merged) == len(set(merged)), "同一个取值在清单里登记了两处"
    assert set(merged) == SOURCES[group]()


def test_tagged_events_are_still_recorded() -> None:
    """任务经过的类型标签按 kind 认，不认识的不打标签：后端改了名字，标签就悄悄没了。"""
    recorders = (
        *STARTERS,
        approved_writes,
        cascade,
        delivery,
        dispatch,
        due,
        handover,
        ledger,
        service,
        takeover,
        trial_env,
        work_writes,
    )
    answers = (service.SELF, service.OTHER, service._DECLINE["key"])
    recorded = (
        _passed("add_event", "kind", *recorders)
        | _passed("human_event", 3, *recorders)
        | _passed("WorkTaskEvent", "kind", *recorders)
        | _passed("_remind", 3, due)
        | _assigned("kind", execute)
        | {f"approve_{answer}" for answer in answers}
    )
    assert set(CONTRACT["event_kinds"]) - recorded == set()


def test_a_switch_job_ends_the_way_the_dialog_expects() -> None:
    """换运行时的弹框只认这几种结束状态，多出一种它会一直转下去。

    作业自己写的、中途出错与进程没了由看护写的、排队时取消的，都算。
    """
    places = (relay_switch, reaper.reap_lost_tasks, worker_service, bots_extra)
    assert _passed("finish", "status", *places) == set(CONTRACT["switch_job_ends"])
