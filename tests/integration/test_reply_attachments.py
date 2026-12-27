"""回复里的图片与本地文件走完整条对话：图片嵌进终稿，链接的文件另发一条飞书文件消息。"""

import base64
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD
from coreman.core.bus import tasks
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, ChatLog, InboundEvent, OutboxItem
from coreman.core.i18n.messages import msg
from coreman.core.platforms.feishu import FeishuClient
from coreman.core.relay.agent_client import AgentError
from coreman.runtime.worker.chat import reply_files, reply_images
from tests.fakes.fake_relay import DONE, FINISH, SCENARIOS, USAGE, FakeRelay, _chunk, _text, _tool
from tests.integration.test_background_runs import feishu_bot, feishu_task
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.worker_helpers import MASTER, seed_bot

PNG = b"\x89PNG\r\n\x1a\n-synthetic"
WORKSPACE = "/data/skills/sales_bot"
CSV = b"day,orders\n1,20\n"


class FeishuUploads:
    """飞书开放平台的替身：发应用令牌、收图片和文件，记下是哪个应用传了什么。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.received: list[tuple[str, str, bytes]] = []
        for module in (reply_images, reply_files):
            monkeypatch.setattr(module, "FeishuClient", self._client)

    def _client(self, app_id: str, secret: str) -> FeishuClient:
        def route(request: httpx.Request) -> httpx.Response:
            if "access_token" in request.url.path:
                token = {"code": 0, "tenant_access_token": "synthetic", "expire": 7200}
                return httpx.Response(200, json=token)
            kind = request.url.path.rsplit("/", 1)[1]
            self.received.append((app_id, kind, request.content))
            keys = {"image_key": "img_v3_demo", "file_key": "file_v3_demo"}
            return httpx.Response(200, json={"code": 0, "data": keys})

        http = httpx.AsyncClient(
            base_url="https://open.example.com", transport=httpx.MockTransport(route)
        )
        return FeishuClient(app_id, secret, http=http)


class Workspace:
    """节点工作区通道的替身：`has` 认可的 (工作目录, 路径) 才读得到，其余报错。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, has: Callable[[str, str], bool]) -> None:
        self.has = has
        self.reads: list[tuple[str, str]] = []
        monkeypatch.setattr(reply_files, "call_agent", self._call)

    async def _call(
        self, relay: Any, cipher: Any, op: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        if op == "ping":
            return {"workspace_protocol": 1}
        assert op == "workspace-read" and payload is not None
        self.reads.append((payload["working_dir"], payload["path"]))
        if not self.has(*self.reads[-1]):
            raise AgentError("文件不存在")
        return {"data": base64.b64encode(CSV).decode(), "size": len(CSV), "eof": True}


async def _bot(session: AsyncSession) -> Bot:
    bot, _ = await feishu_bot(session)
    bot.credentials_enc = Cipher(MASTER).encrypt(
        json.dumps({"app_id": "cli_demo", "app_secret": "s"}), CREDENTIALS_AAD
    )
    await session.commit()
    return bot


def _image(alt: str = "走势图") -> str:
    image = {
        "name": "a.png",
        "mime_type": "image/png",
        "alt": alt,
        "data": base64.b64encode(PNG).decode(),
    }
    return _chunk({"role": "assistant", "content": "", "images": [image]})


def _answer(monkeypatch: pytest.MonkeyPatch, *frames: str) -> FakeRelay:
    script = [*frames, FINISH, _chunk(None, usage=USAGE), DONE]
    monkeypatch.setitem(SCENARIOS, "reply_attachments", lambda: script)
    return FakeRelay("reply_attachments")


async def _files_sent(session: AsyncSession) -> list[OutboxItem]:
    items = await session.scalars(select(OutboxItem).order_by(OutboxItem.id))
    return [item for item in items if "_file" in item.payload]


async def test_a_generated_image_shows_inside_the_reply(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu = FeishuUploads(monkeypatch)
    bot = await _bot(db_session)
    task = await feishu_task(db_session, bot, "画一张走势图")
    relay = _answer(monkeypatch, _text("画好了："), _image(), _text("还要改吗？"))
    await run(db_engine, task, relay)
    final = (await stream_of(db_session, task.id)).final_text or ""
    # 图片按出现的位置独占一段，前后的话都还在。
    assert "画好了：\n\n![走势图](img_v3_demo)\n\n还要改吗？" in final
    [(app_id, kind, body)] = feishu.received
    assert (app_id, kind) == ("cli_demo", "images") and PNG in body
    # 用途要写「消息图片」：按头像传上去的，卡片里显示不出来。
    assert b'name="image_type"\r\n\r\nmessage\r\n' in body


async def test_a_reply_with_only_an_image_is_a_finished_answer(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    FeishuUploads(monkeypatch)
    # 正好等于上限的图片还能传。
    monkeypatch.setattr(reply_images, "MAX_BYTES", len(PNG))
    bot = await _bot(db_session)
    task = await feishu_task(db_session, bot, "只要图")
    await run(db_engine, task, _answer(monkeypatch, _image()))
    final = (await stream_of(db_session, task.id)).final_text or ""
    # 只有图也算回答了：除了图就是完成标记，没有「没有返回内容」一类的说明。
    assert final.startswith("![走势图](img_v3_demo)")
    rest = final.removeprefix("![走势图](img_v3_demo)")
    assert rest.strip() == msg("done_suffix").strip()
    done = await tasks.get(db_session, task.id)
    assert done is not None and done.status == "succeeded"


async def test_an_image_over_the_upload_limit_leaves_a_note(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu = FeishuUploads(monkeypatch)
    monkeypatch.setattr(reply_images, "MAX_BYTES", len(PNG) - 1)
    bot = await _bot(db_session)
    task = await feishu_task(db_session, bot, "画一张大图")
    await run(db_engine, task, _answer(monkeypatch, _text("画好了："), _image()))
    final = (await stream_of(db_session, task.id)).final_text or ""
    assert "画好了：\n\n🖼️ 走势图（图片上传失败）" in final
    assert feishu.received == []


async def test_a_linked_file_is_sent_as_a_file_message_under_the_question(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu = FeishuUploads(monkeypatch)
    node = Workspace(monkeypatch, lambda root, path: path == "out/report.csv")
    bot = await _bot(db_session)
    task = await feishu_task(db_session, bot, "导出订单", chat_type="group", chat_id="oc_group")
    question = await db_session.get(InboundEvent, task.inbound_event_id)
    assert question is not None
    relay = _answer(monkeypatch, _text("做好了，见 [订单表](out/report.csv)。"))
    await run(db_engine, task, relay)

    assert node.reads == [(WORKSPACE, "out/report.csv")]
    [(app_id, kind, body)] = feishu.received
    assert (app_id, kind) == ("cli_demo", "files") and CSV in body
    [item] = await _files_sent(db_session)
    assert item.bot_id == bot.id and item.kind == "send"
    assert item.target == {"chat_id": "oc_group", "message_id": question.platform_msg_id}
    sent = item.payload["_file"]
    assert (sent["file_key"], sent["name"], sent["size"]) == ("file_v3_demo", "report.csv", 16)
    # 终稿里打不开的本地路径换成一行说明；对话记录和用户看到的一致。
    final = (await stream_of(db_session, task.id)).final_text or ""
    assert "做好了，见 📎 **report.csv**（已作为文件发送，见下方）。" in final
    assert "out/report.csv" not in final
    log = await db_session.scalar(select(ChatLog).where(ChatLog.task_id == task.id))
    assert log is not None and log.response_content == final


async def test_a_file_linked_before_the_reply_broke_off_is_still_sent(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """这一轮没有正常结束，已经写出来的话照留：里面链接的文件也要发，不能剩一个打不开的链接。"""
    FeishuUploads(monkeypatch)
    Workspace(monkeypatch, lambda root, path: path == "out/report.csv")
    bot = await _bot(db_session)
    task = await feishu_task(db_session, bot, "导出订单")
    script = [_text("先给你 [订单表](out/report.csv)"), _chunk(None, finish="error"), DONE]
    monkeypatch.setitem(SCENARIOS, "breaks_off", lambda: script)
    await run(db_engine, task, FakeRelay("breaks_off"))
    done = await tasks.get(db_session, task.id)
    assert done is not None and done.status == "failed"
    [item] = await _files_sent(db_session)
    assert item.payload["_file"]["name"] == "report.csv"
    final = (await stream_of(db_session, task.id)).final_text or ""
    assert final.startswith("先给你 📎 **report.csv**（已作为文件发送，见下方）")


async def test_a_bare_file_name_is_found_among_the_files_this_turn_wrote(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型先进了子目录再写相对链接：按这一轮实际写过的文件找，才对得上。"""
    FeishuUploads(monkeypatch)
    node = Workspace(monkeypatch, lambda root, path: path == "out/daily/report.csv")
    bot = await _bot(db_session)
    task = await feishu_task(db_session, bot, "导出订单")
    relay = _answer(
        monkeypatch,
        _tool("Write", "t1", target=f"{WORKSPACE}/out/daily/report.csv"),
        _text("做好了：[订单表](report.csv)"),
    )
    await run(db_engine, task, relay)
    assert node.reads == [(WORKSPACE, "out/daily/report.csv")]
    [item] = await _files_sent(db_session)
    assert item.payload["_file"]["name"] == "report.csv"


async def test_development_mode_reads_from_the_sessions_own_worktree(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    FeishuUploads(monkeypatch)
    node = Workspace(monkeypatch, lambda root, path: root != WORKSPACE)
    bot = await _bot(db_session)
    bot.dev_mode = True
    await db_session.commit()
    task = await feishu_task(db_session, bot, "导出订单")
    relay = _answer(monkeypatch, _text("做好了：[订单表](report.csv)"))
    await run(db_engine, task, relay)
    session_id = relay.requests[0]["session_id"]
    assert node.reads == [(f"{WORKSPACE}/.coreman-worktrees/{session_id}", "report.csv")]
    assert len(await _files_sent(db_session)) == 1


async def test_other_channels_keep_the_link_and_never_read_the_node(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu = FeishuUploads(monkeypatch)
    node = Workspace(monkeypatch, lambda root, path: True)
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "导出订单")
    relay = _answer(monkeypatch, _text("做好了：[订单表](out/report.csv)"))
    await run(db_engine, task, relay)
    assert "[订单表](out/report.csv)" in ((await stream_of(db_session, task.id)).final_text or "")
    assert node.reads == [] and feishu.received == [] and await _files_sent(db_session) == []
