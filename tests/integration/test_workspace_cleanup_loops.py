"""看护进程真的去清：旧副本登记、过期附件、没传完的上传、过期的会话存档。

各项自己的规则由各自的用例核对；这里放好该清的数据、把看护进程跑起来，看库里和存储里还剩什么。
"""

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core import workspace_archives as archives
from coreman.core.bots import stale_copies
from coreman.core.config import get_settings, reset_settings_cache
from coreman.core.db.models import SessionState, StoredObject, WorkspaceArchive, WorkspaceCopy
from coreman.core.object_store import object_store
from coreman.core.s3_store import S3ObjectStore
from coreman.core.timeutils import utcnow
from coreman.runtime.scheduler.service import LOCK_SQL, SchedulerService
from tests.api.test_workspace_archives import FakeS3
from tests.integration.worker_helpers import seed_bot

pytestmark = pytest.mark.usefixtures("runtime_settings")
LOOPS = ("scheduler-workspace-copies", "scheduler-objects")


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runtime_settings: None) -> FakeS3:
    """本机附件目录加一个 S3 桶（请求落到假的客户端上）。"""
    for name, value in {
        "OBJECT_STORAGE_ROOT": str(tmp_path / "storage"),
        "S3_BUCKET": "test-bucket",
        "S3_ACCESS_KEY": "synthetic-access-key",
        "S3_SECRET_KEY": "synthetic-secret-key",
        "S3_ENDPOINT": "https://objects.example.com",
    }.items():
        monkeypatch.setenv(name, value)
    reset_settings_cache()
    fake = FakeS3()
    monkeypatch.setattr(S3ObjectStore, "client", lambda self: fake)
    return fake


@pytest.fixture
def rounds(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """两个清理循环不等满一两分钟就开始下一轮；记下各跑过几轮。"""
    counts: Counter[str] = Counter()
    original = SchedulerService._sleep

    async def sleep(self: SchedulerService, seconds: float) -> None:
        task = asyncio.current_task()
        name = task.get_name() if task else ""
        if name in LOOPS:
            counts[name] += 1
            seconds = 0.02
        await original(self, seconds)

    monkeypatch.setattr(SchedulerService, "_sleep", sleep)
    return counts


async def _overdue(session: AsyncSession, fake: FakeS3) -> dict[str, Path]:
    """每一项各放一条到期的；本机附件另放一条没到期的。返回两个本机附件的路径。"""
    cfg, now = get_settings(), utcnow()
    bot, relay, _ = await seed_bot(session)

    async def body() -> AsyncIterator[bytes]:
        yield b"attachment"

    local = object_store(cfg, "local")
    paths = {}
    for name, stored_at in (("expired", now - timedelta(days=2)), ("fresh", now)):
        row = await local.put(
            session, body(), filename=name, content_type="text/plain", now=stored_at
        )
        paths[name] = local.path(row.id)
    remote = S3ObjectStore(cfg)
    gone = StoredObject(
        id=uuid.uuid4(),
        backend="s3",
        filename="old.bin",
        content_type="application/octet-stream",
        size=1,
        sha256="0" * 64,
        expires_at=now - timedelta(hours=1),
        storage_metadata={"store_id": remote.store_id},
    )
    session.add(gone)
    fake.objects[remote.object_key(gone)] = 1
    # 前天开始传、一直没传完。
    upload = await archives.begin(
        session, cfg, bot_id=bot.id, path="outputs/a.mp4", kind="file", now=now
    )
    upload.created_at = now - timedelta(days=2)
    session.add(
        SessionState(
            bot_id=bot.id,
            backend="claude",
            relay_session_id=uuid.uuid4(),
            relay_id=relay.id,
            expires_at=now - timedelta(minutes=1),
        )
    )
    # 员工又回到了登记成旧副本的那个目录：到期时这条登记作废，不用问节点。
    session.add(
        WorkspaceCopy(
            bot_id=bot.id,
            relay_server_id=relay.id,
            working_dir=bot.working_dir,
            left_at=now - timedelta(days=8),
            next_attempt_at=now - timedelta(days=1),
        )
    )
    await session.commit()
    return paths


async def _left(session: AsyncSession) -> dict[str, int]:
    counts = {
        model.__tablename__: await session.scalar(select(func.count()).select_from(model))
        for model in (StoredObject, WorkspaceArchive, SessionState, WorkspaceCopy)
    }
    await session.rollback()
    return counts


@asynccontextmanager
async def _running() -> AsyncIterator[SchedulerService]:
    svc = SchedulerService(port=0, tick_seconds=0.2, cleanup_seconds=60, leader_retry_seconds=0.1)
    task = asyncio.create_task(svc.run())
    try:
        yield svc
    finally:
        svc.request_stop("test")
        await asyncio.wait_for(task, 10)


async def _until(condition: Callable[[], Awaitable[bool]]) -> bool:
    for _ in range(300):
        if await condition():
            return True
        await asyncio.sleep(0.02)
    return False


async def test_overdue_items_are_cleaned_and_a_failed_round_is_retried(
    db_session: AsyncSession,
    storage: FakeS3,
    rounds: Counter[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = await _overdue(db_session, storage)
    delete_objects, tick = storage.delete_objects, stale_copies.tick
    failures: list[str] = []

    def flaky_delete(**args: Any) -> dict[str, Any]:
        if "objects" not in failures:
            failures.append("objects")
            raise RuntimeError("存储暂时不可用")
        return delete_objects(**args)

    async def flaky_tick(*args: Any) -> dict[str, int]:
        if "copies" not in failures:
            failures.append("copies")
            raise RuntimeError("数据库暂时不可用")
        return await tick(*args)

    monkeypatch.setattr(storage, "delete_objects", flaky_delete)
    monkeypatch.setattr(stale_copies, "tick", flaky_tick)
    # 只剩那条没到期的本机附件。
    expected = {
        "stored_objects": 1,
        "workspace_archives": 0,
        "session_states": 0,
        "workspace_copies": 0,
    }

    async def cleaned() -> bool:
        return await _left(db_session) == expected

    async with _running():
        await _until(cleaned)
    assert await _left(db_session) == expected
    assert sorted(failures) == ["copies", "objects"]
    assert paths["fresh"].exists() and not paths["expired"].exists()
    assert storage.objects == {} and storage.uploads == {}
    assert storage.aborted == ["upload-1"]


async def test_standby_instance_leaves_everything_to_the_leader(
    db_engine: AsyncEngine, db_session: AsyncSession, storage: FakeS3, rounds: Counter[str]
) -> None:
    """看护权在别的实例手里：照常轮询，但一条都不动。"""
    paths = await _overdue(db_session, storage)
    before = await _left(db_session)
    async with db_engine.connect() as leader:
        assert await leader.scalar(text(LOCK_SQL))
        try:
            async with _running() as svc:

                async def polled() -> bool:
                    return all(rounds[name] >= 3 for name in LOOPS)

                assert await _until(polled)
                assert not svc.is_leader
        finally:
            # 会话级的锁不随连接还回连接池而释放。
            await leader.execute(text("SELECT pg_advisory_unlock_all()"))
    assert await _left(db_session) == before
    assert paths["expired"].exists() and len(storage.objects) == 1 and storage.aborted == []
