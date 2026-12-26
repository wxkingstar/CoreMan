"""飞书断网、超时、应答过大、下载中断时，本人的飞书工具给出明确错误，不留下半截文件。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.db.models import StoredObject
from coreman.core.feishu_personal import files
from tests.api.test_feishu_personal import URL, grant, headers, rpc, setup, value

FEISHU = "https://open.feishu.cn/open-apis"
HISTORY = f"{FEISHU}/im/v1/messages"
DRIVE = f"{FEISHU}/drive/v1/files/box1/download"
ATTACHMENT = f"{FEISHU}/mail/v1/user_mailboxes/me/messages/m1/attachments/download_url"
SIGNED = "https://internal-drive-stream.feishu.cn/att/att1"
SCOPES = ["im:message:readonly", "drive:file:download", "mail:user_mailbox.message.body:read"]


@pytest.fixture
async def owner(app, db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(app.state.settings, "object_storage_root", str(tmp_path))
    bot, user, task = await setup(db_session, app)
    await grant(
        db_session,
        app,
        bot,
        user,
        authorization_level="all",
        scopes=SCOPES,
        requested_scopes=SCOPES,
    )
    return await headers(app, task, user)


class Body(httpx.AsyncByteStream):
    """分段的应答体：记下被读走几段、关没关；`broken` 为真时最后以断线收场。"""

    def __init__(self, *chunks: bytes, broken: bool = False) -> None:
        self.chunks, self.broken, self.read, self.closed = chunks, broken, 0, False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            self.read += 1
            yield chunk
        if self.broken:
            raise httpx.ReadError("connection reset")

    async def aclose(self) -> None:
        self.closed = True


def _file(body: Body, mime: str = "application/zip") -> httpx.Response:
    return httpx.Response(200, headers={"content-type": mime}, stream=body)


async def _call(client, auth, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return value(await client.post(URL, headers=auth, json=rpc(name, args)))


async def _history(client, auth) -> dict[str, Any]:
    return await _call(client, auth, "feishu_chat_history", {"chat_id": "oc_1"})


async def _drive(client, auth) -> dict[str, Any]:
    return await _call(client, auth, "feishu_download_drive_file", {"file_token": "box1"})


async def _attachment(client, auth) -> dict[str, Any]:
    return await _call(
        client,
        auth,
        "feishu_download_mail_attachment",
        {"message_id": "m1", "attachment_id": "att1"},
    )


async def _served(client, out: dict[str, Any]) -> bytes:
    response = await client.get(out["download_url"].removeprefix("http://testserver"))
    assert response.status_code == 200
    return response.content


def _files(root: Path) -> list[Path]:
    return [path for path in root.rglob("*") if path.is_file()]


async def _nothing_kept(db_session, tmp_path: Path) -> bool:
    rows = (await db_session.scalars(select(StoredObject))).all()
    return not rows and not _files(tmp_path)


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ReadTimeout])
async def test_an_unreachable_feishu_is_reported_as_unavailable(client, owner, failure):
    with respx.mock as mock:
        mock.get(HISTORY).mock(side_effect=failure("no route"))
        mock.get(DRIVE).mock(side_effect=failure("no route"))
        assert await _history(client, owner) == {"error": "upstream_unavailable"}
        assert await _drive(client, owner) == {"error": "upstream_unavailable"}


async def test_an_oversized_answer_is_cut_off_while_reading(client, owner):
    megabyte = b"x" * 1_000_000
    body = Body(b'{"code":0,"data":{"text":"', *[megabyte] * 12, b'"}}')
    with respx.mock as mock:
        mock.get(HISTORY).mock(return_value=_file(body, "application/json"))
        assert await _history(client, owner) == {"error": "response_too_large"}
    # 超过 8 MB 就停，剩下的不再读进内存。
    assert body.read == 9


async def test_a_mail_attachment_is_fetched_from_the_signed_link(client, owner):
    with respx.mock as mock:
        asked = mock.get(ATTACHMENT).mock(
            return_value=httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "download_urls": [
                            {"attachment_id": "att0", "download_url": f"{SIGNED}?sig=other"},
                            {"attachment_id": "att1", "download_url": f"{SIGNED}?sig=abc"},
                            {"attachment_id": "att2", "download_url": f"{SIGNED}?sig=other"},
                        ]
                    },
                },
            )
        )
        fetched = mock.get(SIGNED).mock(
            return_value=httpx.Response(
                200,
                content=b"signed contract",
                headers={
                    "content-type": "application/pdf",
                    "content-disposition": 'attachment; filename="contract.pdf"',
                },
            )
        )
        out = await _attachment(client, owner)
        assert out["filename"] == "contract.pdf" and out["size"] == 15
        assert await _served(client, out) == b"signed contract"
        # 预签名链接过期时飞书回 403，要说读不到，不能把错误页当附件给出去。
        fetched.mock(return_value=httpx.Response(403, text="<Error>AccessDenied</Error>"))
        assert await _attachment(client, owner) == {"error": "feishu_read_failed"}
    assert dict(asked.calls[0].request.url.params) == {"attachment_ids": "att1"}
    request = fetched.calls[0].request
    assert request.url.params["sig"] == "abc" and "authorization" not in request.headers


async def test_a_download_over_the_limit_stops_and_leaves_no_file(
    client, db_session, owner, tmp_path, monkeypatch
):
    monkeypatch.setattr(files, "DOWNLOAD_LIMIT", 8)
    body = Body(b"1234", b"5678", b"9", b"never", b"read")
    with respx.mock as mock:
        route = mock.get(DRIVE).mock(return_value=_file(body))
        assert await _drive(client, owner) == {"error": "file_too_large"}
        # 不读了就要断开连接，不能一直占着。
        assert body.read == 3 and body.closed
        # JSON 文件要先读一段来分辨是不是报错，这一段超限同样要拒绝。
        route.mock(return_value=httpx.Response(200, json={"rows": [1, 2, 3]}))
        assert await _drive(client, owner) == {"error": "file_too_large"}
        assert await _nothing_kept(db_session, tmp_path)
        # 刚好等于上限的照常放行。
        route.mock(return_value=_file(Body(b"1234", b"5678")))
        out = await _drive(client, owner)
        assert out["size"] == 8 and await _served(client, out) == b"12345678"


async def test_a_download_cut_midway_leaves_no_partial_file(client, db_session, owner, tmp_path):
    body = Body(b"first half", broken=True)
    with respx.mock as mock:
        mock.get(DRIVE).mock(return_value=_file(body))
        assert await _drive(client, owner) == {"error": "upstream_unavailable"}
    assert body.closed
    assert await _nothing_kept(db_session, tmp_path)


async def test_endless_redirects_are_given_up(client, owner):
    hop = "https://cdn.feishucdn.com/hop"
    moved = httpx.Response(302, headers={"location": hop})
    with respx.mock as mock:
        first = mock.get(DRIVE).mock(return_value=moved)
        again = mock.get(hop).mock(return_value=moved)
        assert await _drive(client, owner) == {"error": "feishu_read_failed"}
        assert again.call_count == 3
        # 只有第一跳带本人的令牌，跳出去之后不能再带。
        assert first.calls[0].request.headers["authorization"] == "Bearer user-secret"
        assert all("authorization" not in call.request.headers for call in again.calls)
        # 跳三次以内落到文件的照常下载。
        again.mock(side_effect=[moved, moved, _file(Body(b"zip"))])
        out = await _drive(client, owner)
        assert out["size"] == 3 and await _served(client, out) == b"zip"
