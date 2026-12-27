"""回复里的附件读不到、读坏了、太大或飞书没收下时，回复里都有说明；音视频带着时长上传。"""

import base64
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from coreman.runtime.worker.chat import reply_files
from coreman.runtime.worker.chat.reply_files import ReplyFiles
from tests.unit.test_reply_files import _box, _feishu

# 用小上限代替 30MB，几百字节就能走到「超了」。
LIMIT = 200


def _chunk(data: bytes, *, eof: bool, **extra: Any) -> dict[str, Any]:
    return {"data": base64.b64encode(data).decode(), "eof": eof, **extra}


async def _attach(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    reads: list[dict[str, Any]],
    *,
    node: dict[str, Any] | None = None,
    file_key: str = "file_v3_abc",
) -> tuple[str, list[bytes], list[dict[str, Any]]]:
    """回复里带一个文件链接：节点按 `reads` 依次回内容，飞书收下后回 `file_key`。

    返回改写后的回复、上传给飞书的请求体、排出去的文件消息。
    """
    answers = iter(reads)
    uploads: list[bytes] = []
    queued: list[dict[str, Any]] = []

    async def call_agent(relay, cipher, op, payload=None):  # type: ignore[no-untyped-def]
        return (node or {"workspace_protocol": 1}) if op == "ping" else next(answers)

    async def add(session, **kw):  # type: ignore[no-untyped-def]
        queued.append(kw)

    def upload(request: httpx.Request) -> httpx.Response:
        uploads.append(request.content)
        return httpx.Response(200, json={"code": 0, "data": {"file_key": file_key}})

    monkeypatch.setattr(reply_files, "call_agent", call_agent)
    monkeypatch.setattr(reply_files.outbox, "add", add)
    monkeypatch.setattr(reply_files, "MAX_BYTES", LIMIT)
    bot: Any = SimpleNamespace(
        id=uuid.uuid4(), platform="feishu", working_dir="/srv/ws/bot1", credentials_enc=""
    )
    files = ReplyFiles(bot, SimpleNamespace(), None)  # type: ignore[arg-type]
    files._client = _feishu(upload)
    out = await files.attach(
        None,  # type: ignore[arg-type]
        f"做好了：[文件](out/{name})",
        task_id=7,
        chat_id="oc1",
        reply_to="om_q",
    )
    return out, uploads, queued


FAILED = "做好了：📎 notes.txt（文件发送失败）"
TOO_LARGE = "做好了：📎 notes.txt（超过 30MB，飞书发不了，可以让我压缩或拆分）"


@pytest.mark.parametrize(
    ("reads", "expected"),
    [
        ([_chunk(b"", eof=True, size=0)], FAILED),
        # 宽松解码会悄悄丢掉坏字符，发出去的就是一份残缺的文件。
        ([{"data": "YWJj!!!!ZGVm", "eof": True}], FAILED),
        # 节点没报总大小（读的时候文件还在变大）：边读边数，超了就停。
        (
            [
                _chunk(b"x" * 120, eof=False),
                _chunk(b"x" * 120, eof=False),
                _chunk(b"x", eof=True),
            ],
            TOO_LARGE,
        ),
    ],
    ids=["empty", "corrupted", "grows-past-the-limit"],
)
async def test_unusable_content_is_explained_and_never_uploaded(
    monkeypatch: pytest.MonkeyPatch, reads: list[dict[str, Any]], expected: str
) -> None:
    out, uploads, queued = await _attach(monkeypatch, "notes.txt", reads)
    assert out == expected
    assert uploads == [] and queued == []


async def test_a_file_exactly_at_the_limit_is_still_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = [_chunk(b"x" * 120, eof=False), _chunk(b"x" * 80, eof=True)]
    out, uploads, queued = await _attach(monkeypatch, "notes.txt", reads)
    assert out == "做好了：📎 **notes.txt**（已作为文件发送，见下方）"
    assert b"x" * LIMIT in uploads[0]
    assert queued[0]["payload"]["_file"]["size"] == LIMIT


async def test_a_node_that_cannot_read_workspaces_is_explained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧节点不报工作目录协议：不拿它回的东西当文件内容。"""
    out, uploads, queued = await _attach(
        monkeypatch, "notes.txt", [_chunk(b"abc", eof=True)], node={"workspace_chunk": 1024}
    )
    assert out == FAILED
    assert uploads == [] and queued == []


@pytest.mark.parametrize("file_key", ["", "img_v3_abc"])
async def test_an_upload_without_a_usable_key_is_explained_and_sends_no_message(
    monkeypatch: pytest.MonkeyPatch, file_key: str
) -> None:
    """飞书应答成功却没给能用的文件编号：拿它发消息必然失败，直接在回复里说明。"""
    out, uploads, queued = await _attach(
        monkeypatch, "notes.txt", [_chunk(b"abc", eof=True)], file_key=file_key
    )
    assert out == FAILED
    assert len(uploads) == 1 and queued == []


def _mp4() -> bytes:
    """时长 12.345 秒的最小 MP4。"""
    mvhd = bytes(12) + (1000).to_bytes(4, "big") + (12_345).to_bytes(4, "big") + bytes(80)
    return _box(b"ftyp", b"isom" + bytes(4)) + _box(b"moov", _box(b"mvhd", mvhd))


def _opus() -> bytes:
    """时长 3 秒的最小 Ogg Opus。"""
    head = b"OggS" + bytes(24) + b"OpusHead" + b"\x01\x02" + (312).to_bytes(2, "little") + bytes(8)
    return head + b"OggS\x00\x04" + (48_000 * 3 + 312).to_bytes(8, "little") + bytes(16)


@pytest.mark.parametrize(
    ("name", "data", "media", "said", "duration"),
    [
        ("demo.mp4", _mp4(), "video", "视频", 12_345),
        ("demo.opus", _opus(), "audio", "音频", 3000),
        # 认不出时长的当普通文件发：卡片里的播放器拿不到时长放不了。
        ("demo.mp4", b"not really a video", None, "文件", None),
    ],
    ids=["video", "audio", "unreadable-duration"],
)
async def test_media_is_uploaded_with_its_duration(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    data: bytes,
    media: str | None,
    said: str,
    duration: int | None,
) -> None:
    out, uploads, queued = await _attach(monkeypatch, name, [_chunk(data, eof=True)])
    assert out == f"做好了：📎 **{name}**（已作为{said}发送，见下方）"
    [body] = uploads
    kind = name.rsplit(".", 1)[1].encode()
    assert b'name="file_type"\r\n\r\n' + kind + b"\r\n" in body
    if duration is None:
        assert b'name="duration"' not in body
    else:
        assert b'name="duration"\r\n\r\n' + str(duration).encode() + b"\r\n" in body
    assert queued[0]["payload"]["_file"]["media"] == media
