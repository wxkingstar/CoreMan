"""节点量出来的占用原样交给平台：两边各写一份字段，多一个、少一个、超一点都会整批被拒，
而节点只往日志里写一行，管理台的数字从此不再更新。"""

from __future__ import annotations

import asyncio
import io
import json
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import requests
from sqlalchemy import select

from coreman.core.db.models import WorkspaceCopy, WorkspaceUsage
from runtime_daemon import usage, workspace, worktree
from runtime_daemon.agent import Agent
from tests.api.test_workspace_usage import TOKEN, prepare


class Platform(requests.adapters.BaseAdapter):
    """节点的 HTTP 出口：请求照原样进平台的接口。节点的代码在线程里跑，接口在事件循环上。"""

    def __init__(self, client: httpx.AsyncClient) -> None:
        super().__init__()
        self.client, self.loop = client, asyncio.get_running_loop()

    def send(self, request: requests.PreparedRequest, **_: Any) -> requests.Response:
        call = self.client.request(
            request.method, request.url, content=request.body, headers=dict(request.headers)
        )
        answer = asyncio.run_coroutine_threadsafe(call, self.loop).result(10)
        response = requests.Response()
        response.status_code, response.url, response.request = (
            answer.status_code,
            request.url,
            request,
        )
        response.headers.update(answer.headers)
        response.raw = io.BytesIO(answer.content)
        return response

    def close(self) -> None:
        pass


@pytest.fixture
async def node(client, db_session, tmp_path) -> tuple[Any, Agent, Callable[[], Awaitable[None]]]:
    """一位员工和他所在节点的 Agent；`report` 让 Agent 量一遍、报给平台。"""
    bot, relay, _ = await prepare(db_session)
    root = tmp_path / "workspaces"
    bot.working_dir = str(root / "demo-bot")
    await db_session.commit()
    write(root / "demo-bot" / workspace.MARKER, json.dumps({"bot_id": str(bot.id)}))
    agent = Agent(
        root=root,
        home=tmp_path / "home",
        api_url="http://testserver",
        token=TOKEN,
        relay_id=str(relay.id),
    )
    agent.http.mount("http://testserver", Platform(client))

    async def report() -> None:
        await asyncio.to_thread(agent.report_usage)

    return bot, agent, report


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def recorded(monkeypatch: pytest.MonkeyPatch, name: str) -> list[Any]:
    """节点真正量到的结果：占的盘块和剩余空间随时在变，事后再量一遍对不上。"""
    found: list[Any] = []
    real = getattr(usage, name)

    def run(*args: Any) -> Any:
        found.append(real(*args))
        return found[-1]

    monkeypatch.setattr(usage, name, run)
    return found


async def test_the_platform_keeps_what_the_node_measured(node, db_session, monkeypatch, capsys):
    bot, agent, report = node
    measured, strays = recorded(monkeypatch, "measure"), recorded(monkeypatch, "strays")
    mine, left = agent.root / "demo-bot", agent.root / "left-behind"
    write(mine / "src/app.py", "x" * 100)
    write(mine / ".git/objects/pack", "x" * 4000)
    write(mine / "node_modules/pkg/index.js", "x" * 3000)
    write(mine / "dist/bundle.js", "x" * 2000)
    # 比一次最多带的还多几个久置的会话 worktree。
    old = time.time() - 20 * 86400
    for number in range(usage.STALE_ITEMS + 3):
        tree = mine / worktree.DIRECTORY / f"s{number}"
        write(tree / "a.txt", "x")
        os.utime(tree, (old, old))
    # 换走之后留下的旧目录：带这位员工的标记，不在这个实例的分配里。
    write(left / workspace.MARKER, json.dumps({"bot_id": str(bot.id)}))
    write(left / "data.bin", "x" * 5000)

    await report()

    assert "workspace_usage_report_failed" not in capsys.readouterr().out
    row = await db_session.scalar(select(WorkspaceUsage))
    assert row is not None and (row.bot_id, row.working_dir) == (bot.id, str(mine))
    assert [row.usage] == measured
    assert row.usage["worktrees"]["stale"] == usage.STALE_ITEMS + 3
    assert row.usage["transfer_files"] == 3
    copy = await db_session.scalar(select(WorkspaceCopy))
    [[stray]] = strays
    assert copy is not None and copy.stage == "found"
    assert (copy.bot_id, copy.working_dir, copy.size_bytes) == (
        bot.id,
        str(left),
        stray["bytes"],
    )


async def test_oversized_directories_are_reported_as_partly_measured(
    node, db_session, monkeypatch, capsys
):
    """目录太大没量完时：占用标上「没量完」，旧副本的大小留空，照样收下。"""
    bot, agent, report = node
    left = agent.root / "left-behind"
    write(left / workspace.MARKER, json.dumps({"bot_id": str(bot.id)}))
    for directory in (agent.root / "demo-bot", left):
        for number in range(5):
            write(directory / f"{number}.txt", "x")
    monkeypatch.setattr(usage, "WALK_LIMIT", 2)
    monkeypatch.setattr(usage, "STRAY_LIMIT", 2)

    await report()

    assert "workspace_usage_report_failed" not in capsys.readouterr().out
    row = await db_session.scalar(select(WorkspaceUsage))
    assert row is not None and row.usage["partial"] is True
    copy = await db_session.scalar(select(WorkspaceCopy))
    assert copy is not None and (copy.working_dir, copy.size_bytes) == (str(left), None)


async def test_a_node_with_many_employees_reports_them_in_batches(
    node, db_session, monkeypatch, capsys
):
    """一批带多少位由节点定，平台一批收多少另写一份：节点的更大时一位都报不上去。"""
    bot, agent, report = node
    others = [f"other-{number}" for number in range(usage.REPORT_BATCH)]
    for name in others:
        (agent.root / name).mkdir()
    # 这位员工排在最后，落在第二批里；其余目录不归这个实例，平台收下但不存。
    monkeypatch.setattr(
        agent,
        "assigned_workspaces",
        lambda: [*(str(agent.root / name) for name in others), bot.working_dir],
    )

    await report()

    assert "workspace_usage_report_failed" not in capsys.readouterr().out
    row = await db_session.scalar(select(WorkspaceUsage))
    assert row is not None and row.bot_id == bot.id
