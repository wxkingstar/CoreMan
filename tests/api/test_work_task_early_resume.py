"""在页面上换了凭证、换了账号之后，停着等它的任务当场就能接着做，不等到原定时间、也不用人再去叫。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from coreman.core.bots import switch_relay
from coreman.core.db.models import Bot, CredentialBinding, CredentialRequest
from coreman.core.personal_credentials import store
from tests.api.conftest import login_existing
from tests.api.test_bots_extra import _setup as _bots
from tests.api.test_runtime_seats import SEAT, base, fake_node, prepare
from tests.integration.test_work_task_early_resume import (
    colleague_on,
    quota_waiter,
    resumes_now,
    still_waits,
)
from tests.integration.test_work_task_stuck import _fresh, _queued, _started
from tests.integration.test_work_task_wakeups import _settle, _turn


@pytest.mark.parametrize("page", ["by_employee", "by_item"])
async def test_a_new_credential_value_resumes_the_task_waiting_for_it(
    client, app, db_session, page: str
):
    """「我的凭证」里按员工改、按条目改都一样：等这个变量的任务以存凭证的人的身份接着做。"""
    bot, row, _, alice, bob, _ = await _started(db_session)
    keys = ("GH_TOKEN", "OTHER_KEY")
    await store.save(
        db_session,
        app.state.cipher,
        bot_id=bot.id,
        user_id=bob.id,
        fields=[{"key": key, "label": key, "secret": True} for key in keys],
        values=dict.fromkeys(keys, "old-value-1234"),
    )
    turn = await _turn(db_session, row)
    db_session.add(
        CredentialRequest(
            bot_id=bot.id,
            user_id=bob.id,
            origin_kind="chat",
            origin_task_id=turn.id,
            origin_chat_id=f"work:{row.code}",
            origin_chat_type="single",
            fields=[{"key": "GH_TOKEN", "label": "GitHub 令牌", "secret": True}],
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    await db_session.flush()
    await _settle(db_session, row, bot, turn, "已经给 bob 发了表单", status="success")
    assert (await _fresh(db_session, row)).waiting_on["credential"]["keys"] == ["GH_TOKEN"]
    saved = {
        binding.env_key: binding.credential_id
        for binding in await db_session.scalars(select(CredentialBinding))
    }

    async def change(key: str) -> None:
        where = f"credentials/{bot.id}/{key}" if page == "by_employee" else ""
        r = await client.put(
            f"/api/me/{where or f'credential-items/{saved[key]}'}", json={"value": "new-value-5678"}
        )
        assert r.status_code == 200, r.text

    await login_existing(client, db_session, bob)
    # 改的是它没在等的那个：照旧停着。
    await change("OTHER_KEY")
    assert await _queued(db_session, row) == []
    assert (await _fresh(db_session, row)).waiting_on["kind"] == "human"

    await change("GH_TOKEN")
    (queued,) = await _queued(db_session, row)
    assert (queued.user_id, queued.payload["work_trigger"]) == (bob.id, "credential")
    assert "bob已保存凭证 GH_TOKEN" in queued.payload["work_note"]
    assert (await _fresh(db_session, row)).waiting_on["kind"] == "queue"


async def test_switching_the_seat_brings_tasks_waiting_for_quota_forward(
    client, db_session, monkeypatch
):
    node, relay = await prepare(client, db_session)
    fake_node(monkeypatch)
    bot = await db_session.scalar(select(Bot).where(Bot.relay_server_id == relay.id))
    row = await quota_waiter(db_session, bot)

    # 换到本来就在用的席位：账号没变，照旧等到恢复时间。
    same = await client.post(f"{base(node)}/default/activate")
    assert same.status_code == 200, same.text
    assert await still_waits(db_session, row)

    switched = await client.post(f"{base(node)}/{SEAT}/activate")
    assert switched.status_code == 200, switched.text
    assert await resumes_now(db_session, row)


async def test_moving_the_employee_by_hand_brings_tasks_waiting_for_quota_forward(
    client, db_session, monkeypatch
):
    async def not_configured(*_args: object, **_kwargs: object) -> tuple[str, bool, set]:
        return "not_configured", False, set()

    # 搬记忆、搬文件另有用例，这里不连节点。
    monkeypatch.setattr(switch_relay, "prepare_switch", not_configured)
    created, relays, _ = await _bots(client, db_session)
    bot = await db_session.get(Bot, uuid.UUID(str(created["id"])))
    row = await quota_waiter(db_session, bot)
    others = await colleague_on(db_session, bot, uuid.UUID(relays["codex01"]))

    async def move(to: dict[str, str], version: object) -> object:
        r = await client.post(
            f"/api/admin/bots/{bot.id}/switch-relay",
            json=to,
            headers={"If-Match": f'"{version}"'},
        )
        assert r.status_code == 200, r.text
        return r.json()["data"]["bot"]["version"]

    # 只换模型：还是原来的账号，照旧等。
    version = await move(
        {"relay_server_id": relays["claude01"], "model": "claude-opus-5-6"}, created["version"]
    )
    assert await still_waits(db_session, row)
    await move({"relay_server_id": relays["codex01"]}, version)
    assert await resumes_now(db_session, row)
    assert await still_waits(db_session, others)
