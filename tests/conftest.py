"""测试数据库：优先 TEST_DATABASE_URL（CI 的 postgres service），

否则用 testcontainers 起 postgres:16。`pytest -n N`（pytest-xdist）并行时每个 worker
用 TEST_DATABASE_URL 所在服务器上的独立库 `<库名>_<worker>`，互不 TRUNCATE。
"""

from __future__ import annotations

import functools
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.session import make_engine, make_session_factory

ROOT = Path(__file__).resolve().parents[1]
BUSINESS_TABLES = [
    "work_task_feishu_grants",
    "repo_gates",
    "github_webhook_events",
    "knowledge_chats",
    "knowledge_items",
    "knowledge_runs",
    "assistant_reports",
    "assistant_access_log",
    "assistant_jobs",
    "assistant_delivery",
    "assistant_sent",
    "assistant_inbox",
    "assistant_watch",
    "feishu_rate_usage",
    "assistant_followups",
    "assistant_gaps",
    "assistant_pages",
    "assistant_settings",
    "assistant_lifecycles",
    "assistant_retired_dirs",
    "assistant_transcripts",
    "assistant_approvals",
    "assistant_marks",
    "assistant_keys",
    "credential_requests",
    "personal_credential_bindings",
    "personal_credential_items",
    "personal_credentials",
    "feishu_personal_grants",
    "wecom_personal_grants",
    "wecom_personal_bindings",
    "human_collaborations",
    "bot_human_partners",
    "bot_collaborations",
    "bot_collaboration_routes",
    "bot_collaboration_partners",
    "runtime_chunks",
    "runtime_calls",
    "runtime_install_links",
    "runtime_nodes",
    "alert_states",
    "feishu_deliveries",
    "model_prices",
    "bot_skills",
    "skill_approvals",
    "memories",
    "skills",
    "skill_sources",
    "env_presets",
    "stored_objects",
    "cron_runs",
    "cron_jobs",
    "escalations",
    "business_token_issues",
    "system_catalogs",
    "cloud_pending_approvals",
    "cloud_calls",
    "bot_approvers",
    "system_calls",
    "system_access_requests",
    "bot_system_grants",
    "system_grant_audit",
    "systems",
    "api_clients",
    "jwt_keys",
    "interaction_states",
    "announcements",
    "chat_logs",
    "user_reached",
    "chat_sessions",
    "outbox",
    "task_streams",
    "tasks",
    "inbound_events",
    "bot_leases",
    "app_leases",
    "process_instances",
    "bot_allowed_users",
    "bot_members",
    "bots",
    "relay_servers",
    "runtime_accounts",
    "runtime_node_links",
    "auto_switch_events",
    "model_catalog",
    "contact_sync_runs",
    "platform_apps",
    "login_attempts",
    "auth_nonces",
    "user_departments",
    "departments",
    "user_identities",
    "team_rules",
    "audit_logs",
    "admin_sessions",
    "settings",
    "users",
    "teams",
]


SEED_MODEL_CATALOG = text(
    "INSERT INTO model_catalog"
    " (provider, model, display_name, is_default, retired, supports_xhigh, supports_max,"
    " sort_order)"
    " VALUES (:provider, :model, :display_name, :is_default, :retired, :supports_xhigh,"
    " :supports_max, :sort_order)"
    " ON CONFLICT DO NOTHING"
)


def alembic_config(database_url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.attributes["database_url"] = database_url
    return cfg


@functools.cache
def model_catalog_seed() -> list[dict[str, object]]:
    """迁移 0003 里的模型目录种子，套上 0023 的改名、0043 的档位标记、0051、0055、0061 的
    新增和退役，以及 0072 的 OpenCode 目录、0140 的 Antigravity 目录（只读脚本目录，不连库）。

    `model_catalog` 也列在 BUSINESS_TABLES 里（用例可以增删目录行，不清理会串味），但它同时
    是迁移写入的参考数据；TRUNCATE 之后按这份唯一来源补回，每个用例才都从「迁移后」状态起跑。
    """
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(cfg)
    seed = scripts.get_revision("0003")
    renames = scripts.get_revision("0023")
    efforts = scripts.get_revision("0043")
    refresh = scripts.get_revision("0051")
    sol = scripts.get_revision("0055")
    latest = scripts.get_revision("0061")
    opencode = scripts.get_revision("0072")
    antigravity = scripts.get_revision("0140")
    assert seed is not None and renames is not None and efforts is not None
    assert refresh is not None and sol is not None and latest is not None
    assert opencode is not None and antigravity is not None
    native = dict(renames.module.RENAMES)
    rows: list[dict[str, object]] = []
    for p, m, d, df, s in seed.module.SEED_MODELS:
        model = native.get(m, m)
        xhigh, max_ = efforts.module.known(model) or (False, False)
        rows.append(
            {
                "provider": p,
                "model": model,
                "display_name": d,
                "is_default": df,
                "retired": False,
                "supports_xhigh": xhigh,
                "supports_max": max_,
                "sort_order": s,
            }
        )
    replacements = [*refresh.module.REPLACEMENTS.items()]
    replacements.append(
        (sol.module.PROVIDER, (sol.module.NEW, sol.module.DISPLAY_NAME, sol.module.REPLACED))
    )
    for provider, (new, display_name, replaced) in replacements:
        mine = [r for r in rows if r["provider"] == provider]
        for r in mine:
            r["is_default"] = False
            r["retired"] = (
                bool(r["retired"]) or refresh.module.base_name(str(r["model"])) in replaced
            )
        rows.append(
            {
                "provider": provider,
                "model": new,
                "display_name": display_name,
                "is_default": True,
                "retired": False,
                "supports_xhigh": True,
                "supports_max": True,
                "sort_order": max(int(str(r["sort_order"])) for r in mine) + 10,
            }
        )
    for r in rows:
        if r["provider"] == "claude" and latest.module.replacement_of(str(r["model"])):
            r["retired"] = True
            r["is_default"] = False
    for new, (display_name, sort_order, _) in latest.module.LINES.items():
        if sort_order is None:
            continue
        rows.append(
            {
                "provider": latest.module.PROVIDER,
                "model": new,
                "display_name": display_name,
                "is_default": False,
                "retired": False,
                "supports_xhigh": True,
                "supports_max": True,
                "sort_order": sort_order,
            }
        )
    models = opencode.module.MODELS
    for index, (model, display_name) in enumerate(models):
        rows.append(
            {
                "provider": opencode.module.PROVIDER,
                "model": model,
                "display_name": display_name,
                "is_default": model == opencode.module.DEFAULT,
                "retired": False,
                "supports_xhigh": False,
                "supports_max": False,
                "sort_order": (len(models) - index) * 10,
            }
        )
    listed = antigravity.module.MODELS
    for index, (model, display_name, xhigh) in enumerate(listed):
        rows.append(
            {
                "provider": antigravity.module.PROVIDER,
                "model": model,
                "display_name": display_name,
                "is_default": model == antigravity.module.DEFAULT,
                "retired": False,
                "supports_xhigh": xhigh,
                "supports_max": False,
                "sort_order": (len(listed) - index) * 10,
            }
        )
    return rows


@pytest.fixture(scope="session", autouse=True)
def _ignore_dotenv() -> Iterator[None]:
    """测试不得受本地 .env 影响。

    Settings 启动时读取 .env 是产品行为（README 承诺），但开发机 worktree 根目录的真实
    .env 会让 tests/unit/test_config.py::test_defaults 之类的用例读到本机配置而失败。
    pydantic-settings 在实例化时才读 model_config["env_file"]，运行期改它即可全局隔离。
    """
    from coreman.core.config import Settings

    original = Settings.model_config.get("env_file")
    Settings.model_config["env_file"] = None
    yield
    Settings.model_config["env_file"] = original


def worker_database(url: str, worker: str) -> str:
    """在 url 所在服务器上重建 xdist worker 专用的库，返回它的 URL。

    每次会话都 DROP 再 CREATE：上次中断留下的连接与半迁移状态不会带进来。
    """
    base = make_url(url)
    name = f"{base.database}_{worker}"
    admin = create_engine(base.set(drivername="postgresql+psycopg"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        admin.dispose()
    return base.set(database=name).render_as_string(hide_password=False)


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        worker = os.environ.get("PYTEST_XDIST_WORKER")
        yield worker_database(url, worker) if worker else url
        return
    from testcontainers.community.postgres import PostgresContainer

    with PostgresContainer("postgres:16", driver="asyncpg") as pg:
        yield pg.get_connection_url()


@pytest.fixture(scope="session")
def migrated_database(database_url: str) -> str:
    cfg = alembic_config(database_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    return database_url


@pytest.fixture
async def db_engine(migrated_database: str) -> AsyncIterator[AsyncEngine]:
    engine = make_engine(migrated_database)
    try:
        yield engine
    finally:
        async with engine.begin() as conn:
            await conn.execute(
                text(f"TRUNCATE {', '.join(BUSINESS_TABLES)} RESTART IDENTITY CASCADE")
            )
            await conn.execute(SEED_MODEL_CATALOG, model_catalog_seed())
        await engine.dispose()


@pytest.fixture
async def db_session(db_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    factory = make_session_factory(db_engine)
    async with factory() as session:
        yield session


@pytest.fixture(autouse=True)
def _isolate_network_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep local fake services independent of developer shell proxy settings."""
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.lower(), raising=False)


@pytest.fixture(autouse=True)
def _opencode_cli_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    """节点守护进程按 `opencode --version` 选命令：测试默认当作 1.x，不去跑（或往假 CLI 里记）这次
    探测；测 2.x 的用例自己改 `seats._opencode_generation`。"""
    import math

    from runtime_daemon import seats

    monkeypatch.setitem(seats._opencode_generation, "value", 1)
    monkeypatch.setitem(seats._opencode_generation, "at", math.inf)


@pytest.fixture(autouse=True)
def _no_feishu_scope_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """管理员私聊时会顺带问飞书应用缺不缺权限：默认当作查不到，不打真实网络。"""
    from coreman.core.feishu_apps import scope_prompt

    async def unknown(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(scope_prompt, "fetch_missing", unknown)
    scope_prompt._checked.clear()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="K/N",
        help="只跑 N 份里的第 K 份（按收集顺序轮流分配），CI 拆成并行 job 用",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """`--shard K/N`：按收集顺序轮流分，同一文件的用例摊到各份，慢文件不会扎堆。

    xdist 的每个 worker 各自收集、各自筛，收集顺序一致所以筛出来的也一致。
    """
    spec = config.getoption("--shard")
    if not spec:
        return
    try:
        k, n = (int(part) for part in spec.split("/"))
    except ValueError:
        raise pytest.UsageError(f"--shard 要写成 K/N，收到 {spec!r}") from None
    if not 1 <= k <= n:
        raise pytest.UsageError(f"--shard 的 K 要在 1..N 之间，收到 {spec!r}")
    keep = [item for i, item in enumerate(items) if i % n == k - 1]
    dropped = [item for i, item in enumerate(items) if i % n != k - 1]
    config.hook.pytest_deselected(items=dropped)
    items[:] = keep
