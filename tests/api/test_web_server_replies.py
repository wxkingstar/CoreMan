"""管理台直接照着解读的两种后端答复：登录失败跳回的地址、运行环境检查的事件流。

`tests/fixtures/web_server_replies.json` 两边共用：这里核对后端真的这样答，前端
`web/tests/pageRequestContract.spec.ts` 拿同一份内容放进页面，看有没有对应的说明。
"""

from __future__ import annotations

import ast
import inspect
import json
import re
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from coreman.api.routers import auth_feishu, auth_oidc, auth_wecom, health_report
from coreman.core.db.models import User, UserIdentity
from coreman.core.relay.sse import FinishEvent, TextDelta, ToolUseStart, UsageEvent
from tests.api.conftest import login_existing
from tests.integration.worker_helpers import seed_bot

REPLIES: dict[str, Any] = json.loads(
    (Path(__file__).resolve().parents[1] / "fixtures/web_server_replies.json").read_text("utf-8")
)


def _failures(router: ModuleType) -> set[str]:
    """这个登录方式会跳回的全部地址。"""
    calls = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(router)))
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "_fail"
    ]
    # 原因改成变量传进来时，要换一种取法，不能悄悄漏掉。
    assert calls and all(isinstance(call.args[0], ast.Constant) for call in calls)
    return {router._fail(call.args[0].value).headers["location"] for call in calls}


def test_failed_logins_come_back_with_these_addresses() -> None:
    found = _failures(auth_feishu) | _failures(auth_oidc) | _failures(auth_wecom)
    assert sorted(found) == REPLIES["login_errors"]


@pytest.mark.parametrize(
    ("name", "ending"),
    [
        ("complete", [TextDelta("技能已安装。"), FinishEvent("stop")]),
        ("interrupted", []),
    ],
)
async def test_health_report_streams_these_events(
    client, db_session, monkeypatch, name, ending
) -> None:
    bot, _, _ = await seed_bot(db_session)
    actor = await db_session.get(User, bot.created_by)
    actor.source = "sync"
    db_session.add(UserIdentity(user_id=actor.id, platform="wecom", platform_user_id="operator"))
    await db_session.commit()
    await login_existing(client, db_session, actor)

    class Runtime:
        async def chat_stream(self, request, **kwargs):
            yield ToolUseStart("Bash", "tool-1")
            yield TextDelta("工作目录正常。")
            yield UsageEvent(12, 34, 0, 0)
            for event in ending:
                yield event

        async def aclose(self):
            pass

    monkeypatch.setattr(health_report, "make_client", lambda _: Runtime())
    response = await client.post(f"/api/admin/bots/{bot.id}/health-report")
    # 每次都不同的只有报告编号。
    frames = re.sub(r'(?<="report_id": ")[0-9a-f-]{36}', "report-1", response.text)
    assert frames == REPLIES["health_report"][name]
