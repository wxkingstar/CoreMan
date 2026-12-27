"""任务里以本人身份操作飞书文档的接口：凭证什么时候不算数、参数和协议写错怎么答、出错时不漏内容。"""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest
import respx

from coreman.core.chat import sessions
from coreman.core.db.models import Bot, Task, WorkTask, WorkTaskFeishuGrant
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import feishu_access as fa
from tests.api.test_feishu_group_docs import OPEN
from tests.api.test_feishu_personal import rpc, value
from tests.api.test_work_task_feishu_access import (
    SHEET,
    URL,
    create_sheet,
    fresh,
    granted,
    headers,
    rpc_list,
)

CREATE = rpc("feishu_create_sheet", {"title": "填写表"})


async def _refused(client, sent: dict[str, str], status: int) -> None:
    """这次调用被拒，而且没有去动飞书。"""
    with respx.mock(assert_all_called=False) as mock:
        created = create_sheet(mock)
        response = await client.post(URL, headers=sent, json=CREATE)
        assert response.status_code == status, response.text
        assert created.call_count == 0


# ---- 凭证 ----------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["finished", "cancelled", "being stopped"])
async def test_a_credential_ends_with_the_turn_it_was_issued_for(
    client, app, db_session, db_engine, how: str
):
    """节点上没退干净的进程还拿着凭证：那一轮结束了、有人叫停了，就不能再以他的身份写。"""
    _, _, _, turn, grant_row = await granted(db_session, app, db_engine)
    sent = await headers(app, turn, grant_row)
    assert (await client.post(URL, headers=sent, json=rpc_list())).status_code == 200
    turn = await fresh(db_session, Task, turn.id)
    if how == "being stopped":
        turn.cancel_requested_at = utcnow()
    else:
        turn.status = {"finished": "succeeded", "cancelled": "cancelled"}[how]
    await db_session.commit()
    await _refused(client, sent, 403)


@pytest.mark.parametrize("how", ["cleared", "started over"])
async def test_a_credential_ends_when_the_conversation_is_reset(
    client, app, db_session, db_engine, how: str
):
    _, _, _, turn, grant_row = await granted(db_session, app, db_engine)
    sent = await headers(app, turn, grant_row)
    assert (await client.post(URL, headers=sent, json=rpc_list())).status_code == 200
    assert await sessions.clear(db_session, turn.bot_id, turn.session_key)
    await db_session.commit()
    if how == "started over":
        # 同一轮在新会话里重新拿到的凭证照样能用：拒的只是旧的那张。
        again = await headers(app, turn, grant_row)
        assert (await client.post(URL, headers=again, json=rpc_list())).status_code == 200
    await _refused(client, sent, 403)


@pytest.mark.parametrize(
    "how", ["missing", "other scheme", "forged", "other purpose", "incomplete", "expired"]
)
async def test_unusable_credentials_are_refused(client, app, db_session, db_engine, how: str):
    _, _, _, turn, grant_row = await granted(db_session, app, db_engine)
    good = await headers(app, turn, grant_row)
    token = good["Authorization"].removeprefix("Bearer ")
    cipher, plain = app.state.cipher, app.state.cipher.decrypt(token, fa.AAD)
    auth = {
        "missing": "",
        "other scheme": f"Digest {token}",
        "forged": "Bearer not-a-credential",
        # 平台签给别处用的令牌，内容一样也不认。
        "other purpose": "Bearer " + cipher.encrypt(plain, "other.purpose"),
        "incomplete": "Bearer " + cipher.encrypt(f'{{"exp": {time.time() + 600}}}', fa.AAD),
        "expired": "Bearer "
        + fa.issue_capability(
            cipher,
            task_id=turn.id,
            grant_id=grant_row.id,
            session_id=fa.read_capability(cipher, token).session_id,
            ttl_seconds=-1,
        ),
    }[how]
    await _refused(client, {"Authorization": auth} if auth else {}, 401)


async def test_calls_from_a_web_page_are_refused(client, app, db_session, db_engine):
    _, _, _, turn, grant_row = await granted(db_session, app, db_engine)
    sent = await headers(app, turn, grant_row)
    await _refused(client, {**sent, "Origin": "https://example.com"}, 403)
    assert (await client.post(URL, headers=sent, json=rpc_list())).status_code == 200


@pytest.mark.parametrize("why", ["employee disabled", "handed to another", "taken back"])
async def test_a_running_turn_loses_access_when_the_work_changes(
    client, app, db_session, db_engine, why: str
):
    """那一轮还在跑，但员工停用了、事情换人做了、他的同意不算数了：马上就不能用。"""
    bot, _, row, turn, grant_row = await granted(db_session, app, db_engine)
    sent = await headers(app, turn, grant_row)
    assert (await client.post(URL, headers=sent, json=rpc_list())).status_code == 200
    if why == "employee disabled":
        bot.enabled = False
    elif why == "handed to another":
        other = Bot(
            bot_key="other_bot",
            name="另一位员工",
            platform="feishu",
            relay_server_id=bot.relay_server_id,
            created_by=bot.created_by,
            model=bot.model,
            working_dir="/data/skills/other_bot",
            system_prompt="你是员工",
            merged_system_prompt="你是员工",
            credentials_enc=bot.credentials_enc,
        )
        db_session.add(other)
        await db_session.flush()
        row.assignee_bot_id = other.id
    else:
        grant_row.status = "expired"
    await db_session.commit()
    await _refused(client, sent, 403)


@pytest.mark.parametrize("closed", ["this part", "the whole job"])
async def test_a_credential_ends_when_the_part_or_the_whole_job_is_closed(
    client, app, db_session, db_engine, closed: str
):
    """员工做的是一件大事里的一部分：这部分做完了，或者整件事收掉了，剩下的那个还开着也不能用。"""
    bot, user, row, turn, grant_row = await granted(db_session, app, db_engine)
    whole = WorkTask(
        title="整理归属",
        status="in_progress",
        source="chat",
        requester_user_id=user.id,
        principal_user_id=user.id,
        assignee_bot_id=bot.id,
    )
    db_session.add(whole)
    await db_session.flush()
    whole.root_id = row.root_id = row.parent_id = grant_row.root_id = whole.id
    await db_session.commit()
    sent = await headers(app, turn, grant_row)
    assert (await client.post(URL, headers=sent, json=rpc_list())).status_code == 200
    (row if closed == "this part" else whole).status = "done"
    await db_session.commit()
    await _refused(client, sent, 403)


async def test_agreeing_again_does_not_revive_an_earlier_credential(
    client, app, db_session, db_engine
):
    """上次的同意作废、他又同意了一次：凭证跟着那一次同意走，旧的不会跟着恢复。"""
    _, _, _, turn, before = await granted(db_session, app, db_engine)
    sent = await headers(app, turn, before)
    assert (await client.post(URL, headers=sent, json=rpc_list())).status_code == 200
    before.status = "failed"
    kept = ("root_id", "work_task_id", "bot_id", "user_id", "chat_id", "open_id")
    kept += ("platform_user_id", "tenant_key")
    again = WorkTaskFeishuGrant(
        **{name: getattr(before, name) for name in kept},
        status="active",
        expires_at=before.expires_at,
    )
    db_session.add(again)
    await db_session.commit()
    fresh_one = await headers(app, turn, again)
    assert (await client.post(URL, headers=fresh_one, json=rpc_list())).status_code == 200
    await _refused(client, sent, 403)


# ---- 写错了、出错了 --------------------------------------------------------------------------


async def test_wrong_arguments_name_the_fields_without_repeating_what_was_sent(
    client, app, db_session, db_engine
):
    _, _, _, turn, grant_row = await granted(db_session, app, db_engine)
    arguments = {"spreadsheet_token": SHEET, "range": 7, "sheet_name": "工资表"}
    # 没有注册任何飞书接口：真去调就会报错。
    with respx.mock:
        response = await client.post(
            URL,
            headers=await headers(app, turn, grant_row),
            json=rpc("feishu_sheet_write", arguments),
        )
    out = value(response)
    assert response.json()["result"]["isError"] is True
    assert out["error"] == "invalid_tool_or_arguments"
    assert {line.split(":")[0] for line in out["invalid"]} == {"range", "values", "sheet_name"}
    assert "工资表" not in response.text


async def test_an_internal_failure_does_not_show_what_went_wrong_inside(
    client, app, db_session, db_engine, caplog, capsys
):
    """出错的原文里可能有令牌、文档内容：接口只说用不了，日志里也没有。"""
    _, _, _, turn, grant_row = await granted(db_session, app, db_engine)
    sent = await headers(app, turn, grant_row)
    with respx.mock as mock:
        mock.post(f"{OPEN}/sheets/v3/spreadsheets").mock(
            side_effect=RuntimeError("Bearer user-secret 薪资明细")
        )
        response = await client.post(URL, headers=sent, json=CREATE)
    assert response.status_code == 502
    printed = capsys.readouterr()
    for text in (response.text, caplog.text, printed.out, printed.err):
        assert "user-secret" not in text and "薪资明细" not in text
    # 只是这一次没成：接着还能用。
    with respx.mock as mock:
        create_sheet(mock)
        assert "error" not in value(await client.post(URL, headers=sent, json=CREATE))


def _call(method: str, params: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (_call("ping", {"x": 1}), -32602),
        (_call("tools/list", {"cursor": "2"}), -32602),
        (_call("tools/call", {"name": "feishu_create_sheet", "arguments": {}, "as": "x"}), -32602),
        (_call("tools/call", {"name": 7, "arguments": {}}), -32602),
        (_call("tools/call", {"name": "feishu_create_sheet", "arguments": ["x"]}), -32602),
        (_call("resources/list", {}), -32601),
        ({"id": 1, "method": "ping"}, -32600),
    ],
)
async def test_malformed_requests_get_a_protocol_error(
    client, app, db_session, db_engine, body: dict[str, Any], code: int
):
    _, _, _, turn, grant_row = await granted(db_session, app, db_engine)
    with respx.mock:
        response = await client.post(URL, headers=await headers(app, turn, grant_row), json=body)
    assert response.status_code == 200 and response.json()["error"]["code"] == code


async def test_the_node_can_connect_and_keep_the_connection(client, app, db_session, db_engine):
    _, _, _, turn, grant_row = await granted(db_session, app, db_engine)
    sent = await headers(app, turn, grant_row)
    started = await client.post(
        URL,
        headers=sent,
        json=_call(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": str(uuid.uuid4()), "version": "1"},
            },
        ),
    )
    result = started.json()["result"]
    assert result["protocolVersion"] == "2025-06-18" and "tools" in result["capabilities"]
    ping = await client.post(URL, headers=sent, json=_call("ping", {}))
    assert ping.json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    # 不提供服务端推送：旧客户端先发 GET 试探，要明确答 405，它才退回一问一答。
    stream = await client.get(URL, headers=sent)
    assert stream.status_code == 405 and stream.headers["allow"] == "POST"
