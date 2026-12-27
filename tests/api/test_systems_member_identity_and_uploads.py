"""业务系统认不出成员时各入口怎么说明；没有声明长度的上传也受大小限制。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from coreman.api.routers import systems_catalog as router
from coreman.core.db.models import OutboxItem, StoredObject, SystemCall, User
from coreman.core.systems_catalog import confirm, context, uploads
from tests.api import test_systems_proxy_upload as proxy_upload
from tests.api.test_systems_catalog import bearer, call
from tests.api.test_systems_catalog_member import agent, modern, rpc, setup
from tests.api.test_systems_catalog_member import call as member_call
from tests.api.test_systems_proxy import proxied_turn
from tests.api.test_systems_write_confirm import (
    batch,
    draft,
    last_update,
    press,
    release,
    resumed,
    run_click,
    stage,
    turn,
)
from tests.fakes.business_system import FakeBusinessSystem, install

# 复用上传用例的临时存储。
storage = proxy_upload.storage
READ = {"system": "stock", "operation_id": "listDocuments", "query": {"status": "confirmed"}}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeBusinessSystem:
    system = FakeBusinessSystem()
    install(monkeypatch, system)
    return system


@pytest.fixture(autouse=True)
def fresh_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(context, "_own_tokens", {})
    monkeypatch.setattr(context, "_own_perms", {})
    monkeypatch.setattr(router, "_member_limit", router._RateLimit(120))


async def _no_email(session: Any, user: User) -> None:
    user.email = None
    await session.commit()


async def _same_prefix(session: Any, user: User) -> None:
    assert user.email is not None
    prefix = user.email.split("@")[0]
    session.add(User(login_name="other", display_name="另一位", email=f"{prefix}@example.org"))
    await session.commit()


UNKNOWN = pytest.mark.parametrize(
    ("lose", "reason"),
    [(_no_email, "email_missing"), (_same_prefix, "email_prefix_ambiguous")],
    ids=["no-email", "same-prefix"],
)
Lose = Callable[[Any, User], Awaitable[None]]


# 认不出成员 --------------------------------------------------------------------------------------


@UNKNOWN
async def test_an_employees_turn_is_told_the_member_has_no_identity(
    client, app, db_session, fake, lose: Lose, reason: str
) -> None:
    _, user, task = await proxied_turn(db_session)
    await lose(db_session, user)
    auth = bearer(app, task, user)
    for name, arguments in (("systems_browse", {}), ("systems_call", READ)):
        out = await call(client, auth, name, arguments)
        assert out == {"error": "subject_unavailable", "reason": reason}
    # 没有身份就什么都不发，包括拉目录。
    assert fake.requests == []


@UNKNOWN
async def test_a_members_own_agent_still_browses_but_cannot_call(
    app, db_session, fake, lose: Lose, reason: str
) -> None:
    _, member, _, access = await setup(db_session)
    await lose(db_session, member)
    fake.requests.clear()
    async with agent(app, access) as mine:
        systems = (await member_call(mine, "systems_browse", {}))["systems"]
        assert [item["key"] for item in systems] == ["stock"]
        detail = await member_call(
            mine, "systems_describe", {"system": "stock", "operation_id": "listDocuments"}
        )
        assert detail["operation_id"] == "listDocuments"
        listed = await rpc(mine, "tools/list")
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert "systems_search" in names and "systems_call" not in names
        for name, arguments in (("systems_call", READ), ("systems_call_result", {"id": "x"})):
            out = await member_call(mine, name, arguments)
            assert (out["error"], out["reason"]) == ("subject_unavailable", reason)
            assert "管理员" in out["message"]
        waiting = await modern(
            mine, "tasks/get", {"taskId": "00000000-0000-0000-0000-000000000000"}
        )
        assert waiting.json()["error"]["message"] == "Task not found"
    assert fake.requests == []
    assert list(await db_session.scalars(select(SystemCall.id))) == []


@UNKNOWN
async def test_a_confirmed_write_is_not_sent_once_the_member_has_no_identity(
    client, app, db_session, db_engine, fake, lose: Lose, reason: str
) -> None:
    bot, user, task = await turn(db_session, app)
    (staged,) = await stage(client, app, task, user, draft("SKU-1"))
    assert staged["status"] == "pending_confirmation"
    assert await release(app, task)
    await lose(db_session, user)
    state = await batch(db_session)
    clicked = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, clicked) == "systems_write_unavailable"
    assert not any(request.method == "POST" for request in fake.requests)
    assert "无法以你的身份调用业务系统" in await last_update(db_session)
    (follow,) = await resumed(db_session)
    assert "都没有执行" in follow.payload[confirm.RESULT_KEY]
    # 确认卡已经用掉：补上邮箱后再点旧卡也不会执行。
    again = await press(db_session, bot, task, state.id)
    assert await run_click(db_session, db_engine, again) == "expired"
    sent = await db_session.scalars(select(OutboxItem.id).where(OutboxItem.kind == "send"))
    assert len(list(sent)) == 1


# 上传大小 ----------------------------------------------------------------------------------------


async def test_an_upload_without_a_declared_length_is_cut_off_at_the_limit(
    client, app, db_session, fake, storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(uploads, "UPLOAD_LIMIT", 1024)
    _, user, task = await proxied_turn(db_session)
    auth = bearer(app, task, user)

    async def piped(chunks: int) -> AsyncIterator[bytes]:
        for _ in range(chunks):
            yield b"x" * 512

    async def put(chunks: int) -> Any:
        response = await client.put(
            uploads.UPLOAD_PATH,
            params={"filename": "stock.csv"},
            content=piped(chunks),
            headers={**auth, "content-type": "text/csv"},
        )
        assert "content-length" not in response.request.headers
        return response

    refused = await put(4)
    assert refused.status_code == 413, refused.text
    assert list(await db_session.scalars(select(StoredObject.id))) == []
    objects = Path(app.state.settings.object_storage_root) / "objects"
    assert list(objects.iterdir()) == []
    # 刚好到上限的照收，内容完整。
    accepted = await put(2)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["bytes"] == 1024
    (stored,) = objects.iterdir()
    assert stored.read_bytes() == b"x" * 1024
