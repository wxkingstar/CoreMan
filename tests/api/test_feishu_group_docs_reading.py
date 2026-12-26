"""群里按链接读知识库、电子表格、多维表格和图片：读对东西、换对身份，用错了说清错在哪。"""

import json

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.db.models import FeishuAuthWait, OutboxItem
from coreman.core.feishu_docs import tools
from coreman.core.feishu_personal import service
from tests.api.test_feishu_group_docs import (
    DOC,
    OPEN,
    READ_SCOPES,
    URL,
    app_scopes,
    connected,
    connected_scopes,
    group,
    headers,
    tenant,
    user_fetch,
)
from tests.api.test_feishu_inflow import device
from tests.api.test_feishu_personal import rpc, value

WIKI = "https://example.feishu.cn/wiki/WikiNode1234"
SHEET = "https://example.feishu.cn/sheets/SheetToken12"
BASE = "https://example.feishu.cn/base/BaseToken123"
SCOPES = [*READ_SCOPES, "wiki:wiki:readonly", "bitable:app:readonly"]
UNTRUSTED = {"content_trust": "external_untrusted_data"}


def ok(data):
    return httpx.Response(200, json={"code": 0, "data": data})


def visibility(mock, token, *, shared):
    """这份文档的协作者名单：shared 时本群在里面，应用身份就能读。"""
    members = [{"member_type": "openchat", "member_id": "oc_group"}] if shared else []
    route = mock.get(f"{OPEN}/drive/v1/permissions/{token}/members")
    route.mock(return_value=ok({"items": members}))
    mock.get(f"{OPEN}/drive/v1/permissions/{token}/public").mock(
        return_value=ok({"permission_public": {"link_share_entity": "closed"}})
    )
    return route


async def ask(client, auth, name, arguments):
    return value(await client.post(URL, headers=auth, json=rpc(name, arguments)))


async def turn(db_session, app, link, reader):
    """本群有人发了 link 的一轮；reader 是 requester 时提问人已连接飞书。"""
    bot, user, task = await group(db_session, app, f"看看 {link}")
    if reader == "requester":
        await connected(db_session, app, bot, user)
        await connected_scopes(db_session, SCOPES)
    return await headers(app, task)


# 两种身份的令牌：断言请求真的是以谁的身份发出去的。
BEARER = {"app": "Bearer t-app", "requester": "Bearer user-secret"}


def sent_as(route, reader):
    assert route.call_count == 1
    assert route.calls[0].request.headers["authorization"] == BEARER[reader]
    return route.calls[0].request


@pytest.mark.parametrize("reader", ["app", "requester"])
@pytest.mark.parametrize("obj_type", ["docx", "sheet", "bitable", "slides", "nothing", "no_token"])
async def test_a_wiki_link_is_read_as_the_document_behind_it(
    client, app, db_session, reader, obj_type
):
    auth = await turn(db_session, app, WIKI, reader)
    found = {
        "nothing": {},
        "no_token": {"obj_type": "docx"},
    }.get(obj_type, {"obj_type": obj_type, "obj_token": "Behind12345"})
    with respx.mock as mock:
        tenant(mock)
        members = visibility(mock, "WikiNode1234", shared=reader == "app")
        node = mock.get(f"{OPEN}/wiki/v2/spaces/get_node").mock(return_value=ok({"node": found}))
        if reader == "app":
            text = mock.get(f"{OPEN}/docx/v1/documents/Behind12345/raw_content")
            text.mock(return_value=ok({"content": "知识库正文"}))
        else:
            text = mock.post(f"{OPEN}/docs_ai/v1/documents/Behind12345/fetch")
            text.mock(return_value=ok({"document": {"content": "知识库正文"}}))
        sheets = mock.get(f"{OPEN}/sheets/v3/spreadsheets/Behind12345/sheets/query")
        sheets.mock(return_value=ok({"sheets": [{"sheet_id": "sh1", "title": "库存"}]}))
        tables = mock.get(f"{OPEN}/bitable/v1/apps/Behind12345/tables")
        tables.mock(return_value=ok({"items": [{"table_id": "tblA", "name": "订单"}]}))
        out = await ask(client, auth, "feishu_doc_read", {"url": WIKI})

    # 本群看不看得到，查的是知识库节点本身。
    assert members.calls[0].request.url.params["type"] == "wiki"
    assert sent_as(node, reader).url.params["token"] == "WikiNode1234"
    if obj_type in ("slides", "nothing", "no_token"):
        # 读不了的类型要说清楚，不能说成「他本人也打不开」。
        assert out == {"error": "unsupported_type", **UNTRUSTED}
        assert not (text.called or sheets.called or tables.called)
        return
    assert out["read_as"] == reader and out["content_trust"] == "external_untrusted_data"
    if obj_type == "docx":
        assert out["content"] == "知识库正文"
        sent_as(text, reader)
    elif obj_type == "sheet":
        assert out["sheets"] == [{"sheet_id": "sh1", "title": "库存"}]
        assert "feishu_doc_sheet_read" in out["hint"]
        sent_as(sheets, reader)
    else:
        assert out["items"] == [{"table_id": "tblA", "name": "订单"}]
        assert "feishu_doc_base_records" in out["hint"]
        sent_as(tables, reader)


@pytest.mark.parametrize("reader", ["app", "requester"])
@pytest.mark.parametrize("link", [SHEET, WIKI])
async def test_a_spreadsheet_link_lists_sheets_and_reads_ranges(
    client, app, db_session, reader, link
):
    auth = await turn(db_session, app, link, reader)
    values = [{"range": "sh1!A1:B2", "values": [["品名", "数量"], ["包", "3"]]}]
    with respx.mock as mock:
        tenant(mock)
        visibility(mock, link.rsplit("/", 1)[1], shared=reader == "app")
        mock.get(f"{OPEN}/wiki/v2/spaces/get_node").mock(
            return_value=ok({"node": {"obj_type": "sheet", "obj_token": "SheetToken12"}})
        )
        listed = mock.get(f"{OPEN}/sheets/v3/spreadsheets/SheetToken12/sheets/query")
        listed.mock(return_value=ok({"sheets": [{"sheet_id": "sh1", "title": "库存"}]}))
        ranges = mock.get(f"{OPEN}/sheets/v2/spreadsheets/SheetToken12/values_batch_get")
        ranges.mock(return_value=ok({"valueRanges": values}))
        info = await ask(client, auth, "feishu_doc_read", {"url": link})
        cells = await ask(
            client, auth, "feishu_doc_sheet_read", {"url": link, "ranges": ["sh1!A1:B2", "sh2"]}
        )

    assert info["sheets"] == [{"sheet_id": "sh1", "title": "库存"}] and info["read_as"] == reader
    assert "feishu_doc_sheet_read" in info["hint"]
    sent_as(listed, reader)
    assert cells["valueRanges"] == values and cells["read_as"] == reader
    assert sent_as(ranges, reader).url.params["ranges"] == "sh1!A1:B2,sh2"


@pytest.mark.parametrize("reader", ["app", "requester"])
async def test_a_base_link_lists_tables_and_reads_records(client, app, db_session, reader):
    link = f"{BASE}?table=tblOrders&view=vewOpen"
    auth = await turn(db_session, app, link, reader)
    records = [{"record_id": f"rec{n}", "fields": {"编号": n}} for n in range(3)]
    with respx.mock as mock:
        tenant(mock)
        visibility(mock, "BaseToken123", shared=reader == "app")
        listed = mock.get(f"{OPEN}/bitable/v1/apps/BaseToken123/tables")
        listed.mock(return_value=ok({"items": [{"table_id": "tblOrders", "name": "订单"}]}))
        page = ok({"items": records, "has_more": True, "page_token": "next-page", "total": 9})
        linked = mock.post(f"{OPEN}/bitable/v1/apps/BaseToken123/tables/tblOrders/records/search")
        linked.mock(return_value=page)
        picked = mock.post(f"{OPEN}/bitable/v1/apps/BaseToken123/tables/tblOther/records/search")
        picked.mock(return_value=page)
        info = await ask(client, auth, "feishu_doc_read", {"url": link})
        # 只给链接：表和视图都取链接里的。
        first = await ask(client, auth, "feishu_doc_base_records", {"url": link})
        # 明确指定的表、视图优先；上游多给了也只留要的条数，翻页用上一次给的 page_token。
        rest = await ask(
            client,
            auth,
            "feishu_doc_base_records",
            {
                "url": link,
                "table_id": "tblOther",
                "view_id": "vewDone",
                "limit": 2,
                "page_token": "next-page",
            },
        )

    assert info["items"] == [{"table_id": "tblOrders", "name": "订单"}]
    assert info["read_as"] == reader and "feishu_doc_base_records" in info["hint"]
    sent_as(listed, reader)
    assert first["items"] == records and first["read_as"] == reader
    assert first["has_more"] is True and first["page_token"] == "next-page"
    asked = sent_as(linked, reader)
    assert json.loads(asked.content) == {"view_id": "vewOpen"}
    assert "page_token" not in asked.url.params
    assert rest["items"] == records[:2]
    asked = sent_as(picked, reader)
    assert json.loads(asked.content) == {"view_id": "vewDone"}
    assert (asked.url.params["page_size"], asked.url.params["page_token"]) == ("2", "next-page")


@pytest.mark.parametrize(
    ("link", "tool", "arguments", "error"),
    [
        (BASE, "feishu_doc_sheet_read", {"ranges": ["sh1"]}, "not_a_spreadsheet"),
        (SHEET, "feishu_doc_base_records", {}, "not_a_base"),
        (SHEET, "feishu_doc_base_dashboard", {}, "not_a_base"),
        (BASE, "feishu_doc_base_records", {}, "table_id_required"),
    ],
)
async def test_using_the_wrong_tool_says_so_without_bothering_the_asker(
    client, app, db_session, monkeypatch, link, tool, arguments, error
):
    auth = await turn(db_session, app, link, "app")
    monkeypatch.setattr(service.permissions, "app_user_scopes", app_scopes)
    with respx.mock as mock:
        tenant(mock)
        visibility(mock, link.rsplit("/", 1)[1], shared=True)
        card = device(mock)
        out = await ask(client, auth, tool, {"url": link, **arguments})
    assert out == {"error": error, **UNTRUSTED}
    # 换成提问人身份也一样错：不发授权卡。
    assert not card.called
    assert (await db_session.scalars(select(OutboxItem))).all() == []


@pytest.mark.parametrize("failure", ["denied", "wiki_node"])
async def test_when_the_app_cannot_read_the_asker_reads_instead(client, app, db_session, failure):
    link = DOC if failure == "denied" else WIKI
    auth = await turn(db_session, app, link, "requester")
    denied = httpx.Response(403, json={"code": 99991672, "msg": "access denied"})

    def node(request):
        # 应用没开知识库权限，提问人本人有。
        if request.headers["authorization"] == BEARER["app"]:
            return denied
        return ok({"node": {"obj_type": "docx", "obj_token": "DocToken1234"}})

    with respx.mock as mock:
        tenant(mock)
        # 本群是协作者，本来该用应用身份读。
        visibility(mock, link.rsplit("/", 1)[1], shared=True)
        mock.get(f"{OPEN}/wiki/v2/spaces/get_node").mock(side_effect=node)
        text = mock.get(f"{OPEN}/docx/v1/documents/DocToken1234/raw_content")
        text.mock(return_value=denied)
        fetched = user_fetch(mock)
        out = await ask(client, auth, "feishu_doc_read", {"url": link})
    assert text.called is (failure == "denied")
    assert out["read_as"] == "requester" and out["content"] == "# 方案" and "error" not in out
    sent_as(fetched, "requester")


def document_with(mock, tokens):
    content = "\n".join(f"![图](https://feishu.cn/file/{token})" for token in tokens)
    return mock.post(f"{OPEN}/docs_ai/v1/documents/DocToken1234/fetch").mock(
        return_value=ok({"document": {"content": content}})
    )


def image(mock, token, response=None):
    return mock.get(f"{OPEN}/drive/v1/medias/{token}/download").mock(
        return_value=response
        or httpx.Response(200, content=token.encode(), headers={"content-type": "image/png"})
    )


@pytest.mark.parametrize("link", [DOC, WIKI])
async def test_one_image_that_fails_does_not_lose_the_others(
    client, app, db_session, tmp_path, monkeypatch, link
):
    monkeypatch.setattr(app.state.settings, "object_storage_root", str(tmp_path))
    auth = await turn(db_session, app, link, "requester")
    with respx.mock as mock:
        mock.get(f"{OPEN}/wiki/v2/spaces/get_node").mock(
            return_value=ok({"node": {"obj_type": "docx", "obj_token": "DocToken1234"}})
        )
        document_with(mock, ["ImgLocked", "ImgOpen"])
        image(mock, "ImgLocked", httpx.Response(403, json={"code": 1061004, "msg": "forbidden"}))
        image(mock, "ImgOpen")
        out = await ask(client, auth, "feishu_doc_media", {"url": link})
    locked, opened = out["items"]
    assert locked == {"token": "ImgLocked", "error": "feishu_read_failed", "upstream_code": 1061004}
    assert opened["token"] == "ImgOpen" and "error" not in opened and "error" not in out
    served = await client.get(opened["download_url"].removeprefix("http://testserver"))
    assert served.status_code == 200 and served.content == b"ImgOpen"


async def test_images_are_only_taken_from_documents(client, app, db_session):
    auth = await turn(db_session, app, WIKI, "requester")
    with respx.mock as mock:
        mock.get(f"{OPEN}/wiki/v2/spaces/get_node").mock(
            return_value=ok({"node": {"obj_type": "sheet", "obj_token": "SheetToken12"}})
        )
        fetched = mock.post(f"{OPEN}/docs_ai/v1/documents/SheetToken12/fetch")
        fetched.mock(return_value=ok({"document": {"content": ""}}))
        out = await ask(client, auth, "feishu_doc_media", {"url": WIKI})
    # 知识库链接背后是表格：说清楚取不了，而不是「这篇里没有图」。
    assert out == {"error": "unsupported_type", **UNTRUSTED} and not fetched.called


async def test_an_authorization_that_lapses_midway_is_asked_for_again(
    client, app, db_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(app.state.settings, "object_storage_root", str(tmp_path))
    auth = await turn(db_session, app, DOC, "requester")

    async def scopes(*args, **kwargs):
        return [*SCOPES, "offline_access"]

    monkeypatch.setattr(service.permissions, "app_user_scopes", scopes)
    with respx.mock as mock:
        document_with(mock, ["ImgFirst", "ImgSecond"])
        image(mock, "ImgFirst", httpx.Response(401, json={"code": 99991677, "msg": "expired"}))
        later = image(mock, "ImgSecond")
        device(mock)
        out = await ask(client, auth, "feishu_doc_media", {"url": DOC})
    # 令牌失效不是「这张图取不到」：后面的也不用试了，私信提问人重新授权，授权完自动续接。
    assert out["status"] == "authorization_sent" and not later.called
    assert (await db_session.scalars(select(FeishuAuthWait))).one().status == "waiting"


async def test_images_beyond_one_batch_are_listed_to_fetch_next(
    client, app, db_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(app.state.settings, "object_storage_root", str(tmp_path))
    auth = await turn(db_session, app, DOC, "requester")
    tokens = [f"Img{n:02d}" for n in range(tools.MAX_MEDIA + 2)]
    with respx.mock as mock:
        document_with(mock, tokens)
        for token in tokens:
            image(mock, token)
        first = await ask(client, auth, "feishu_doc_media", {"url": DOC})
        rest = await ask(
            client,
            auth,
            "feishu_doc_media",
            # 名单里重复的只取一次。
            {"url": DOC, "tokens": [*first["more_tokens"], first["more_tokens"][0]]},
        )
    assert first["total"] == rest["total"] == len(tokens)
    assert [item["token"] for item in first["items"]] == tokens[: tools.MAX_MEDIA]
    assert first["more_tokens"] == tokens[tools.MAX_MEDIA :]
    # 按名单取的不再列剩下的，否则会来回取。
    assert [item["token"] for item in rest["items"]] == first["more_tokens"]
    assert "more_tokens" not in rest


@pytest.mark.parametrize(
    ("tool", "arguments", "fields"),
    [
        ("feishu_doc_read", {}, ["url"]),
        (
            "feishu_doc_sheet_read",
            {"url": SHEET, "ranges": ["sh1"], "sheet": "库存"},
            ["sheet"],
        ),
        ("feishu_doc_sheet_read", {"url": SHEET, "ranges": ["sh1", "库存"]}, ["ranges.1"]),
        (
            "feishu_doc_base_records",
            {"url": BASE, "limit": 21},
            ["limit"],
        ),
        # 写入类工具走另一条校验。
        (
            "feishu_append_document",
            {"document_id": "DocToken1234"},
            ["blocks"],
        ),
        (
            "feishu_append_document",
            {"document_id": "DocToken1234", "blocks": [{"type": "text"}], "note": "x"},
            ["blocks.0.text", "note"],
        ),
    ],
)
async def test_wrong_arguments_name_the_field(client, app, db_session, tool, arguments, fields):
    auth = await turn(db_session, app, DOC, "app")
    with respx.mock:  # 没登记任何路由：参数不对就不该去问飞书
        response = await client.post(URL, headers=auth, json=rpc(tool, arguments))
    out = value(response)
    assert out["error"] == "invalid_tool_or_arguments"
    problems = [item.split(": ", 1) for item in out["invalid"]]
    assert [name for name, _ in problems] == fields and all(why for _, why in problems)
    assert response.json()["result"]["isError"] is True


@pytest.mark.parametrize(
    ("tool", "arguments", "error"),
    [
        ("feishu_doc_read", {"url": "https://example.com/docx/DocToken1234"}, "invalid_link"),
        ("feishu_doc_media", {"url": "看这篇文档"}, "invalid_link"),
        ("feishu_doc_media", {"url": SHEET}, "unsupported_type"),
        (
            "feishu_doc_read",
            {"url": "https://example.feishu.cn/slides/SlideToken12"},
            "unsupported_type",
        ),
        (
            "feishu_doc_offer_share",
            {"urls": [DOC, "https://example.com/docx/DocToken1234"]},
            "invalid_link",
        ),
    ],
)
async def test_a_wrong_link_is_reported_not_treated_as_an_outage(
    client, app, db_session, tool, arguments, error
):
    auth = await turn(db_session, app, DOC, "requester")
    with respx.mock:
        response = await client.post(URL, headers=auth, json=rpc(tool, arguments))
    assert value(response) == {"error": error}
    assert (await db_session.scalars(select(OutboxItem))).all() == []


async def test_a_tool_name_outside_the_list_is_refused(client, app, db_session):
    auth = await turn(db_session, app, DOC, "requester")
    with respx.mock:
        out = await ask(client, auth, "feishu_doc_delete", {"url": DOC})
    assert out == {"error": "invalid_tool_or_arguments"}
