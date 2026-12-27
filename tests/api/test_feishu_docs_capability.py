"""群文档工具的凭证只在签发它的那一轮、那个群里有效；换了任何一样都不能再用。"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, ChatSession, InboundEvent, Task
from coreman.core.feishu_docs import policy
from coreman.core.timeutils import utcnow
from tests.api.test_feishu_group_docs import URL, group, headers

LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


@pytest.fixture
async def turn(app: FastAPI, db_session: AsyncSession) -> tuple[Task, dict[str, Any], str]:
    """正在进行的一轮、凭证里写的内容，以及这份有效凭证。"""
    _, _, task = await group(db_session, app)
    token = (await headers(app, task))["Authorization"].removeprefix("Bearer ")
    claims = policy.read_capability(app.state.cipher, token)
    issued = {"task_id": task.id, "chat_id": claims.chat_id, "session_id": claims.session_id}
    return task, issued, token


async def _ask(client: httpx.AsyncClient, token: str) -> int:
    response = await client.post(URL, headers={"Authorization": f"Bearer {token}"}, json=LIST)
    assert ("tools" in response.text) == (response.status_code == 200)
    return response.status_code


@pytest.mark.parametrize(
    ("changed", "refused"),
    [
        pytest.param({"ttl_seconds": -1}, 401, id="expired"),
        pytest.param({"chat_id": "oc_other"}, 403, id="another-chat"),
        pytest.param({"session_id": uuid.uuid4()}, 403, id="another-session"),
        pytest.param({"task_id": 2**40}, 403, id="no-such-turn"),
    ],
)
async def test_a_token_that_does_not_match_the_turn_is_refused(
    client: httpx.AsyncClient,
    app: FastAPI,
    turn: tuple[Task, dict[str, Any], str],
    changed: dict[str, Any],
    refused: int,
) -> None:
    _, issued, good = turn
    # 只差这一项：原样的凭证能用，拒绝才只能是因为它。
    assert await _ask(client, good) == 200
    values = {**issued, "ttl_seconds": 600, **changed}
    assert await _ask(client, policy.issue_capability(app.state.cipher, **values)) == refused


async def test_a_token_signed_with_another_key_is_refused(
    client: httpx.AsyncClient, turn: tuple[Task, dict[str, Any], str]
) -> None:
    _, issued, good = turn
    forged = policy.issue_capability(Cipher(b"y" * 32), **issued, ttl_seconds=600)
    assert (await _ask(client, forged), await _ask(client, good)) == (401, 200)


@pytest.mark.parametrize(
    ("model", "changes"),
    [
        pytest.param(Task, {"status": "succeeded"}, id="turn-finished"),
        pytest.param(Task, {"cancel_requested_at": utcnow()}, id="turn-stopped"),
        pytest.param(Bot, {"enabled": False}, id="bot-disabled"),
        pytest.param(InboundEvent, {"chat_type": "single"}, id="private-chat"),
        pytest.param(ChatSession, {"relay_session_id": uuid.uuid4()}, id="conversation-reset"),
    ],
)
async def test_a_good_token_stops_working_once_the_turn_is_over(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    turn: tuple[Task, dict[str, Any], str],
    model: type[Any],
    changes: dict[str, Any],
) -> None:
    task, _, token = turn
    assert await _ask(client, token) == 200
    await _change(db_session, task, model, changes)
    assert await _ask(client, token) == 403


async def _change(
    session: AsyncSession, task: Task, model: type[Any], changes: dict[str, Any]
) -> None:
    key = {
        Task: task.id,
        Bot: task.bot_id,
        InboundEvent: task.inbound_event_id,
        ChatSession: (task.bot_id, task.session_key),
    }[model]
    row = await session.get_one(model, key, populate_existing=True)
    for name, value in changes.items():
        setattr(row, name, {**row.payload, **value} if name == "payload" else value)
    await session.commit()


def _raw(sender_type: str = "user", user_id: str = "human", chat_id: str = "oc_group") -> Any:
    """飞书推来的原始消息；默认值与落库的列一致。"""
    ids = {"user_id": user_id, "open_id": "ou_human"}
    return {
        "header": {"tenant_key": "tenant-test", "app_id": "cli_test"},
        "event": {
            "sender": {"sender_type": sender_type, "sender_id": ids},
            "message": {"chat_type": "group", "chat_id": chat_id},
        },
    }


@pytest.mark.parametrize(
    ("model", "changes"),
    [
        pytest.param(Task, {"kind": "cron_run"}, id="scheduled"),
        pytest.param(Task, {"payload": {"collaboration_id": 7}}, id="helping-another-bot"),
        pytest.param(InboundEvent, {"kind": "feedback"}, id="not-a-message"),
        pytest.param(
            InboundEvent,
            {"payload": {"sender": {"sender_type": "app"}, "raw": _raw(sender_type="app")}},
            id="sent-by-a-bot",
        ),
        pytest.param(InboundEvent, {"payload": {"raw": _raw(user_id="other")}}, id="other-sender"),
        pytest.param(InboundEvent, {"payload": {"raw": _raw(chat_id="oc_other")}}, id="other-chat"),
    ],
)
async def test_a_turn_no_person_opened_in_this_chat_has_no_docs_tools(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    turn: tuple[Task, dict[str, Any], str],
    model: type[Any],
    changes: dict[str, Any],
) -> None:
    task, _, token = turn
    # 原始消息照默认值重写一遍仍能用：下面被拒只因为改的那一项。
    await _change(db_session, task, InboundEvent, {"payload": {"raw": _raw()}})
    assert await _ask(client, token) == 200
    await _change(db_session, task, model, changes)
    assert await _ask(client, token) == 403
