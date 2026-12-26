"""日程与云文档工具真正发给飞书的请求：地址、参数、正文逐项核对，用户说的和发出去的必须一致。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from coreman.core.feishu_personal import service, tools

PREFIX = "/open-apis"
EVENT = {"calendar_id": "cal_work", "event_id": "ev_1"}
EVENT_PATH = "/calendar/v4/calendars/cal_work/events/ev_1"
TABLE = {"app_token": "app1", "table_id": "tbl1"}
TABLE_PATH = "/bitable/v1/apps/app1/tables/tbl1"


class Feishu:
    """假飞书：记下收到的每个请求；`answers` 按「方法 路径」给应答，没登记的回空数据。"""

    def __init__(self) -> None:
        self.answers: dict[str, Any] = {}
        self.sent: list[tuple[str, str, dict[str, str], Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(PREFIX)
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else None
        self.sent.append((request.method, path, params, body))
        answer = self.answers.get(f"{request.method} {path}", {})
        if callable(answer):
            answer = answer(params, body)
        # 整数代表飞书的错误码，其余是成功时的 data。
        data = {"code": answer} if isinstance(answer, int) else {"code": 0, "data": answer}
        return httpx.Response(200, json=data)


@pytest.fixture
def feishu(monkeypatch: pytest.MonkeyPatch) -> Iterator[Feishu]:
    """只把授权行换成现成的一份，参数校验、拼地址与发请求都走真实代码。"""

    async def tokens(*_: Any, **__: Any) -> tuple[Any, str, dict[str, Any]]:
        row = SimpleNamespace(app_id="cli_test", message_range="all")
        return row, "app-secret", {"access_token": "user-secret"}

    monkeypatch.setattr(service, "_tokens", tokens)
    server = Feishu()
    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="open.feishu.cn").mock(side_effect=server)
        yield server


async def invoke(name: str, args: dict[str, Any]) -> dict[str, Any]:
    scope: Any = SimpleNamespace(
        bot=SimpleNamespace(kind="standard"),
        open_id="ou_self",
        platform_user_id="u_self",
        scheduled=False,
        shared_run=False,
    )
    out = await tools.dispatch(None, None, scope, name, args)  # type: ignore[arg-type]
    assert "invalid" not in out, out
    return out


# 日程


@pytest.mark.parametrize("answer", ["accept", "decline", "tentative"])
async def test_an_invitation_gets_the_answer_the_user_chose(feishu: Feishu, answer: str) -> None:
    await invoke("feishu_calendar_reply", {**EVENT, "rsvp_status": answer})
    assert feishu.sent == [("POST", EVENT_PATH + "/reply", {}, {"rsvp_status": answer})]


@pytest.mark.parametrize(
    ("asked", "sent"),
    [({}, "true"), ({"need_notification": True}, "true"), ({"need_notification": False}, "false")],
)
async def test_deleting_an_event_notifies_people_unless_told_not_to(
    feishu: Feishu, asked: dict[str, bool], sent: str
) -> None:
    await invoke("feishu_calendar_delete_event", {**EVENT, **asked})
    assert feishu.sent == [("DELETE", EVENT_PATH, {"need_notification": sent}, None)]


async def test_updating_an_event_sends_only_what_changed(feishu: Feishu) -> None:
    await invoke("feishu_calendar_update_event", {**EVENT, "summary": "改名后的周会"})
    await invoke(
        "feishu_calendar_update_event",
        {
            **EVENT,
            "description": "新议程",
            "start_time": "2026-09-21T10:00:00+08:00",
            "end_time": "2026-09-21T11:00:00+08:00",
            "location": "三楼",
            "video_meeting": False,
            "recurrence": "FREQ=DAILY;COUNT=3",
            "reminder_minutes": [5, 30],
            "need_notification": False,
        },
    )
    params = {"user_id_type": "open_id"}
    assert feishu.sent == [
        ("PATCH", EVENT_PATH, params, {"summary": "改名后的周会", "need_notification": True}),
        (
            "PATCH",
            EVENT_PATH,
            params,
            {
                "description": "新议程",
                "start_time": {"timestamp": "1789956000"},
                "end_time": {"timestamp": "1789959600"},
                "location": {"name": "三楼"},
                "vchat": {"vc_type": "no_meeting"},
                "recurrence": "FREQ=DAILY;COUNT=3",
                "reminders": [{"minutes": 5}, {"minutes": 30}],
                "need_notification": False,
            },
        ),
    ]


async def test_people_and_rooms_are_added_to_an_existing_event(feishu: Feishu) -> None:
    await invoke(
        "feishu_calendar_add_attendees",
        {
            **EVENT,
            "attendee_open_ids": ["ou_1", "ou_2"],
            "room_ids": ["omm_1"],
            "need_notification": False,
        },
    )
    await invoke("feishu_calendar_add_attendees", {**EVENT, "attendee_open_ids": ["ou_3"]})
    path, params = EVENT_PATH + "/attendees", {"user_id_type": "open_id"}
    assert feishu.sent == [
        (
            "POST",
            path,
            params,
            {
                "attendees": [
                    {"type": "user", "user_id": "ou_1"},
                    {"type": "user", "user_id": "ou_2"},
                    {"type": "resource", "room_id": "omm_1"},
                ],
                "need_notification": False,
            },
        ),
        (
            "POST",
            path,
            params,
            {"attendees": [{"type": "user", "user_id": "ou_3"}], "need_notification": True},
        ),
    ]


@pytest.mark.parametrize(
    "times",
    [
        {"start_time": "2026-08-01T00:00:00+08:00", "end_time": "2026-09-01T00:00:00+08:00"},
        {"start_time": "2026-08-01T00:00:00+08:00"},
        {},
    ],
)
async def test_searching_events_keeps_the_time_range(feishu: Feishu, times: dict[str, str]) -> None:
    await invoke(
        "feishu_calendar_search",
        {"calendar_id": "cal_work", "query": "评审", "page_token": "p2", **times},
    )
    ((method, path, params, body),) = feishu.sent
    assert (method, path) == ("POST", "/calendar/v4/calendars/cal_work/events/search_event")
    assert params == {"page_size": "20", "page_token": "p2", "user_id_type": "open_id"}
    assert body == {"query": "评审", **({"filter": {"time_range": times}} if times else {})}


async def test_the_first_usable_primary_calendar_is_taken(feishu: Feishu) -> None:
    feishu.answers["POST /calendar/v4/calendars/primary"] = {
        "calendars": [{"calendar": {"calendar_id": ""}}, {"calendar": {"calendar_id": "cal_me"}}]
    }
    await invoke("feishu_calendar_event", {"event_id": "ev_1"})
    assert [path for _, path, _, _ in feishu.sent] == [
        "/calendar/v4/calendars/primary",
        "/calendar/v4/calendars/cal_me/events/ev_1",
    ]


@pytest.mark.parametrize("data", [{}, {"calendars": []}, {"calendars": [{"calendar": {}}]}])
async def test_a_missing_primary_calendar_is_named_as_such(
    feishu: Feishu, data: dict[str, Any]
) -> None:
    feishu.answers["POST /calendar/v4/calendars/primary"] = data
    with pytest.raises(service.PersonalError) as failed:
        await invoke("feishu_calendar_search", {"query": "评审"})
    assert failed.value.payload() == {"error": "primary_calendar_unavailable"}
    # 没有日历可查，后面的请求一个都不该发。
    assert len(feishu.sent) == 1


# 云空间文件与评论


async def test_moving_copying_and_renaming_a_file(feishu: Feishu) -> None:
    await invoke("feishu_move_file", {"token": "doc1", "type": "docx", "folder_token": "fld_to"})
    await invoke(
        "feishu_copy_file",
        {"token": "doc1", "type": "docx", "name": "副本", "folder_token": "fld_to"},
    )
    await invoke("feishu_rename_file", {"token": "sht1", "type": "sheet", "new_title": "新名字"})
    assert feishu.sent == [
        ("POST", "/drive/v1/files/doc1/move", {}, {"type": "docx", "folder_token": "fld_to"}),
        (
            "POST",
            "/drive/v1/files/doc1/copy",
            {"user_id_type": "open_id"},
            {"name": "副本", "type": "docx", "folder_token": "fld_to"},
        ),
        ("PATCH", "/drive/v1/files/sht1", {"type": "sheet"}, {"new_title": "新名字"}),
    ]


async def test_file_info_asks_for_every_named_file(feishu: Feishu) -> None:
    files = [{"token": "doc1", "type": "docx"}, {"token": "sht1", "type": "sheet"}]
    await invoke("feishu_file_info", {"files": files})
    assert feishu.sent == [
        (
            "POST",
            "/drive/v1/metas/batch_query",
            {"user_id_type": "open_id"},
            {
                "request_docs": [
                    {"doc_token": "doc1", "doc_type": "docx"},
                    {"doc_token": "sht1", "doc_type": "sheet"},
                ],
                "with_url": True,
            },
        )
    ]


async def test_comments_are_listed_by_page_and_added_with_their_text(feishu: Feishu) -> None:
    target = {"file_token": "sht1", "file_type": "sheet"}
    await invoke("feishu_document_comments", {**target, "limit": 5, "page_token": "p2"})
    await invoke("feishu_add_document_comment", {**target, "text": "这里的数对不上"})
    assert feishu.sent == [
        (
            "GET",
            "/drive/v1/files/sht1/comments",
            {
                "page_size": "5",
                "page_token": "p2",
                "file_type": "sheet",
                "user_id_type": "open_id",
            },
            None,
        ),
        (
            "POST",
            "/drive/v1/files/sht1/new_comments",
            {},
            {
                "file_type": "sheet",
                "reply_elements": [{"type": "text", "text": "这里的数对不上"}],
            },
        ),
    ]


# 搜索、列目录与新建放在哪


async def test_searching_docs_filters_drive_and_wiki_by_type(feishu: Feishu) -> None:
    feishu.answers["POST /search/v2/doc_wiki/search"] = {"res_units": [{"token": "doc1"}]}
    out = await invoke(
        "feishu_search_docs",
        {"query": "方案", "doc_types": ["docx", "sheet"], "limit": 7, "page_token": "p2"},
    )
    await invoke("feishu_search_docs", {"query": "方案"})
    assert out["items"] == [{"token": "doc1"}]
    kinds = {"doc_types": ["docx", "sheet"]}
    assert [body for _, _, _, body in feishu.sent] == [
        {
            "query": "方案",
            "page_size": 7,
            "doc_filter": kinds,
            "wiki_filter": kinds,
            "page_token": "p2",
        },
        {"query": "方案", "page_size": 20, "doc_filter": {}, "wiki_filter": {}},
    ]


async def test_a_folder_is_listed_by_last_edit(feishu: Feishu) -> None:
    feishu.answers["GET /drive/v1/files"] = {"files": [{"token": "doc1"}], "has_more": False}
    out = await invoke(
        "feishu_drive_files", {"folder_token": "fld1", "limit": 3, "page_token": "p2"}
    )
    await invoke("feishu_drive_files", {})
    assert out["items"] == [{"token": "doc1"}]
    order = {"order_by": "EditedTime", "direction": "DESC"}
    assert feishu.sent == [
        (
            "GET",
            "/drive/v1/files",
            {"page_size": "3", "page_token": "p2", "folder_token": "fld1", **order},
            None,
        ),
        ("GET", "/drive/v1/files", {"page_size": "20", **order}, None),
    ]


async def test_new_files_go_into_the_named_folder(feishu: Feishu) -> None:
    for name, title in (
        ("feishu_create_document", "title"),
        ("feishu_create_sheet", "title"),
        ("feishu_create_folder", "name"),
    ):
        await invoke(name, {title: "季度总结", "folder_token": "fld1"})
        await invoke(name, {title: "季度总结"})
    inside = {"title": "季度总结", "folder_token": "fld1"}
    assert [(path, body) for _, path, _, body in feishu.sent] == [
        ("/docx/v1/documents", inside),
        ("/docx/v1/documents", {"title": "季度总结"}),
        ("/sheets/v3/spreadsheets", inside),
        ("/sheets/v3/spreadsheets", {"title": "季度总结"}),
        ("/drive/v1/files/create_folder", {"name": "季度总结", "folder_token": "fld1"}),
        # 建文件夹时飞书要求带上父目录，空串代表「我的空间」根目录。
        ("/drive/v1/files/create_folder", {"name": "季度总结", "folder_token": ""}),
    ]


async def test_wiki_pages_are_listed_and_created_under_the_parent(feishu: Feishu) -> None:
    under = {"space_id": "sp1", "parent_node_token": "wik_parent"}
    await invoke("feishu_wiki_nodes", {**under, "page_token": "p2"})
    await invoke("feishu_wiki_create_node", {**under, "title": "会议纪要", "obj_type": "sheet"})
    await invoke("feishu_wiki_create_node", {"space_id": "sp1", "title": "首页"})
    path = "/wiki/v2/spaces/sp1/nodes"
    parent = {"parent_node_token": "wik_parent"}
    assert feishu.sent == [
        ("GET", path, {"page_size": "20", "page_token": "p2", **parent}, None),
        (
            "POST",
            path,
            {},
            {"obj_type": "sheet", "node_type": "origin", "title": "会议纪要", **parent},
        ),
        ("POST", path, {}, {"obj_type": "docx", "node_type": "origin", "title": "首页"}),
    ]


# 分享


def _refuse(*codes: int) -> Any:
    """依次给每位同事的结果：0 是成功，其余是飞书的错误码。"""
    left = list(codes)
    return lambda _params, _body: left.pop(0) or {}


@pytest.mark.parametrize(
    ("code", "error"),
    [
        (99991679, "user_permission_missing"),
        (99991672, "app_permission_missing"),
        (99991668, "authorization_required"),
    ],
)
async def test_a_missing_share_permission_is_reported_once(
    feishu: Feishu, code: int, error: str
) -> None:
    feishu.answers["POST /drive/v1/permissions/doc1/members"] = _refuse(code, code, code)
    with pytest.raises(service.PersonalError) as failed:
        await invoke(
            "feishu_share_document",
            {"token": "doc1", "doc_type": "docx", "member_open_ids": ["ou_1", "ou_2", "ou_3"]},
        )
    assert failed.value.payload() == {"error": error}
    assert len(feishu.sent) == 1


@pytest.mark.parametrize(
    ("first", "shared", "failed"),
    [
        (0, ["ou_1"], []),
        (
            1063001,
            [],
            [{"open_id": "ou_1", "error": "feishu_request_failed", "upstream_code": 1063001}],
        ),
    ],
)
async def test_a_later_permission_error_keeps_the_results_so_far(
    feishu: Feishu, first: int, shared: list[str], failed: list[dict[str, Any]]
) -> None:
    feishu.answers["POST /drive/v1/permissions/doc1/members"] = _refuse(first, 99991679)
    out = await invoke(
        "feishu_share_document",
        {"token": "doc1", "doc_type": "docx", "member_open_ids": ["ou_1", "ou_2"]},
    )
    assert out["shared"] == shared
    assert out["failed"] == [*failed, {"open_id": "ou_2", "error": "user_permission_missing"}]


# 电子表格


async def test_sheet_ranges_and_values_are_sent_as_given(feishu: Feishu) -> None:
    sheet = {"spreadsheet_token": "sht1"}
    await invoke("feishu_sheet_read", {**sheet, "ranges": ["s1!A1:B2", "s2"]})
    values = [["张三", 3, None], ["李四", 4.5, True]]
    await invoke("feishu_sheet_write", {**sheet, "range": "s1!A2:C3", "values": values})
    await invoke("feishu_sheet_append", {**sheet, "range": "s1!A1:C1", "values": values})
    base = "/sheets/v2/spreadsheets/sht1"
    assert feishu.sent == [
        (
            "GET",
            base + "/values_batch_get",
            {
                "ranges": "s1!A1:B2,s2",
                "valueRenderOption": "ToString",
                "dateTimeRenderOption": "FormattedString",
            },
            None,
        ),
        ("PUT", base + "/values", {}, {"valueRange": {"range": "s1!A2:C3", "values": values}}),
        # 追加必须插入新行，不能落在原有数据上。
        (
            "POST",
            base + "/values_append",
            {"insertDataOption": "INSERT_ROWS"},
            {"valueRange": {"range": "s1!A1:C1", "values": values}},
        ),
    ]


# 多维表格


async def test_records_are_queried_with_the_filter_and_sort(feishu: Feishu) -> None:
    await invoke(
        "feishu_base_search",
        {
            **TABLE,
            "view_id": "vew1",
            "field_names": ["状态", "金额"],
            "conjunction": "or",
            "conditions": [
                {"field_name": "状态", "operator": "isNot", "value": ["完成"]},
                {"field_name": "负责人", "operator": "isEmpty"},
            ],
            "sort": [{"field_name": "金额", "desc": True}, {"field_name": "状态"}],
            "limit": 10,
            "page_token": "p2",
        },
    )
    await invoke("feishu_base_search", TABLE)
    path = TABLE_PATH + "/records/search"
    assert feishu.sent == [
        (
            "POST",
            path,
            {"page_size": "10", "page_token": "p2", "user_id_type": "open_id"},
            {
                "view_id": "vew1",
                "field_names": ["状态", "金额"],
                "filter": {
                    "conjunction": "or",
                    "conditions": [
                        {"field_name": "状态", "operator": "isNot", "value": ["完成"]},
                        {"field_name": "负责人", "operator": "isEmpty", "value": []},
                    ],
                },
                "sort": [
                    {"field_name": "金额", "desc": True},
                    {"field_name": "状态", "desc": False},
                ],
            },
        ),
        ("POST", path, {"page_size": "20", "user_id_type": "open_id"}, {}),
    ]


async def test_record_changes_name_the_record_and_its_fields(feishu: Feishu) -> None:
    fields = {"状态": "完成", "金额": 12.5, "标签": ["急"]}
    records = [
        {"record_id": "rec1", "fields": {"状态": "完成"}},
        {"record_id": "rec2", "fields": {"金额": None}},
    ]
    await invoke("feishu_base_create_record", {**TABLE, "fields": fields})
    await invoke("feishu_base_update_record", {**TABLE, "record_id": "rec1", "fields": fields})
    await invoke("feishu_base_batch_update_records", {**TABLE, "records": records})
    await invoke("feishu_base_delete_record", {**TABLE, "record_id": "rec2"})
    path, params = TABLE_PATH + "/records", {"user_id_type": "open_id"}
    assert feishu.sent == [
        ("POST", path, params, {"fields": fields}),
        ("PUT", path + "/rec1", params, {"fields": fields}),
        ("POST", path + "/batch_update", params, {"records": records}),
        ("DELETE", path + "/rec2", {}, None),
    ]


async def test_a_new_field_carries_its_type_and_choices(feishu: Feishu) -> None:
    await invoke(
        "feishu_base_create_field",
        {**TABLE, "name": "阶段", "type": "single_select", "options": ["新建", "成交"]},
    )
    await invoke("feishu_base_create_field", {**TABLE, "name": "截止", "type": "date"})
    path = TABLE_PATH + "/fields"
    choices = {"options": [{"name": "新建"}, {"name": "成交"}]}
    assert feishu.sent == [
        ("POST", path, {}, {"field_name": "阶段", "type": 3, "property": choices}),
        ("POST", path, {}, {"field_name": "截止", "type": 5}),
    ]


# 仪表盘

BOARD = "/base/v3/bases/app1/dashboards/blkD/blocks"
DASHBOARD = {"app_token": "app1", "dashboard_id": "blkD"}


def _texts(feishu: Feishu, *names: str) -> list[dict[str, Any]]:
    """从上到下排好的几个文本块；每块的文字就是自己的编号。"""
    for name in names:
        feishu.answers[f"GET {BOARD}/{name}"] = {"data_config": {"text": name}}
    return [
        {"block_id": name, "name": name, "type": "text", "position": {"x": 0, "y": y}}
        for y, name in enumerate(names)
    ]


async def test_a_large_dashboard_is_listed_to_the_last_page(feishu: Feishu) -> None:
    first, second, third = _texts(feishu, "txt1", "txt2", "txt3")
    pages = {
        None: {"items": [first, second], "has_more": True, "page_token": "p2"},
        "p2": {"items": [third], "has_more": False, "page_token": "p3"},
    }
    feishu.answers[f"GET {BOARD}"] = lambda params, _body: pages[params.get("page_token")]
    out = await invoke("feishu_base_dashboard", {**DASHBOARD, "limit": 2})
    listed = [params for _, path, params, _ in feishu.sent if path == BOARD]
    assert listed == [{"page_size": "100"}, {"page_size": "100", "page_token": "p2"}]
    assert out["total_blocks"] == 3
    assert [item["block_id"] for item in out["outline"]] == ["txt1", "txt2", "txt3"]
    # 这次只读前两块，要说清后面还有。
    assert [item["text"] for item in out["blocks"]] == ["txt1", "txt2"]
    assert out["next_offset"] == 2
    rest = await invoke("feishu_base_dashboard", {**DASHBOARD, "limit": 2, "offset": 2})
    assert [item["text"] for item in rest["blocks"]] == ["txt3"] and "next_offset" not in rest


async def test_one_unreadable_block_does_not_hide_the_others(feishu: Feishu) -> None:
    feishu.answers[f"GET {BOARD}"] = {"items": _texts(feishu, "txt1", "txt2", "txt3")}
    feishu.answers[f"GET {BOARD}/txt2"] = 91403
    out = await invoke("feishu_base_dashboard", DASHBOARD)
    one, two, three = out["blocks"]
    assert (one["text"], three["text"]) == ("txt1", "txt3")
    assert two == {
        "block_id": "txt2",
        "name": "txt2",
        "type": "text",
        "error": {"error": "feishu_read_failed", "upstream_code": 91403},
    }


async def test_an_expired_authorization_stops_the_dashboard(feishu: Feishu) -> None:
    feishu.answers[f"GET {BOARD}"] = {"items": _texts(feishu, "txt1", "txt2")}
    feishu.answers[f"GET {BOARD}/txt1"] = 99991668
    with pytest.raises(service.PersonalError) as failed:
        await invoke("feishu_base_dashboard", DASHBOARD)
    assert failed.value.code == "authorization_required"
    assert not [path for _, path, _, _ in feishu.sent if path.endswith("/txt2")]


async def test_only_the_picked_blocks_are_read(feishu: Feishu) -> None:
    feishu.answers[f"GET {BOARD}"] = {"items": _texts(feishu, "txt1", "txt2", "txt3")}
    out = await invoke(
        "feishu_base_dashboard", {**DASHBOARD, "block_ids": ["txt3", "txt1"], "limit": 1}
    )
    # 点了名的块全部读，不受 limit 限制，也就没有「接着读」的提示。
    assert [item["text"] for item in out["blocks"]] == ["txt1", "txt3"]
    assert [path for _, path, _, _ in feishu.sent] == [BOARD, f"{BOARD}/txt1", f"{BOARD}/txt3"]
    assert out["total_blocks"] == 3 and "next_offset" not in out
