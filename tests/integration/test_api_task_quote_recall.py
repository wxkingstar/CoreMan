"""员工在私聊里引用业务系统任务的结果接着问：图片多、图片过期、做过写操作、又附了新附件、
换过新会话、在别的会话里引用，分别带进来什么。"""

from __future__ import annotations

import base64
import json
import re
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from coreman.core.api_tasks import uploads
from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    ApiTaskUpload,
    Bot,
    ChatSession,
    FeishuDelivery,
    InboundEvent,
    SystemCall,
)
from coreman.core.timeutils import utcnow
from tests.integration.test_api_task_clients import (
    _content,
    _finished_api_task,
    _quote,
    _setup,
)
from tests.integration.test_api_tasks import _run
from tests.integration.test_chat_handler import chat_task
from tests.integration.worker_helpers import MASTER

RECALLED = "业务系统「资料录入」里发起"
LINK = re.compile(r"^(\d+)\. \S+/api/infra/tasks/uploads/([0-9a-f-]{36})/raw\?token=(\S+)$", re.M)


def _text(body: dict[str, Any]) -> str:
    content = body["messages"][1]["content"]
    if isinstance(content, str):
        return content
    return "\n".join(str(p.get("text") or "") for p in content)


def _images(body: dict[str, Any]) -> list[bytes]:
    return [
        base64.b64decode(p["image_url"]["url"].partition("base64,")[2])
        for p in _content(body)
        if p.get("type") == "image_url"
    ]


async def _seeded(session):  # type: ignore[no-untyped-def]
    row, member, client = await _setup(session)
    return await session.get(Bot, row.id), member, client


async def test_many_images_come_back_as_eight_plus_links(db_engine, db_session):
    bot, member, client = await _seeded(db_session)
    _, ids = await _finished_api_task(
        db_engine, db_session, client, member, images=uploads.INLINE + 3
    )
    data = {i: (await db_session.get(ApiTaskUpload, i)).data for i in ids}
    # 第二张过了保留期，被平台清掉。
    (await db_session.get(ApiTaskUpload, ids[1])).expires_at = utcnow() - timedelta(minutes=1)
    await db_session.flush()
    assert await uploads.sweep(db_session, utcnow()) == 1
    await db_session.commit()
    left = [ids[0], *ids[2:]]

    fake = await _run(db_engine, await _quote(db_session, bot, "om_result"))
    body = fake.requests[0]
    assert _images(body) == [bytes(data[i]) for i in left[: uploads.INLINE]]
    text = _text(body)
    assert "图片：原任务共 11 张。" in text
    assert "其中 1 张已过保留期，看不到了。" in text
    assert "前 8 张附在这条消息里。" in text
    # 余下的按顺序接着编号给链接，令牌就是给那张图签的。
    links = LINK.findall(text)
    assert [(n, i) for n, i, _ in links] == [("9", str(left[8])), ("10", str(left[9]))]
    assert "24 小时内有效" in text
    for index, identity, token in links:
        assert int(index) and uploads.link_valid(
            Cipher(MASTER),
            uuid.UUID(identity),
            httpx.QueryParams(f"token={token}")["token"],
            utcnow(),
        )


async def test_few_images_need_no_links_or_expiry_note(db_engine, db_session):
    bot, member, client = await _seeded(db_session)
    await _finished_api_task(db_engine, db_session, client, member, images=uploads.INLINE)
    fake = await _run(db_engine, await _quote(db_session, bot, "om_result"))
    assert len(_images(fake.requests[0])) == uploads.INLINE
    text = _text(fake.requests[0])
    assert RECALLED in text and "图片：原任务共 8 张。" in text
    assert "保留期" not in text and "其余的" not in text and not LINK.findall(text)
    # 没做过写操作就不提。
    assert "写操作" not in text


async def test_writes_already_made_are_listed(db_engine, db_session):
    """不说清已经写过什么，追问时很容易再写一遍。"""
    bot, member, client = await _seeded(db_session)
    await _finished_api_task(db_engine, db_session, client, member)
    first = await db_session.scalar(
        select(FeishuDelivery.task_id).where(FeishuDelivery.message_id == "om_result")
    )
    for operation, outcome in (
        ("createDraft", "system_approval_ok"),
        ("refund", "not_allowed"),
        # 只读查询不算写操作。
        ("listOrders", "ok"),
    ):
        db_session.add(
            SystemCall(
                task_id=first,
                bot_id=bot.id,
                user_id=member.id,
                system_key="stock",
                operation_id=operation,
                method="POST",
                risk="write",
                outcome=outcome,
            )
        )
        await db_session.commit()
    fake = await _run(db_engine, await _quote(db_session, bot, "om_result"))
    text = _text(fake.requests[0])
    assert (
        "原任务提出的业务系统写操作：\nstock.createDraft：submitted\nstock.refund：not_allowed"
    ) in text
    assert "listOrders" not in text


@pytest.mark.parametrize("how", ["reset", "idle"])
async def test_quoting_again_in_a_new_session_brings_it_in_again(db_engine, db_session, how):
    """新会话里什么都没有：以为带过了，AI 员工就不知道在说哪件事。"""
    bot, member, client = await _seeded(db_session)
    await _finished_api_task(db_engine, db_session, client, member)

    async def quoted(text: str) -> bool:
        fake = await _run(db_engine, await _quote(db_session, bot, "om_result", text))
        return RECALLED in _text(fake.requests[0])

    async def current() -> ChatSession:
        return await db_session.get(ChatSession, (bot.id, "p2p-alice"), populate_existing=True)

    assert await quoted("粉丝数不对")
    before = (await current()).relay_session_id
    assert not await quoted("再看一下")
    if how == "reset":
        # 员工自己发命令换新会话。
        reset = await chat_task(db_session, bot, "/new", sender="ou_alice", chat_id="p2p-alice")
        assert (await _run(db_engine, reset)).requests == []
    else:
        # 一个月没聊，会话过期自动换新。
        (await current()).last_active_at = utcnow() - timedelta(days=30)
        await db_session.commit()
    assert await quoted("接着那条改")
    assert (await current()).relay_session_id != before
    # 新会话里带过一次之后同样不再重复。
    assert not await quoted("再改一下")


async def test_each_quoted_task_is_brought_in_once(db_engine, db_session):
    """一个会话里引用两条任务：带过第一条不耽误第二条，再回头引用第一条也不重复带。"""
    bot, member, client = await _seeded(db_session)
    await _finished_api_task(db_engine, db_session, client, member)
    delivery = await db_session.scalar(
        select(FeishuDelivery).where(FeishuDelivery.message_id == "om_result")
    )
    delivery.message_id = "om_earlier"
    await db_session.commit()
    await _finished_api_task(db_engine, db_session, client, member)

    brought = []
    for parent_id in ("om_earlier", "om_result", "om_earlier", "om_result"):
        fake = await _run(db_engine, await _quote(db_session, bot, parent_id))
        brought.append(RECALLED in _text(fake.requests[0]))
    assert brought == [True, True, False, False]


PNG = b"\x89PNG\r\n\x1a\n" + b"new-screenshot"
SHEET = "账号,粉丝数\ndemo,120000\n".encode()


@pytest.fixture
def feishu_files(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """只替换到飞书的网络：发令牌、给一张图片和一个文件，读消息一律读不到。返回下载记录。"""
    asked: list[tuple[str, str]] = []

    async def handle(transport: Any, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "open.feishu.cn"
        await request.aread()
        path = request.url.path
        if path.endswith("/tenant_access_token/internal"):
            body = {"code": 0, "tenant_access_token": "t-1", "expire": 7200}
            return httpx.Response(200, json=body, request=request)
        if "/resources/" in path:
            kind = request.url.params["type"]
            asked.append((path.removeprefix("/open-apis/im/v1/messages/"), kind))
            return httpx.Response(200, content=PNG if kind == "image" else SHEET, request=request)
        return httpx.Response(400, json={"code": 230002}, request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    return asked


async def _with_app(session, bot):  # type: ignore[no-untyped-def]
    bot.credentials_enc = Cipher(MASTER).encrypt(
        json.dumps({"app_id": "cli_demo", "app_secret": "app-secret"}), CREDENTIALS_AAD
    )
    await session.commit()


async def test_new_attachments_sent_with_the_quote_are_fetched_too(
    db_engine, db_session, feishu_files
):
    bot, member, client = await _seeded(db_session)
    await _with_app(db_session, bot)
    _, ids = await _finished_api_task(db_engine, db_session, client, member, images=1)
    original = bytes((await db_session.get(ApiTaskUpload, ids[0])).data)

    message_id = f"om_{uuid.uuid4().hex}"
    ref = {"message_id": message_id}
    task = await chat_task(
        db_session,
        bot,
        "",
        sender="ou_alice",
        chat_id="p2p-alice",
        parts=[
            {"type": "text", "text": "按这张图和表格改"},
            {"type": "image", "ref": {**ref, "file_key": "img_new"}},
            {"type": "file", "ref": {**ref, "file_key": "file_new"}, "filename": "粉丝数.csv"},
        ],
    )
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    event.platform_msg_id = message_id
    event.reply_context = {
        **event.reply_context,
        "chat_id": "p2p-alice",
        "message_id": message_id,
        "parent_id": "om_result",
    }
    await db_session.commit()

    fake = await _run(db_engine, task)
    body = fake.requests[0]
    assert RECALLED in _text(body) and "按这张图和表格改" in _text(body)
    # 原任务的图来自上传记录，新的图和文件找飞书下载。
    assert sorted(_images(body)) == sorted([original, PNG])
    files = [p["file_url"] for p in _content(body) if p.get("type") == "file_url"]
    assert [f["filename"] for f in files] == ["粉丝数.csv"]
    assert base64.b64decode(files[0]["url"].partition("base64,")[2]) == SHEET
    assert sorted(feishu_files) == [
        (f"{message_id}/resources/file_new", "file"),
        (f"{message_id}/resources/img_new", "image"),
    ]


async def test_quoting_from_another_chat_brings_nothing_in(db_engine, db_session, feishu_files):
    """原任务的内容只进它结果所在的那个私聊，本人在别的会话里引用也不带。"""
    bot, member, client = await _seeded(db_session)
    await _with_app(db_session, bot)
    await _finished_api_task(db_engine, db_session, client, member, images=1)
    task = await chat_task(
        db_session, bot, "这条怎么回事", sender="ou_alice", chat_id="p2p-elsewhere"
    )
    event = await db_session.get(InboundEvent, task.inbound_event_id)
    event.reply_context = {
        **event.reply_context,
        "chat_id": "p2p-elsewhere",
        "message_id": event.platform_msg_id,
        "parent_id": "om_result",
    }
    await db_session.commit()
    fake = await _run(db_engine, task)
    content = str(fake.requests[0]["messages"][1]["content"])
    assert "这条怎么回事" in content
    assert RECALLED not in content and "识别截图里的账号信息" not in content
    assert "image_url" not in content
    # 换回结果所在的私聊就带。
    same = await _run(db_engine, await _quote(db_session, bot, "om_result"))
    assert RECALLED in _text(same.requests[0])
