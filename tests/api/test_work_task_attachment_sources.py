"""任务附件从哪来、归谁：群文件真的从飞书下载，一个失败不影响别的；别的任务的附件取不到。"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
import respx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.db.models import Bot, WorkTask, WorkTaskAttachment
from coreman.core.object_store import MAX_SIZE
from coreman.core.platforms.feishu import BASE_URL
from coreman.core.work_tasks import agent_tools, attachments
from tests.api.conftest import login_as
from tests.api.test_work_task_attachments import _event, _file, _task
from tests.integration.test_work_task_group_create import _creds

PNG = b"\x89PNG\r\n\x1a\n" + b"screenshot"
PDF = b"%PDF-1.7 contract"


@pytest.fixture(autouse=True)
def local_store(app: FastAPI, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(app.state.settings, "object_storage_root", str(tmp_path))


# ---- 群文件从飞书下载 -------------------------------------------------------------------------


def _image(mid: str, key: str) -> dict:  # type: ignore[type-arg]
    return {"type": "image", "ref": {"message_id": mid, "file_key": key, "type": "image"}}


class Feishu:
    """飞书的取令牌和消息资源两个接口；没登记的资源答 404。"""

    def __init__(self, router: respx.MockRouter) -> None:
        self.files: dict[tuple[str, str, str], httpx.Response] = {}
        self.asked: list[tuple[str, str, str]] = []
        self.logins: list[dict[str, str]] = []
        router.post("/open-apis/auth/v3/tenant_access_token/internal").mock(side_effect=self._login)
        router.get(path__regex=r"^/open-apis/im/v1/messages/(?P<mid>\w+)/resources/(?P<key>\w+)$")(
            self._resource
        )

    def _login(self, request: httpx.Request) -> httpx.Response:
        self.logins.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 0, "tenant_access_token": "t-1", "expire": 7200})

    def _resource(self, request: httpx.Request, mid: str, key: str) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer t-1"
        wanted = (mid, key, request.url.params["type"])
        self.asked.append(wanted)
        return self.files.get(wanted) or httpx.Response(404, json={"code": 234003})


@pytest.fixture
def feishu():  # type: ignore[no-untyped-def]
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        yield Feishu(router)


class Round:
    """群里发来一条带几个文件的消息，触发任务的一轮。"""

    def __init__(self, app: FastAPI, db_engine, row: WorkTask, event_id: int) -> None:  # type: ignore[no-untyped-def]
        self.app, self.row, self.event_id = app, row, event_id
        self.factory = async_sessionmaker(db_engine, expire_on_commit=False)

    async def collect(self) -> int:
        return await attachments.collect(
            self.factory,
            lambda: self.app.state.settings,
            self.app.state.cipher,
            code=self.row.code,
            event_id=self.event_id,
        )

    async def names(self) -> list[str]:
        async with self.factory() as session:
            return [a.filename for a in await attachments.listed(session, self.row.id)]


async def _colleague(app: FastAPI, db_session: AsyncSession, like: Bot, app_id: str) -> Bot:
    bot = Bot(
        bot_key="files_bot",
        platform="feishu",
        name="文件助手",
        created_by=like.created_by,
        relay_server_id=like.relay_server_id,
        model=like.model,
        working_dir="/data/skills/files_bot",
        system_prompt="你是文件助手",
        merged_system_prompt="你是文件助手",
        credentials_enc=_creds(app.state.cipher, app_id),
        env_vars_enc=like.env_vars_enc,
    )
    db_session.add(bot)
    await db_session.flush()
    return bot


async def _round(app: FastAPI, db_engine, db_session: AsyncSession, parts: list[dict]) -> Round:  # type: ignore[no-untyped-def,type-arg]
    row = await _task(db_session)
    bot = await db_session.get(Bot, row.assignee_bot_id)
    assert bot is not None
    bot.credentials_enc = _creds(app.state.cipher, "cli_assignee")
    # 消息是群里另一位员工收到的：资源只有收到它的那个应用取得到。
    got = await _colleague(app, db_session, bot, "cli_files")
    event = _event(got.id, "om_1", "u1", datetime.now(UTC), parts)
    db_session.add(event)
    await db_session.commit()
    return Round(app, db_engine, row, event.id)


async def test_files_and_pictures_in_the_group_are_fetched_from_feishu(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_engine,  # type: ignore[no-untyped-def]
    db_session: AsyncSession,
    feishu: Feishu,
) -> None:
    parts = [_file("om_1", "file_contract", "合同.pdf"), _image("om_1", "img_shot01")]
    turn = await _round(app, db_engine, db_session, parts)
    # 飞书按类型分开给：拿图片的类型取文件、拿文件的类型取图片都取不到。
    feishu.files = {
        ("om_1", "file_contract", "file"): httpx.Response(200, content=PDF),
        ("om_1", "img_shot01", "image"): httpx.Response(200, content=PNG),
    }
    assert await turn.collect() == 2
    assert feishu.asked == [("om_1", "file_contract", "file"), ("om_1", "img_shot01", "image")]
    # 用当时收到这条消息的那位员工的应用身份取，不用做这件事的那位的。
    assert {(one["app_id"], one["app_secret"]) for one in feishu.logins} == {("cli_files", "s")}

    await login_as(client, db_session, role="member", display_name="王五")
    path = f"/api/admin/work-tasks/{turn.row.code}/attachments"
    listed = (await client.get(path)).json()["data"]
    assert [(a["filename"], a["content_type"]) for a in listed] == [
        ("合同.pdf", "application/pdf"),
        ("image-shot01.png", "image/png"),
    ]
    bodies = [(await client.get(f"{path}/{a['id']}/download")).content for a in listed]
    assert bodies == [PDF, PNG]


@pytest.mark.parametrize(
    ("data", "name"),
    [
        (b"\xff\xd8\xff\xe0 photo", "image-shot01.jpg"),
        (b"GIF89a anim", "image-shot01.gif"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image-shot01.webp"),
    ],
    ids=["jpg", "gif", "webp"],
)
async def test_a_picture_is_named_by_what_it_is(
    app: FastAPI,
    db_engine,  # type: ignore[no-untyped-def]
    db_session: AsyncSession,
    feishu: Feishu,
    data: bytes,
    name: str,
) -> None:
    turn = await _round(app, db_engine, db_session, [_image("om_1", "img_shot01")])
    feishu.files[("om_1", "img_shot01", "image")] = httpx.Response(200, content=data)
    assert await turn.collect() == 1
    assert await turn.names() == [name]


TWO = [_file("om_1", "file_a", "合同.pdf"), _file("om_1", "file_b", "报价.pdf")]


@pytest.mark.parametrize(
    "bad",
    [
        httpx.Response(503, text="busy"),
        httpx.Response(200, headers={"content-length": str(MAX_SIZE + 1)}, content=b"x"),
    ],
    ids=["feishu_is_down", "over_the_limit"],
)
async def test_a_file_that_cannot_be_fetched_is_skipped_and_tried_next_round(
    app: FastAPI,
    db_engine,  # type: ignore[no-untyped-def]
    db_session: AsyncSession,
    feishu: Feishu,
    bad: httpx.Response,
) -> None:
    turn = await _round(app, db_engine, db_session, TWO)
    first, second = ("om_1", "file_a", "file"), ("om_1", "file_b", "file")
    feishu.files = {first: bad, second: httpx.Response(200, content=b"%PDF quote")}
    assert await turn.collect() == 1
    assert await turn.names() == ["报价.pdf"]

    # 下一轮只补没收到的那个。
    feishu.asked.clear()
    feishu.files[first] = httpx.Response(200, content=PDF)
    assert await turn.collect() == 1
    assert feishu.asked == [first]
    assert await turn.names() == ["报价.pdf", "合同.pdf"]


async def test_an_empty_file_does_not_stop_the_ones_after_it(
    app: FastAPI,
    db_engine,  # type: ignore[no-untyped-def]
    db_session: AsyncSession,
    feishu: Feishu,
) -> None:
    turn = await _round(app, db_engine, db_session, TWO)
    feishu.files = {
        ("om_1", "file_a", "file"): httpx.Response(200, content=b""),
        ("om_1", "file_b", "file"): httpx.Response(200, content=b"%PDF quote"),
    }
    assert await turn.collect() == 1
    assert await turn.names() == ["报价.pdf"]


async def test_a_task_that_is_full_stops_fetching_and_the_round_goes_on(
    app: FastAPI,
    db_engine,  # type: ignore[no-untyped-def]
    db_session: AsyncSession,
    feishu: Feishu,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(attachments, "MAX_PER_TASK", 1)
    parts = [*TWO, _file("om_1", "file_c", "清单.pdf")]
    turn = await _round(app, db_engine, db_session, parts)
    feishu.files = {
        ("om_1", key, "file"): httpx.Response(200, content=f"%PDF {key}".encode())
        for key in ("file_a", "file_b", "file_c")
    }
    # 放得下的那个留着；满了以后的不再一个个下载，也不抛错。
    assert await turn.collect() == 1
    assert await turn.names() == ["合同.pdf"]
    assert [key for _, key, _ in feishu.asked] == ["file_a", "file_b"]


# ---- 别的任务的附件 ---------------------------------------------------------------------------


async def _with_file(app: FastAPI, db_session: AsyncSession, row: WorkTask, name: str) -> int:
    added = await attachments.add(
        db_session,
        app.state.settings,
        row,
        f"%PDF {name}".encode(),
        filename=name,
        content_type="application/pdf",
        source="feishu",
    )
    await db_session.commit()
    return added.id


async def test_an_attachment_of_another_task_is_not_found_here(
    app: FastAPI, client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    row = await _task(db_session)
    other = WorkTask(
        title="另一件事",
        status="in_progress",
        platform="feishu",
        assignee_bot_id=row.assignee_bot_id,
    )
    db_session.add(other)
    await db_session.flush()
    other.root_id = other.id
    mine = await _with_file(app, db_session, row, "甲的报价.pdf")
    theirs = await _with_file(app, db_session, other, "乙的报价.pdf")

    # 员工拿错编号：不给链接，免得把别的事的文件当成这件事的依据。
    me = await db_session.get(Bot, row.assignee_bot_id)
    assert me is not None

    async def read(attachment_id: int, task: WorkTask = row) -> dict:  # type: ignore[type-arg]
        return await agent_tools.invoke(
            db_session,
            task,
            me,
            "read_attachment",
            {"id": attachment_id},
            chat_task_id=1,
            base_url="http://testserver",
            cipher=app.state.cipher,
        )

    wrong = await read(theirs)
    assert wrong["error"] == "invalid_arguments" and "download_url" not in wrong
    assert f"没有 id 为 {theirs} 的附件" in wrong["message"]
    assert (await read(mine))["filename"] == "甲的报价.pdf"
    # 附件都记在最上面那件：拆出去的子任务一样取得到，别的事的还是取不到。
    child = WorkTask(
        title="核对报价",
        status="in_progress",
        platform="feishu",
        assignee_bot_id=me.id,
        parent_id=row.id,
        root_id=row.id,
        depth=1,
    )
    db_session.add(child)
    await db_session.commit()
    assert (await read(mine, child))["filename"] == "甲的报价.pdf"
    assert (await read(theirs, child))["error"] == "invalid_arguments"

    # 任务页上用这件事的地址带别的事的编号：下载、缩略图、删除都是没有这个附件。
    await login_as(client, db_session, role="platform_admin", display_name="老板")
    path = f"/api/admin/work-tasks/{row.code}/attachments"
    for part in ("download", "thumbnail"):
        assert (await client.get(f"{path}/{theirs}/{part}")).status_code == 404, part
    assert (await client.delete(f"{path}/{theirs}")).status_code == 404
    db_session.expire_all()
    assert await db_session.get(WorkTaskAttachment, theirs) is not None
    ok = await client.get(f"{path}/{mine}/download")
    assert ok.status_code == 200 and ok.content == "%PDF 甲的报价.pdf".encode()
