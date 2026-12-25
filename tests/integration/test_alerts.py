from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from coreman.core.db.models import AlertState
from coreman.core.observability.alerts import observe


async def test_alert_holdoff_and_recovery_survive_transactions(db_session):
    now = datetime.now(UTC)
    assert not await observe(db_session, "queue", True, "alert_queue", now, delay=300)
    await db_session.commit()
    assert not await observe(
        db_session, "queue", True, "alert_queue", now + timedelta(seconds=299), delay=300
    )
    assert await observe(
        db_session, "queue", True, "alert_queue", now + timedelta(seconds=300), delay=300
    )
    await db_session.commit()
    assert not await observe(
        db_session, "queue", True, "alert_queue", now + timedelta(seconds=330), delay=300
    )
    assert await observe(
        db_session, "queue", False, "alert_queue", now + timedelta(seconds=360), delay=300
    )
    await db_session.commit()
    row = await db_session.scalar(select(AlertState))
    assert not row.active and not row.firing and row.generation == 1


async def test_evaluation_ignores_future_queue_and_detects_enabled_disconnected_bot(db_session):
    from coreman.core.bus import tasks
    from coreman.core.bus.tasks import NewTask
    from coreman.core.observability.alerts import tick
    from tests.integration.test_scheduler_reaper import _bot

    bot = await _bot(db_session)
    now = datetime.now(UTC)
    await tasks.enqueue(
        db_session, NewTask(bot_id=bot.id, kind="chat", run_after=now + timedelta(days=1))
    )
    await db_session.commit()
    await tick(db_session, now)
    await db_session.commit()
    queue = await db_session.get(AlertState, "queue")
    gateway = await db_session.get(AlertState, f"gateway:{bot.id}")
    assert not queue.active and gateway.active and not gateway.firing
    await tick(db_session, now + timedelta(seconds=301))
    await db_session.commit()
    await db_session.refresh(gateway)
    assert gateway.firing


async def test_assistants_alert_per_app_connection_not_per_record(db_session):
    from coreman.core.assistants.records import new_assistant_bot
    from coreman.core.bus import app_leases, instances
    from coreman.core.db.models import PlatformApp, User
    from coreman.core.observability.alerts import tick

    owner = User(login_name="zhangsan", display_name="张三")
    app = PlatformApp(
        platform="feishu",
        name="个人助理",
        capabilities=["assistant"],
        app_id="cli_example",
        secret_enc="x",
    )
    # 还没填 App ID 的应用网关不会去连，也就不该报断线。
    draft = PlatformApp(
        platform="feishu", name="个人助理（未填）", capabilities=["assistant"], secret_enc="x"
    )
    db_session.add_all([owner, app, draft])
    await db_session.flush()
    await db_session.refresh(app)
    assistant = new_assistant_bot(
        owner, app, relay_server_id=None, model="m", working_dir="/w", credentials_enc="x"
    )
    db_session.add(assistant)
    await db_session.commit()
    now = datetime.now(UTC)
    await tick(db_session, now)
    await db_session.commit()
    assert await db_session.get(AlertState, f"gateway:{assistant.id}") is None
    assert await db_session.get(AlertState, f"gateway:app:{draft.id}") is None
    connection = await db_session.get(AlertState, f"gateway:app:{app.id}")
    assert connection.active and not connection.firing
    # 应用连上之后告警解除。
    await instances.register(
        db_session, instance_id="gw-a", service="gateway-feishu", version="dev", capacity=None
    )
    await app_leases.ensure_rows(db_session)
    assert await app_leases.acquire(db_session, app.id, "gw-a") == 1
    await app_leases.set_state(db_session, app.id, "subscribed", instance_id="gw-a")
    await db_session.commit()
    await tick(db_session, datetime.now(UTC))
    await db_session.commit()
    await db_session.refresh(connection)
    assert not connection.active


async def test_auto_switch_alerts_follow_the_event_log(db_session):
    from coreman.core.bots import auto_switch
    from coreman.core.bots.auto_switch import Candidate
    from coreman.core.observability.alerts import tick
    from tests.integration.test_scheduler_reaper import _bot

    bot = await _bot(db_session)
    now = datetime.now(UTC)
    keys = ("auto_switch:cross_backend", "auto_switch:no_capacity", "auto_switch:failed")

    async def firing(at: datetime) -> list[bool]:
        await tick(db_session, at)
        await db_session.commit()
        rows = [await db_session.get(AlertState, key, populate_existing=True) for key in keys]
        return [bool(row and row.firing) for row in rows]

    def target(*, kind: str, lossy: bool) -> Candidate:
        return Candidate(
            tier=4 if lossy else 1,
            kind=kind,  # type: ignore[arg-type]
            node_id=bot.id,
            node_name="node-1",
            provider="codex" if lossy else "claude",
            relay_id=bot.id,
            seat_id=None if kind == "relay" else "aaaaaaaaaaaa",
            account="b@example.com",
            capacity="ok",
            used=10.0,
            lossy=lossy,
            needs_probe=False,
        )

    async def log(outcome: str, **kw: object) -> None:
        await auto_switch.record(
            db_session,
            bot_id=bot.id,
            trigger="limit_hit",
            mode="on",
            origin=None,
            outcome=outcome,
            now=now,
            **kw,  # type: ignore[arg-type]
        )
        await db_session.commit()

    assert await firing(now) == [False, False, False]
    # 同底座的切换、单个候选的失败、只记录的记录：都不告警。
    await log("switched", chosen=target(kind="seat", lossy=False))
    await log("failed", chosen=target(kind="seat", lossy=False), error="席位操作未完成")
    await log("observed", chosen=target(kind="relay", lossy=True))
    assert await firing(now) == [False, False, False]
    await log("switched", chosen=target(kind="relay", lossy=True))
    assert await firing(now) == [True, False, False]
    await log("waiting", resume_at=now + timedelta(hours=1))
    assert await firing(now) == [True, True, False]
    await log("failed", error="所有候选都没有换成", resume_at=now + timedelta(minutes=40))
    assert await firing(now) == [True, True, True]
    # 同一段时间里再多几条也只算这一次，不重复通知。
    await log("switched", chosen=target(kind="relay", lossy=True))
    row = await db_session.get(AlertState, keys[0], populate_existing=True)
    generation = row.generation
    assert await firing(now + timedelta(minutes=5)) == [True, True, True]
    row = await db_session.get(AlertState, keys[0], populate_existing=True)
    assert row.generation == generation
    # 半小时内没有新的跨底座切换：恢复；还在等额度的两项要等到预计恢复时间之后。
    assert await firing(now + timedelta(minutes=31)) == [False, True, True]
    assert await firing(now + timedelta(minutes=41)) == [False, True, False]
    assert await firing(now + timedelta(minutes=61)) == [False, False, False]


async def _queue_case(db_session, monkeypatch):
    """建一位员工、一个能认领的 worker 和一位告警接收人；返回 (员工, 入队函数, 评估函数)。"""
    from coreman.core.bus import instances, tasks
    from coreman.core.bus.tasks import NewTask
    from coreman.core.observability import alerts
    from tests.integration.test_scheduler_reaper import _bot

    bot = await _bot(db_session)
    await instances.register(
        db_session, instance_id="w1", service="worker", version="dev", capacity=30
    )
    await db_session.commit()
    sent: list[tuple[str, str]] = []

    async def emit(session, row, *, recovered, params=None):
        sent.append((row.key, alerts.alert_text(row, "zh", recovered=recovered, params=params)))

    monkeypatch.setattr(alerts, "emit", emit)

    async def put(session_key: str, run_after: datetime, *, serialize: bool = True) -> int:
        task = await tasks.enqueue(
            db_session,
            NewTask(
                bot_id=bot.id,
                kind="chat",
                session_key=session_key,
                run_after=run_after,
                payload={"serialize_session": True} if serialize else {},
            ),
        )
        await db_session.commit()
        return task.id

    async def tick(at: datetime) -> list[tuple[str, str]]:
        sent.clear()
        await alerts.tick(db_session, at)
        await db_session.commit()
        return [item for item in sent if item[0].startswith("queue")]

    return bot, put, tick


async def _run_with_output_at(db_session, bot, task_id: int, started: datetime, at: datetime):
    """认领并开跑一条任务，最后一次输出在 `at`；心跳一直正常。"""
    from sqlalchemy import update

    from coreman.core.bus import streams, tasks
    from coreman.core.chat import liveness
    from coreman.core.db.models import Task

    claimed = await tasks.claim(db_session, lane="normal", instance_id="w1")
    assert claimed is not None and claimed.id == task_id
    await tasks.start(db_session, task_id)
    await db_session.execute(
        update(Task).where(Task.id == task_id).values(claimed_at=started, started_at=started)
    )
    await streams.create(
        db_session,
        task_id=task_id,
        bot_id=bot.id,
        platform="wecom",
        stream_id=f"s{task_id}",
        reply_context={},
        lease_generation=1,
        running_since=started,
    )
    await streams.update(
        db_session, task_id, activity={"at": liveness.iso(at), "label": "运行命令"}
    )
    await db_session.commit()


async def test_a_message_waiting_for_a_task_that_still_has_output_is_not_a_backlog(
    db_session, monkeypatch
):
    now = datetime.now(UTC)
    bot, put, tick = await _queue_case(db_session, monkeypatch)
    prior = await put("zs", now - timedelta(minutes=50))
    await _run_with_output_at(
        db_session, bot, prior, now - timedelta(minutes=50), now - timedelta(minutes=2)
    )
    await put("zs", now - timedelta(minutes=30))
    assert await tick(now) == []
    # 等得再久，只要前一条还有输出就不报（容量那条要持续 300 秒才报，所以隔 301 秒再看一次）。
    assert await tick(now + timedelta(seconds=301)) == []
    row = await db_session.get(AlertState, "queue")
    assert not row.active


async def test_a_message_blocked_by_a_silent_task_names_the_task_not_the_capacity(
    db_session, monkeypatch
):
    from coreman.core.bus import tasks

    now = datetime.now(UTC)
    bot, put, tick = await _queue_case(db_session, monkeypatch)
    prior = await put("zs", now - timedelta(minutes=50))
    await _run_with_output_at(
        db_session, bot, prior, now - timedelta(minutes=50), now - timedelta(minutes=16)
    )
    await put("zs", now - timedelta(minutes=9))
    await put("zs", now - timedelta(minutes=8))
    [(key, content)] = await tick(now)
    assert key == f"queue:blocked:{prior}"
    assert "「b」" in content and f"任务 {prior} " in content
    assert "16 分钟没有输出" in content and "2 条消息" in content
    assert "请检查 worker 容量" not in content
    # 同一条任务只报一次，也不会过一会儿又按容量不足报。
    assert await tick(now + timedelta(seconds=301)) == []
    # 前一条结束后恢复，恢复通知也说清是哪条任务。
    await tasks.finish(db_session, prior, status="succeeded")
    await db_session.commit()
    [(key, content)] = await tick(now + timedelta(seconds=330))
    assert key == f"queue:blocked:{prior}" and f"任务 {prior} " in content
    assert "告警恢复" in content and "{" not in content


async def test_a_requeued_task_is_measured_from_its_latest_start(db_session, monkeypatch):
    """放回队列又重新开跑的任务，流里留着上一次的动作时间：不能一开跑就算没有输出。"""
    now = datetime.now(UTC)
    bot, put, tick = await _queue_case(db_session, monkeypatch)
    prior = await put("zs", now - timedelta(minutes=50))
    await _run_with_output_at(
        db_session, bot, prior, now - timedelta(minutes=1), now - timedelta(minutes=40)
    )
    await put("zs", now - timedelta(minutes=30))
    assert await tick(now) == []


async def test_a_claimable_task_nobody_takes_is_a_capacity_alert(db_session, monkeypatch):
    now = datetime.now(UTC)
    _bot, put, tick = await _queue_case(db_session, monkeypatch)
    await put("zs", now - timedelta(minutes=6))
    # 排在它后面的那条只是跟着等，不另外报。
    await put("zs", now - timedelta(minutes=6))
    assert await tick(now) == []
    [(key, content)] = await tick(now + timedelta(seconds=301))
    assert key == "queue" and "worker 容量" in content


async def test_a_hundred_queued_tasks_still_alert_whatever_they_wait_for(db_session, monkeypatch):
    now = datetime.now(UTC)
    _bot, put, tick = await _queue_case(db_session, monkeypatch)
    for i in range(100):
        await put(f"u{i}", now)
    assert await tick(now) == []
    [(key, _content)] = await tick(now + timedelta(seconds=300))
    assert key == "queue"


async def test_messages_held_by_a_workspace_that_is_not_ready_still_alert(db_session, monkeypatch):
    now = datetime.now(UTC)
    bot, put, tick = await _queue_case(db_session, monkeypatch)
    bot.workspace_state = "failed"
    task_id = await put("zs", now - timedelta(minutes=6))
    assert await tick(now) == []
    [(key, content)] = await tick(now + timedelta(seconds=301))
    assert key == "queue:held"
    assert "「b」" in content and str(task_id) in content and "工作目录" in content
    bot.workspace_state = "ready"
    await db_session.commit()
    await db_session.refresh(bot)
    # 目录好了却还没人领：从这时起按容量重新计时，原来那条恢复。
    [(key, content)] = await tick(now + timedelta(seconds=330))
    assert key == "queue:held" and "告警恢复" in content and "{" not in content


async def test_messages_behind_a_postponed_task_still_alert(db_session, monkeypatch):
    """同一对话排在前面的任务被推迟（等额度、等重试）：后面的领不了，也不是容量问题。"""
    now = datetime.now(UTC)
    _bot, put, tick = await _queue_case(db_session, monkeypatch)
    await put("zs", now + timedelta(hours=2))
    await put("zs", now - timedelta(minutes=6))
    assert await tick(now) == []
    [(key, _content)] = await tick(now + timedelta(seconds=301))
    assert key == "queue:held"


async def _relay_case(db_session, monkeypatch, **kw):
    """建一个运行时实例；返回 (实例, 改健康状态并评估一次的函数)。"""
    from coreman.core.db.models import RelayServer
    from coreman.core.observability import alerts
    from tests.integration.dispatch_helpers import target_bot

    bot = await target_bot(db_session, **kw)
    relay = await db_session.get(RelayServer, bot.relay_server_id)
    sent: list[str] = []

    async def emit(session, row, *, recovered, params=None):
        if not row.key.startswith("relay:"):
            return
        for locale in ("zh", "ja"):
            text = alerts.alert_text(row, locale, recovered=recovered, params=params)
            assert "{" not in text
        sent.append(alerts.alert_text(row, "zh", recovered=recovered, params=params))

    monkeypatch.setattr(alerts, "emit", emit)

    async def tick(at: datetime, status: str, detail: str | None = None) -> list[str]:
        sent.clear()
        relay.health_status, relay.health_detail = status, detail
        await db_session.commit()
        await alerts.tick(db_session, at)
        await db_session.commit()
        await db_session.refresh(relay)
        return list(sent)

    return relay, tick


async def test_a_brief_runtime_failure_sends_neither_an_alert_nor_a_recovery(
    db_session, monkeypatch
):
    now = datetime.now(UTC)
    _relay, tick = await _relay_case(db_session, monkeypatch)
    assert await tick(now, "down", "模型调用失败") == []
    assert await tick(now + timedelta(seconds=599), "down", "模型调用失败") == []
    assert await tick(now + timedelta(seconds=630), "healthy") == []
    # 再次异常重新计时。
    assert await tick(now + timedelta(seconds=660), "down") == []


async def test_a_lasting_runtime_failure_names_the_runtime_and_the_reason(db_session, monkeypatch):
    from coreman.core.db.models import RuntimeNode

    now = datetime.now(UTC)
    relay, tick = await _relay_case(db_session, monkeypatch)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    name = node.name
    assert await tick(now, "down", "weekly limit") == []
    [text] = await tick(now + timedelta(seconds=600), "down", "weekly limit\nresets 9pm")
    assert "运行告警" in text and f"「{name}」" in text and "claude" in text
    assert "weekly limit resets 9pm" in text
    assert await tick(now + timedelta(seconds=630), "down") == []
    [text] = await tick(now + timedelta(seconds=660), "healthy")
    assert "告警恢复" in text and f"「{name}」" in text and "已恢复正常" in text


async def test_a_disabled_runtime_is_not_reported_as_recovered(db_session, monkeypatch):
    now = datetime.now(UTC)
    relay, tick = await _relay_case(db_session, monkeypatch)
    await tick(now, "timeout")
    [text] = await tick(now + timedelta(seconds=600), "timeout")
    assert "原因：timeout" in text
    relay.is_active = False
    [text] = await tick(now + timedelta(seconds=630), "timeout")
    assert "不再监控" in text and "已恢复正常" not in text


async def test_private_runtimes_do_not_alert_administrators(db_session, monkeypatch):
    now = datetime.now(UTC)
    relay, tick = await _relay_case(db_session, monkeypatch, private_to="creator")
    assert await tick(now, "down") == []
    assert await tick(now + timedelta(hours=1), "down") == []
    assert await db_session.get(AlertState, f"relay:{relay.id}") is None
