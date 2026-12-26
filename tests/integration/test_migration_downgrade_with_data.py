"""带着数据降级：旧版本不认识的内容按每个迁移写明的办法改写、停用或删掉，其余的行原样留着。

放一次数据、一路降下来，每到一个会改写数据的迁移就记下结果，用例逐条核对。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from alembic import command
from alembic.script import ScriptDirectory
from sqlalchemy import Connection
from sqlalchemy.exc import IntegrityError

from tests.conftest import alembic_config
from tests.integration.migration_helpers import (
    Rows,
    query,
    scratch_database,
    sync_engine,
)

# 造数按这个版本的表结构写。要覆盖更新的迁移时，把它挪到那个迁移，并补上对应的数据。
TOP = "0229"
# 0212、0213 有意让约束拦住降级，见本文件最后一条用例；一路往下降时不放这两种数据。
REFUSED = ("sand", "browser_file")
KINDS = [
    "choice",
    "relay_switch",
    "session_switch",
    "self_reminder",
    "personal_schedule",
    "feishu_group_write",
    "systems_write",
    "cloud_write",
    "assistant_write",
    "systems_batch",
    "member_write",
    "work_task_create",
    "work_task_group_dissolve",
]
BATCH = uuid.uuid4()
DOCS = "https://docs.example.com/openapi.json"


def _seed(conn: Connection) -> None:
    rows = Rows(conn)
    rows.populate(skip=REFUSED)
    for trigger in ("limit_hit", "dispatcher_request", "seat_paused", "node_offline"):
        rows.add("auto_switch_events", trigger=trigger, error="walk")
    for name, values in {
        "todo": {"status": "todo", "source": "system"},
        "in_progress": {"status": "in_progress", "source": "chat"},
        "queued": {"status": "waiting", "waiting_on": {"kind": "queue"}, "source": "api"},
        "asked": {"status": "waiting", "waiting_on": {"kind": "human"}},
        "waiting": {"status": "waiting"},
        "review": {"status": "review"},
        "done": {"status": "done"},
    }.items():
        rows.add("work_tasks", title=f"walk-{name}", platform="wecom", chat_id="group", **values)
    rows.add("work_tasks", title="walk-page", status="todo", platform=None, chat_id=None)
    for status in ("waiting", "failed"):
        rows.add("work_task_runs", status=status, outcome=f"walk-{status}")
    for chat in (None, "oc_demo"):
        rows.add("api_client_group_routes", chat_id=chat)
    for value in ("none", "group"):
        rows.made.clear()
        rows.add("feishu_personal_grants", message_range=value, tenant_key=f"walk-{value}")
    rows.made.clear()
    for value in ("same_model", "off"):
        rows.add("bots", bot_key=f"switch-{value}", auto_switch=value)
    for status in ("incomplete", "failed"):
        rows.add("cron_jobs", name=f"walk-{status}", last_status=status)
        rows.add("cron_runs", status=status, job_name=f"walk-{status}")
    for mode in ("ai", "self_reminder", "personal_ai"):
        rows.add("cron_jobs", name=f"mode-{mode}", execution_mode=mode)
    for kind in KINDS:
        rows.add("interaction_states", kind=kind, scope_key="walk")
    for key in (
        "onboarding_completed_at",
        "knowledge.cursor.cron",
        "knowledge.cursor.usage",
        "knowledge.cursor.group",
    ):
        rows.add("settings", key=key, value={})
    for source in ("group", "cron", "usage"):
        rows.add("knowledge_items", source_kind=source, topic="walk")
    client = rows.add("api_clients")["app_key"]
    rows.add("api_tasks", prompt="walk-client", client_key=client)
    rows.add("api_tasks", prompt="walk-token")
    for code in ("origin_recalled", "talked"):
        rows.add("assistant_followups", title_enc=f"walk-{code}", close_code=code)
    for kind in ("message", "owner_said"):
        rows.add("assistant_inbox", kind=kind, chat_id="walk")
    for tool, values in {
        # 合单的第一项用自己的编号当批次号，审批系统只认得它。
        "first": {"id": BATCH, "batch_id": BATCH, "status": "approved"},
        "second": {"batch_id": BATCH, "status": "approved"},
        "third": {"batch_id": BATCH, "status": "pending"},
        "finished": {"batch_id": BATCH, "status": "executed"},
        "alone": {"batch_id": None, "status": "approved"},
    }.items():
        rows.add("assistant_approvals", tool=f"walk-{tool}", **values)
    for budget in (20000, 1500, None):
        rows.made.clear()
        rows.add("assistant_settings", daily_turn_budget=budget, open_id=f"walk-{budget}")
    for status in ("approved", "awaiting_auth", "resumed"):
        rows.add("feishu_doc_consents", status=status, chat_id=f"walk-{status}")
    for source in ("manual", "service"):
        rows.add("users", login_name=f"walk-{source}", source=source)
    rows.made.clear()  # 服务账号登录不了，后面的行都不会是它建的
    for visibility in ("admins", "private"):
        rows.add("runtime_nodes", name=f"walk-{visibility}", visibility=visibility)
        rows.add("relay_servers", name=f"walk-{visibility}", visibility=visibility)
        rows.add("runtime_install_links", name=f"walk-{visibility}", visibility=visibility)
    rows.add("runtime_nodes", name="node")  # 一个节点每种后端各一个运行时
    # 这一列可空、默认 host：两种都放。
    rows.add("relay_servers", name="node-claude", model_provider="claude")
    rows.add("relay_servers", name="node-codex", model_provider="codex", runtime_env=None)
    rows.add(
        "relay_servers",
        name="node-legacy",
        host="192.0.2.10",
        clawrelay_port=50123,
        runtime_env="chroot",
    )
    for delivery in ("env", "proxy", "mcp"):
        rows.add("systems", key=f"walk_{delivery}", token_delivery=delivery, openapi_url=DOCS)
    for purpose in ("chat", "catalog", "proxy"):
        rows.add("business_token_issues", purpose=purpose, audience="walk")
    for outcome in ("proposed", "confirmed_ok", "confirmed_http_error", "denied"):
        rows.add("cloud_calls", action=f"walk-{outcome}", outcome=outcome)
    for name, code in (("bare", None), ("coded", "upstream")):
        rows.add("chat_logs", status="running", session_key=f"walk-{name}", error_code=code)
    rows.add("chat_logs", status="success", session_key="walk-finished")
    rows.add(
        "bot_collaboration_routes", chat_id="walk", setup={"partner_id": "x", "status": "ready"}
    )
    rows.add("bots", bot_key="member-plain")
    for state in ("active", "provisioning", "deprovisioning", "deprovisioned", None):
        rows.made.clear()
        rows.add(
            "bots",
            bot_key=f"member-{state or 'unset'}",
            kind="assistant",
            assistant_state=state,
        )


def _kinds(*gone: str) -> tuple[str, set[str]]:
    sql = "SELECT kind FROM interaction_states WHERE scope_key = 'walk'"
    return sql, {kind for kind in KINDS if kind not in gone}


TRIGGERS = "SELECT trigger FROM auto_switch_events WHERE error = 'walk'"
SOURCES = (
    "SELECT title, source FROM work_tasks"
    " WHERE title IN ('walk-todo', 'walk-in_progress', 'walk-queued')"
)
MEMBERS = "SELECT bot_key, enabled FROM bots WHERE bot_key LIKE 'member-%'"
# （撤掉哪个迁移, 查什么, 应当看到什么）：集合核对剩下哪些行，字典核对改写成了什么。
STEPS: list[tuple[str, str, set[Any] | dict[Any, Any]]] = [
    ("0225", TRIGGERS, {"limit_hit", "dispatcher_request", "seat_paused"}),
    ("0223", SOURCES, {"walk-todo": "web", "walk-in_progress": "chat", "walk-queued": "api"}),
    (
        "0218",
        "SELECT chat_id FROM api_client_group_routes WHERE chat_id IS NULL OR chat_id = 'oc_demo'",
        {"oc_demo"},
    ),
    (
        "0203",
        "SELECT tenant_key, message_range FROM feishu_personal_grants"
        " WHERE tenant_key LIKE 'walk-%'",
        {"walk-none": "all", "walk-group": "group"},
    ),
    ("0195", TRIGGERS, {"limit_hit", "dispatcher_request"}),
    ("0191", TRIGGERS, {"limit_hit"}),
    (
        "0188",
        "SELECT bot_key, auto_switch FROM bots WHERE bot_key LIKE 'switch-%'",
        {"switch-same_model": "seat_only", "switch-off": "off"},
    ),
    (
        "0183",
        "SELECT job_name, status FROM cron_runs WHERE job_name LIKE 'walk-%'",
        {"walk-incomplete": "success", "walk-failed": "failed"},
    ),
    (
        "0183",
        "SELECT name, last_status FROM cron_jobs WHERE name LIKE 'walk-%'",
        {"walk-incomplete": "success", "walk-failed": "failed"},
    ),
    ("0180", *_kinds("work_task_group_dissolve")),
    (
        "0179",
        "SELECT key FROM settings WHERE key LIKE 'knowledge.%' OR key LIKE 'onboarding%'",
        {"knowledge.cursor.cron", "knowledge.cursor.usage", "knowledge.cursor.group"},
    ),
    ("0148", "SELECT source_kind FROM knowledge_items WHERE topic = 'walk'", {"group"}),
    ("0148", "SELECT key FROM settings WHERE key LIKE 'knowledge.%'", {"knowledge.cursor.group"}),
    ("0147", *_kinds(*KINDS[11:])),
    ("0147", SOURCES, {"walk-todo": "web", "walk-in_progress": "web", "walk-queued": "api"}),
    ("0134", *_kinds(*KINDS[10:])),
    (
        "0130",
        "SELECT outcome, status FROM work_task_runs WHERE outcome LIKE 'walk-%'",
        {"walk-waiting": "done", "walk-failed": "failed"},
    ),
    (
        "0129",
        "SELECT title, status FROM work_tasks WHERE title LIKE 'walk-%'",
        {
            "walk-todo": "pending",
            "walk-in_progress": "running",
            "walk-queued": "queued",
            "walk-asked": "awaiting_confirmation",
            "walk-waiting": "awaiting_confirmation",
            "walk-review": "awaiting_confirmation",
            "walk-done": "done",
            "walk-page": "pending",
        },
    ),
    (
        "0129",
        "SELECT title, platform || '|' || chat_id FROM work_tasks"
        " WHERE title IN ('walk-page', 'walk-done')",
        {"walk-page": "feishu|", "walk-done": "wecom|group"},
    ),
    ("0125", "SELECT prompt FROM api_tasks WHERE prompt LIKE 'walk-%'", {"walk-token"}),
    (
        "0120",
        "SELECT title_enc, close_code FROM assistant_followups WHERE title_enc LIKE 'walk-%'",
        {"walk-origin_recalled": "origin_recalled", "walk-talked": None},
    ),
    ("0112", *_kinds(*KINDS[9:])),
    ("0111", "SELECT kind FROM assistant_inbox WHERE chat_id = 'walk'", {"message"}),
    ("0109", *_kinds(*KINDS[8:])),
    (
        "0109",
        "SELECT tool, status || ':' || coalesce(error_code, '') || ':' || (decided_at IS NOT NULL)"
        " FROM assistant_approvals WHERE tool LIKE 'walk-%'",
        {
            "walk-first": "approved::false",
            "walk-second": "withdrawn:downgraded:true",
            "walk-third": "withdrawn:downgraded:true",
            "walk-finished": "executed::false",
            "walk-alone": "approved::false",
        },
    ),
    ("0106", *_kinds(*KINDS[7:])),
    (
        "0106",
        "SELECT action, outcome FROM cloud_calls WHERE action LIKE 'walk-%'",
        {
            "walk-proposed": "approval_required",
            "walk-confirmed_ok": "ok",
            "walk-confirmed_http_error": "http_error",
            "walk-denied": "denied",
        },
    ),
    ("0105", *_kinds(*KINDS[6:])),
    (
        "0104",
        "SELECT open_id, daily_turn_budget FROM assistant_settings WHERE open_id LIKE 'walk-%'",
        {"walk-20000": 2000, "walk-1500": 1500, "walk-None": None},
    ),
    (
        "0093",
        MEMBERS,
        {
            "member-plain": True,
            "member-active": True,
            "member-provisioning": False,
            "member-deprovisioning": False,
            "member-deprovisioned": False,
            "member-unset": False,
        },
    ),
    ("0087", MEMBERS, {"member-plain": True}),
    (
        "0083",
        "SELECT login_name, source FROM users WHERE login_name LIKE 'walk-%'",
        {"walk-manual": "manual", "walk-service": "manual"},
    ),
    ("0082", *_kinds(*KINDS[5:])),
    (
        "0079",
        "SELECT chat_id, status FROM feishu_doc_consents WHERE chat_id LIKE 'walk-%'",
        {
            "walk-approved": "approved",
            "walk-awaiting_auth": "expired",
            "walk-resumed": "expired",
        },
    ),
    *(
        (
            "0074",
            f"SELECT name, visibility FROM {table} WHERE name LIKE 'walk-%'",
            {"walk-admins": "admins", "walk-private": "all"},
        )
        for table in ("relay_servers", "runtime_nodes", "runtime_install_links")
    ),
    (
        "0068",
        "SELECT key, token_delivery || ':' || enabled FROM systems WHERE key LIKE 'walk_%'",
        {"walk_env": "env:true", "walk_proxy": "proxy:true", "walk_mcp": "env:false"},
    ),
    (
        "0060",
        "SELECT purpose FROM business_token_issues WHERE audience = 'walk'",
        {"chat", "catalog"},
    ),
    ("0059", "SELECT purpose FROM business_token_issues WHERE audience = 'walk'", {"chat"}),
    ("0059", "SELECT DISTINCT sitemap_url FROM systems WHERE key LIKE 'walk_%'", {DOCS}),
    (
        "0044",
        "SELECT session_key, status || ':' || coalesce(error_code, '') FROM chat_logs"
        " WHERE session_key LIKE 'walk-%'",
        {
            "walk-bare": "error:turn_unfinished",
            "walk-coded": "error:upstream",
            "walk-finished": "success:",
        },
    ),
    ("0037", *_kinds(*KINDS[4:])),
    (
        "0037",
        "SELECT name FROM cron_jobs WHERE name LIKE 'mode-%'",
        {"mode-ai", "mode-self_reminder"},
    ),
    ("0033", *_kinds(*KINDS[3:])),
    ("0033", "SELECT name FROM cron_jobs WHERE name LIKE 'mode-%'", {"mode-ai"}),
    (
        "0027",
        "SELECT chat_id, setup::text FROM bot_collaboration_routes WHERE chat_id = 'walk'",
        {"walk": '{"status": "ready"}'},
    ),
    (
        "0022",
        "SELECT name, replace(host, runtime_node_id::text, 'node') || ':' || clawrelay_port"
        " || ':' || runtime_env FROM relay_servers WHERE name LIKE 'node-%'",
        {
            "node-claude": "node:50009:host",
            "node-codex": "node:50010:host",
            "node-legacy": "192.0.2.10:50123:chroot",
        },
    ),
]


@pytest.fixture(scope="module")
def top(database_url: str) -> Iterator[str]:
    with scratch_database(database_url, "top") as url:
        command.upgrade(alembic_config(url), TOP)
        yield url


@pytest.fixture(scope="module")
def walked(database_url: str, top: str) -> Iterator[dict[int | str, Any]]:
    """每一步查到的结果（键是 STEPS 的下标）；中途报错时后面的都没有，`stopped` 里是原因。"""
    results: dict[int | str, Any] = {"stopped": None}
    with scratch_database(database_url, "walk", template=top) as url:
        cfg = alembic_config(url)
        scripts = ScriptDirectory.from_config(cfg)
        with sync_engine(url).begin() as conn:
            _seed(conn)
        undone = ""
        try:
            for index, (revision, sql, _) in enumerate(STEPS):
                if revision != undone:
                    undone = revision
                    script = scripts.get_revision(revision)
                    command.downgrade(cfg, str(script and script.down_revision))
                results[index] = query(url, sql)
            command.upgrade(cfg, "head")
            results["back"] = query(url, "SELECT version_num FROM alembic_version")
        except Exception as exc:  # noqa: BLE001 留给用例去断言，夹具里报错看不出是哪一步
            results["stopped"] = f"撤到 {undone} 时报错：{exc}"
        yield results


# 用例名是「迁移-这个迁移的第几项」：中间插入别的迁移时名字不变。
STEP_IDS = [f"{t}-{sum(s[0] == t for s in STEPS[:i])}" for i, (t, *_) in enumerate(STEPS)]


@pytest.mark.parametrize("index", range(len(STEPS)), ids=STEP_IDS)
def test_downgrade_rewrites_only_what_the_older_release_cannot_read(
    walked: dict[int | str, Any], index: int
) -> None:
    _, _, expected = STEPS[index]
    if index not in walked:
        pytest.fail(walked["stopped"])
    rows = walked[index]
    assert ({row[0] for row in rows} if isinstance(expected, set) else dict(rows)) == expected


def test_downgraded_data_upgrades_back(walked: dict[int | str, Any], top: str) -> None:
    if "back" not in walked:
        pytest.fail(walked["stopped"])
    head = ScriptDirectory.from_config(alembic_config(top)).get_current_head()
    assert walked["back"] == [(head,)]


@pytest.mark.parametrize(
    ("target", "table", "values"),
    [
        ("0211", "systems", {"key": "demo_sand", "environment": "sand"}),
        ("0212", "interaction_states", {"scope_key": "demo-file", "kind": "browser_file"}),
    ],
)
def test_downgrade_refuses_to_guess_and_changes_nothing(
    database_url: str, top: str, target: str, table: str, values: dict[str, str]
) -> None:
    """仿真环境的系统、还没处理的文件确认：不静默归到别处也不删，整次降级撤回。"""
    with scratch_database(database_url, "refused", template=top) as url:
        with sync_engine(url).begin() as conn:
            Rows(conn).add(table, **values)
        with pytest.raises(IntegrityError):
            command.downgrade(alembic_config(url), target)
        assert query(url, "SELECT version_num FROM alembic_version") == [(TOP,)]
        assert query(url, f"SELECT {', '.join(values)} FROM {table}") == [tuple(values.values())]
