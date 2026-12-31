"""测试数据库：优先 TEST_DATABASE_URL（CI 的 postgres service），

否则用 testcontainers 起 postgres:16。`pytest -n N`（pytest-xdist）并行时每个 worker
用 TEST_DATABASE_URL 所在服务器上的独立库 `<库名>_<worker>`，互不 TRUNCATE。
"""

from __future__ import annotations

import functools
import graphlib
import json
import os
import statistics
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from coreman.core.db.session import make_engine, make_session_factory

if sys.platform == "darwin":
    # 系统给的临时目录有五十来个字符，并行时工作目录会超过节点认的路径长度上限（200）。
    os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", "/tmp")

ROOT = Path(__file__).resolve().parents[1]
# 每个测试文件在 CI 上的总耗时（秒，各用例 setup+call+teardown 之和），`--shard` 按它分份；
# 更新方法见 scripts/update-shard-durations.py。
SHARD_DURATIONS = Path(__file__).with_name("shard_durations.json")
BUSINESS_TABLES = [
    "usage_advice",
    "workspace_copies",
    "workspace_usage",
    "work_task_feishu_grants",
    "work_task_signals",
    "repo_gates",
    "release_holds",
    "github_webhook_events",
    "knowledge_revisions",
    "knowledge_feedback",
    "knowledge_queries",
    "knowledge_citations",
    "knowledge_statements",
    "knowledge_pages",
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
    "relay_provider_bindings",
    "model_providers",
    "relay_servers",
    "runtime_account_readings",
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


TRUNCATE_BUSINESS_TABLES = f"TRUNCATE {', '.join(BUSINESS_TABLES)} RESTART IDENTITY CASCADE"

# 清库范围：BUSINESS_TABLES 加上经外键 CASCADE 会被连带截断的表。
CLEANUP_SCOPE = text(
    "WITH RECURSIVE scope(oid) AS ("
    " SELECT c.oid FROM pg_class c"
    " WHERE c.relnamespace = 'public'::regnamespace AND c.relname = ANY (:tables)"
    " UNION"
    " SELECT k.conrelid FROM pg_constraint k JOIN scope ON k.confrelid = scope.oid"
    " WHERE k.contype = 'f'"
    ")"
    " SELECT c.relname, p.relname AS parent, s.relname AS sequence"
    " FROM scope JOIN pg_class c ON c.oid = scope.oid"
    " LEFT JOIN pg_constraint k ON k.conrelid = scope.oid AND k.contype = 'f'"
    "  AND k.confrelid <> scope.oid"
    " LEFT JOIN pg_class p ON p.oid = k.confrelid"
    " LEFT JOIN pg_depend d ON d.refobjid = scope.oid AND d.deptype IN ('a', 'i')"
    "  AND d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass"
    " LEFT JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S'"
)

_cleanup_sql: dict[str, str] = {}


async def cleanup_sql(conn: AsyncConnection, url: str) -> str:
    """用例结束时清库的语句，结果等同 TRUNCATE_BUSINESS_TABLES。

    `teams`、`users` 被近百张表引用，只要它们有一行，TRUNCATE ... CASCADE 就得给这近百张表
    全部换新数据文件（每个用例几十毫秒）。这里改成按外键「子表先」逐表 DELETE：空表几乎不花时间；
    再把这些表自有的、用过的序列拨回起始值，等同 RESTART IDENTITY。表之间有外键环时退回 TRUNCATE。
    每个库只算一次：用例都在迁移到最新之后的库上结束，表名固定。
    """
    if url in _cleanup_sql:
        return _cleanup_sql[url]
    rows = (await conn.execute(CLEANUP_SCOPE, {"tables": BUSINESS_TABLES})).all()
    order = graphlib.TopologicalSorter[str]()
    sequences: set[str] = set()
    for table, parent, sequence in rows:
        order.add(table)
        if parent is not None:
            order.add(parent, table)
        if sequence is not None:
            sequences.add(sequence)
    try:
        tables = list(order.static_order())
    except graphlib.CycleError:
        _cleanup_sql[url] = TRUNCATE_BUSINESS_TABLES
        return TRUNCATE_BUSINESS_TABLES
    deletes = "".join(f' DELETE FROM "{table}";' for table in tables)
    names = ", ".join(f"'{name}'" for name in sorted(sequences))
    _cleanup_sql[url] = (
        f"DO $cleanup$ BEGIN{deletes}"
        " PERFORM setval(format('%I', sequencename)::regclass, start_value, false)"
        " FROM pg_sequences WHERE schemaname = 'public' AND last_value IS NOT NULL"
        f" AND sequencename = ANY (ARRAY[{names}]::text[]);"
        " END $cleanup$"
    )
    return _cleanup_sql[url]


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
    upgrade = scripts.get_revision("0217")
    assert upgrade is not None
    for old, (new, display_name) in upgrade.module.REPLACEMENTS.items():
        previous = next(r for r in rows if r["model"] == old)
        rows.append({**previous, "model": new, "display_name": display_name})
        previous.update(retired=True, is_default=False)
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


def require_test_database(url: str) -> None:
    """TEST_DATABASE_URL 的库名不像测试库就拒绝：测试会清空这个库（并行时还会在旁边删库建库）。

    库名按 `_` 或 `-` 分段，有一段是 test 或 dev 才放行。报错只写库名，连接串里有账号密码。
    """
    name = make_url(url).database or ""
    if {"test", "dev"}.isdisjoint(name.replace("-", "_").split("_")):
        raise pytest.UsageError(
            f"TEST_DATABASE_URL 指向的库是 {name!r}，看名字不是测试库；测试会清空它指向的库，"
            "所以没有执行。请换成名字里带 test 或 dev 的库（按 _ 或 - 分段，其中一段是 "
            "test 或 dev），例如 coreman_test"
        )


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
            await conn.exec_driver_sql(await cleanup_sql(conn, migrated_database))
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
def _isolate_cli_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """管理命令不带 `--as` 时走远程模式，用 `coreman login` 留在本机的登录去连它登录的地址。

    开发机上有这份登录时，「没给 --as 应报错」的用例会失败，还会真的向那个地址发出请求：
    测试里一律指到一个没有登录信息的目录。要用登录信息的用例自己再指到它的目录。
    """
    from coreman.admin_cli import remote

    monkeypatch.setenv(remote.CONFIG_ENV, str(tmp_path_factory.getbasetemp() / "no-cli-login"))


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
        help="只跑 N 份里的第 K 份（按 tests/shard_durations.json 的历史耗时整文件分配），"
        "CI 拆成并行 job 用",
    )


def shard_spec(config: pytest.Config) -> tuple[int, int] | None:
    spec = config.getoption("--shard")
    if not spec:
        return None
    try:
        k, n = (int(part) for part in spec.split("/"))
    except ValueError:
        raise pytest.UsageError(f"--shard 要写成 K/N，收到 {spec!r}") from None
    if not 1 <= k <= n:
        raise pytest.UsageError(f"--shard 的 K 要在 1..N 之间，收到 {spec!r}")
    return k, n


@functools.cache
def shard_plan(n: int) -> dict[str, int]:
    """把 tests/ 下每个测试文件整个分给 N 份之一：按历史耗时从大到小，每次给当前最轻的一份。

    按文件分，别的份的文件根本不导入：收集（主要是 pytest 改写断言）原来每份都要把全部测试
    文件过一遍。耗时表里没有的新文件按中位数估；耗时表只影响各份是否均衡，不影响每个文件
    恰好进一份。
    """
    known: dict[str, float] = (
        json.loads(SHARD_DURATIONS.read_text()) if SHARD_DURATIONS.exists() else {}
    )
    files = sorted(
        path.relative_to(ROOT).as_posix() for path in (ROOT / "tests").rglob("test_*.py")
    )
    default = statistics.median(known.values()) if known else 1.0
    loads = [0.0] * n
    plan: dict[str, int] = {}
    for name in sorted(files, key=lambda f: (-known.get(f, default), f)):
        lightest = min(range(n), key=lambda i: (loads[i], i))
        plan[name] = lightest + 1
        loads[lightest] += known.get(name, default)
    return plan


def pytest_configure(config: pytest.Config) -> None:
    shard_spec(config)
    # 在会话一开始就查，不放进夹具：这时还没有任何夹具连库，`-n` 并行的 worker 也还没启动。
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        require_test_database(url)


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """`--shard K/N`：不属于第 K 份的测试文件不收集。

    xdist 的每个 worker 各自收集，分配只看文件列表和耗时表，所以各 worker 一致。
    """
    spec = shard_spec(config)
    if spec is None or collection_path.suffix != ".py":
        return None
    k, n = spec
    try:
        name = collection_path.relative_to(ROOT).as_posix()
    except ValueError:
        return None
    shard = shard_plan(n).get(name)
    return True if shard is not None and shard != k else None
