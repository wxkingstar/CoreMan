"""对接文档里的 Python 示例会被原样抄进别人的系统：把发布出去的那几段真的跑一遍。

示例访问的是本用例起的应用，`httpx` 和 `time.sleep` 换成替身，其余（签名、参数、轮询）照原文执行。
"""

from __future__ import annotations

import asyncio
import builtins
import time
from collections.abc import Awaitable, Callable, Coroutine
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from markdown_it import MarkdownIt
from sqlalchemy import select

from coreman.core.auth.signatures import sign_request
from coreman.core.bus import tasks
from coreman.core.chat import human_collaboration
from coreman.core.db.models import ApiTask, ApiTaskUpload, BotConversationAlias, Task
from coreman.core.timeutils import utcnow
from tests.api.test_api_task_clients_api import _setup as business_setup
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_api_tasks import _claim, _run, _trigger_sent
from tests.integration.test_api_tasks import _setup as token_setup

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
DONE_MARK = "任务已经结束，示例还在继续查询"


async def python_blocks(client: httpx.AsyncClient, slug: str) -> list[str]:
    """文档站发布的 Markdown 里的 Python 代码块，按出现顺序。"""
    page = await client.get(f"/docs/{slug}.md")
    assert page.status_code == 200
    fences = [t for t in MarkdownIt("commonmark").parse(page.text) if t.type == "fence"]
    return [t.content for t in fences if t.info == "python"]


class Example:
    """在另一个线程里执行示例；每次 `time.sleep` 换成跑一步 `on_wait(第几次)`。"""

    def __init__(self, client: httpx.AsyncClient, on_wait: Callable[[int], Awaitable[None]]):
        self._client, self._on_wait = client, on_wait
        self.waits: list[float] = []
        self.statuses: list[str] = []
        self.printed: list[str] = []

    async def run(self, source: str) -> None:
        loop = asyncio.get_running_loop()

        def wait[T](step: Coroutine[Any, Any, T]) -> T:
            return asyncio.run_coroutine_threadsafe(step, loop).result(30)

        async def waited() -> None:
            await self._on_wait(len(self.waits))

        def sleep(seconds: float) -> None:
            self.waits.append(seconds)
            wait(waited())

        def send(method: str) -> Callable[..., httpx.Response]:
            def request(url: str, **kw: Any) -> httpx.Response:
                response = wait(self._client.request(method, url, **kw))
                if "status" in (response.json().get("data") or {}):
                    self.statuses.append(response.json()["data"]["status"])
                return response

            return request

        stand_ins: dict[str, Any] = {
            "httpx": SimpleNamespace(get=send("GET"), post=send("POST")),
            "time": SimpleNamespace(time=time.time, sleep=sleep),
        }
        scope = {
            "__name__": "__main__",
            "__builtins__": {
                **vars(builtins),
                "__import__": lambda name, *a: stand_ins.get(name) or __import__(name, *a),
                "print": lambda *a: self.printed.append(" ".join(str(x) for x in a)),
            },
        }
        await asyncio.to_thread(exec, compile(source, "docs-example", "exec"), scope)


SIGNED_PARAMS: tuple[dict[str, Any], ...] = (
    {},
    {"user": "alice", "bot_key": "demo-bot"},
    # 键名顺序、空格、波浪号、中文与需要转义的符号。
    {"z": "a b~c", "a": "中文 & 100%", "m": "x=1/2?y+z", "k~ey 1": "v"},
    {"silent": True, "new_session": False, "model": None, "n": 0, "ratio": 1.5, "empty": ""},
    {"images": ["b~1", "a 2", None, True, False], "allowed_writes": []},
    # 值是对象的键不参与签名。
    {"conversation": {"target": "p2p"}, "prompt": "整理今天的告警"},
)


@pytest.mark.parametrize("method", ["GET", "post"])
@pytest.mark.parametrize("params", SIGNED_PARAMS)
async def test_the_documented_signature_is_the_one_the_server_checks(client, method, params):
    scope: dict[str, Any] = {}
    exec((await python_blocks(client, "business-system-tasks"))[0], scope)
    path = "/api/infra/tasks/run"
    headers = scope["sign"](method, path, params, "intake", "client-secret")
    assert headers == {
        "X-App-Key": "intake",
        "X-Timestamp": headers["X-Timestamp"],
        "X-Signature": sign_request(
            method, path, params, headers["X-Timestamp"], "intake", "client-secret"
        ),
    }
    assert abs(int(headers["X-Timestamp"]) - time.time()) < 60


@pytest.fixture
async def business(client, db_session, monkeypatch, tmp_path):
    """文档里写的调用方、员工、AI 员工和两张截图。返回整段可执行的示例。"""
    bot = await business_setup(client, db_session)
    bot.bot_key = "demo-bot"
    await db_session.commit()
    # 示例自己签名，不用测试客户端代签。
    client.auth = None
    monkeypatch.setenv("COREMAN_APP_KEY", "intake")
    monkeypatch.setenv("COREMAN_APP_SECRET", "client-secret")
    monkeypatch.chdir(tmp_path)
    (tmp_path / "profile-1.png").write_bytes(PNG + b"1")
    (tmp_path / "profile-2.png").write_bytes(PNG + b"2")
    signing, example = await python_blocks(client, "business-system-tasks")
    return bot, signing + example


@pytest.fixture
async def personal(client, db_session, monkeypatch):
    """用个人令牌在「值班群」里下任务的示例。"""
    bot, _, minted = await token_setup(db_session)
    bot.bot_key = "demo-bot"
    db_session.add(BotConversationAlias(bot_id=bot.id, alias="值班群", chat_id="oc_duty"))
    await db_session.commit()
    monkeypatch.setenv("COREMAN_API_TOKEN", minted.plaintext)
    (example,) = await python_blocks(client, "api-tasks")
    with patch.object(human_collaboration, "in_group", new=AsyncMock(return_value=True)):
        yield bot, example


async def end(db_engine, db_session, bot, status: str) -> None:  # type: ignore[no-untyped-def]
    """让排着的那条任务走到指定的结束状态。"""
    row = await db_session.scalar(select(ApiTask).execution_options(populate_existing=True))
    await _trigger_sent(db_session, row)
    if status in ("cancelled", "superseded"):
        await tasks.request_cancel(db_session, row.task_id, status)
        await tasks.finish(db_session, row.task_id, status="cancelled", error_code=status)
        await db_session.commit()
        return
    if status == "failed":
        # 开始前复核没通过：AI 员工关掉了「允许 API 驱动」。
        bot.api_access = False
        await db_session.commit()
    relay = FakeRelay("ask_user" if status == "waiting_user" else "normal")
    await _run(db_engine, await _claim(db_session), relay)


async def run_until(client, db_engine, db_session, bot, source, status) -> Example:  # type: ignore[no-untyped-def]
    async def on_wait(count: int) -> None:
        assert count == 1, DONE_MARK
        await end(db_engine, db_session, bot, status)

    example = Example(client, on_wait)
    await example.run(source)
    assert example.statuses == ["queued", status]
    return example


PRINTED = {
    "succeeded": "你好，世界",
    "waiting_user": "用哪个",
    # 没有回复时打印原因。
    "failed": "允许 API 驱动",
    "cancelled": "None",
    "superseded": "None",
}


@pytest.mark.parametrize("status", ["succeeded", "waiting_user", "failed", "cancelled"])
async def test_the_business_system_example_stops_at_every_final_status(
    client, db_engine, db_session, business, status
):
    bot, source = business
    example = await run_until(client, db_engine, db_session, bot, source, status)
    assert example.printed[0].startswith(f"{status} ") and PRINTED[status] in example.printed[0]
    # 两张截图按给出的顺序进了任务，内容就是本地那两个文件。
    row = await db_session.scalar(select(ApiTask).execution_options(populate_existing=True))
    assert row.client_key == "intake" and row.request_id == "form-8812"
    stored = [bytes((await db_session.get(ApiTaskUpload, i)).data) for i in row.image_ids]
    assert stored == [PNG + b"1", PNG + b"2"]


@pytest.mark.parametrize(
    "status", ["succeeded", "waiting_user", "failed", "cancelled", "superseded"]
)
async def test_the_personal_token_example_stops_at_every_final_status(
    client, db_engine, db_session, personal, status
):
    bot, source = personal
    example = await run_until(client, db_engine, db_session, bot, source, status)
    assert example.printed[0].startswith(f"{status} ") and PRINTED[status] in example.printed[0]
    row = await db_session.scalar(select(ApiTask).execution_options(populate_existing=True))
    assert row.chat_id == "oc_duty" and row.request_id == "alert-2026-11-06"


async def test_the_business_system_example_keeps_waiting_while_queued_out_of_quota_or_running(
    client, db_engine, db_session, business
):
    bot, source = business

    async def on_wait(count: int) -> None:
        assert count <= 5, DONE_MARK
        row = await db_session.scalar(select(ApiTask).execution_options(populate_existing=True))
        task = await db_session.get(Task, row.task_id, populate_existing=True)
        if count == 2:
            row.resume_at = task.run_after = utcnow() + timedelta(hours=1)
        elif count == 3:
            row.resume_at, task.run_after, task.status = None, utcnow(), "running"
        elif count == 5:
            task.status = "queued"
            await db_session.commit()
            await end(db_engine, db_session, bot, "succeeded")
        await db_session.commit()

    example = Example(client, on_wait)
    await example.run(source)
    assert example.statuses == [
        "queued",
        "queued",
        "waiting_quota",
        "running",
        "running",
        "succeeded",
    ]
    # 文档写的节奏：第一次等 5 秒，之后加倍，最长 30 秒。
    assert example.waits == [5, 10, 20, 30, 30]


async def test_the_personal_token_example_keeps_waiting_while_queued_or_running(
    client, db_engine, db_session, personal
):
    bot, source = personal

    async def on_wait(count: int) -> None:
        assert count <= 5, DONE_MARK
        row = await db_session.scalar(select(ApiTask).execution_options(populate_existing=True))
        task = await db_session.get(Task, row.task_id, populate_existing=True)
        if count == 3:
            task.status = "running"
            await db_session.commit()
        elif count == 5:
            task.status = "queued"
            await db_session.commit()
            await end(db_engine, db_session, bot, "succeeded")

    example = Example(client, on_wait)
    await example.run(source)
    assert example.statuses == ["queued", "queued", "queued", "running", "running", "succeeded"]
    assert example.waits == [5, 10, 20, 30, 30]
