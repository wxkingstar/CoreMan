"""审批、通讯录、OKR、群与任务工具真正发给飞书的请求：地址、参数、正文逐项核对。"""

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
OPEN_ID = {"user_id_type": "open_id"}
# 北京时间 2026-10-02 18:00，以及全天日期 2026-10-02（飞书约定取 UTC 零点）。
FRIDAY_EVENING = {"timestamp": "1790935200000", "is_all_day": False}
FRIDAY = {"timestamp": "1790899200000", "is_all_day": True}


class Feishu:
    """假飞书：记下收到的每个请求；`answers` 按路径给应答的 data，没登记的回空数据。"""

    def __init__(self) -> None:
        self.answers: dict[str, dict[str, Any]] = {}
        self.sent: list[tuple[str, str, dict[str, str], Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(PREFIX)
        body = json.loads(request.content) if request.content else None
        self.sent.append((request.method, path, dict(request.url.params), body))
        return httpx.Response(200, json={"code": 0, "data": self.answers.get(path, {})})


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
    assert "error" not in out, out
    return out


# 审批：转交、提交、撤回、催办


@pytest.mark.parametrize("comment", ["出差了，请代看", None])
async def test_transferring_an_approval_names_the_colleague(
    feishu: Feishu, comment: str | None
) -> None:
    args = {"instance_code": "ins1", "task_id": "task1", "transfer_open_id": "ou_2"}
    note = {"comment": comment} if comment else {}
    await invoke("feishu_approval_transfer", {**args, **note})
    body = {"instance_code": "ins1", "task_id": "task1", "transfer_user_id": "ou_2", **note}
    assert feishu.sent == [("POST", "/approval/v4/tasks/forward", OPEN_ID, body)]


async def test_submitting_an_approval_sends_the_form_and_the_chosen_people(feishu: Feishu) -> None:
    await invoke(
        "feishu_approval_submit",
        {
            "approval_code": "LEAVE-1",
            "form": [{"id": "widget1", "type": "input", "value": "年假"}],
            "approvers": [{"key": "manager", "open_ids": ["ou_3"]}],
            "cc": [{"key": "hr", "open_ids": ["ou_4", "ou_5"]}],
            "uuid": "submit-1",
        },
    )
    [(method, path, params, body)] = feishu.sent
    assert (method, path, params) == ("POST", "/approval/v4/instances/initiate", {})
    # 飞书要求表单是 JSON 字符串，不是嵌套对象。
    assert json.loads(body.pop("form")) == [{"id": "widget1", "type": "input", "value": "年假"}]
    assert body == {
        "approval_code": "LEAVE-1",
        "node_approver_list": [{"key": "manager", "value": ["ou_3"]}],
        "node_cc_list": [{"key": "hr", "value": ["ou_4", "ou_5"]}],
        "uuid": "submit-1",
    }


async def test_withdrawing_an_approval_recalls_it(feishu: Feishu) -> None:
    await invoke("feishu_approval_recall", {"instance_code": "ins1"})
    assert feishu.sent == [("POST", "/approval/v4/instances/recall", {}, {"instance_code": "ins1"})]


@pytest.mark.parametrize("note", [{"comment": "今天要付款"}, {}])
async def test_reminding_approvers_names_the_pending_tasks(
    feishu: Feishu, note: dict[str, str]
) -> None:
    args = {"instance_code": "ins1", "task_ids": ["task1", "task2"], **note}
    await invoke("feishu_approval_remind", args)
    assert feishu.sent == [("POST", "/approval/v4/instances/remind", {}, args)]


# 审批：待办分类、找表单、看表单栏位


@pytest.mark.parametrize(
    ("args", "topic"),
    [
        ({}, "1"),
        ({"topic": "todo"}, "1"),
        ({"topic": "done"}, "2"),
        ({"topic": "cc_unread"}, "17"),
        ({"topic": "cc_read"}, "18"),
    ],
)
async def test_approval_lists_ask_for_the_kind_the_user_wants(
    feishu: Feishu, args: dict[str, Any], topic: str
) -> None:
    await invoke("feishu_approval_tasks", args)
    assert feishu.sent == [
        ("GET", "/approval/v4/tasks", {"page_size": "20", "topic": topic, **OPEN_ID}, None)
    ]


async def test_approval_lists_are_narrowed_by_keyword_and_page(feishu: Feishu) -> None:
    await invoke("feishu_approval_tasks", {"keyword": " 采购 ", "limit": 5, "page_token": "next"})
    [(_, _, params, _)] = feishu.sent
    assert params == {
        "page_size": "5",
        "page_token": "next",
        "topic": "1",
        "keyword": "采购",
        **OPEN_ID,
    }


async def test_finding_an_approval_form_searches_by_keyword(feishu: Feishu) -> None:
    await invoke("feishu_approval_templates", {"keyword": "请假", "limit": 5, "page_token": "next"})
    await invoke("feishu_approval_templates", {})
    path = "/approval/v4/approvals/search_launchable"
    named = {"keyword": "请假", "locale": "zh-CN", "page_size": 5, "page_token": "next"}
    assert feishu.sent == [
        ("POST", path, {}, named),
        ("POST", path, {}, {"locale": "zh-CN", "page_size": 20}),
    ]


FORM_PATH = "/approval/v4/approvals/LEAVE-1/detail"
WIDGETS = [{"id": "widget1", "type": "input", "name": "事由", "required": True}]


@pytest.mark.parametrize(
    ("form", "shown"),
    [
        (json.dumps(WIDGETS, ensure_ascii=False), WIDGETS),
        (WIDGETS, WIDGETS),
        # 解不开的字符串原样交回去，不能把栏位整个丢掉。
        ("[{坏的", "[{坏的"),
    ],
)
async def test_an_approval_form_is_returned_as_widgets(
    feishu: Feishu, form: Any, shown: Any
) -> None:
    feishu.answers[FORM_PATH] = {"form": form, "approval_name": "请假"}
    out = await invoke("feishu_approval_template", {"approval_code": "LEAVE-1"})
    assert feishu.sent == [("GET", FORM_PATH, {"locale": "zh-CN"}, None)]
    assert out["form"] == shown and out["approval_name"] == "请假"


# 通讯录、审批单、OKR、群：只读查询

PAGED = {"limit": 5, "page_token": "next"}
PAGE = {"page_size": "5", "page_token": "next"}
DEPARTMENT = {"department_id_type": "open_department_id", **OPEN_ID}


@pytest.mark.parametrize(
    ("name", "args", "request_"),
    [
        (
            "feishu_search_users",
            {"query": " Alex ", **PAGED},
            ("POST", "/contact/v3/users/search", PAGE, {"query": "Alex"}),
        ),
        (
            "feishu_get_user",
            {"open_id": "ou_1"},
            ("GET", "/contact/v3/users/ou_1", OPEN_ID, None),
        ),
        (
            "feishu_search_departments",
            {"query": "市场", **PAGED},
            (
                "POST",
                "/contact/v3/departments/search",
                {**PAGE, **DEPARTMENT},
                {"query": "市场"},
            ),
        ),
        (
            "feishu_get_department",
            {"department_id": "od-1"},
            ("GET", "/contact/v3/departments/od-1", DEPARTMENT, None),
        ),
        (
            "feishu_department_members",
            {"department_id": "od-1", **PAGED},
            (
                "GET",
                "/contact/v3/users/find_by_department",
                {**PAGE, "department_id": "od-1", **DEPARTMENT},
                None,
            ),
        ),
        (
            "feishu_approval_initiated",
            {"keyword": "报销", **PAGED},
            (
                "GET",
                "/approval/v4/instances/initiated",
                {**PAGE, "keyword": "报销", **OPEN_ID},
                None,
            ),
        ),
        (
            "feishu_approval_instance",
            {"instance_code": "ins1"},
            (
                "GET",
                "/approval/v4/instances/detail",
                {"instance_code": "ins1", **OPEN_ID},
                None,
            ),
        ),
        (
            "feishu_okr_cycles",
            PAGED,
            ("GET", "/okr/v2/cycles", {**PAGE, "user_id": "ou_self", **OPEN_ID}, None),
        ),
        (
            "feishu_okr_objectives",
            {"cycle_id": "c1", **PAGED},
            ("GET", "/okr/v2/cycles/c1/objectives", {**PAGE, **OPEN_ID}, None),
        ),
        (
            "feishu_okr_key_results",
            {"objective_id": "o1", **PAGED},
            ("GET", "/okr/v2/objectives/o1/key_results", {**PAGE, **OPEN_ID}, None),
        ),
        (
            "feishu_chat_members",
            {"chat_id": "oc_1", **PAGED},
            ("GET", "/im/v1/chats/oc_1/members", {**PAGE, "member_id_type": "open_id"}, None),
        ),
        (
            "feishu_message_read_users",
            {"message_id": "om_1", **PAGED},
            ("GET", "/im/v1/messages/om_1/read_users", {**PAGE, **OPEN_ID}, None),
        ),
        (
            "feishu_chat_announcement",
            {"chat_id": "oc_1"},
            ("GET", "/im/v1/chats/oc_1/announcement", OPEN_ID, None),
        ),
    ],
)
async def test_lookups_ask_for_exactly_what_was_named(
    feishu: Feishu, name: str, args: dict[str, Any], request_: tuple[Any, ...]
) -> None:
    await invoke(name, args)
    assert feishu.sent == [request_]


# 任务


@pytest.mark.parametrize(
    ("changes", "task"),
    [
        ({"summary": "新标题"}, {"summary": "新标题"}),
        ({"description": "补充说明"}, {"description": "补充说明"}),
        ({"due": "2026-10-02T18:00:00+08:00"}, {"due": FRIDAY_EVENING}),
        ({"due": "2026-10-02"}, {"due": FRIDAY}),
        ({"completed": False}, {"completed_at": "0"}),
        (
            {"summary": "新标题", "due": "2026-10-02"},
            {"summary": "新标题", "due": FRIDAY},
        ),
        # 清空描述
        ({"description": ""}, {"description": ""}),
        ({"description": None}, {"description": ""}),
    ],
)
async def test_editing_a_task_changes_only_what_was_asked(
    feishu: Feishu, changes: dict[str, Any], task: dict[str, Any]
) -> None:
    await invoke("feishu_task_update", {"task_guid": "t-1", **changes})
    # update_fields 漏了哪项，飞书会返回成功但不改它。
    body = {"task": task, "update_fields": sorted(task)}
    assert feishu.sent == [("PATCH", "/task/v2/tasks/t-1", OPEN_ID, body)]


async def test_clearing_a_due_date_names_the_field_without_a_value(feishu: Feishu) -> None:
    await invoke("feishu_task_update", {"task_guid": "t-1", "due": None})
    [(_, _, _, body)] = feishu.sent
    assert body == {"task": {}, "update_fields": ["due"]}


@pytest.mark.parametrize(
    ("where", "placed"),
    [({"tasklist_guid": "tl-1"}, {"tasklists": [{"tasklist_guid": "tl-1"}]}), ({}, {})],
)
async def test_a_task_is_created_in_the_chosen_list(
    feishu: Feishu, where: dict[str, Any], placed: dict[str, Any]
) -> None:
    args = {"summary": "写周报", "description": "含数据", "client_token": "create-1"}
    await invoke("feishu_task_create", {**args, **where})
    assert feishu.sent == [("POST", "/task/v2/tasks", OPEN_ID, {**args, **placed})]


@pytest.mark.parametrize(
    ("args", "filtered"),
    [
        ({"completed": True}, {"completed": "true"}),
        ({"completed": False}, {"completed": "false"}),
        ({}, {}),
    ],
)
async def test_a_task_list_is_read_by_completion(
    feishu: Feishu, args: dict[str, Any], filtered: dict[str, str]
) -> None:
    await invoke("feishu_tasklist_tasks", {"tasklist_guid": "tl-1", **args})
    params = {"page_size": "20", **OPEN_ID, **filtered}
    assert feishu.sent == [("GET", "/task/v2/tasklists/tl-1/tasks", params, None)]


async def test_reading_and_deleting_touch_the_named_task(feishu: Feishu) -> None:
    await invoke("feishu_task_get", {"task_guid": "t-1"})
    await invoke("feishu_task_delete", {"task_guid": "t-2"})
    assert feishu.sent == [
        ("GET", "/task/v2/tasks/t-1", OPEN_ID, None),
        ("DELETE", "/task/v2/tasks/t-2", {}, None),
    ]


async def test_a_comment_lands_on_the_named_task(feishu: Feishu) -> None:
    await invoke("feishu_task_comment", {"task_guid": "t-1", "content": "已完成初稿"})
    body = {"content": "已完成初稿", "resource_type": "task", "resource_id": "t-1"}
    assert feishu.sent == [("POST", "/task/v2/comments", OPEN_ID, body)]
