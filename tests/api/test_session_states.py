"""会话状态进对象存储（平台侧）：开轮记账、归属、增量与完整、有效期、换机时哪些不用搬。"""

import uuid
from datetime import timedelta

from sqlalchemy import select

from coreman.core import session_states as states
from coreman.core.db.models import RelayServer, RuntimeNode, SessionState, StoredObject
from coreman.core.timeutils import utcnow
from tests.api.test_workspace_archives import configure, prepare
from tests.fakes.runtime_node import attach_node

NODE = "/api/infra/session-states"


async def setup(client, app, db_session, monkeypatch):
    cfg, fake, clients = configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    sid = uuid.uuid4()

    async def open_turn(relay_id=None, now=None):
        spec = await states.open_turn(
            db_session,
            bot_id=bot.id,
            backend=relay.model_provider,
            relay_session_id=sid,
            relay_id=relay_id or relay.id,
            ttl_hours=72,
            now=now or utcnow(),
        )
        await db_session.commit()
        return spec

    async def call(spec, action, **body):
        return await client.post(
            f"{NODE}/{spec['id']}/{action}",
            json={"server_id": str(relay.id), **body},
            headers=headers,
        )

    async def store(spec, size=10, *, full=False, base=None, blob=None):
        if blob is None:
            slot = (await call(spec, "upload", size=size)).json()["data"]
            assert slot["url"].startswith("https://public.example.com/put_object/")
            fake.objects[slot["url"].rsplit("put_object/", 1)[1]] = size
            blob = slot["id"]
        item = {"area": "project", "path": f"{sid}.jsonl", "size": size}
        return await call(
            spec,
            "commit",
            turn=spec["turn"],
            base=spec["generation"] if base is None else base,
            full=full,
            ttl_hours=72,
            files=[item],
            blob={
                "id": blob,
                "size": size,
                "sha256": "a" * 64,
                "writes": [{**item, "offset": 0}],
            },
        )

    async def row():
        return await db_session.scalar(
            select(SessionState).execution_options(populate_existing=True)
        )

    return bot, relay, sid, open_turn, call, store, row


async def test_turns_are_stored_incrementally_then_replaced(client, app, db_session, monkeypatch):
    _, _, _, open_turn, call, store, row = await setup(client, app, db_session, monkeypatch)
    first = await open_turn()
    assert first["turn"] == 1 and first["generation"] == 0 and first["latest"] is True
    # 还没存过的，头一份必须是完整的。
    assert (await store(first)).status_code == 409
    done = await store(first, full=True)
    assert done.status_code == 200, done.text
    second = await open_turn()
    assert second["generation"] == 1 and second["latest"] is True
    assert (await store(second, base=7)).status_code == 409
    assert len((await store(second)).json()["data"]["blobs"]) == 2
    data = (await call(second, "fetch")).json()["data"]
    assert data["generation"] == 2 and len(data["blobs"]) == 2
    assert all("/get_object/" in blob["url"] for blob in data["blobs"])

    third = await open_turn()
    old = [uuid.UUID(blob["id"]) for blob in data["blobs"]]
    assert len((await store(third, full=True)).json()["data"]["blobs"]) == 1
    now = utcnow()
    objects = {item.id: item for item in await db_session.scalars(select(StoredObject))}
    for item in objects.values():
        await db_session.refresh(item)
    assert all(objects[identity].expires_at <= now for identity in old)
    live = uuid.UUID((await row()).blobs[0]["id"])
    assert objects[live].expires_at > now + timedelta(hours=72)


async def test_only_the_relay_of_the_last_turn_may_write_or_read(
    client, app, db_session, monkeypatch
):
    _, _, _, open_turn, call, store, _ = await setup(client, app, db_session, monkeypatch)
    spec = await open_turn()
    assert (await store(spec, full=True)).status_code == 200
    moved = await open_turn(relay_id=uuid.uuid4())
    assert (await store(spec, full=True, blob=str(uuid.uuid4()))).status_code == 410
    assert (await call(moved, "fetch")).status_code == 410
    anonymous = await client.post(f"{NODE}/{spec['id']}/fetch", json={})
    assert anonymous.status_code == 401


async def test_unstored_turn_is_reported_and_expired_state_starts_over(
    client, app, db_session, monkeypatch
):
    _, _, _, open_turn, _, store, row = await setup(client, app, db_session, monkeypatch)
    assert (await store(await open_turn(), full=True)).status_code == 200
    await open_turn()
    assert (await open_turn())["latest"] is False
    later = utcnow() + timedelta(days=30)
    spec = await open_turn(now=later)
    assert spec["generation"] == 0 and (await row()).blobs == []
    assert await states.sweep(db_session, later + timedelta(days=30)) == 1


async def test_wrong_size_or_foreign_object_is_refused(client, app, db_session, monkeypatch):
    _, _, _, open_turn, call, store, _ = await setup(client, app, db_session, monkeypatch)
    spec = await open_turn()
    slot = (await call(spec, "upload", size=5)).json()["data"]
    assert (await store(spec, full=True, blob=slot["id"], size=6)).status_code != 200
    foreign = StoredObject(
        backend="s3",
        id=uuid.uuid4(),
        filename="x",
        content_type="x",
        size=10,
        sha256="",
        expires_at=utcnow() + timedelta(days=1),
    )
    db_session.add(foreign)
    await db_session.commit()
    assert (await store(spec, full=True, blob=str(foreign.id))).status_code == 409


async def test_disabled_without_s3(client, db_session):
    _, relay, headers = await prepare(db_session)
    result = await client.post(
        f"{NODE}/{uuid.uuid4()}/fetch", json={"server_id": str(relay.id)}, headers=headers
    )
    assert result.status_code == 404


async def test_switch_skips_sessions_that_are_stored(client, app, db_session, monkeypatch):
    from coreman.core.bots import workspace_transfer
    from coreman.core.relay.agent_client import AgentError

    bot, relay, sid, open_turn, _, store, _ = await setup(client, app, db_session, monkeypatch)
    target = RelayServer(
        name="target",
        host="relay.test",
        clawrelay_port=80,
        model_provider=relay.model_provider,
    )
    db_session.add(target)
    await db_session.flush()
    await attach_node(db_session, target)
    await db_session.commit()

    async def latest():
        return await states.latest_on(db_session, bot.id, relay, target, utcnow())

    assert (await store(await open_turn(), full=True)).status_code == 200
    # 目标节点太旧，不会取：照旧搬。
    assert await latest() == set()
    node = await db_session.get(RuntimeNode, target.runtime_node_id)
    capability = node.capabilities[relay.model_provider]
    node.capabilities = {
        **node.capabilities,
        relay.model_provider: {**capability, states.RUNTIME_CAPABILITY: True},
    }
    await db_session.commit()
    assert await latest() == {sid}

    answers = {"current": [str(sid)]}
    calls = []

    async def node_call(server, cipher, operation, payload=None, **_kwargs):
        calls.append(operation)
        if isinstance(answers, Exception):
            raise answers
        if operation == "ping":
            return {}
        assert payload["stored"] is True
        return answers

    monkeypatch.setattr(workspace_transfer, "call_agent", node_call)

    async def copy():
        calls.clear()
        return await workspace_transfer.copy_sessions(
            db_session, bot, relay, target, "a", "a", None, only={sid}, stored={sid}
        )

    assert await copy() == {sid} and calls == ["session-mirror-status"]
    # 源节点说存的不是最新的：退回逐个搬。
    answers = {"current": []}
    assert await copy() == set() and "ping" in calls
    # 源节点连不上：按平台记的算。
    answers = AgentError("连接中断", code="connection_lost")
    assert await copy() == {sid}
    # 又开了一轮、还没存上：不算。
    await open_turn()
    assert await latest() == set()
