"""看护进程的循环跑起来之后，外面看得到的结果：通知送出、授权取回、过期的清掉。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core import session_states
from coreman.core.bus import outbox
from coreman.core.chat import background_runs
from coreman.core.config import get_settings, reset_settings_cache
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    BackgroundRun,
    Bot,
    BotSkill,
    Escalation,
    GlobalSkill,
    OutboxItem,
    PlatformApp,
    RuntimeNode,
    SessionState,
    Setting,
    Skill,
    SkillSource,
    StoredObject,
    Task,
    User,
    UserIdentity,
    UserReached,
    WecomPersonalBinding,
    WorkspaceArchive,
)
from coreman.core.db.models.cloud_proxy import CloudPendingApproval
from coreman.core.escalations import service as escalation_service
from coreman.core.feishu_apps import registration
from coreman.core.knowledge import global_skills
from coreman.core.object_store import LocalObjectStore
from coreman.core.s3_store import S3ObjectStore
from coreman.core.systems_catalog import member_tower
from coreman.core.timeutils import utcnow
from coreman.runtime.scheduler import notifications
from tests.api import test_escalations as escalation_cases
from tests.api import test_feishu_app_scope_prompt as scope_cases
from tests.api import test_systems_catalog_member as member_cases
from tests.api import test_tower_reconcile as tower_cases
from tests.api import test_wecom_binding as wecom_cases
from tests.api import test_wecom_bot_provisions as provision_cases
from tests.api import test_workspace_archives as archive_cases
from tests.api import test_workspace_copies as copy_cases
from tests.api.test_systems_catalog_member import fake, fresh_caches  # noqa: F401 （夹具）
from tests.api.test_systems_catalog_member_tower import (  # noqa: F401 （夹具）
    WRITE,
    FakeTower,
    cards,
    state_of,
    towered,
)
from tests.api.test_tower_callback import pending_chat, resumes
from tests.api.test_wecom_personal import PERSONAL_BOT, PERSONAL_SECRET, SENDER, bind
from tests.api.test_workspace_copies import stage  # noqa: F401 （夹具）
from tests.integration.scheduler_loop_helpers import Clock, standby, until
from tests.integration.test_scheduler_reaper import _one_round
from tests.integration.worker_helpers import seed_bot


async def _outbox(session: AsyncSession, **where: Any) -> list[OutboxItem]:
    rows = await session.scalars(
        select(OutboxItem)
        .filter_by(**where)
        .order_by(OutboxItem.id)
        .execution_options(populate_existing=True)
    )
    return list(rows)


# ---- 通知投递 ----------------------------------------------------------------


async def test_queued_notifications_go_out_one_after_another_without_a_pause(
    app: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in (1, 2, 3):
        await outbox.add(
            db_session,
            bot_id=None,
            platform="wecom",
            kind="notify",
            dedupe_key=f"notice-{number}",
            target={},
            payload={"content": f"第 {number} 条"},
        )
    await db_session.commit()
    sent: list[tuple[str, int]] = []
    loop = "scheduler-notifications"

    async with standby(monkeypatch, "notifications") as scheduler:

        async def send(session: AsyncSession, item: OutboxItem, cipher: Cipher) -> None:
            # 平台应用的密钥要拿进程的主密钥解。
            assert cipher.decrypt(app.state.cipher.encrypt("s", "aad"), "aad") == "s"
            sent.append((item.payload["content"], scheduler.rounds[loop]))

        monkeypatch.setattr(notifications, "send_notification", send)
        await scheduler.turns()
        assert sent == []
        await scheduler.lead()

        async def delivered() -> bool:
            return all(item.status == "sent" for item in await _outbox(db_session))

        await until(delivered, "三条都送出")
    assert [content for content, _ in sent] == ["第 1 条", "第 2 条", "第 3 条"]
    # 三条之间没有停下来睡过。
    assert len({rounds for _, rounds in sent}) == 1


# ---- 求助催办 ----------------------------------------------------------------


async def test_an_unanswered_escalation_is_nudged_and_a_stuck_attachment_is_closed(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await escalation_cases.setup(client, db_session)
    asked = await client.post(
        "/api/infra/escalations",
        json={"bot_key": bot.bot_key, "to_user_id": "recipient", "question": "请确认结果"},
    )
    assert asked.status_code == 200, asked.text
    waiting = await db_session.scalar(select(Escalation))
    assert waiting is not None
    now = datetime.now(UTC)
    waiting.activated_at, waiting.last_polled_at = now - timedelta(seconds=500), now
    # 另一件：对方回了附件，下载附件的任务没做完就没了。
    answered = Escalation(
        **{
            column.key: getattr(waiting, column.key)
            for column in Escalation.__table__.columns
            if column.key not in {"id", "escalation_id", "group_id", "request_id"}
        }
    )
    answered.escalation_id, answered.group_id = "esc-media", "group-media"
    # 同一个人同时只能有一件在等：这件问的是另一个人。
    answered.to_user_id, answered.to_platform_user_id = bot.created_by, "creator"
    answered.status = "replied"
    answered.replies = [{"message_id": "m1", "media": {"type": "file", "status": "pending"}}]
    db_session.add_all(
        [
            answered,
            Task(
                bot_id=bot.id,
                kind="escalation_media",
                status="failed",
                error_code="worker_lost",
                payload={"escalation_id": "esc-media", "message_id": "m1"},
            ),
        ]
    )
    await db_session.execute(update(OutboxItem).values(status="sent"))
    await db_session.commit()
    real, failures = escalation_service.tick, [1]

    async def flaky(session: AsyncSession, moment: datetime) -> int:
        count = await real(session, moment)
        if failures:
            failures.pop()
            raise RuntimeError("boom")
        return count

    monkeypatch.setattr(escalation_service, "tick", flaky)

    async def nudged() -> list[OutboxItem]:
        return await _outbox(db_session, status="pending")

    async with standby(monkeypatch, "escalations") as scheduler:
        await scheduler.turns()
        assert await nudged() == []
        await scheduler.lead()
        # 头一轮催到一半出错、整轮退回，下一轮照样催出去。
        await until(nudged, "催办通知入队")
        await scheduler.turns()
    assert not failures
    keys = [item.dedupe_key for item in await nudged()]
    assert len(keys) == len(set(keys)) == 2
    assert any("nudge1" in key for key in keys) and any("media_failed" in key for key in keys)
    await db_session.refresh(waiting)
    await db_session.refresh(answered)
    assert waiting.nudge_stage == 1
    assert answered.replies[0]["media"]["status"] == "failed"


# ---- 审批对账 ----------------------------------------------------------------


@pytest.mark.parametrize("configured", [True, False])
async def test_a_decision_whose_callback_was_lost_still_takes_effect(
    app: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    """回调没送到的批准由对账补上，续接只续一次；没配发送密钥就不去问。"""
    monkeypatch.setenv("TOWER_URL", tower_cases.URL)
    if configured:
        monkeypatch.setenv("TOWER_SENDER_KEY", tower_cases.KEY)
    else:
        monkeypatch.delenv("TOWER_SENDER_KEY", raising=False)
    reset_settings_cache()
    await pending_chat(db_session)

    async def approved() -> bool:
        row = await db_session.get(CloudPendingApproval, "cm-1-aa", populate_existing=True)
        return row is not None and row.status == "approved"

    with respx.mock(assert_all_called=False) as mock:
        route = mock.get(f"{tower_cases.URL}/v1/approvals").mock(
            return_value=httpx.Response(
                200, json={"items": [tower_cases.item("cm-1-aa")], "next_cursor": "c1"}
            )
        )
        async with standby(monkeypatch, "tower-reconcile") as scheduler:
            await scheduler.turns()
            assert not route.called
            await scheduler.lead()
            if configured:
                await until(approved, "补上批准")
            await scheduler.turns()
        assert route.called == configured
        if configured:
            assert route.calls[0].request.headers["X-API-Key"] == tower_cases.KEY
    assert await approved() == configured
    assert len(await resumes(db_session)) == (1 if configured else 0)


# ---- 附件与旧副本清理 ----------------------------------------------------------


async def _source() -> Any:
    yield b"content"


async def _stored(session: AsyncSession, identity: uuid.UUID) -> bool:
    row = await session.scalar(select(StoredObject.id).where(StoredObject.id == identity))
    return row is not None


async def test_expired_attachments_go_away_even_after_a_failed_round(
    app: Any, db_session: AsyncSession, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只用本地存储：到期的文件和记录都删、没到期的留着；目录一时不对，好了之后接着清。"""
    monkeypatch.setenv("OBJECT_STORAGE_ROOT", str(tmp_path))
    reset_settings_cache()
    store = LocalObjectStore(str(tmp_path), get_settings().master_key_bytes, "http://testserver")
    ages = {"old.txt": 3, "new.txt": 0}
    old, new = [
        await store.put(
            db_session,
            _source(),
            filename=name,
            content_type="text/plain",
            now=utcnow() - timedelta(days=days),
        )
        for name, days in ages.items()
    ]
    old_id, new_id = old.id, new.id
    await db_session.commit()
    # 附件目录被换成了链接：清理拒绝动手，每轮都报错。
    aside = tmp_path / "aside"
    store.root.rename(aside)
    store.root.symlink_to(aside)

    async def cleaned() -> bool:
        return not await _stored(db_session, old_id)

    async with standby(monkeypatch, "objects") as scheduler:
        await scheduler.lead()
        await scheduler.turns()
        assert not await cleaned() and (aside / old_id.hex).exists()
        store.root.unlink()
        aside.rename(store.root)
        await until(cleaned, "到期附件清掉")
    assert not (store.root / old_id.hex).exists()
    assert await _stored(db_session, new_id) and (store.root / new_id.hex).exists()


async def test_the_bucket_is_swept_together_with_unfinished_archives_and_old_sessions(
    client: httpx.AsyncClient,
    app: Any,
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key, value in {
        "OBJECT_STORAGE_ROOT": str(tmp_path),
        "S3_BUCKET": "test-bucket",
        "S3_ACCESS_KEY": "synthetic-access-key",
        "S3_SECRET_KEY": "synthetic-secret-key",
        "S3_ENDPOINT": "https://internal.example.com",
    }.items():
        monkeypatch.setenv(key, value)
    reset_settings_cache()
    _, bucket, _ = archive_cases.configure(app, monkeypatch, public=False)
    bot, relay, headers = await archive_cases.prepare(db_session)
    long_ago = utcnow() - timedelta(days=30)
    # 桶里：到期的附件、传了一天还没传完的归档。
    s3 = S3ObjectStore(get_settings())
    attachment = StoredObject(
        id=uuid.uuid4(),
        backend="s3",
        filename="old.txt",
        content_type="text/plain",
        size=7,
        sha256="",
        expires_at=long_ago,
        storage_metadata={"store_id": s3.store_id},
    )
    db_session.add(attachment)
    begun = await client.post(
        archive_cases.NODE + "/begin",
        json={
            "server_id": str(relay.id),
            "working_dir": bot.working_dir,
            "kind": "file",
            "path": "jobs/a.mp4",
        },
        headers=headers,
    )
    assert begun.status_code == 200, begun.text
    await db_session.execute(
        update(WorkspaceArchive).values(created_at=utcnow() - timedelta(days=2))
    )
    # 库里：到期的会话状态。本地：到期的附件。
    await session_states.open_turn(
        db_session,
        bot_id=bot.id,
        backend="claude",
        relay_session_id=uuid.uuid4(),
        relay_id=relay.id,
        ttl_hours=1,
        now=long_ago,
    )
    local = await LocalObjectStore(
        str(tmp_path), get_settings().master_key_bytes, "http://testserver"
    ).put(db_session, _source(), filename="a", content_type="text/plain", now=long_ago)
    local_id = local.id
    key = s3.object_key(attachment)
    bucket.objects[key] = 7
    await db_session.commit()
    listing, down = bucket.list_objects_v2, [True]

    def list_objects_v2(**args: Any) -> Any:
        if down:
            raise ConnectionError("bucket unreachable")
        return listing(**args)

    monkeypatch.setattr(bucket, "list_objects_v2", list_objects_v2, raising=False)

    async def left() -> set[str]:
        rows = {
            "附件": select(StoredObject.id),
            "归档": select(WorkspaceArchive.id),
            "会话状态": select(SessionState.id),
        }
        return {name for name, stmt in rows.items() if await db_session.scalar(stmt.limit(1))}

    async def nothing_left() -> bool:
        return not await left()

    async with standby(monkeypatch, "objects") as scheduler:
        await scheduler.turns()
        assert await left() == {"附件", "归档", "会话状态"} and bucket.aborted == []
        await scheduler.lead()
        await scheduler.turns()
        # 桶连不上：本地那份照清，桶里的留到下一轮。
        assert not await _stored(db_session, local_id)
        assert await left() == {"附件", "归档", "会话状态"}
        down.clear()
        await until(nothing_left, "桶里的也清掉")
    assert bucket.aborted == ["upload-1"] and key not in bucket.objects


async def test_the_copy_left_behind_after_a_move_is_removed_when_it_is_due(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    stage: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await copy_cases.switch(client, db_session, stage, stage.target)
    # 换走三十一天之后。
    Clock(monkeypatch, utcnow() + timedelta(days=31))

    async def gone() -> bool:
        return await copy_cases.copies(db_session) == []

    async with standby(monkeypatch, "workspace-copies") as scheduler:
        await scheduler.turns()
        assert stage.source_dir.exists() and not await gone()
        await scheduler.lead()
        await until(gone, "旧副本删掉")
    assert not stage.source_dir.exists()
    assert (stage.target_dir / "app.py").exists()


# ---- 扫码与授权的取回 ----------------------------------------------------------


async def test_a_scanned_employee_is_collected_after_its_creator_left_the_page(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    scans = provision_cases._fake(monkeypatch)
    await provision_cases._member(client, db_session)
    started = str((await provision_cases._start(client))["id"])
    await provision_cases._due(db_session, started)
    scans.results.append(provision_cases._bound("aib-left"))

    async def state(wanted: str) -> bool:
        return (await provision_cases._row(db_session, started)).status == wanted

    async with standby(monkeypatch, "wecom-provisions") as scheduler:
        await scheduler.turns()
        assert scans.queried == []
        await scheduler.lead()
        await until(lambda: state("succeeded"), "取回扫码结果")
        row = await provision_cases._row(db_session, started)
        assert row.wecom_bot_id == "aib-left" and row.secret_enc
        # 取回来的密钥过了暂存期没人用，也由它清掉。
        row.expires_at = utcnow() - timedelta(seconds=1)
        await db_session.commit()
        await until(lambda: state("expired"), "清掉过期密钥")
    assert (await provision_cases._row(db_session, started)).secret_enc is None


async def test_confirmed_app_permissions_are_reported_back_on_the_card(
    app: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, _, feishu, row = await scope_cases._started(db_session, app, monkeypatch)
    feishu.results.append(registration.Poll("succeeded", "cli_test", "rotated-secret", "ou_x"))
    before = len(await _outbox(db_session, kind="card_update"))

    async def consumed() -> bool:
        await db_session.refresh(row)
        return row.status == "consumed"

    async with standby(monkeypatch, "feishu-app-scopes") as scheduler:
        await scheduler.turns()
        assert not await consumed()
        await scheduler.lead()
        await until(consumed, "取回飞书的确认结果")
    updates = await _outbox(db_session, kind="card_update")
    assert len(updates) == before + 1 and "权限补上了" in str(updates[-1].payload["card"])


async def test_a_personal_scan_is_bound_after_the_member_left_the_page(
    client: httpx.AsyncClient, app: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本人的加密用户号还没见过：要经公司的自建应用换成明文，才认得出是他。"""
    scans = provision_cases._fake(monkeypatch)
    user = await wecom_cases.member(client, db_session)
    await db_session.execute(update(UserIdentity).values(open_id=None))
    db_session.add(
        PlatformApp(
            platform="wecom",
            name="登录",
            capabilities=["login"],
            corp_id="ww-demo",
            app_id="1000001",
            secret_enc=app.state.cipher.encrypt("synthetic-secret", "platform_apps.secret_enc"),
        )
    )
    await db_session.commit()
    assert (await client.post(wecom_cases.BASE + "/scan")).status_code == 200
    scans.results.append(provision_cases._bound(PERSONAL_BOT, PERSONAL_SECRET))
    await db_session.execute(update(WecomPersonalBinding).values(scan_next_poll_at=None))
    await db_session.commit()

    async def settled() -> WecomPersonalBinding | None:
        row = await db_session.get(WecomPersonalBinding, user.id, populate_existing=True)
        return row if row is not None and row.scan_status != "pending" else None

    api = "https://qyapi.weixin.qq.com/cgi-bin"
    with respx.mock(assert_all_called=False) as mock:
        wecom_cases.mock_wecom(mock)
        mock.get(f"{api}/gettoken").mock(
            return_value=httpx.Response(
                200, json={"errcode": 0, "access_token": "t", "expires_in": 7200}
            )
        )
        mock.post(f"{api}/batch/openuserid_to_userid").mock(
            return_value=httpx.Response(
                200,
                json={
                    "errcode": 0,
                    "userid_list": [{"open_userid": SENDER, "userid": "binder"}],
                    "invalid_open_userid_list": [],
                },
            )
        )
        async with standby(monkeypatch, "wecom-personal") as scheduler:
            await scheduler.turns()
            assert scans.queried == []
            await scheduler.lead()
            row = await until(settled, "取回扫码结果")
    assert (row.scan_status, row.status) == ("succeeded", "bound"), row.scan_error


async def test_expiry_reminders_are_looked_at_every_ten_minutes(
    app: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _ = await seed_bot(db_session)
    user = User(login_name="remind", display_name="提醒", source="sync")
    db_session.add(user)
    await db_session.flush()
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="chat-remind"))

    def authorized(hours: int) -> dict[str, Any]:
        at = datetime.now(UTC) - timedelta(days=6, hours=hours)
        return {"todo:read": {"state": "ok", "authorized_at": at.isoformat()}}

    row = await bind(db_session, app, user, capabilities=authorized(12))
    clock = Clock(monkeypatch, datetime.now(UTC))

    async def sent(count: int) -> bool:
        return len(await _outbox(db_session, kind="send")) == count

    async with standby(monkeypatch, "wecom-personal") as scheduler:
        await scheduler.turns()
        assert await sent(0)
        await scheduler.lead()
        await until(lambda: sent(1), "头一次提醒")
        # 又有一份快到期了：扫码结果每几秒取一次，提醒要等满十分钟才再看。
        await db_session.refresh(row)
        row.reminded_at, row.capabilities = None, authorized(10)
        await db_session.commit()
        await scheduler.turns()
        clock.advance(599)
        await scheduler.turns()
        assert await sent(1)
        clock.advance(1)
        await until(lambda: sent(2), "十分钟后的提醒")
    first, _ = await _outbox(db_session, kind="send")
    assert first.target == {"chat_id": "chat-remind"}
    assert "http://testserver/my-wecom" in first.payload["markdown"]


# ---- 主循环里顺带做的三件 -------------------------------------------------------


@pytest.mark.parametrize("broken", [None, "写操作改发", "后台阶段", "补装技能"])
async def test_the_main_loop_also_moves_writes_ends_background_runs_and_installs_skills(
    app: Any,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    fake: Any,  # noqa: F811
    towered: FakeTower,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    broken: str | None,
) -> None:
    """一轮主循环里三件都做；其中一件出错，另外两件和排在后面的过期清理照做。"""
    bot, _, _, access = await member_cases.setup(db_session)
    async with member_cases.agent(app, access) as client:
        staged = await member_cases.call(client, "systems_call", WRITE)
    assert staged["via"] == "tower"
    # 审批平台上一个半小时没人理；管理员设的是等一小时。
    state = await state_of(db_session, staged["confirmation_id"])
    state.state = {**state.state, "tower_at": (utcnow() - timedelta(minutes=90)).isoformat()}
    db_session.add(Setting(key=member_tower.WAIT_SETTING, value=60))
    # 一段后台阶段到了时限。
    relay_id = (await db_session.get(Bot, bot.id)).relay_server_id
    node = await db_session.scalar(select(RuntimeNode))
    node.heartbeat_at = utcnow()
    run = BackgroundRun(
        bot_id=bot.id,
        session_key="oc_chat",
        relay_session_id=uuid.uuid4(),
        origin_task_id=1,
        owner_platform_user_id="ou_owner",
        node_id=node.id,
        relay_server_id=relay_id,
        platform="feishu",
        chat_id="oc_chat",
        chat_type="group",
        origin_message_id="om_origin",
        tasks=[],
        deadline=utcnow() - timedelta(minutes=1),
        card_ref={"task_id": 1},
    )
    # 勾成全局的技能，这位员工还没装。
    committee = User(login_name="keeper", display_name="委员", role="ai_committee", source="sync")
    source = SkillSource(
        key="tools", label="Tools", git_url="https://git.example.com/example/skills.git"
    )
    db_session.add_all([run, committee, source])
    await db_session.flush()
    skill = Skill(name="file-share", source_id=source.id, enabled=True, env_groups=[])
    db_session.add(skill)
    await db_session.flush()
    db_session.add(GlobalSkill(skill_id=skill.id, set_by=committee.id))
    # 半年前就做完的一件，早过了保留期。
    long_ago = utcnow() - timedelta(days=180)
    expired = Task(bot_id=bot.id, kind="chat", status="succeeded", payload={}, finished_at=long_ago)
    db_session.add(expired)
    await db_session.flush()
    expired_id = expired.id
    await db_session.commit()

    async def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    places = {
        "写操作改发": (member_tower, "fall_back"),
        "后台阶段": (background_runs, "tick"),
        "补装技能": (global_skills, "sweep"),
    }
    if broken is not None:
        monkeypatch.setattr(*places[broken], boom)
    await _one_round(monkeypatch)

    done = set()
    if towered.withdrawn and await cards(db_session, bot.id):
        assert (await state_of(db_session, staged["confirmation_id"])).state["route"] == "feishu"
        done.add("写操作改发")
    await db_session.refresh(run)
    if run.close_reason == "expired":
        control = select(Task).where(Task.kind == background_runs.CONTROL_KIND)
        assert await db_session.scalar(control) is not None
        done.add("后台阶段")
    installed = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
    if installed is not None:
        assert installed.status == "installing" and installed.installed_globally
        done.add("补装技能")
    assert done == set(places) - {broken}
    assert await db_session.scalar(select(Task.id).where(Task.id == expired_id)) is None
