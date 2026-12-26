"""看护进程的各条循环：备用时一件都不做，当上主就按各自的节奏干活，一轮出错下一轮再来。"""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core import (
    object_store,
    s3_store,
    session_states,
    usage_advice,
    workspace_archives,
)
from coreman.core.assistants import (
    cold_start,
    compiling,
    delivery,
    delivery_checks,
    digest,
    jobs,
    lifecycle_runner,
)
from coreman.core.assistants import watch as assistant_watch
from coreman.core.bots import rules_backup, stale_copies
from coreman.core.cloud_proxy import reconcile
from coreman.core.config import reset_settings_cache
from coreman.core.contacts import runner as contact_runner
from coreman.core.contacts.types import Directory, DirectoryDept, DirectoryUser
from coreman.core.db.models import (
    AlertState,
    CronJob,
    CronRun,
    KnowledgeRun,
    OutboxItem,
    PlatformApp,
    RelayServer,
    Setting,
    Task,
    UsageAdvice,
    User,
    UserIdentity,
    UserReached,
)
from coreman.core.db.session import make_session_factory
from coreman.core.escalations import media_recovery
from coreman.core.escalations import service as escalations
from coreman.core.feishu_apps import scope_prompt
from coreman.core.kb import runner as kb_runner
from coreman.core.observability import alerts, relay_health
from coreman.core.wecom_bots import service as provisions
from coreman.core.wecom_personal import binding, reminders
from coreman.core.work_tasks import failover, ship
from coreman.runtime.scheduler import contacts, cron, notifications, service
from coreman.runtime.scheduler.service import USAGE_ADVICE_PARALLEL, WORK_TASK_SHIP_PARALLEL
from tests.integration import test_kb_runner as kb
from tests.integration import test_rules_backup as rules
from tests.integration import test_usage_advice as advice
from tests.integration.evacuate_helpers import switch_tasks
from tests.integration.scheduler_loop_helpers import Clock, standby, until
from tests.integration.test_contact_sync_schedule import _app, _past_run, _runs
from tests.integration.test_cron_scheduler import job
from tests.integration.test_kb_runner import group_info, model, node  # noqa: F401 （夹具）
from tests.integration.test_rules_backup import agent  # noqa: F401 （夹具）
from tests.integration.test_usage_advice import model as advice_model  # noqa: F401 （夹具）
from tests.integration.test_work_task_failover import _scene
from tests.integration.worker_helpers import seed_bot

pytestmark = pytest.mark.usefixtures("runtime_settings", "db_engine")

# 每条循环干活时调的东西：（循环名，所在处，名字，没活可干时的返回值）。任务平台那几步另有
# test_work_task_loops.py。
STEPS: list[tuple[str, Any, str, Any]] = [
    ("notifications", notifications, "deliver_one", False),
    ("cron", cron, "recover_runs", 0),
    ("cron", cron, "run_tick", 0),
    ("escalations", escalations, "tick", 0),
    ("escalations", media_recovery, "recover", 0),
    ("objects", object_store.LocalObjectStore, "cleanup", 0),
    ("objects", s3_store.S3ObjectStore, "cleanup", 0),
    ("objects", workspace_archives, "sweep", 0),
    ("objects", session_states, "sweep", 0),
    ("workspace-copies", stale_copies, "tick", {}),
    ("alerts", alerts, "tick", None),
    ("relay-health", relay_health, "tick", 0),
    ("wecom-provisions", provisions, "sweep", {"wecom_secrets_expired": 0}),
    ("feishu-app-scopes", scope_prompt, "sweep", {}),
    ("wecom-personal", binding, "sweep", 0),
    ("wecom-personal", reminders, "remind", 0),
    ("tower-reconcile", reconcile, "run", {"matched": 0}),
    ("contact-sync", contacts, "run_due", {}),
    ("rules-backup", rules_backup, "run_due", None),
    ("knowledge", kb_runner, "run_due", None),
    ("usage-advice", usage_advice, "run_one", None),
    ("assistant-lifecycle", lifecycle_runner, "tick", {}),
    ("assistant-watch", assistant_watch, "tick", {}),
    ("assistant-delivery", delivery, "tick", {}),
    ("assistant-delivery", jobs, "tick", {}),
    ("assistant-delivery", delivery_checks, "tick", {}),
    ("assistant-delivery", digest, "tick", {}),
    ("assistant-shift", cold_start, "tick", {}),
    ("assistant-shift", compiling, "tick", {}),
    ("work-task-ship", ship, "tick", 0),
    ("work-task-failover", failover, "tick", 0),
]
SEVERAL = {"usage-advice": USAGE_ADVICE_PARALLEL, "work-task-ship": WORK_TASK_SHIP_PARALLEL}
# 只发一次就要隔 10 分钟才再发，出错的那次也算；它的节奏另有用例。
SPACED = "coreman.core.wecom_personal.reminders.remind"


def _label(place: Any, name: str) -> str:
    owner = place.__name__ if hasattr(place, "__file__") else place.__qualname__
    return f"{owner}.{name}"


LABELS = {_label(place, name) for _, place, name, _ in STEPS}
LOOPS = [
    each
    for loop in dict.fromkeys(loop for loop, *_ in STEPS)
    for each in ([f"{loop}-{n}" for n in range(SEVERAL[loop])] if loop in SEVERAL else [loop])
]


@pytest.fixture
def everything_on(monkeypatch: pytest.MonkeyPatch, runtime_settings: None, tmp_path: Any) -> None:
    """要配置才干活的几条（对象存储、规则备份、审批对账）都配上。"""
    for key, value in {
        "OBJECT_STORAGE_ROOT": str(tmp_path),
        "S3_BUCKET": "demo-bucket",
        "S3_ACCESS_KEY": "synthetic-access-key",
        "S3_SECRET_KEY": "synthetic-secret-key",
        "RULES_BACKUP_REPO": "acme/rules",
        "RULES_BACKUP_TOKEN": "secret-token",
        "TOWER_URL": "https://tower.example.com",
        "TOWER_SENDER_KEY": "sender-key",
    }.items():
        monkeypatch.setenv(key, value)
    reset_settings_cache()


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch, everything_on: None) -> dict[str, Counter[str]]:
    """每件活都换成只记次数的。`broken` 里还有次数的先报错、扣掉一次。"""
    seen: dict[str, Counter[str]] = {"done": Counter(), "broken": Counter()}

    def fake(label: str, idle: Any) -> Any:
        async def step(*args: Any, **kwargs: Any) -> Any:
            if seen["broken"][label]:
                seen["broken"][label] -= 1
                raise RuntimeError("boom")
            seen["done"][label] += 1
            return idle

        return step

    for _, place, name, idle in STEPS:
        monkeypatch.setattr(place, name, fake(_label(place, name), idle))
    return seen


async def test_a_standby_scheduler_leaves_all_the_work_to_the_leader(
    work: dict[str, Counter[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """备用的那台循环照转，但一件都不做；主退出、轮到它之后，每一件都有人做。"""
    async with standby(monkeypatch, *LOOPS) as scheduler:
        await scheduler.turns(3)
        assert work["done"] == {}
        await scheduler.lead()
        await scheduler.turns(3)
        assert set(work["done"]) == LABELS


async def test_a_round_that_fails_is_tried_again_and_no_loop_dies(
    work: dict[str, Counter[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """每件活头一次都出错：那条循环下一轮再来，不退出（退出了 /health 会报 503）。"""
    work["broken"].update(LABELS - {SPACED})
    async with standby(monkeypatch, *LOOPS) as scheduler:
        await scheduler.lead()
        await scheduler.turns(8)
        assert set(work["done"]) == LABELS
        assert not +work["broken"]


async def test_a_scheduler_that_lost_its_lock_stops_until_it_leads_again(
    work: dict[str, Counter[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """锁连接断了、另一台接手：这一台没退出，但不能再和新主一起干活。"""
    async with standby(monkeypatch, *LOOPS, tick_seconds=0.02) as scheduler:
        await scheduler.lead()
        await scheduler.turns(3)
        await scheduler.lose()
        # 丢锁那一刻正做到一半的那一轮让它做完。
        await scheduler.turns(2)
        work["done"].clear()
        await scheduler.turns(3)
        assert work["done"] == {}
        await scheduler.lead()
        await scheduler.turns(3)
        assert set(work["done"]) == LABELS - {SPACED}


@pytest.mark.parametrize(("loop", "place"), [("alerts", alerts), ("relay-health", relay_health)])
async def test_a_round_that_hangs_is_given_up(
    work: dict[str, Counter[str]], monkeypatch: pytest.MonkeyPatch, loop: str, place: Any
) -> None:
    """告警和健康探测卡在一处不返回时，到时限就放弃这一轮，不能从此不再看。"""
    usual, hung = place.tick, [1]

    async def tick(*args: Any, **kwargs: Any) -> Any:
        if hung:
            hung.pop()
            await asyncio.Event().wait()
        return await usual(*args, **kwargs)

    class Hurried:
        """看护自己的时限缩到两百分之一，别的照旧。"""

        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        def timeout(self, seconds: float) -> asyncio.Timeout:
            return asyncio.timeout(seconds / 200)

    monkeypatch.setattr(place, "tick", tick)
    monkeypatch.setattr(service, "asyncio", Hurried())
    async with standby(monkeypatch, loop) as scheduler:
        await scheduler.lead()

        async def looked_again() -> int:
            return work["done"][_label(place, "tick")]

        await until(looked_again, "卡住之后又看了一轮")
    assert not hung


# ---- 定时任务 ----------------------------------------------------------------


async def test_due_jobs_fire_and_lost_runs_are_closed(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime.now(UTC)
    due = await job(db_session, now)
    # 另一件上次执行到一半，工作进程没了：任务已经收尸，执行记录还写着进行中。
    lost = CronJob(
        bot_id=due.bot_id,
        created_by=due.created_by,
        name="周报",
        cron_expression="0 0 1 1 *",
        prompt="请生成周报",
        next_run_at=now + timedelta(days=30),
    )
    gone = Task(bot_id=due.bot_id, kind="cron_run", status="failed", error_code="worker_lost")
    gone.payload = {}
    db_session.add_all([lost, gone])
    await db_session.flush()
    lost.running_task_id = gone.id
    db_session.add(
        CronRun(
            cron_job_id=lost.id,
            bot_id=due.bot_id,
            job_name=lost.name,
            task_id=gone.id,
            executed_by=due.created_by,
            trigger_kind="scheduled",
            status="running",
            prompt=lost.prompt,
            started_at=now - timedelta(minutes=10),
        )
    )
    db_session.add(
        UserReached(bot_id=due.bot_id, user_id=due.created_by, platform_chat_id="chat-creator")
    )
    due_id, lost_id, gone_id = due.id, lost.id, gone.id
    await db_session.commit()

    async def runs() -> dict[str, tuple[str, int | None]]:
        rows = await db_session.scalars(select(CronRun).execution_options(populate_existing=True))
        return {row.job_name: (row.status, row.task_id) for row in rows}

    async with standby(monkeypatch, "cron") as scheduler:
        await scheduler.turns()
        assert await runs() == {"周报": ("running", gone_id)}
        await scheduler.lead()

        async def both() -> bool:
            return (await runs()).get("周报", ("",))[0] == "failed" and "日报" in await runs()

        await until(both, "到点的开跑、掉线的收尾")
    fired = await db_session.scalar(select(Task).where(Task.kind == "cron_run", Task.id != gone_id))
    assert fired is not None and fired.status == "queued"
    assert fired.payload["cron_job_id"] == str(due_id)
    assert (await runs())["日报"] == ("running", fired.id)
    closed = await db_session.get(CronJob, lost_id, populate_existing=True)
    assert closed is not None and closed.running_task_id is None
    assert closed.last_status == "failed"
    ended = await db_session.scalar(select(CronRun).where(CronRun.task_id == gone_id))
    assert ended is not None and ended.finished_at is not None and ended.finished_at >= now
    # 创建人收到「没跑完」的通知。
    told = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "send"))
    assert told is not None and told.target["chat_id"] == "chat-creator"
    assert "周报" in told.payload["markdown"]


# ---- 告警与运行时健康 ----------------------------------------------------------


async def test_a_long_disconnected_employee_reaches_the_alert_receiver(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _ = await seed_bot(db_session)
    admin = User(login_name="oncall", display_name="值班", role="platform_admin", source="sync")
    app = PlatformApp(platform="feishu", name="通知", capabilities=["notify"], secret_enc="x")
    db_session.add_all([admin, app])
    await db_session.flush()
    long_ago = datetime.now(UTC) - timedelta(minutes=10)
    db_session.add_all(
        [
            UserIdentity(user_id=admin.id, platform="feishu", platform_user_id="ou_oncall"),
            Setting(
                key="alert_channels",
                value={"channels": [{"platform_app_id": str(app.id), "user_id": str(admin.id)}]},
            ),
            # 十分钟前就断了，还没通知过。
            AlertState(
                key=f"gateway:{bot.id}",
                active=True,
                firing=False,
                generation=1,
                first_seen_at=long_ago,
                updated_at=long_ago,
                message_key="alert_gateway",
            ),
        ]
    )
    await db_session.commit()

    async def notice() -> OutboxItem | None:
        return await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "notify"))

    async with standby(monkeypatch, "alerts") as scheduler:
        await scheduler.turns()
        assert await notice() is None
        await scheduler.lead()
        sent = await until(notice, "告警通知入队")
        await scheduler.turns()
    assert sent.target["platform_user_id"] == "ou_oncall"
    assert sent.target["alert_key"] == f"gateway:{bot.id}"
    # 之后每轮还断着：同一次断开只通知一回。
    assert len((await db_session.scalars(select(OutboxItem))).all()) == 1


async def test_a_silent_runtime_is_probed_and_marked_down(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, relay, _ = await seed_bot(db_session)
    asked: list[Any] = []

    async def no_answer(snapshot: RelayServer) -> tuple[str, int]:
        asked.append(snapshot.id)
        return "timeout", 5000

    monkeypatch.setattr(relay_health, "read_health", no_answer)

    async def status() -> str | None:
        await db_session.refresh(relay)
        return None if relay.health_checked_at is None else relay.health_status

    async with standby(monkeypatch, "relay-health") as scheduler:
        await scheduler.turns()
        assert asked == []
        await scheduler.lead()
        assert await until(status, "探测结果写回实例") == "timeout"
        await scheduler.turns()
    assert relay.health_fail_count == 1 and relay.health_latency_ms == 5000
    # 两小时内探过的不再探。
    assert asked == [relay.id]


# ---- 节点断线换机 --------------------------------------------------------------


async def test_an_employee_on_a_dead_node_is_moved_after_ten_minutes(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    scene = await _scene(db_session)
    await db_session.commit()
    clock = Clock(monkeypatch, datetime.now(UTC))
    async with standby(monkeypatch, "work-task-failover") as scheduler:
        await scheduler.lead()
        await scheduler.turns()
        for _ in range(2):
            clock.advance(240)
            await scheduler.turns()
        assert await switch_tasks(db_session) == []
        clock.advance(240)

        async def queued() -> list[Task]:
            return await switch_tasks(db_session)

        (task,) = await until(queued, "排上切换作业")
        await scheduler.turns()
    assert task.bot_id == scene.bot.id
    assert task.payload["target_relay_server_id"] == str(scene.spare.id)
    assert task.payload["auto"]["trigger"] == "node_offline"
    assert len(await switch_tasks(db_session)) == 1


# ---- 通讯录、规则备份、知识库、使用建议 ------------------------------------------


@pytest.mark.parametrize(("hours", "synced"), [("24", True), ("48", False), ("0", False)])
async def test_new_colleagues_are_synced_when_the_interval_is_up(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    hours: str,
    synced: bool,
) -> None:
    """上次同步在 25 小时前：间隔 24 小时的该再同步，48 小时的没到，关掉的不同步。"""

    async def fetch(client: Any) -> Directory:
        newcomer = DirectoryUser("newcomer", "新同事", ["1"], "1", None, None, None, None, True, {})
        return Directory("feishu", [DirectoryDept("1", None, "公司", 1)], [newcomer])

    monkeypatch.setattr(contact_runner, "fetch_feishu_directory", fetch)
    monkeypatch.setenv("CONTACT_SYNC_INTERVAL_HOURS", hours)
    reset_settings_cache()
    factory = make_session_factory(db_engine)
    app = await _app(factory, "通讯录", "feishu")
    await _past_run(factory, app, timedelta(hours=25), "success")

    async def newcomer() -> User | None:
        return await db_session.scalar(select(User).where(User.login_name == "newcomer"))

    # 关掉时这条循环不转，借另一条的轮次计时。
    loop, off = ("feishu-app-scopes", "contact-sync") if hours == "0" else ("contact-sync", None)
    async with standby(monkeypatch, loop, off=off) as scheduler:
        await scheduler.turns()
        assert await newcomer() is None
        await scheduler.lead()
        if synced:
            await until(newcomer, "新同事进库")
        await scheduler.turns()
        assert not (off and scheduler.rounds["scheduler-contact-sync"])
    assert (await newcomer() is not None) == synced
    # 刚同步过的不会一轮接一轮地重跑。
    statuses = [run.status for run in await _runs(factory, app)]
    assert statuses == (["success", "success"] if synced else ["success"])


@respx.mock
async def test_rule_documents_are_committed_once_a_day(
    db_engine: AsyncEngine,
    agent: list[Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RULES_BACKUP_REPO", "acme/rules")
    monkeypatch.setenv("RULES_BACKUP_TOKEN", "secret-token")
    reset_settings_cache()
    await rules.seed(db_engine)
    github = rules.FakeGitHub({})
    respx.route(host="api.github.com").mock(side_effect=github.handler)
    clock = Clock(monkeypatch, rules.NOW)

    async def commits() -> int:
        return len(github.commits)

    async def twice() -> bool:
        return len(github.commits) == 2

    async with standby(monkeypatch, "rules-backup") as scheduler:
        await scheduler.turns()
        assert not github.commits and not agent
        await scheduler.lead()
        await until(commits, "提交到备份仓库")
        await scheduler.turns()
        assert len(github.commits) == 1
        clock.advance(timedelta(hours=24).total_seconds())
        await until(twice, "第二天再备份一次")
    paths = {entry["path"] for entry in github.trees[0]["tree"]}
    assert {"INDEX.md", "bots/alpha/AGENTS.md", "bots/alpha/docs/refunds.md"} <= paths


@pytest.mark.parametrize("missing", ["RULES_BACKUP_REPO", "RULES_BACKUP_TOKEN"])
async def test_rule_documents_stay_put_until_the_backup_is_fully_configured(
    work: dict[str, Counter[str]], monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    """仓库和令牌只配了一个：不备份，也不影响看护健康。"""
    monkeypatch.delenv(missing)
    reset_settings_cache()
    # 这条循环不转，借另一条的轮次计时。
    async with standby(monkeypatch, "cron", off="rules-backup") as scheduler:
        await scheduler.lead()
        await scheduler.turns()
    assert work["done"][_label(rules_backup, "run_due")] == 0
    assert work["done"][_label(cron, "run_tick")] > 0


async def test_the_team_wiki_is_compiled_daily_with_what_groups_agreed_on(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    model: Any,  # noqa: F811
    group_info: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await kb.seed(db_engine)
    await kb.seed_groups(db_engine)
    model.node.session_purge = 1
    clock = Clock(monkeypatch, kb.NOW)

    async def finished() -> list[KnowledgeRun]:
        rows = await db_session.scalars(
            select(KnowledgeRun)
            .where(KnowledgeRun.finished_at.is_not(None))
            .execution_options(populate_existing=True)
        )
        return list(rows)

    async def second() -> bool:
        return len(await finished()) == 2

    async with standby(monkeypatch, "knowledge") as scheduler:
        await scheduler.turns()
        assert model.calls == []
        await scheduler.lead()
        (run,) = await until(finished, "编译完一次")
        await scheduler.turns()
        assert run.status == "ok" and len(await finished()) == 1
        clock.advance(timedelta(days=1).total_seconds())
        await until(second, "第二天再编译一次")
    # 群里说定的事也进了：读群要能解开员工的飞书密钥，循环得把密钥交给它。
    assert "（群聊 2026-11-28，K-" in model.node.files[kb.LEAD_DIR]["docs/roles.md"]


async def test_requested_advice_is_written_and_its_owner_is_told(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    advice_model: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = await advice.seed(db_session)
    db_session.add(UsageAdvice(user_id=user.id))
    await db_session.commit()

    async def done() -> UsageAdvice | None:
        return await db_session.scalar(
            select(UsageAdvice)
            .where(UsageAdvice.finished_at.is_not(None))
            .execution_options(populate_existing=True)
        )

    async with standby(monkeypatch, "usage-advice-0", "usage-advice-1") as scheduler:
        await scheduler.turns()
        assert advice_model["calls"] == []
        await scheduler.lead()
        row = await until(done, "建议写好")
        await scheduler.turns()
    assert row.status == "done" and row.report == advice.REPORT
    # 两条循环并排认领，一份只做一次。
    assert len(advice_model["calls"]) == 1
    (notice,) = (await db_session.scalars(select(OutboxItem))).all()
    assert "http://localhost/my-advice" in str(notice.payload)
