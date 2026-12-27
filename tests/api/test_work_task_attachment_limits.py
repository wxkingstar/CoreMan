"""任务附件的边界：只能从附件所在的那件事去删；太大、空的、超过个数的不收，并说清原因。"""

from __future__ import annotations

from types import ModuleType

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile

from coreman.api.routers import work_tasks as pages
from coreman.core.db.models import WorkTaskAttachment
from coreman.core.work_tasks import attachments
from tests.api.conftest import login_as

URL = "/api/admin/work-tasks"
MB = 1024 * 1024


@pytest.fixture(autouse=True)
def local_store(app: FastAPI, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(app.state.settings, "object_storage_root", str(tmp_path))


async def _own_task(client: httpx.AsyncClient, db_session: AsyncSession, name: str) -> str:
    """以这个人登录并建一件自己的事，返回附件接口的地址。"""
    await login_as(client, db_session, role="member", display_name=name)
    made = await client.post(URL, json={"title": f"{name}的事"})
    assert made.status_code == 200, made.text
    return f"{URL}/{made.json()['data']['code']}/attachments"


async def _upload(client: httpx.AsyncClient, path: str, name: str, data: bytes) -> httpx.Response:
    return await client.post(path, files={"file": (name, data, "text/plain")})


async def test_a_file_can_only_be_deleted_from_the_task_it_belongs_to(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bobs = await _own_task(client, db_session, "bob")
    contract = (await _upload(client, bobs, "合同.txt", b"contract")).json()["data"]

    # alice 能管自己的事，不等于能动别人那件事的附件：换成自己任务的地址也不行。
    alices = await _own_task(client, db_session, "alice")
    assert (await client.delete(f"{bobs}/{contract['id']}")).status_code == 403
    assert (await client.delete(f"{alices}/{contract['id']}")).status_code == 404

    kept = (await client.get(bobs)).json()["data"]
    assert [a["filename"] for a in kept] == ["合同.txt"]
    body = await client.get(f"{bobs}/{contract['id']}/download")
    assert body.status_code == 200 and body.content == b"contract"

    # 她自己那件事的附件照样删得掉。
    own = (await _upload(client, alices, "草稿.txt", b"draft")).json()["data"]
    assert (await client.delete(f"{alices}/{own['id']}")).status_code == 200


@pytest.mark.parametrize("limited", [pages, attachments], ids=["while reading", "before storing"])
async def test_a_file_over_the_limit_is_turned_away(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    limited: ModuleType,
) -> None:
    """读上传内容时边读边拦（不把整个大文件攒进内存），存之前再核对一次（群里来的只经过这一道）。"""
    monkeypatch.setattr(limited, "MAX_SIZE", MB)
    path = await _own_task(client, db_session, "alice")
    refused = await _upload(client, path, "录屏.txt", b"x" * (MB + 1))
    assert refused.status_code == 413
    assert refused.json()["message"] == "单个文件不能超过 1MB"
    assert (await client.get(path)).json()["data"] == []
    # 正好到上限的收。
    assert (await _upload(client, path, "刚好.txt", b"x" * MB)).status_code == 200


async def test_reading_stops_as_soon_as_an_upload_is_too_large(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """超过上限就不再往内存里读：几个 G 的录屏不能占满接口进程。"""
    taken = 0
    read = UploadFile.read

    async def counted(self: UploadFile, size: int = -1) -> bytes:
        nonlocal taken
        chunk = await read(self, size)
        taken += len(chunk)
        return chunk

    monkeypatch.setattr(UploadFile, "read", counted)
    monkeypatch.setattr(pages, "MAX_SIZE", MB)
    path = await _own_task(client, db_session, "alice")
    assert (await _upload(client, path, "录屏.txt", b"x" * (6 * MB))).status_code == 413
    assert MB < taken <= 2 * MB


async def test_an_empty_file_is_turned_away(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    path = await _own_task(client, db_session, "alice")
    refused = await _upload(client, path, "空的.txt", b"")
    assert refused.status_code == 422 and refused.json()["message"] == "文件是空的"
    assert (await client.get(path)).json()["data"] == []


async def test_a_task_takes_only_so_many_files(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(attachments, "MAX_PER_TASK", 2)
    path = await _own_task(client, db_session, "alice")
    for name, data in (("一.txt", b"one"), ("二.txt", b"two")):
        assert (await _upload(client, path, name, data)).status_code == 200
    refused = await _upload(client, path, "三.txt", b"three")
    assert refused.status_code == 409
    assert refused.json()["message"] == "一件事最多 2 个附件"
    assert await db_session.scalar(select(func.count()).select_from(WorkTaskAttachment)) == 2
    # 已经有的那份再传一次不占名额；个数按每件事各算各的。
    assert (await _upload(client, path, "一.txt", b"one")).status_code == 200
    other = await _own_task(client, db_session, "bob")
    assert (await _upload(client, other, "三.txt", b"three")).status_code == 200
