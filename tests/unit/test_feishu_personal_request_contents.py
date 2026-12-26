"""消息、群、审批、会议类个人工具发给飞书的请求：接口、参数与正文逐项核对。

写操作一旦发错对象或调错接口就对外生效，所以这里断言完整请求，而不只是「路径在登记表里」。
"""

import json

import pytest

from tests.unit import test_feishu_personal_toolsets as toolsets
from tests.unit.test_feishu_personal_toolsets import UPLOAD, calls, invoke

upstream = toolsets.upstream

RECEIVERS = [("open_id", "ou_1"), ("user_id", "u_1"), ("chat_id", "oc_1")]
START, END = "2026-09-14T00:00:00+08:00", "2026-09-19T00:00:00+08:00"


def requests(mock):
    return [(method, path, kw["params"], kw["json"]) for method, path, kw in calls(mock)]


@pytest.mark.parametrize("comment", [{}, {"comment": "金额已核对"}])
@pytest.mark.parametrize(
    "name,path",
    [
        ("feishu_approval_approve", "/approval/v4/tasks/pass"),
        ("feishu_approval_reject", "/approval/v4/tasks/refuse"),
    ],
)
async def test_approval_decision_reaches_the_matching_api(upstream, name, path, comment):
    decision = {"instance_code": "ins1", "task_id": "task1", **comment}
    await invoke(name, decision)
    # 审批结论对外生效、难以撤回：只能有一次请求，而且方向必须对。
    assert requests(upstream) == [("POST", path, None, decision)]


@pytest.mark.parametrize("kind,receiver", RECEIVERS)
async def test_messages_are_sent_to_the_kind_of_receiver_asked_for(upstream, kind, receiver):
    await invoke(
        "feishu_send_message",
        {"receive_id": receiver, "receive_id_type": kind, "text": "你好", "uuid": "s1"},
    )
    assert requests(upstream) == [
        (
            "POST",
            "/im/v1/messages",
            {"receive_id_type": kind},
            {
                "receive_id": receiver,
                "msg_type": "text",
                "content": '{"text": "你好"}',
                "uuid": "s1",
            },
        )
    ]


@pytest.mark.parametrize("kind,receiver", RECEIVERS)
async def test_files_are_sent_to_the_kind_of_receiver_asked_for(upstream, kind, receiver):
    await invoke(
        "feishu_send_file",
        {
            "receive_id": receiver,
            "receive_id_type": kind,
            "upload_id": UPLOAD,
            "uuid": "f1",
        },
    )
    upload, send = calls(upstream)
    assert upload[1] == "/im/v1/files"
    assert (send[0], send[1], send[2]["params"]) == (
        "POST",
        "/im/v1/messages",
        {"receive_id_type": kind},
    )
    assert send[2]["json"] == {
        "receive_id": receiver,
        "msg_type": "file",
        "content": '{"file_key": "file_1"}',
        "uuid": "f1",
    }


@pytest.mark.parametrize("kind,receiver", RECEIVERS)
async def test_forward_carries_receiver_and_dedup_key(upstream, kind, receiver):
    # 飞书按 uuid 去重：丢了它，超时重试就会以本人身份转发两遍。
    await invoke(
        "feishu_forward_message",
        {"message_id": "om_1", "receive_id": receiver, "receive_id_type": kind, "uuid": "fw1"},
    )
    assert requests(upstream) == [
        (
            "POST",
            "/im/v1/messages/om_1/forward",
            {"receive_id_type": kind, "uuid": "fw1"},
            {"receive_id": receiver},
        )
    ]


async def test_recall_withdraws_the_named_message(upstream):
    await invoke("feishu_recall_message", {"message_id": "om_9"})
    assert requests(upstream) == [("DELETE", "/im/v1/messages/om_9", None, None)]


@pytest.mark.parametrize(
    "extra,kind,content",
    [
        ({}, "text", {"text": "**更正**"}),
        ({"format": "text"}, "text", {"text": "**更正**"}),
        (
            {"format": "markdown"},
            "post",
            {"zh_cn": {"content": [[{"tag": "md", "text": "**更正**"}]]}},
        ),
    ],
)
async def test_edit_replaces_the_named_message_in_the_asked_format(upstream, extra, kind, content):
    await invoke("feishu_edit_message", {"message_id": "om_9", "text": "**更正**", **extra})
    [(method, path, params, body)] = requests(upstream)
    assert (method, path, params) == ("PUT", "/im/v1/messages/om_9", None)
    assert body.keys() == {"msg_type", "content"}
    assert body["msg_type"] == kind and json.loads(body["content"]) == content


async def test_reaction_and_pin_name_the_message(upstream):
    await invoke("feishu_add_reaction", {"message_id": "om_9", "emoji_type": "DONE"})
    await invoke("feishu_pin_message", {"message_id": "om_9"})
    assert requests(upstream) == [
        (
            "POST",
            "/im/v1/messages/om_9/reactions",
            None,
            {"reaction_type": {"emoji_type": "DONE"}},
        ),
        ("POST", "/im/v1/pins", None, {"message_id": "om_9"}),
    ]


async def test_new_chat_has_its_members_and_dedup_key(upstream):
    await invoke(
        "feishu_create_chat",
        {
            "name": "项目群",
            "description": "周会与进度",
            "member_open_ids": ["ou_1", "ou_2"],
            "uuid": "c1",
        },
    )
    # 只给群名也能建，未填的字段不发空值。
    await invoke("feishu_create_chat", {"name": "临时群", "uuid": "c2"})
    assert requests(upstream) == [
        (
            "POST",
            "/im/v1/chats",
            {"user_id_type": "open_id", "uuid": "c1"},
            {"name": "项目群", "description": "周会与进度", "user_id_list": ["ou_1", "ou_2"]},
        ),
        (
            "POST",
            "/im/v1/chats",
            {"user_id_type": "open_id", "uuid": "c2"},
            {"name": "临时群"},
        ),
    ]


async def test_people_are_added_to_the_chat_by_open_id(upstream):
    await invoke(
        "feishu_add_chat_members", {"chat_id": "oc_7", "member_open_ids": ["ou_1", "ou_2"]}
    )
    assert requests(upstream) == [
        (
            "POST",
            "/im/v1/chats/oc_7/members",
            {"member_id_type": "open_id"},
            {"id_list": ["ou_1", "ou_2"]},
        )
    ]


async def test_message_search_can_be_limited_to_one_chat(upstream):
    await invoke("feishu_search_messages", {"query": "报价", "chat_id": "oc_7"})
    await invoke("feishu_search_messages", {"query": "报价", "chat_type": "p2p"})
    await invoke("feishu_search_messages", {"query": "报价"})
    path, params = "/im/v1/messages/search", {"page_size": 20}
    assert requests(upstream) == [
        ("POST", path, params, {"query": "报价", "filter": {"chat_ids": ["oc_7"]}}),
        ("POST", path, params, {"query": "报价", "filter": {"chat_type": "p2p"}}),
        ("POST", path, params, {"query": "报价"}),
    ]


async def test_message_search_conditions_apply_together(upstream):
    times = {"start_time": START, "end_time": END}
    await invoke(
        "feishu_search_messages",
        {"query": "报价", "chat_id": "oc_7", "chat_type": "group", **times},
    )
    [(_, _, _, body)] = requests(upstream)
    assert body == {
        "query": "报价",
        "filter": {"time_range": times, "chat_type": "group", "chat_ids": ["oc_7"]},
    }


async def test_listing_chats_without_a_query_returns_the_owners_chats(upstream):
    async def respond(session, cipher, scope, method, path, **kwargs):
        found = {"/im/v1/chats": "oc_mine", "/im/v1/chats/search": "oc_found"}[path]
        return {"items": [{"chat_id": found}]}

    upstream.side_effect = respond
    mine = await invoke("feishu_list_chats", {"limit": 5, "page_token": "next"})
    found = await invoke("feishu_list_chats", {"query": "项目"})
    assert [out["items"] for out in (mine, found)] == [
        [{"chat_id": "oc_mine"}],
        [{"chat_id": "oc_found"}],
    ]
    # 搜索接口必须带关键词，列出全部只能走另一个接口。
    assert requests(upstream) == [
        ("GET", "/im/v1/chats", {"page_size": 5, "page_token": "next"}, None),
        ("GET", "/im/v1/chats/search", {"page_size": 20, "query": "项目"}, None),
    ]


@pytest.mark.parametrize(
    "asked",
    [
        {"start_time": START, "end_time": END},
        {"start_time": START},
        {"end_time": END},
    ],
)
async def test_meetings_and_minutes_are_filtered_by_time(upstream, asked):
    await invoke("feishu_search_meetings", {**asked, "query": "周会"})
    await invoke("feishu_search_minutes", asked)
    own = {"participant_ids": ["ou_self"]}
    # 两个接口的时间字段不同名：会议按开始时间，妙记按创建时间。
    assert requests(upstream) == [
        (
            "POST",
            "/vc/v1/meetings/search",
            {"page_size": 20},
            {"query": "周会", "meeting_filter": {**own, "start_time": asked}},
        ),
        (
            "POST",
            "/minutes/v1/minutes/search",
            {"page_size": 20},
            {"filter": {**own, "create_time": asked}, "sorter": "create_time_desc"},
        ),
    ]


async def test_owned_minutes_are_searched_by_keyword_and_time(upstream):
    times = {"start_time": START, "end_time": END}
    await invoke("feishu_search_minutes", {"relationship": "owner", "query": "周会", **times})
    [(_, _, _, body)] = requests(upstream)
    assert body == {
        "query": "周会",
        "filter": {"owner_ids": ["ou_self"], "create_time": times},
        "sorter": "create_time_desc",
    }
