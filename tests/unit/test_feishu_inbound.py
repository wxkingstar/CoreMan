import copy
import json
import uuid
from datetime import UTC, datetime

from coreman.runtime.gateway_feishu.inbound import normalize_event

BOT = uuid.uuid4()
KW = dict(
    bot_id=BOT,
    app_id="cli_a",
    bot_open_id="ou_bot",
    gateway_instance="gateway",
    now=datetime.now(UTC),
)
RAW = {
    "header": {"app_id": "cli_a", "event_type": "im.message.receive_v1", "event_id": "ev1"},
    "event": {
        "sender": {
            "sender_type": "user",
            "sender_id": {"user_id": "employee", "open_id": "ou_employee"},
        },
        "message": {
            "message_id": "om1",
            "chat_id": "oc1",
            "chat_type": "group",
            "message_type": "text",
            "content": json.dumps({"text": "@_user_1 hello"}),
            "mentions": [{"key": "@_user_1", "id": {"open_id": "ou_bot"}}],
        },
    },
}


def test_admission_requires_exact_bot_mention_and_human():
    message = normalize_event(RAW, **KW)
    assert message is not None
    assert message.sender.platform_user_id == "employee"
    assert message.parts[0].text == "hello"
    assert message.reply_context["message_id"] == "om1"
    other = copy.deepcopy(RAW)
    other["event"]["message"]["mentions"][0]["id"]["open_id"] = "other_bot"
    assert normalize_event(other, **KW) is None
    other = copy.deepcopy(RAW)
    other["event"]["sender"]["sender_type"] = "app"
    assert normalize_event(other, **KW) is None
    assert normalize_event(RAW, **{**KW, "app_id": "other"}) is None
    assert normalize_event(RAW, **{**KW, "bot_open_id": ""}) is None


def test_no_guessing_identity_or_remote_media_url():
    raw = copy.deepcopy(RAW)
    raw["event"]["sender"]["sender_id"] = {"open_id": "app_specific_openid"}
    raw["event"]["message"].update(
        message_type="image",
        content=json.dumps({"image_key": "img_x", "url": "http://169.254.169.254"}),
    )
    message = normalize_event(raw, **KW)
    assert message is not None and message.sender.platform_user_id == ""
    assert message.parts[0].ref == {"message_id": "om1", "file_key": "img_x", "type": "image"}
    assert normalize_event({"header": []}, **KW) is None
    assert normalize_event({"header": {"app_id": "cli_a"}, "event": "malformed"}, **KW) is None


def test_post_preserves_top_level_files_from_real_feishu_shape():
    raw = copy.deepcopy(RAW)
    raw["event"]["message"].update(
        message_type="post",
        content=json.dumps(
            {
                "title": "库存检查",
                "content_v2": [[{"tag": "text", "text": "请检查附件"}]],
                "files": [
                    {
                        "file_key": "file_v3_test",
                        "file_name": "inventory-test.csv",
                        "is_folder": False,
                    }
                ],
            }
        ),
    )

    message = normalize_event(raw, **KW)

    assert message is not None
    assert [part.model_dump() for part in message.parts] == [
        {"type": "text", "text": "库存检查"},
        {"type": "text", "text": "请检查附件"},
        {
            "type": "file",
            "ref": {"message_id": "om1", "file_key": "file_v3_test", "type": "file"},
            "filename": "inventory-test.csv",
        },
    ]


def test_post_ignores_folder_and_unsafe_file_entries():
    raw = copy.deepcopy(RAW)
    raw["event"]["message"].update(
        message_type="post",
        content=json.dumps(
            {
                "content_v2": [],
                "files": [
                    {"file_key": "folder_key", "file_name": "folder", "is_folder": True},
                    {"file_key": "../secret", "file_name": "secret.txt", "is_folder": False},
                    {"file_key": "safe_key", "file_name": "safe.txt", "is_folder": False},
                ],
            }
        ),
    )

    message = normalize_event(raw, **KW)

    assert message is not None
    assert [part.model_dump() for part in message.parts] == [
        {
            "type": "file",
            "ref": {"message_id": "om1", "file_key": "safe_key", "type": "file"},
            "filename": "safe.txt",
        }
    ]


def test_sender_preserves_union_id_without_inventing_user_id():
    raw = copy.deepcopy(RAW)
    raw["event"]["sender"]["sender_id"] = {"open_id": "ou_app", "union_id": "on_stable"}
    message = normalize_event(raw, **KW)
    assert message is not None
    assert message.sender.model_dump().get("union_id") == "on_stable"
    assert message.sender.platform_user_id == ""


def _click_event(value, *, user_id="employee", event_id="ev_click"):
    return {
        "header": {
            "app_id": "cli_a",
            "event_type": "card.action.trigger",
            "event_id": event_id,
            "tenant_key": "tenant",
        },
        "event": {
            "operator": {"user_id": user_id, "open_id": "ou_employee", "union_id": "on_employee"},
            "context": {"open_chat_id": "oc_group", "open_message_id": "om_card"},
            "action": {"tag": "button", "value": value},
        },
    }


def _rendered_value(requester="employee"):
    from coreman.core.feishu_cards.compile import compile_reply

    text = '```card:actions\n{"buttons": [{"text": "继续分析退款原因", "reply": true}]}\n```'
    card = compile_reply(text, requester=requester).cards[0]
    [row] = card["body"]["elements"]
    return row["columns"][0]["elements"][0]["behaviors"][0]["value"]


def test_reply_button_click_becomes_the_askers_next_message():
    value = _rendered_value()
    message = normalize_event(_click_event(value), **KW)
    assert message is not None
    # 会话类型先按群记，网关应答前按真实私聊记录改判；群里视同 @ 了机器人。
    assert message.kind == "message" and message.chat_type == "group"
    assert message.mentions_bot
    # 发出去的就是按钮上的字。
    assert [p.model_dump() for p in message.parts] == [{"type": "text", "text": "继续分析退款原因"}]
    assert message.chat_id == "oc_group"
    assert message.sender.platform_user_id == "employee"
    # 与打字的消息一样带上 union_id，身份按同一套规则核验。
    assert message.sender.union_id == "on_employee"
    # 回答引用被点的那张卡片；置灰要用的信息跟着入站走，等这一轮真正开始再用。
    assert message.reply_context["message_id"] == "om_card"
    assert message.reply_context["reply_button"] == {
        "message_id": "om_card",
        "row": value["row"],
        "buttons": value["buttons"],
        "label": "继续分析退款原因",
        "requester": "employee",
    }
    # 同一行只算一次：平台重推、连点都落到同一个去重键上。
    again = normalize_event(_click_event(value, event_id="ev_again"), **KW)
    assert again is not None
    assert again.message_id == message.message_id == f"action:om_card:{value['row']}"
    # 找不到按钮行：退回按事件去重。
    message = normalize_event(_click_event({**value, "row": None}), **KW)
    assert message is not None and message.message_id == "action:ev_click"


def test_value_cannot_choose_the_chat_type():
    """value 里写的会话类型一律不认：飞书回调不带它，只能由服务端判定。"""
    message = normalize_event(_click_event({**_rendered_value(), "chat": "single"}), **KW)
    assert message is not None and message.chat_type == "group"
    assert message.reply_context["chat_type"] == "group"


def test_malformed_or_anonymous_reply_clicks_are_dropped():
    value = _rendered_value()
    assert normalize_event(_click_event(value, user_id=""), **KW) is None
    assert normalize_event(_click_event({**value, "text": "x" * 41}), **KW) is None
    assert normalize_event(_click_event({**value, "text": ""}), **KW) is None
    assert normalize_event(_click_event({**value, "requester": None}), **KW) is None
    raw = _click_event(value)
    raw["event"]["context"] = {"open_chat_id": "oc_group"}
    assert normalize_event(raw, **KW) is None
    assert normalize_event(_click_event(value), **{**KW, "app_id": "other"}) is None


def _form_submit(task_id, form, *, event_id="ev_form"):
    raw = _click_event({"task_id": task_id}, event_id=event_id)
    raw["event"]["action"]["form_value"] = form
    return raw


def test_credential_form_is_sealed_before_persistence():
    from coreman.core.crypto import Cipher
    from coreman.core.personal_credentials.policy import sealed_aad

    cipher = Cipher(b"\x07" * 32)
    rid = uuid.uuid4()
    raw = _form_submit(f"credential@{rid}", {"DEMO_PIN": "pin-778899"})
    message = normalize_event(raw, cipher=cipher, **KW)
    assert message is not None and message.kind == "card_action"
    assert message.card_action["card_type"] == "credential"
    assert "selected" not in message.card_action
    assert message.raw["event"]["action"]["form_value"] == {}
    assert "pin-778899" not in json.dumps(message.model_dump(mode="json"), ensure_ascii=False)
    opened = cipher.decrypt(message.card_action["sealed"], sealed_aad(rid))
    assert json.loads(opened) == {"DEMO_PIN": "pin-778899"}
    # 只改落库副本，不动 SDK 交来的原始对象。
    assert raw["event"]["action"]["form_value"] == {"DEMO_PIN": "pin-778899"}


def test_browser_secret_confirm_click_carries_only_the_decision():
    from coreman.core.crypto import Cipher

    cipher = Cipher(b"\x07" * 32)
    rid = uuid.uuid4()
    for decision in ("confirm", "decline"):
        value = {"task_id": f"credential@{rid}", "decision": decision}
        message = normalize_event(_click_event(value), cipher=cipher, **KW)
        assert message is not None and message.card_action["card_type"] == "credential"
        assert message.card_action["decision"] == decision
    forged = {"task_id": f"credential@{rid}", "decision": "approve_all"}
    message = normalize_event(_click_event(forged), cipher=cipher, **KW)
    assert message is not None and "decision" not in message.card_action


def test_credential_form_without_cipher_is_dropped():
    raw = _form_submit(f"credential@{uuid.uuid4()}", {"DEMO_PIN": "pin-778899"})
    assert normalize_event(raw, **KW) is None


def test_malformed_credential_task_id_is_ignored():
    from coreman.core.crypto import Cipher

    raw = _form_submit("credential@not-a-uuid", {"DEMO_PIN": "x"})
    assert normalize_event(raw, cipher=Cipher(b"\x07" * 32), **KW) is None


def test_member_write_confirm_clicks_are_admitted():
    # 成员本机发起的写操作，确认卡的 task_id 是 `personal:member-write:<uuid>`。
    state_id = uuid.uuid4()
    value = {
        "task_id": f"personal:member-write:{state_id}",
        "event_key": "member_write",
        "level": f"confirm:{state_id}",
    }
    message = normalize_event(_click_event(value), **KW)
    assert message is not None and message.kind == "card_action"
    assert message.card_action["task_id"] == value["task_id"]
    assert message.card_action["event_key"] == "member_write"
    assert message.card_action["level"] == value["level"]
    for bad in ("personal:member-write:not-a-uuid", f"personal:member-write:{state_id.hex}"):
        assert normalize_event(_click_event({**value, "task_id": bad}), **KW) is None


def test_work_task_feishu_grant_clicks_are_admitted():
    # 任务里「以你的身份操作飞书文档」授权卡：点「同意」要能到 worker，不能在网关被丢掉。
    from coreman.core.work_tasks import feishu_access

    grant_id = uuid.uuid4()
    value = {
        "task_id": f"{feishu_access.CARD_PREFIX}{grant_id}",
        "event_key": feishu_access.CARD_EVENT,
        "level": f"approve:{grant_id}",
    }
    message = normalize_event(_click_event(value), **KW)
    assert message is not None and message.kind == "card_action"
    assert message.card_action["task_id"] == value["task_id"]
    assert message.card_action["event_key"] == feishu_access.CARD_EVENT
    assert message.card_action["level"] == value["level"]
    for bad in (
        f"{feishu_access.CARD_PREFIX}not-a-uuid",
        f"{feishu_access.CARD_PREFIX}{grant_id.hex}",
    ):
        assert normalize_event(_click_event({**value, "task_id": bad}), **KW) is None


def test_group_observe_admits_unmentioned_group_messages():
    other = copy.deepcopy(RAW)
    other["event"]["message"]["mentions"] = []
    other["event"]["message"]["content"] = json.dumps({"text": "who has last week's GMV?"})
    assert normalize_event(other, **KW) is None
    message = normalize_event(other, **{**KW, "observe": True})
    assert message is not None
    assert not message.mentions_bot
    assert message.parts[0].text == "who has last week's GMV?"
    # 私聊不受影响；@ 它的消息照旧 mentions_bot。
    mentioned = normalize_event(RAW, **{**KW, "observe": True})
    assert mentioned is not None and mentioned.mentions_bot


def _card_event(sender_type: str, card: dict) -> dict:
    raw = copy.deepcopy(RAW)
    raw["event"]["sender"] = {"sender_type": sender_type, "sender_id": {"open_id": "ou_other"}}
    raw["event"]["message"].update(
        message_type="interactive", content=json.dumps(card), mentions=[]
    )
    return raw


def test_card_from_another_bot_becomes_text_without_link_targets():
    card = {
        "title": "Monitor   alert",
        "elements": [
            [
                {"tag": "text", "text": "Memory usage\n"},
                {"tag": "a", "href": "https://example.com/?token=signed", "text": "instance-1"},
            ],
            [{"tag": "button", "text": {"tag": "plain_text", "content": "Details"}}],
            [{"tag": "img", "image_key": "img_1"}],
        ],
    }
    message = normalize_event(_card_event("bot", card), **KW, allow_bot=True, observe=True)
    assert message is not None
    assert message.parts[0].text == "Monitor alert\nMemory usage\ninstance-1Details"
    assert "signed" not in message.parts[0].text


def test_card_text_is_bounded_and_tolerates_unknown_shapes():
    long_card = {"elements": [[{"tag": "text", "text": "x" * 20_000}]]}
    message = normalize_event(_card_event("bot", long_card), **KW, allow_bot=True, observe=True)
    assert len(message.parts[0].text) == 16_000
    odd = normalize_event(
        _card_event("bot", {"elements": "nope", "title": 3}), **KW, allow_bot=True, observe=True
    )
    assert odd.parts[0].text == ""


def test_card_from_a_person_is_read_by_the_worker():
    """人发的卡片不信事件里的内容：不出 part，交给 worker 用消息接口读（与引用同一套渲染）。"""
    message = normalize_event(_card_event("user", {"title": "t"}), **KW, observe=True)
    assert message is not None
    assert message.parts == [] and message.reply_context["self_render"] == "om1"


def test_forwarded_chats_stickers_and_videos_are_rendered_by_the_worker():
    for kind in ("merge_forward", "sticker", "media", "share_chat", "location"):
        raw = copy.deepcopy(RAW)
        raw["event"]["message"]["message_type"] = kind
        raw["event"]["message"]["content"] = json.dumps({"content": "Merged and Forwarded Message"})
        message = normalize_event(raw, **KW)
        assert message is not None and message.parts == [], kind
        assert message.reply_context["self_render"] == "om1"
    plain = normalize_event(copy.deepcopy(RAW), **KW)
    assert plain is not None and "self_render" not in plain.reply_context


def test_video_is_received_as_a_downloadable_file():
    raw = copy.deepcopy(RAW)
    raw["event"]["message"].update(
        message_type="media",
        content=json.dumps(
            {"file_key": "file_v3_video", "image_key": "img_cover", "file_name": "a.mp4"}
        ),
    )
    message = normalize_event(raw, **KW)
    assert message is not None and "self_render" not in message.reply_context
    assert [part.model_dump() for part in message.parts] == [
        {
            "type": "file",
            "ref": {"message_id": "om1", "file_key": "file_v3_video", "type": "file"},
            "filename": "a.mp4",
        }
    ]


def test_topic_messages_carry_their_thread():
    raw = copy.deepcopy(RAW)
    raw["event"]["message"]["thread_id"] = "omt_topic"
    message = normalize_event(raw, **KW)
    assert message is not None and message.reply_context["thread_id"] == "omt_topic"
    plain = normalize_event(copy.deepcopy(RAW), **KW)
    assert plain is not None and plain.reply_context["thread_id"] is None


def test_topic_choice_clicks_are_admitted():
    message = normalize_event(
        _click_event({"task_id": "topic@42", "event_key": "topic_fork"}), **KW
    )
    assert message is not None and message.kind == "card_action"
    assert message.card_action["task_id"] == "topic@42"
    assert message.card_action["event_key"] == "topic_fork"
    assert (
        normalize_event(_click_event({"task_id": "topic@x", "event_key": "topic_fork"}), **KW)
        is None
    )


def test_user_agent_is_kept_only_as_a_client_kind():
    raw = copy.deepcopy(RAW)
    raw["event"]["sender"]["user_agent"] = "Mozilla/5.0 (iPhone) Lark/7.30"
    message = normalize_event(raw, **KW)
    assert message is not None and message.reply_context["client"] == "mobile"
    assert "user_agent" not in message.raw["event"]["sender"]
    plain = normalize_event(copy.deepcopy(RAW), **KW)
    assert plain is not None and "client" not in plain.reply_context


def test_dissolve_card_click_reaches_the_worker():
    from types import SimpleNamespace

    from coreman.core.work_tasks import group_manage

    # 用真实发出去的确认卡取按钮值：卡片编号的形状网关得认，不然点了在网关就被丢掉。
    state_id = uuid.uuid4()
    row = SimpleNamespace(code="T-1", title="示例")
    card = group_manage.dissolve_card(row, state_id, "做完了", "示例用户（代表人）")
    button = next(e for e in card["body"]["elements"] if e["tag"] == "button")
    value = button["behaviors"][0]["value"]
    message = normalize_event(_click_event(value), **KW)
    assert message is not None and message.kind == "card_action"
    assert message.card_action["task_id"] == f"personal:dissolve:{state_id}"
    assert message.card_action["level"] == f"confirm:{state_id}"


def _p2p(kind: str, content: object) -> dict:
    raw = copy.deepcopy(RAW)
    raw["event"]["message"].update(chat_type="p2p", message_type=kind, content=content, mentions=[])
    return raw


def test_forwarded_chat_sent_privately_is_kept_whatever_its_placeholder_content():
    """私聊里单独转来一条合并转发：事件内容只是占位，长什么样都不能把整条消息丢掉。"""
    for content in (
        json.dumps({"content": "Merged and Forwarded Message"}),
        json.dumps("Merged and Forwarded Message"),
        "Merged and Forwarded Message",
        None,
    ):
        message = normalize_event(_p2p("merge_forward", content), **KW)
        assert message is not None, content
        assert message.chat_type == "single" and message.parts == []
        assert message.reply_context["self_render"] == "om1"


def test_broken_content_of_parsed_kinds_is_still_dropped_and_logged(monkeypatch):
    from coreman.runtime.gateway_feishu import inbound

    seen: list[dict] = []
    monkeypatch.setattr(
        inbound.log, "info", lambda event, **kw: seen.append({"event": event, **kw})
    )
    for kind in ("text", "post", "image", "file", "audio"):
        assert normalize_event(_p2p(kind, "not json"), **KW) is None, kind
    assert [s["message_type"] for s in seen] == ["text", "post", "image", "file", "audio"]
    assert {s["event"] for s in seen} == {"feishu_inbound_dropped"}
    # 群里没 @ 的消息天天大量丢弃，属于正常，不记。
    seen.clear()
    unmentioned = copy.deepcopy(RAW)
    unmentioned["event"]["message"]["mentions"] = []
    assert normalize_event(unmentioned, **KW) is None
    assert seen == []


def test_reopening_a_private_chat_with_history_is_not_a_first_visit():
    """每次打开私聊飞书都推这个事件；会话里已经有消息的不算第一次进来，不再发欢迎语。"""
    raw = {
        "header": {
            "app_id": "cli_a",
            "event_type": "im.chat.access_event.bot_p2p_chat_entered_v1",
            "event_id": "ev_open",
        },
        "event": {"chat_id": "oc_private", "operator_id": {"user_id": "employee"}},
    }
    first = normalize_event(raw, **KW)
    assert first is not None and first.kind == "enter_chat" and first.chat_type == "single"
    raw["event"].update(last_message_id="", last_message_create_time="")
    assert normalize_event(raw, **KW) is not None
    raw["event"].update(last_message_id="om_9", last_message_create_time="1700000000000")
    assert normalize_event(raw, **KW) is None


_PEOPLE = [
    {"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "小助"},
    {"key": "@_user_2", "id": {"open_id": "ou_zhang"}, "name": "张三"},
    {"key": "@_user_10", "id": {"open_id": "ou_li"}, "name": "李四"},
]


def _received(kind: str, content: dict, mentions: list | None = None):
    raw = copy.deepcopy(RAW)
    raw["event"]["message"].update(
        message_type=kind, content=json.dumps(content), mentions=mentions or _PEOPLE
    )
    message = normalize_event(raw, **KW)
    assert message is not None and message.mentions_bot
    return message


def test_text_names_the_colleagues_mentioned_and_drops_the_bot():
    message = _received("text", {"text": "@_user_1 帮我问下 @_user_2 和 @_user_10 进度"})
    assert [p.text for p in message.parts] == ["帮我问下 @张三 和 @李四 进度"]


def test_post_names_the_colleagues_mentioned_and_drops_the_bot():
    message = _received(
        "post",
        {
            "content": [
                [
                    {"tag": "at", "user_id": "@_user_1", "user_name": "小助"},
                    {"tag": "text", "text": "帮我问下 "},
                    {"tag": "at", "user_id": "@_user_2", "user_name": ""},
                    {"tag": "at", "user_id": "@_user_10", "user_name": "李四"},
                    {"tag": "text", "text": " 进度"},
                ]
            ]
        },
    )
    assert [p.text for p in message.parts] == ["帮我问下 ", "@张三", "@李四", " 进度"]


def test_post_markdown_names_the_colleagues_mentioned_and_drops_the_bot():
    text = (
        '<at user_id="ou_bot"></at>问下 <at user_id="ou_zhang"></at> <at user_id="ou_other"></at>'
    )
    message = _received("post", {"content_v2": [[{"tag": "md", "text": text}]]})
    # 名字查不到的原样留着。
    assert [p.text for p in message.parts] == ['问下 @张三 <at user_id="ou_other"></at>']


def test_post_link_keeps_its_target():
    message = _received(
        "post",
        {
            "content": [
                [
                    {"tag": "text", "text": "按 "},
                    {"tag": "a", "text": "这份说明", "href": "https://example.com/spec/42"},
                    {
                        "tag": "a",
                        "text": "https://example.com/raw",
                        "href": "https://example.com/raw",
                    },
                ]
            ]
        },
    )
    assert [p.text for p in message.parts] == [
        "按 ",
        "[这份说明](https://example.com/spec/42)",
        "https://example.com/raw",
    ]


def _image_keys(message) -> list[str]:
    return [p.ref["file_key"] for p in message.parts if p.type == "image"]


def test_post_markdown_keeps_its_text_and_its_pictures():
    """官方文档的形状：content_v2 的 md 里写 `![](key)`，独立的 img 节点只在 content 里。"""
    markdown = "**看图**\n![img](img_v3_x)\n![img](img_v3_y)"
    message = _received(
        "post",
        {
            "content": [
                [{"tag": "text", "text": "看图", "style": ["bold"]}],
                [{"tag": "img", "image_key": "img_v3_x"}],
                [{"tag": "img", "image_key": "img_v3_y"}],
            ],
            "content_v2": [[{"tag": "md", "text": markdown}]],
        },
    )
    assert [p.text for p in message.parts if p.type == "text"] == [markdown]
    assert _image_keys(message) == ["img_v3_x", "img_v3_y"]


def test_post_without_markdown_takes_each_picture_once():
    """没有 md 时 content_v2 与 content 一致：图片不重复。"""
    rows = [[{"tag": "text", "text": "看图"}], [{"tag": "img", "image_key": "img_v3_x"}]]
    message = _received("post", {"content": rows, "content_v2": rows})
    assert _image_keys(message) == ["img_v3_x"]


def test_colleague_whose_name_starts_with_the_bots_name_stays_whole():
    from coreman.runtime.worker.chat.inbound import joined_text, mentioned, strip_mention

    people = [_PEOPLE[0], {**_PEOPLE[1], "name": "小助手"}]
    payload = _received("text", {"text": "@_user_1 问下 @_user_2 进度"}, people).model_dump(
        mode="json"
    )
    text = strip_mention(joined_text(payload["parts"]), "小助", mentioned(payload))
    assert text == "问下 @小助手 进度"
    assert strip_mention("@小助 stop", "小助", mentioned(payload)) == "stop"
