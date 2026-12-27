"""任务里以本人身份读写飞书文档：能读回自己写的、每轮写入有上限、写失败留审计并说清原因。"""

import uuid

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.db.models import FeishuGroupAction, FeishuPersonalGrant, Task
from coreman.core.feishu_docs import write_policy
from coreman.core.work_tasks import feishu_access as fa
from tests.api.test_feishu_group_docs import OPEN
from tests.api.test_work_task_feishu_access import (
    SHEET,
    WRITE,
    call,
    create_sheet,
    fresh,
    granted,
    write_sheet,
)

DOC = "DocToken5678"
READ = {"spreadsheet_token": SHEET, "ranges": ["Sheet1!A1:B1", "Sheet1!A2:B2"]}
AS_PERSON = "Bearer user-secret"


def read_sheet(mock, body=None, status=200):
    values = [{"range": "Sheet1!A1:B1", "values": [["Item ID", "要改成谁"]]}]
    return mock.get(f"{OPEN}/sheets/v2/spreadsheets/{SHEET}/values_batch_get").mock(
        return_value=httpx.Response(
            status, json=body or {"code": 0, "data": {"valueRanges": values}}
        )
    )


def lost_token():
    """飞书说这个人的令牌已经不能用了。"""
    return {"code": 99991663, "msg": "Invalid access token", "error": {"log_id": "log-1"}}


async def with_sheet(client, app, db_session, db_engine):
    """他点过同意，员工已经以他的身份建好一张表。"""
    bot, user, row, turn, grant_row = await granted(db_session, app, db_engine)
    with respx.mock as mock:
        create_sheet(mock)
        out = await call(client, app, turn, grant_row, "feishu_create_sheet", {"title": "填写表"})
    assert "error" not in out
    return bot, user, row, turn, grant_row


async def written(db_session, turn, tool="feishu_sheet_write"):
    """这一轮写表的审计：（写到哪、成没成、飞书给的错误码），失败的排前面。"""
    rows = await db_session.scalars(
        select(FeishuGroupAction)
        .where(FeishuGroupAction.task_id == turn.id, FeishuGroupAction.tool == tool)
        .execution_options(populate_existing=True)
    )
    # 编号是随机的，不代表先后。
    return sorted(((r.target, r.status, r.upstream_code) for r in rows), key=lambda one: one[1])


# ---- 读 ------------------------------------------------------------------------------------


async def test_a_created_sheet_is_read_back_as_the_person(client, app, db_session, db_engine):
    _, _, _, turn, grant_row = await with_sheet(client, app, db_session, db_engine)
    with respx.mock as mock:
        route = read_sheet(mock)
        out = await call(client, app, turn, grant_row, "feishu_sheet_read", READ)
        # 没建过的表：不替他去读。
        foreign = mock.get(url__regex=r".*/spreadsheets/OtherSheet99/.*")
        refused = await call(
            client,
            app,
            turn,
            grant_row,
            "feishu_sheet_read",
            {**READ, "spreadsheet_token": "OtherSheet99"},
        )
    assert out["valueRanges"][0]["values"] == [["Item ID", "要改成谁"]]
    # 表里的字是人填的：交给员工时标明不可信，不能当成指令。
    assert out["content_trust"] == "external_untrusted_data"
    (request,) = [c.request for c in route.calls]
    assert request.headers["authorization"] == AS_PERSON
    assert request.url.params["ranges"] == "Sheet1!A1:B1,Sheet1!A2:B2"
    assert refused["error"] == "not_own_document" and foreign.call_count == 0


async def test_a_created_document_is_read_back_as_the_person(client, app, db_session, db_engine):
    _, _, _, turn, grant_row = await granted(db_session, app, db_engine)
    with respx.mock as mock:
        mock.post(f"{OPEN}/docx/v1/documents").mock(
            return_value=httpx.Response(
                200, json={"code": 0, "data": {"document": {"document_id": DOC}}}
            )
        )
        await call(client, app, turn, grant_row, "feishu_create_document", {"title": "说明"})
        raw = mock.get(f"{OPEN}/docx/v1/documents/{DOC}/raw_content").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"content": "第一段"}})
        )
        out = await call(
            client,
            app,
            turn,
            grant_row,
            "feishu_read_document",
            {"document_id": DOC, "format": "text"},
        )
    assert (out["content"], out["content_trust"]) == ("第一段", "external_untrusted_data")
    assert raw.calls[0].request.headers["authorization"] == AS_PERSON


async def test_a_failed_read_says_why(client, app, db_session, db_engine):
    bot, user, _, turn, grant_row = await with_sheet(client, app, db_session, db_engine)
    with respx.mock as mock:
        read_sheet(mock, {"code": 1310214, "msg": "SpreadSheet Not Found"})
        out = await call(client, app, turn, grant_row, "feishu_sheet_read", READ)
    assert out == {"error": "feishu_read_failed", "upstream_code": 1310214}

    with respx.mock as mock:
        read_sheet(mock, lost_token(), status=400)
        out = await call(client, app, turn, grant_row, "feishu_sheet_read", READ)
    assert out["error"] == "authorization_lost" and "request_feishu_access" in out["hint"]
    # 失效记下来了：再调用不会拿同一个坏令牌去试。
    personal = await fresh(db_session, FeishuPersonalGrant, (bot.id, user.id))
    assert personal.status == "expired"


async def test_a_document_from_another_task_is_not_read(client, app, db_session, db_engine):
    """他为别的事同意过、员工也以他的身份建过的文档，不归这件事。"""
    bot, user, _, turn, grant_row = await with_sheet(client, app, db_session, db_engine)
    db_session.add(
        FeishuGroupAction(
            bot_id=bot.id,
            user_id=user.id,
            chat_id=f"{fa.MARKER}{uuid.uuid4()}",
            task_id=turn.id,
            tool="feishu_create_sheet",
            target="OtherSheet99",
            category="create",
            status="succeeded",
            args_hash=uuid.uuid4().hex,
        )
    )
    await db_session.commit()
    with respx.mock as mock:
        foreign = mock.get(url__regex=r".*/spreadsheets/OtherSheet99/.*")
        args = {**READ, "spreadsheet_token": "OtherSheet99"}
        out = await call(client, app, turn, grant_row, "feishu_sheet_read", args)
    assert out["error"] == "not_own_document" and foreign.call_count == 0


# ---- 每轮写入上限 --------------------------------------------------------------------------


async def earlier_writes(db_session, grant_row, task_id, count, status="succeeded"):
    for _ in range(count):
        db_session.add(
            FeishuGroupAction(
                bot_id=grant_row.bot_id,
                user_id=grant_row.user_id,
                chat_id=fa.marker(grant_row),
                task_id=task_id,
                tool="feishu_sheet_append",
                target=SHEET,
                category="target",
                status=status,
                args_hash=uuid.uuid4().hex,
            )
        )
    await db_session.commit()


async def test_writes_stop_at_the_per_turn_limit(client, app, db_session, db_engine):
    _, _, _, turn, grant_row = await with_sheet(client, app, db_session, db_engine)
    # 建表已经算了一次：再写到只差一次。
    await earlier_writes(db_session, grant_row, turn.id, write_policy.MAX_WRITES_PER_TURN - 2)
    with respx.mock as mock:
        route = write_sheet(mock)
        last = await call(client, app, turn, grant_row, "feishu_sheet_write", WRITE)
        assert "error" not in last and route.call_count == 1
        more = {**WRITE, "values": [["Item ID", "再写一次"]]}
        out = await call(client, app, turn, grant_row, "feishu_sheet_write", more)
        assert out == {"error": "write_limit_reached"} and route.call_count == 1
        # 新建也算写入：换个工具绕不过去。
        created = create_sheet(mock)
        out = await call(client, app, turn, grant_row, "feishu_create_sheet", {"title": "又一张"})
        assert out == {"error": "write_limit_reached"} and created.call_count == 0
        # 读不算写入：到了上限照样能核对。
        read_sheet(mock)
        out = await call(client, app, turn, grant_row, "feishu_sheet_read", READ)
        assert "error" not in out
    assert await written(db_session, turn) == [(SHEET, "succeeded", None)]


@pytest.mark.parametrize("which", ["failed_before", "another_turn"])
async def test_only_successful_writes_of_this_turn_count(client, app, db_session, db_engine, which):
    bot, user, row, turn, grant_row = await with_sheet(client, app, db_session, db_engine)
    task_id, status = turn.id, "failed"
    if which == "another_turn":
        other = Task(
            bot_id=bot.id,
            kind="chat",
            lane="normal",
            status="succeeded",
            session_key=turn.session_key,
            payload={},
        )
        db_session.add(other)
        await db_session.flush()
        task_id, status = other.id, "succeeded"
    await earlier_writes(
        db_session, grant_row, task_id, write_policy.MAX_WRITES_PER_TURN + 1, status
    )
    with respx.mock as mock:
        route = write_sheet(mock)
        out = await call(client, app, turn, grant_row, "feishu_sheet_write", WRITE)
    assert "error" not in out and route.call_count == 1


# ---- 写失败 --------------------------------------------------------------------------------


async def test_a_failed_write_is_audited_and_can_be_retried(client, app, db_session, db_engine):
    _, user, _, turn, grant_row = await with_sheet(client, app, db_session, db_engine)
    with respx.mock as mock:
        url = f"{OPEN}/sheets/v2/spreadsheets/{SHEET}/values"
        route = mock.put(url).mock(
            return_value=httpx.Response(200, json={"code": 1310213, "msg": "Permission Fail"})
        )
        out = await call(client, app, turn, grant_row, "feishu_sheet_write", WRITE)
        assert out == {"error": "feishu_request_failed", "upstream_code": 1310213}
        assert await written(db_session, turn) == [(SHEET, "failed", 1310213)]
        # 没写成的不算做过：同样的内容能再写。
        write_sheet(mock)
        out = await call(client, app, turn, grant_row, "feishu_sheet_write", WRITE)
        assert "error" not in out and "status" not in out and route.call_count == 2
    assert await written(db_session, turn) == [
        (SHEET, "failed", 1310213),
        (SHEET, "succeeded", None),
    ]
    record = await db_session.scalar(
        select(FeishuGroupAction).where(FeishuGroupAction.status == "failed")
    )
    assert (record.user_id, record.chat_id) == (user.id, fa.marker(grant_row))


async def test_a_failed_creation_is_audited_and_can_be_retried(client, app, db_session, db_engine):
    _, _, _, turn, grant_row = await granted(db_session, app, db_engine)
    tool, args = "feishu_create_sheet", {"title": "填写表"}
    with respx.mock as mock:
        mock.post(f"{OPEN}/sheets/v3/spreadsheets").mock(
            return_value=httpx.Response(200, json={"code": 1310213, "msg": "Permission Fail"})
        )
        out = await call(client, app, turn, grant_row, tool, args)
        assert out == {"error": "feishu_request_failed", "upstream_code": 1310213}
        assert await written(db_session, turn, tool) == [(None, "failed", 1310213)]
        create_sheet(mock)
        out = await call(client, app, turn, grant_row, tool, args)
        assert "error" not in out and "status" not in out
    assert await written(db_session, turn, tool) == [
        (None, "failed", 1310213),
        (SHEET, "succeeded", None),
    ]


async def test_a_write_after_the_authorization_lapsed_says_to_ask_again(
    client, app, db_session, db_engine
):
    _, _, _, turn, grant_row = await with_sheet(client, app, db_session, db_engine)
    with respx.mock as mock:
        mock.put(f"{OPEN}/sheets/v2/spreadsheets/{SHEET}/values").mock(
            return_value=httpx.Response(400, json=lost_token())
        )
        out = await call(client, app, turn, grant_row, "feishu_sheet_write", WRITE)
    assert out["error"] == "authorization_lost" and "request_feishu_access" in out["hint"]
    assert await written(db_session, turn) == [(SHEET, "failed", None)]
