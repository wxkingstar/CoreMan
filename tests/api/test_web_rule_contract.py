"""上下限、筛选参数与错误应答，与 `tests/fixtures/web_rules.json` 对照，后端这一侧。

管理台把后端的规则又写了一遍：输入框的上下限、列表页的筛选参数名、每页条数、按错误码决定怎么
提示。两边各写一份，后端对不认识的查询参数又不报错，改了一边不会有人发现。这里用真实的校验、
接口与应答核对清单；`web/tests/ruleContract.spec.ts` 打开真实页面核对同一份清单。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.pagination import PageParams
from coreman.api.routers import (
    announcements,
    api_tasks,
    batch_alert,
    bots,
    cron_jobs,
    knowledge,
    runtime_nodes,
    work_tasks,
)
from coreman.api.routers import infrastructure_admin as systems
from coreman.core.assistants import access_requests, followups, notes, owner_feedback
from coreman.core.assistants import settings as assistant_settings
from coreman.core.db.models import User
from coreman.core.personal_credentials import policy
from coreman.core.settings_schema import SettingsPatch
from coreman.core.work_tasks import service
from tests.api.conftest import login_existing
from tests.api.my_assistant_helpers import URL as ASSISTANT
from tests.api.my_assistant_helpers import owned
from tests.api.test_bots import _bot_body
from tests.api.test_platform_apps import ASSISTANT_BODY, BODY, _standard_bot_on
from tests.fakes.archives import pack
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import seed_bot

RULES = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures" / "web_rules.json").read_text("utf-8")
)
Accepts = Callable[[Any], bool]


def _field(model: type[BaseModel], name: str) -> Accepts:
    """这个值能不能过请求模型里这一项的校验；没给的其它必填项不算。"""

    def accepts(value: Any) -> bool:
        try:
            model.model_validate({name: value})
        except ValidationError as exc:
            return not any(error["loc"][0] == name for error in exc.errors())
        return True

    return accepts


def _allowed(check: Callable[[Any], Any]) -> Accepts:
    def accepts(value: Any) -> bool:
        try:
            check(value)
        except Exception as exc:
            # 只认业务自己的拒绝；写错参数之类的不能当成「超出上限」。
            assert not isinstance(exc, TypeError | AttributeError | KeyError), exc
            return False
        return True

    return accepts


def _all(*checks: Accepts) -> Accepts:
    """先后两道校验（请求模型一道、业务代码一道）：都放行才算收。"""
    return lambda value: all(check(value) for check in checks)


def _each(*checks: Accepts) -> Accepts:
    """新建、修改各有一份校验：必须收得一样，只放宽或收紧其中一份就算不一致。"""

    def accepts(value: Any) -> bool:
        said = {check(value) for check in checks}
        assert len(said) == 1, f"几份校验对 {str(value)[:20]} 的结论不一样"
        return said.pop()

    return accepts


def _note(text: str) -> None:
    option = {"key": "a", "label": "A"}
    item = {"key": "q1", "question": "Q", "options": [option], "recommended": "a"}
    service.items_answer({"items": [item]}, None, {"q1": text})


def _ca_size(text: str) -> bool:
    """证书大小够不够格：不是证书的内容也会被拒，只看是不是嫌大。"""
    try:
        runtime_nodes.InstallOptions(ca_pem=text)
    except ValidationError as exc:
        [error] = exc.errors()
        return error["type"] != "string_too_long" and "不能超过" not in error["msg"]
    raise AssertionError("不是证书的内容被接受了")


def _credential(text: str) -> None:
    policy.clean_values([{"key": "TOKEN"}], {"TOKEN": text})


def _prompts(value: str) -> bool:
    names = [name for name in SettingsPatch.model_fields if name.startswith("prompt_")]
    accepted = {_field(SettingsPatch, name)(value) for name in names}
    assert len(accepted) == 1, "各段提示词的上限不一样，页面上只写了一个"
    return accepted.pop()


LIMITS: dict[str, Accepts] = {
    "assistant.node_concurrency": _field(SettingsPatch, "assistant_node_concurrency"),
    "assistant.daily_turn_budget": _field(SettingsPatch, "assistant_daily_turn_budget"),
    "batch_alert.threshold": _field(batch_alert.BatchAlertIn, "threshold"),
    "bot.turn_seconds": _each(
        _field(bots.BotIn, "sse_timeout_seconds"), _field(bots.BotPatch, "sse_timeout_seconds")
    ),
    "cron.name": _field(cron_jobs.CronIn, "name"),
    "cron.prompt": _field(cron_jobs.CronIn, "prompt"),
    "cron.system_prompt": _field(cron_jobs.CronIn, "system_prompt"),
    "cron.precheck_script": _field(cron_jobs.CronIn, "precheck_script"),
    "task.title": _all(
        _field(work_tasks.CreateIn, "title"),
        _allowed(lambda v: service._require(v, "标题", service.TITLE_MAX)),
    ),
    "task.summary": _all(
        _field(work_tasks.CreateIn, "summary"),
        _allowed(lambda v: service._require(v, "一句话说明", service.SUMMARY_MAX)),
    ),
    "task.brief": _field(work_tasks.CreateIn, "brief"),
    "task.answer": _field(work_tasks.AnswerIn, "text"),
    "task.item_note": _allowed(_note),
    "assistant.digest_times": _allowed(assistant_settings._digest_times),
    "announcement.content": _field(announcements.AnnouncementIn, "content"),
    "note.path": _allowed(notes.normalize),
    "note.title": lambda v: len(v) <= notes.MAX_TITLE_CHARS,
    "note.summary": lambda v: len(v) <= notes.MAX_SUMMARY_CHARS,
    "followup.title": _allowed(followups._title),
    "followup.supplement": _allowed(owner_feedback._note),
    "gap.reason": _allowed(access_requests.clean_reason),
    "credential.value": _allowed(_credential),
    "knowledge.hour": _field(knowledge.SettingsIn, "hour"),
    "knowledge.quota_7d": _field(knowledge.SettingsIn, "quota_7d"),
    "knowledge.quota_5h": _field(knowledge.SettingsIn, "quota_5h"),
    "node.name": _each(
        _field(runtime_nodes.InstallIn, "name"), _field(runtime_nodes.NodePatch, "name")
    ),
    "node.workspace_root": lambda v: _each(
        _field(runtime_nodes.InstallIn, "workspace_root"),
        _field(runtime_nodes.NodePatch, "workspace_root"),
    )("/" + v[1:]),
    "node.max_concurrent": _field(runtime_nodes.InstallOptions, "max_concurrent"),
    "node.ca_pem": _ca_size,
    "token.name": _field(api_tasks.TokenIn, "name"),
    "token.days": _field(api_tasks.TokenIn, "days"),
    "settings.prompt": _prompts,
    **{
        f"settings.{name}": _field(SettingsPatch, name)
        for name in (
            "session_ttl_hours",
            "max_concurrent_tasks",
            "fast_lane_slots",
            "group_observe_threshold",
            "group_observe_quiet_seconds",
            "group_observe_max_wait_seconds",
            "group_observe_bot_streak_limit",
            "busy_confirm_minutes",
        )
    },
    **{f"system.{name}": _field(systems.SystemIn, name) for name in systems.PROXY_LIMITS},
}


def test_every_limit_is_checked_against_the_backend() -> None:
    assert sorted(LIMITS) == sorted(RULES["limits"])


@pytest.mark.parametrize("name", sorted(LIMITS))
def test_limits_match_the_shared_list(name: str) -> None:
    limit, accepts = RULES["limits"][name], LIMITS[name]
    if "min" in limit:
        inside, outside = [limit["min"], limit["max"]], [limit["min"] - 1, limit["max"] + 1]
    elif "max_items" in limit:
        times = [f"{hour:02d}:00" for hour in range(24)]
        inside, outside = [times[: limit["max_items"]]], [times[: limit["max_items"] + 1]]
    else:
        size = limit.get("max_length") or limit["max_bytes"]
        inside, outside = ["x" * size], ["x" * (size + 1)]
    assert [value for value in inside if not accepts(value)] == []
    # 页面故意收得比后端紧的（narrower）只要求后端都收。
    if not limit.get("narrower"):
        assert [value for value in outside if accepts(value)] == []


@pytest.mark.parametrize("name", sorted(RULES["requests"]))
async def test_filters_are_understood(
    admin_client: httpx.AsyncClient, app: FastAPI, name: str
) -> None:
    """后端对不认识的查询参数不报错，直接返回没筛过的结果：参数名必须是接口声明过的。"""
    request = RULES["requests"][name]
    template, declared = _declared(app, request["path"])
    assert set(request["query"]) <= declared, template
    response = await admin_client.get(request["path"], params=request["query"])
    # 样例里的员工、批次不存在时是 404；422 说明参数的取值或范围接口不收。
    assert response.status_code in (200, 404), response.text


def _declared(app: FastAPI, path: str) -> tuple[str, set[str]]:
    schema = app.openapi()["paths"]
    parts = path.split("/")
    for template, operations in schema.items():
        names = template.split("/")
        if "get" in operations and len(names) == len(parts):
            # 固定的路径先于带参数的登记，和真实匹配的先后一致。
            if all(a == b or a.startswith("{") for a, b in zip(names, parts, strict=True)):
                found = operations["get"].get("parameters", [])
                return template, {p["name"] for p in found if p["in"] == "query"}
    raise AssertionError(f"没有这个接口：GET {path}")


def test_choices_match_the_shared_list(app: FastAPI) -> None:
    """页面上固定的几个选项：与接口声明的取值一个不多、一个不少。"""
    spec = app.openapi()

    def query(path: str, name: str) -> list[str]:
        found = spec["paths"][path]["get"]["parameters"]
        return next(p["schema"]["enum"] for p in found if p["name"] == name)

    def bot(name: str) -> list[str]:
        """新建与修改收的取值要一样；修改时可以不给，所以是「枚举或空」。"""
        sides = []
        for model in ("BotIn", "BotPatch"):
            field = spec["components"]["schemas"][model]["properties"].get(name)
            if field is not None:
                sides.append(
                    next(p["enum"] for p in [field, *field.get("anyOf", [])] if "enum" in p)
                )
        assert all(sorted(side) == sorted(sides[0]) for side in sides), name
        return sides[0]

    declared = {
        "bots.scope": query("/api/admin/bots", "scope"),
        "work_tasks.view": query("/api/admin/work-tasks", "view"),
        "system_access.status": query("/api/admin/system-access-requests", "status"),
        "bot.group_observe": bot("group_observe"),
        "bot.effort_level": bot("effort_level"),
    }
    assert {name: sorted(values) for name, values in declared.items()} == RULES["choices"]


async def test_statistics_accept_every_time_zone_of_the_page(
    admin_client: httpx.AsyncClient,
) -> None:
    sample = RULES["requests"]["statistics"]
    for zone in RULES["timezones"]:
        response = await admin_client.get(
            sample["path"], params={**sample["query"], "timezone": zone}
        )
        assert response.status_code == 200, response.text


async def test_the_page_size_cap_and_envelope(admin_client: httpx.AsyncClient) -> None:
    """页面上写死的每页条数最大就是这个数；后端收得更紧时这些页面会一起打不开。"""
    top = RULES["max_per_page"]
    for path in ("/api/admin/bots", "/api/admin/users", "/api/admin/audit-logs"):
        full = await admin_client.get(path, params={"page": 1, "per_page": top})
        assert full.status_code == 200, full.text
        data = full.json()["data"]
        assert {"items", "total", "page", "per_page"} <= set(data)
        assert (data["page"], data["per_page"]) == (1, top)
        for bad in ({"per_page": top + 1}, {"page": 0}):
            assert (await admin_client.get(path, params=bad)).status_code == 422
    assert PageParams(page=3, per_page=20).offset == 40


def _refusal(response: httpx.Response) -> dict[str, Any]:
    return {"status": response.status_code, **response.json()}


def _matches(name: str, response: httpx.Response) -> None:
    """页面用例拿清单里的应答当后端返回：必须和真实应答一字不差。"""
    assert _refusal(response) == RULES["refusals"][name]


async def test_bot_refusals(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session, model="claude-sonnet-5-6")
    target = await add_node_relay(db_session, name="target")
    await db_session.commit()
    owner = await db_session.get(User, bot.created_by)
    assert owner is not None
    owner.role = "platform_admin"
    await db_session.commit()
    await login_existing(client, db_session, owner)
    page = f"/api/admin/bots/{bot.id}"
    stale, fresh = {"If-Match": f'"{bot.version + 5}"'}, {"If-Match": f'"{bot.version}"'}
    _matches("version_conflict", await client.patch(page, json={"name": "新名字"}, headers=stale))

    switch, body = f"{page}/switch-relay?background=true", {"relay_server_id": str(target.id)}
    _matches("version_conflict", await client.post(switch, json=body, headers=stale))
    assert (await client.post(switch, json=body, headers=fresh)).status_code == 202
    _matches("switch_running", await client.post(switch, json=body, headers=fresh))

    dry_run = "/api/admin/bots?dry_run=true"
    taken = _bot_body(bot_key=bot.bot_key)
    _matches("bot_key_taken", await client.post(dry_run, json=taken))
    placed = _bot_body(
        bot_key="demo", relay_server_id=str(target.id), working_dir="/data/skills/demo"
    )
    created = await client.post("/api/admin/bots", json=placed)
    assert created.status_code == 201, created.text
    inside = {**placed, "bot_key": "other", "working_dir": "/data/skills/demo/inner"}
    _matches("directory_taken", await client.post(dry_run, json=inside))
    invalid = _bot_body(bot_key="third", name="", env_vars={"bad-key": "v"}, sse_timeout_seconds=10)
    _matches("bot_invalid", await client.post(dry_run, json=invalid))


async def test_platform_app_refusals(
    admin_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    made = (await admin_client.post("/api/admin/platform-apps", json=BODY)).json()["data"]
    page = f"/api/admin/platform-apps/{made['id']}"
    stale = await admin_client.put(page, json=BODY, headers={"If-Match": '"9"'})
    _matches("version_conflict", stale)
    await _standard_bot_on(db_session, "cli_example")
    used = await admin_client.post("/api/admin/platform-apps", json=ASSISTANT_BODY)
    _matches("app_taken", used)


@pytest.mark.usefixtures("assistant_master")
async def test_assistant_refusals(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    await owned(client, db_session)
    page, body = f"{ASSISTANT}/notes/page", {"path": "demo", "body": "x"}
    assert (await client.put(page, json=body)).status_code == 200
    _matches("note_conflict", await client.put(page, json={**body, "version": 9}))
    _matches("note_exists", await client.put(page, json={**body, "version": 0}))
    # 标题与摘要的上限在写入时检查，不在请求模型里：用清单里的上限真的写一次。
    for field in ("title", "summary"):
        size = RULES["limits"][f"note.{field}"]["max_length"]
        for length, status in ((size, 200), (size + 1, 422)):
            sent = {"path": f"{field}-{length}", "body": "x", field: "x" * length}
            assert (await client.put(page, json=sent)).status_code == status, (field, length)
    changed = await client.post(
        f"{ASSISTANT}/import",
        files={"archive": ("notes.zip", pack({"a.md": "x"}), "application/zip")},
        data={"dry_run": "false", "expect": "0" * 64},
    )
    _matches("import_changed", changed)


async def test_task_and_session_refusals(
    client: httpx.AsyncClient, admin_client: httpx.AsyncClient
) -> None:
    tasks = "/api/admin/work-tasks"
    _matches("task_missing", await admin_client.get(f"{tasks}/T-99999"))
    # 搜索框没有长度限制：超过 100 字由后端拒绝，页面照原因提示。
    assert (await admin_client.get(tasks, params={"q": "x" * 100})).status_code == 200
    _matches("task_query_long", await admin_client.get(tasks, params={"q": "x" * 101}))
    admin_client.cookies.clear()
    _matches("signed_out", await client.get("/api/admin/bots"))
