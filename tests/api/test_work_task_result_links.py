"""AI 员工交付时附的产出物：会变成任务页上全公司都能点的链接，只收网页地址。"""

from __future__ import annotations

import json

import httpx
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import WorkTask
from coreman.core.work_tasks import tools
from tests.api.conftest import login_as
from tests.integration.test_work_task_approval import _ends
from tests.integration.test_work_task_subtasks import _setup


async def test_only_web_links_reach_the_task_page(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    bot, _, alice, row, turn = await _setup(db_session)
    row.status, row.waiting_on, turn.status = "in_progress", None, "running"
    await db_session.commit()
    token = tools.issue_capability(
        app.state.cipher, task_id=turn.id, bot_id=bot.id, actor_id=alice.id, kind="chat"
    )
    response = await client.post(
        tools.API_PATH,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "submit_result",
                "arguments": {
                    "result": "周报写好了",
                    "output": "全文",
                    "digest": "记要",
                    "artifacts": [
                        {"title": "周报", "url": " https://example.com/weekly\n"},
                        {"title": "脚本", "url": "javascript:alert(1)"},
                        {"title": "带网址的脚本", "url": "javascript:open('https://example.com')"},
                        {"title": "节点上的文件", "url": "/tmp/a.xlsx"},
                        {"title": "节点上的文件", "url": "file:///tmp/a.xlsx"},
                        {"title": "以 http 开头的文件名", "url": "http-notes.txt"},
                        {"title": "没有地址"},
                        # 没有标题的在页面上是一个看不见的链接。
                        {"title": " ", "url": "https://example.com/untitled"},
                        # 接口不按声明的格式校验参数：只写了一串地址也不能让交付失败。
                        "https://example.com/bare",
                        {"title": "明细表", "url": "http://192.0.2.10/detail"},
                    ],
                },
            },
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    result = response.json()["result"]
    assert result["isError"] is False, result
    assert json.loads(result["content"][0]["text"])["ok"] is True

    # 夹着不能用的地址，交付照常算数：等派活的人验收。
    row = await db_session.scalar(
        select(WorkTask).where(WorkTask.id == row.id).execution_options(populate_existing=True)
    )
    await _ends(db_session, row, bot, turn, "周报写好了")
    assert row.status == "review" and row.summary == "周报写好了"

    # 不相干的同事打开任务页，看到的只有能点开的那两个。
    await login_as(client, db_session, role="member")
    detail = await client.get(f"/api/admin/work-tasks/{row.code}")
    assert detail.status_code == 200
    assert detail.json()["data"]["artifacts"] == [
        {"title": "周报", "url": "https://example.com/weekly"},
        {"title": "明细表", "url": "http://192.0.2.10/detail"},
    ]
