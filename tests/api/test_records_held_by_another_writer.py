"""记忆回收、求助通知、登录授权、过期文件清理：别处正改着同一条记录时，按它提交后的结果办。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update

from coreman.core import notifications
from coreman.core.db.models import (
    Escalation,
    Memory,
    OAuthClient,
    OAuthGrant,
    OutboxItem,
    StoredObject,
    User,
)
from coreman.core.knowledge.memory import MemoryInput, collect
from coreman.core.oauth import server
from coreman.core.object_store import LocalObjectStore
from tests.api.test_escalations import setup
from tests.integration.first_writer import meanwhile, uncommitted
from tests.integration.test_object_store import source
from tests.integration.worker_helpers import seed_bot


@pytest.mark.parametrize(
    ("ages", "outcome", "kept"),
    [((2, 1), "updated", "后到的"), ((1, 2), "stale", "先到的")],
    ids=["late-is-newer", "late-is-older"],
)
async def test_two_nodes_reporting_a_new_memory_keep_one_file(
    db_engine, db_session, ages, outcome, kept
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    now = datetime.now(UTC)

    def report(content: str, age: int):
        entry = MemoryInput(
            working_dir=bot.working_dir,
            file_name="notes.md",
            content=content,
            file_mtime=now - timedelta(minutes=age),
        )
        return lambda session: collect(session, relay, [entry], now)

    async with uncommitted(db_engine) as first:
        assert (await report("先到的", ages[0])(first))["created"] == 1
        late, waited = await meanwhile(db_engine, first, report("后到的", ages[1]))
    assert waited
    assert (late["created"], late[outcome]) == (0, 1)
    assert list(await db_session.scalars(select(Memory.content))) == [kept]


@pytest.mark.parametrize(
    "change",
    [{"status": "replied"}, {"status": "cancelled"}, {"rounds": 1}],
    ids=["replied", "cancelled", "next-round"],
)
async def test_question_is_not_sent_once_it_is_being_settled(
    client, db_engine, db_session, monkeypatch, change
) -> None:
    """提问还在排队，求助那边正被答复、取消或进入下一轮：等它提交，然后不再打扰对方。"""
    bot, _, _, cipher = await setup(client, db_session)
    sent: list[str] = []

    async def deliver(self, *, content, **_) -> None:
        sent.append(content)

    monkeypatch.setattr(notifications.WeComClient, "send_message", deliver)
    created = await client.post(
        "/api/infra/escalations",
        json={"bot_key": bot.bot_key, "to_user_id": "recipient", "question": "确认"},
    )
    assert created.status_code == 200, created.text
    item = await db_session.scalar(select(OutboxItem))
    await notifications.send_notification(db_session, item, cipher)
    await db_session.commit()
    assert len(sent) == 1

    async def send(session) -> str:
        try:
            await notifications.send_notification(session, item, cipher)
        except notifications.NotificationSkipped:
            return "skipped"
        return "sent"

    async with uncommitted(db_engine) as first:
        await first.execute(update(Escalation).values(**change))
        outcome, waited = await meanwhile(db_engine, first, send)
    assert (outcome, waited, len(sent)) == ("skipped", True, 1)


async def test_revoking_during_a_renewal_ends_the_renewed_login(db_engine, db_session) -> None:
    """退出登录时客户端正在续期：刚换出来的那一对也一起失效。"""
    user = User(login_name="alice", display_name="Alice", source="sync")
    db_session.add_all(
        [user, OAuthClient(client_id="cmc_demo", client_name="Demo", redirect_uris=[])]
    )
    await db_session.flush()
    grant = OAuthGrant(
        client_id="cmc_demo",
        user_id=user.id,
        scope="mcp",
        refresh_hash=server.digest("cmr_demo"),
        refresh_expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    db_session.add(grant)
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        renewed, _ = await server.refresh_grant(
            first, refresh_token="cmr_demo", client_id="cmc_demo", scope=None
        )
        _, waited = await meanwhile(
            db_engine, first, lambda s: server.revoke(s, "cmr_demo", "cmc_demo")
        )
    assert waited
    db_session.expire_all()
    with pytest.raises(server.Unauthenticated):
        await server.authenticate(db_session, renewed.access_token, "mcp")
    with pytest.raises(server.OAuthError, match="已吊销"):
        await server.refresh_grant(
            db_session, refresh_token=renewed.refresh_token, client_id="cmc_demo", scope=None
        )


async def test_expired_file_is_cleaned_by_one_round_only(db_engine, db_session, tmp_path) -> None:
    """换主的一瞬两个调度进程同时清理：后到的跳过正在删的那几条，不等也不重复计数。"""
    now = datetime.now(UTC)
    store = LocalObjectStore(str(tmp_path), b"x" * 32, "https://example.test")
    await store.put(
        db_session, source(), filename="old", content_type="text/plain", now=now - timedelta(days=2)
    )
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        assert await store.cleanup(first, now) == 1
        assert not [path for path in tmp_path.rglob("*") if path.is_file()]
        late, waited = await meanwhile(db_engine, first, lambda s: store.cleanup(s, now))
    assert (late, waited) == (0, False)
    assert await db_session.scalar(select(func.count()).select_from(StoredObject)) == 0
