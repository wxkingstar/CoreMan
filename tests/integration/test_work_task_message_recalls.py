"""依据的群消息被撤回：从飞书的答复里认出撤回，读不到不算；撤回后什么算重发；附件原文件一并删掉。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Bot,
    InboundEvent,
    OutboxItem,
    StoredObject,
    WorkTaskAttachment,
    WorkTaskEvent,
    WorkTaskMessage,
)
from coreman.core.object_store import LocalObjectStore
from coreman.core.work_tasks import sources
from tests.integration.test_group_observe import CHAT
from tests.integration.test_work_task_sources import _queued, _setup
from tests.integration.worker_helpers import MASTER

CIPHER = Cipher(MASTER)
OPEN = "https://open.feishu.cn/open-apis"
MINUTE = timedelta(minutes=1)

ALIVE = httpx.Response(
    200,
    json={
        "code": 0,
        "data": {
            "items": [
                {
                    "message_id": "om_ask",
                    "msg_type": "text",
                    "deleted": False,
                    "updated": False,
                    "body": {"content": json.dumps({"text": "查一下上周退货率"})},
                }
            ]
        },
    },
)
RECALLED = httpx.Response(
    200, json={"code": 0, "data": {"items": [{"message_id": "om_ask", "deleted": True}]}}
)


class Feishu:
    """假的飞书：取令牌、读那条消息。`token`、`message` 是此刻的答复，给异常就当连不上。"""

    def __init__(self) -> None:
        self.token: Any = httpx.Response(
            200, json={"code": 0, "tenant_access_token": "t", "expire": 7200}
        )
        self.message: Any = ALIVE

    def answer(self, what: str) -> Any:
        def reply(request: httpx.Request) -> httpx.Response:
            found = getattr(self, what)
            if isinstance(found, Exception):
                raise found
            return found

        return reply


@pytest.fixture
def feishu() -> Iterator[Feishu]:
    fake = Feishu()
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{OPEN}/auth/v3/tenant_access_token/internal").mock(
            side_effect=fake.answer("token")
        )
        mock.get(f"{OPEN}/im/v1/messages/om_ask").mock(side_effect=fake.answer("message"))
        yield fake


async def _task(db_session, now: datetime):  # type: ignore[no-untyped-def]
    """alice 三分钟前在群里提的一件事，员工正在做；收到消息的机器人配好了飞书应用。"""
    row, origin, worker = await _setup(db_session, now)
    reader = await db_session.get(Bot, origin.bot_id)
    reader.credentials_enc = CIPHER.encrypt(
        json.dumps({"app_id": "cli_demo", "app_secret": "s"}), CREDENTIALS_AAD
    )
    await db_session.commit()
    return row, origin, worker


async def _tick(db_session, at: datetime) -> int:  # type: ignore[no-untyped-def]
    count = await sources.tick(db_session, at, CIPHER, "")
    await db_session.commit()
    return count


async def _mark(db_session) -> WorkTaskMessage:  # type: ignore[no-untyped-def]
    return (
        await db_session.scalars(
            select(WorkTaskMessage)
            .where(WorkTaskMessage.message_id == "om_ask")
            .execution_options(populate_existing=True)
        )
    ).one()


# ---- 从飞书的答复里认出撤回 --------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        RECALLED,
        httpx.Response(200, json={"code": 230110, "msg": "message deleted"}),
        httpx.Response(400, json={"code": 230110, "msg": "message deleted"}),
    ],
    ids=["marked_deleted", "error_code", "error_code_http_400"],
)
async def test_a_recalled_message_pauses_the_task(db_session, feishu: Feishu, answer) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(UTC)
    row, _, _ = await _task(db_session, now)
    feishu.message = answer
    assert await _tick(db_session, now) == 1
    await db_session.refresh(row)
    assert row.status == "waiting" and row.waiting_on["by"] == sources.RECALL_KIND
    assert (await _mark(db_session)).state == "recalled"
    said = await db_session.scalars(
        select(WorkTaskEvent.human_text).where(WorkTaskEvent.work_task_id == row.id)
    )
    assert any("撤回了一条消息，先暂停：查一下上周退货率" in line for line in said)


@pytest.mark.parametrize(
    ("what", "answer"),
    [
        ("message", httpx.Response(400, json={"code": 230002, "msg": "bot not in chat"})),
        ("message", httpx.Response(400, json={"code": 99991672, "msg": "no permission"})),
        ("message", httpx.Response(502, text="bad gateway")),
        ("message", httpx.ReadTimeout("slow")),
        ("message", httpx.ConnectError("down")),
        ("message", httpx.Response(200, json={"code": 0, "data": {"items": []}})),
        ("token", httpx.Response(200, json={"code": 10014, "msg": "app secret invalid"})),
        # 令牌答复里的有效期是空的：客户端抛的不是飞书错误。
        (
            "token",
            httpx.Response(200, json={"code": 0, "tenant_access_token": "t", "expire": None}),
        ),
        ("credentials", None),
    ],
    ids=[
        "not_in_chat",
        "no_permission",
        "server_error",
        "timeout",
        "unreachable",
        "nothing_found",
        "token_refused",
        "token_malformed",
        "no_credentials",
    ],
)
async def test_a_message_that_cannot_be_read_is_not_a_recall(  # type: ignore[no-untyped-def]
    db_session, feishu: Feishu, what: str, answer
) -> None:
    """飞书抖动、应用缺权限时读不到：不能当成撤回，把群里正在做的事都停掉。"""
    now = datetime.now(UTC)
    row, origin, _ = await _task(db_session, now)
    if what == "credentials":
        reader = await db_session.get(Bot, origin.bot_id)
        reader.credentials_enc = ""
        await db_session.commit()
    else:
        setattr(feishu, what, answer)
    assert await _tick(db_session, now) == 0
    await db_session.refresh(row)
    assert row.status == "in_progress" and row.waiting_on is None
    mark = await _mark(db_session)
    # 记下查过了，但不算「看到它还在」：之后真撤回了，重发从上一次确实看到时算起。
    assert (mark.state, mark.checked_at, mark.alive_at) == ("alive", now, origin.received_at)

    # 恢复之后照常认得出撤回。
    if what != "credentials":
        feishu.token = Feishu().token
        feishu.message = RECALLED
        assert await _tick(db_session, now + 2 * MINUTE) == 1
        assert (await _mark(db_session)).state == "recalled"


# ---- 撤回之后，什么算重发 ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("seen_first", "said"),
    [
        (True, {"sender_platform_user_id": "u2", "sender_open_id": "ou_u2"}),
        # 撤回之前说的：上一次看到原消息还在时，这句已经在群里了。
        (True, {"received_at": -1 * MINUTE}),
        (True, {"chat_id": "oc_other"}),
        (True, {"kind": "card_action"}),
        (True, {"received_at": 8 * MINUTE}),
        # 原消息自己：群里另一个机器人晚一点也收到了它，不是新消息。
        (False, {"platform_msg_id": "om_ask", "received_at": -2 * MINUTE}),
    ],
    ids=["someone_else", "said_before", "another_group", "a_click", "too_late", "another_copy"],
)
async def test_only_what_he_says_there_after_the_recall_is_a_resend(
    db_session,  # type: ignore[no-untyped-def]
    feishu: Feishu,
    seen_first: bool,
    said: dict[str, Any],
) -> None:
    """别的话都不能当成新要求交回员工：照样问他这件事还做不做。"""
    now = datetime.now(UTC)
    row, _, worker = await _task(db_session, now)
    if seen_first:
        assert await _tick(db_session, now) == 0
    values = {
        "platform_msg_id": "om_new",
        "kind": "message",
        "chat_id": CHAT,
        "sender_platform_user_id": "u1",
        "sender_open_id": "ou_u1",
        "received_at": 3 * MINUTE,
        **said,
    }
    values["received_at"] = now + values["received_at"]
    db_session.add(
        InboundEvent(
            # 与原消息不是同一个机器人收到的：同一条消息每个机器人各收一份。
            bot_id=worker.id,
            platform="feishu",
            chat_type="group",
            payload={"parts": [{"type": "text", "text": "中午吃什么"}]},
            reply_context={"chat_id": values["chat_id"], "message_id": values["platform_msg_id"]},
            **values,
        )
    )
    await db_session.commit()

    feishu.message = RECALLED
    assert await _tick(db_session, now + 2 * MINUTE) == 1
    assert await _tick(db_session, now + 10 * MINUTE) == 1
    assert (await _mark(db_session)).state == "asked"
    await db_session.refresh(row)
    assert row.status == "waiting" and row.waiting_on["by"] == sources.RECALL_KIND
    assert await _queued(db_session, worker) == []
    (card,) = await db_session.scalars(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{row.id}:recall:%"))
    )
    assert "还要继续吗" in str(card.payload["card"])


async def test_words_sent_before_the_recall_was_noticed_are_a_resend(
    db_session,  # type: ignore[no-untyped-def]
    feishu: Feishu,
) -> None:
    """撤回后马上重发，平台下一次查看时才发现撤回：重发的话已经在群里，照样算，不再问他。"""
    now = datetime.now(UTC)
    _, _, worker = await _task(db_session, now)
    assert await _tick(db_session, now) == 0
    db_session.add(
        InboundEvent(
            bot_id=worker.id,
            platform="feishu",
            platform_msg_id="om_new",
            kind="message",
            chat_type="group",
            chat_id=CHAT,
            sender_platform_user_id="u1",
            sender_open_id="ou_u1",
            payload={"parts": [{"type": "text", "text": "查一下上周退款率"}]},
            reply_context={"chat_id": CHAT, "message_id": "om_new"},
            received_at=now + MINUTE,
        )
    )
    await db_session.commit()
    feishu.message = RECALLED
    assert await _tick(db_session, now + 2 * MINUTE) == 1
    assert await _tick(db_session, now + 10 * MINUTE) == 1
    assert (await _mark(db_session)).state == "resent"
    (turn,) = await _queued(db_session, worker)
    assert "查一下上周退款率" in turn.payload["work_note"]


# ---- 带来的附件 --------------------------------------------------------------------------


async def test_a_recalled_file_is_gone_from_storage_too(
    db_session,  # type: ignore[no-untyped-def]
    feishu: Feishu,
    tmp_path: Path,
) -> None:
    """发错的文件撤回了：任务页上看不到，原文件也在下一次清理时删掉；别的消息带来的不动。"""
    now = datetime.now(UTC)
    row, _, _ = await _task(db_session, now)
    store = LocalObjectStore(str(tmp_path), b"x" * 32, "https://example.test")

    async def attached(message_id: str, words: bytes) -> StoredObject:
        async def content() -> AsyncIterator[bytes]:
            yield words

        stored = await store.put(
            db_session, content(), filename="a.pdf", content_type="application/pdf", now=now
        )
        # 任务没结束，附件一直留着。
        stored.expires_at = now + timedelta(days=3650)
        db_session.add(
            WorkTaskAttachment(
                work_task_id=row.id,
                object_id=stored.id,
                filename="a.pdf",
                content_type="application/pdf",
                size=stored.size,
                sha256=stored.sha256,
                source="feishu",
                message_id=message_id,
            )
        )
        return stored

    # 一条消息可以带好几个文件。
    wrong = [await attached("om_ask", b"one"), await attached("om_ask", b"two")]
    kept = await attached("om_other", b"three")
    await db_session.commit()
    feishu.message = RECALLED
    assert await _tick(db_session, now) == 1

    assert list(await db_session.scalars(select(WorkTaskAttachment.object_id))) == [kept.id]
    assert await store.cleanup(db_session, now) == 2
    await db_session.commit()
    assert not any(store.path(one.id).exists() for one in wrong) and store.path(kept.id).exists()
