"""AI 员工在自己那一轮里经真实接口做任务：列工具、记进展、问人、派活、交付；什么时候会被拒绝。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.auth.system_access import (
    MCP_MOUNTS_ENV,
    MCP_RUNTIME_CAPABILITY,
    token_env_var,
)
from coreman.core.bus import instances, tasks
from coreman.core.chat.dispatch import DISCUSSION
from coreman.core.db.models import (
    Bot,
    OutboxItem,
    RelayServer,
    RuntimeNode,
    Task,
    User,
    UserIdentity,
    UserReached,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.work_tasks import agent_tools, attachments, execute, retest, service, tools
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.fakes import fake_relay
from tests.integration.worker_helpers import build_ctx, seed_bot

URL = tools.API_PATH
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
SUBMIT = {
    "result": "上周退货率 4.2%",
    "output": "按渠道拆开：渠道 A 6.1%，渠道 B 2.8%",
    "digest": "口径按退货单数除以签收单数",
    "artifacts": [{"title": "明细表", "url": "https://example.com/returns"}],
}
ASK = {
    "question": "周报发全员还是只发管理层？",
    "options": ["全员", "管理层"],
    "context": "上周有涉及薪资的数据",
}


def _call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def _names(response: httpx.Response) -> set[str]:
    assert response.status_code == 200, response.text
    return {tool["name"] for tool in response.json()["result"]["tools"]}


def _value(response: httpx.Response) -> dict[str, Any]:
    """工具回的内容；协议上的出错标记要和内容里有没有 error 一致，AI 工具靠它认失败。"""
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    value: dict[str, Any] = json.loads(result["content"][0]["text"])
    assert result["isError"] is ("error" in value)
    return value


async def _people(db_session: AsyncSession) -> tuple[Bot, User]:
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    alice = User(login_name="alice", display_name="alice", email="alice@example.test")
    db_session.add(alice)
    await db_session.flush()
    db_session.add(UserIdentity(user_id=alice.id, platform="feishu", platform_user_id="ou_a"))
    db_session.add(UserReached(bot_id=bot.id, user_id=alice.id, platform_chat_id="oc_dm"))
    return bot, alice


async def _other_bot(db_session: AsyncSession, bot: Bot) -> Bot:
    other = Bot(
        bot_key="data_bot",
        platform="feishu",
        name="数据助手",
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/data/skills/data_bot",
        system_prompt="你是数据助手",
        merged_system_prompt="你是数据助手",
        credentials_enc=bot.credentials_enc,
        env_vars_enc=bot.env_vars_enc,
    )
    db_session.add(other)
    await db_session.commit()
    return other


async def _at_work(
    app: FastAPI, db_session: AsyncSession, **payload: Any
) -> tuple[Bot, User, WorkTask, Task, dict[str, str]]:
    """一件派给员工、正在做的任务，和正在跑的那一轮的令牌。"""
    bot, alice = await _people(db_session)
    row = await service.create(
        db_session, alice, title="查上周退货率", assignee=service.Assignee("bot", bot.id)
    )
    row.status, row.claimed_at = "in_progress", row.created_at
    turn = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="chat",
            user_id=alice.id,
            session_key=f"work:{row.code}",
            payload=payload,
        ),
    )
    turn.status = "running"
    await db_session.commit()
    token = tools.issue_capability(
        app.state.cipher, task_id=turn.id, bot_id=bot.id, actor_id=alice.id, kind="chat"
    )
    return bot, alice, row, turn, {"Authorization": f"Bearer {token}"}


async def _fresh(db_session: AsyncSession, code: str) -> WorkTask:
    row = await db_session.scalar(
        select(WorkTask).where(WorkTask.code == code).execution_options(populate_existing=True)
    )
    assert row is not None
    return row


class _WorkingRuntime(fake_relay.FakeRelay):
    """假运行时：用平台下发的地址和令牌调任务工具，调完才说话收尾，和真的员工一样。"""

    def __init__(self, api: httpx.AsyncClient, calls: list[dict[str, Any]]) -> None:
        super().__init__("work_answer")
        self.api, self.calls = api, calls
        self.replies: list[httpx.Response] = []

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            env = json.loads(request.content)["env_vars"]
            mounts = {m["key"]: m["url"] for m in json.loads(env[MCP_MOUNTS_ENV])}
            auth = {"Authorization": f"Bearer {env[token_env_var(tools.MOUNT_KEY)]}"}
            for body in self.calls:
                self.replies.append(
                    await self.api.post(mounts[tools.MOUNT_KEY], json=body, headers=auth)
                )
        return await super()._handle(request)


async def test_an_employee_delivers_with_the_address_and_token_it_was_given(
    client: httpx.AsyncClient,
    db_engine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开工到交付整条路：令牌由开轮时签发，工具经接口调用，这一轮结束后任务进待验收。"""
    bot, alice = await _people(db_session)
    relay_row = await db_session.get(RelayServer, bot.relay_server_id)
    node = await db_session.get(RuntimeNode, relay_row.runtime_node_id)
    node.capabilities = {
        "claude": {**node.capabilities["claude"], MCP_RUNTIME_CAPABILITY: True},
    }
    row = await service.create(
        db_session, alice, title="查上周退货率", assignee=service.Assignee("bot", bot.id)
    )
    await execute.start(db_session, row, bot=bot, trigger="chat", triggered_by={"name": "alice"})
    await instances.register(
        db_session, instance_id="worker-test", service="worker", version="dev", capacity=8
    )
    await db_session.commit()
    turn = await tasks.claim(db_session, lane="normal", instance_id="worker-test")
    await db_session.commit()

    monkeypatch.setitem(
        fake_relay.SCENARIOS,
        "work_answer",
        lambda: [
            fake_relay._text("查好了，明细在任务里"),
            fake_relay.FINISH,
            fake_relay._chunk(None, usage=fake_relay.USAGE),
            fake_relay.DONE,
        ],
    )
    runtime = _WorkingRuntime(
        client,
        [
            LIST,
            _call("update_task", {"detail": "已拉到签收明细", "human_text": "在按渠道拆"}),
            _call("submit_result", SUBMIT),
        ],
    )
    ctx = build_ctx(
        db_engine,
        turn,
        relay_client_factory=lambda _r: runtime.client(),
        public_base_url="http://testserver",
    )
    await ChatTaskHandler().run(ctx)
    await ctx.chat_logs.drain(5)

    listed, updated, submitted = runtime.replies
    assert {"update_task", "submit_result", "ask_human", "create_task", "wait_for"} <= _names(
        listed
    )
    assert _value(updated) == {"ok": True}
    assert _value(submitted)["ok"] is True
    done = await _fresh(db_session, row.code)
    # 人派的任务交付后等派的人验收；结论用交付时写的，不是最后说的那句话。
    assert (done.status, done.summary) == ("review", "上周退货率 4.2%")
    assert done.ask["to_user_id"] == str(alice.id)
    assert done.digest == "口径按退货单数除以签收单数" and done.artifacts == SUBMIT["artifacts"]
    progress = await db_session.scalar(
        select(WorkTaskEvent).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "progress"
        )
    )
    assert progress.human_text == "在按渠道拆"
    assert progress.agent_detail == {"detail": "已拉到签收明细"}


async def test_asking_a_person_and_waiting_goes_out_through_the_endpoint(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    _, alice, row, _, auth = await _at_work(app, db_session)
    asked = _value(await client.post(URL, json=_call("ask_human", ASK), headers=auth))
    child = await _fresh(db_session, asked["code"])
    assert child.parent_id == row.id and child.assignee_user_id == alice.id
    card = await db_session.scalar(
        select(OutboxItem).where(OutboxItem.dedupe_key.like(f"work-task:{child.id}:ask:%"))
    )
    # 卡片真的排进了发送队列，链接指向这个平台。
    assert card.target == {"user_id": "ou_a"} and "管理层" in str(card.payload["card"])
    assert f"http://testserver/work-tasks/{child.code}" in str(card.payload["card"])

    waited = _value(await client.post(URL, json=_call("wait_for", {}), headers=auth))
    assert waited["ok"] is True
    stopped = await _fresh(db_session, row.code)
    assert stopped.status == "waiting" and stopped.waiting_on["codes"] == [child.code]
    # 停下来等人也还是它的事：做任务的工具照样在。
    assert "submit_result" in _names(await client.post(URL, json=LIST, headers=auth))


async def test_handing_out_a_subtask_goes_out_through_the_endpoint(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    bot, alice, row, _, auth = await _at_work(app, db_session)
    other = await _other_bot(db_session, bot)
    made = _value(
        await client.post(
            URL,
            json=_call(
                "create_task",
                {
                    "title": "拉签收明细",
                    "brief": "按渠道拆开",
                    "assignee": {"type": "bot", "id": str(other.id)},
                },
            ),
            headers=auth,
        )
    )
    child = await _fresh(db_session, made["code"])
    assert child.parent_id == row.id and child.assignee_bot_id == other.id
    queued = await db_session.scalar(select(Task).where(Task.session_key == f"work:{child.code}"))
    # 派出去的活以代表人的身份做。
    assert queued.bot_id == other.id and queued.user_id == alice.id


async def test_an_attachment_link_from_the_endpoint_can_be_downloaded(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app.state.settings, "object_storage_root", str(tmp_path))
    _, _, row, _, auth = await _at_work(app, db_session)
    added = await attachments.add(
        db_session,
        app.state.settings,
        row,
        b"fees",
        filename="价目表.txt",
        content_type="text/plain",
        source="feishu",
    )
    await db_session.commit()
    call = _call("read_attachment", {"id": added.id})
    got = _value(await client.post(URL, json=call, headers=auth))
    url = got["download_url"]
    assert url.startswith("http://testserver/")
    # 下载用 curl，不带令牌。
    downloaded = await client.get(url)
    assert downloaded.status_code == 200 and downloaded.content == b"fees"


async def test_some_tools_are_listed_only_in_the_turns_that_can_use_them(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot, _, row, turn, auth = await _at_work(app, db_session)

    async def listed() -> set[str]:
        return _names(await client.post(URL, json=LIST, headers=auth))

    usual = await listed()
    only_here = {"wait_for_ci", "submit_verification", "submit_watch", "propose_plan"}
    assert not usual & (only_here | agent_tools.GROUP_TOOLS)

    # 接了 GitHub 通知，才能停下来等 CI。
    monkeypatch.setattr(app.state.settings, "github_webhook_secret", SecretStr("hook"))
    assert await listed() - usual == {"wait_for_ci"}
    monkeypatch.setattr(app.state.settings, "github_webhook_secret", None)

    # 线上验收、上线前复测各有一个交结论的工具。
    row.delivery = {service.WATCH: {"look": "下单成功率"}}
    await db_session.commit()
    assert await listed() - usual == {"submit_watch"}
    row.delivery = None
    db_session.add(
        WorkTaskEvent(
            work_task_id=row.id,
            kind="created",
            actor_type="system",
            agent_detail={retest.KEY: {}},
        )
    )
    await db_session.commit()
    assert await listed() - usual == {"submit_verification"}

    # 自己建了群、在群里牵头的调度员才能管群。
    bot.group_role, row.dispatcher_bot_id, row.chat_id = "dispatcher", bot.id, "oc_task_group"
    await db_session.commit()
    assert not await listed() & agent_tools.GROUP_TOOLS
    db_session.add(
        WorkTaskEvent(
            work_task_id=row.id,
            kind="comment",
            actor_type="bot",
            agent_detail={"chat_id": "oc_task_group"},
        )
    )
    await db_session.commit()
    assert await listed() >= agent_tools.GROUP_TOOLS

    # 讨论汇总那一轮不动手：派活、交付这些都不列。
    turn.payload = {"work_mode": DISCUSSION}
    await db_session.commit()
    assert await listed() & agent_tools.NAMES == agent_tools.DISCUSSION_TOOLS


@pytest.mark.parametrize("to", ["employee", "person"])
async def test_a_task_given_to_someone_else_is_out_of_reach(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession, to: str
) -> None:
    """改派后，原来那位正在跑的一轮要过一会才停下：这段时间里它动不了已经归别人的任务。"""
    bot, alice, row, _, auth = await _at_work(app, db_session)
    asked = _value(await client.post(URL, json=_call("ask_human", ASK), headers=auth))
    row = await _fresh(db_session, row.code)
    if to == "employee":
        row.assignee_bot_id = (await _other_bot(db_session, bot)).id
    else:
        row.assignee_bot_id, row.assignee_user_id = None, alice.id
    await db_session.commit()

    names = _names(await client.post(URL, json=LIST, headers=auth))
    assert names == {"list_my_tasks", "start_task", "search_tasks", "get_task"}
    for call in (
        _call("submit_result", SUBMIT),
        _call("cancel_task", {"code": asked["code"], "reason": "不用问了"}),
        _call("handoff_task", {"to_bot_id": str(bot.id), "reason": "拿回来", "handoff": "全文"}),
    ):
        refused = _value(await client.post(URL, json=call, headers=auth))
        assert refused["error"] == "not_in_task" and refused["stop"] is True

    row = await _fresh(db_session, row.code)
    assert row.status == "in_progress" and row.assignee_bot_id != bot.id
    assert not row.summary and not row.digest
    assert (await _fresh(db_session, asked["code"])).status == "todo"
    submitted = select(WorkTaskEvent.id).where(WorkTaskEvent.kind == "submitted")
    assert await db_session.scalar(submitted) is None


async def test_a_disabled_employee_loses_its_tools_at_once(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    bot, _, row, _, auth = await _at_work(app, db_session)
    assert "submit_result" in _names(await client.post(URL, json=LIST, headers=auth))
    bot.enabled = False
    await db_session.commit()
    for body in (LIST, _call("list_my_tasks", {}), _call("submit_result", SUBMIT)):
        assert (await client.post(URL, json=body, headers=auth)).status_code == 403
    assert not (await _fresh(db_session, row.code)).digest


async def test_a_token_only_works_for_the_employee_running_the_turn(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    bot, alice, _, turn, _ = await _at_work(app, db_session)
    other = await _other_bot(db_session, bot)
    token = tools.issue_capability(
        app.state.cipher, task_id=turn.id, bot_id=other.id, actor_id=alice.id, kind="chat"
    )
    response = await client.post(
        URL, json=_call("list_my_tasks", {}), headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 403


async def test_tokens_that_cannot_be_read_are_unauthorized(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    """解不开、过期、太长都是 401；500 会让 AI 工具当成平台故障反复重试。"""
    bot, alice, _, turn, auth = await _at_work(app, db_session)
    fields = {"task_id": turn.id, "bot_id": bot.id, "actor_id": alice.id, "kind": "chat"}
    expired = tools.issue_capability(app.state.cipher, now=0, **fields)
    elsewhere = app.state.cipher.encrypt("{}", "another.purpose")
    good = auth["Authorization"]
    for header in (
        "Bearer made-up",
        "Bearer ",
        f"Bearer {expired}",
        f"Bearer {elsewhere}",
        good.replace("Bearer ", "Digest "),
        f"{good}{'x' * 4096}",
    ):
        response = await client.post(URL, json=LIST, headers={"Authorization": header})
        assert response.status_code == 401, header[:40]
    assert (await client.post(URL, json=LIST, headers=auth)).status_code == 200


async def test_requests_from_a_browser_are_refused(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    *_, auth = await _at_work(app, db_session)
    headers = {**auth, "Origin": "https://example.com"}
    response = await client.post(URL, json=LIST, headers=headers)
    assert response.status_code == 403


@pytest.mark.parametrize(
    ("body", "code"),
    [
        pytest.param({"method": "resources/list"}, -32601, id="unknown method"),
        pytest.param({"method": "tools/list", "params": {"page": 2}}, -32602, id="list params"),
        pytest.param({"method": "tools/call", "params": {}}, -32602, id="no tool name"),
        pytest.param(
            {"method": "tools/call", "params": {"name": "update_task", "arguments": ["x"]}},
            -32602,
            id="arguments not an object",
        ),
        pytest.param(
            {"method": "tools/call", "params": {"name": "list_my_tasks", "as": "someone"}},
            -32602,
            id="extra field",
        ),
    ],
)
async def test_bad_calls_get_an_error_the_client_can_read(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_session: AsyncSession,
    body: dict[str, Any],
    code: int,
) -> None:
    *_, auth = await _at_work(app, db_session)
    response = await client.post(URL, json={"jsonrpc": "2.0", "id": 7, **body}, headers=auth)
    assert response.status_code == 200
    out = response.json()
    assert out["id"] == 7 and out["error"]["code"] == code and "result" not in out


async def test_get_says_there_is_no_event_stream(client: httpx.AsyncClient) -> None:
    """有的 AI 客户端先用 GET 试连事件流：要明确说不支持，不能让它一直等。"""
    response = await client.get(URL)
    assert response.status_code == 405 and response.headers["allow"] == "POST"
