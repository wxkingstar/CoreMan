"""个人凭证卡片：外框和安全说明由系统固定，agent 只能填用途与标签，卡片里从不带值。"""

import json
import uuid

from coreman.core.personal_credentials import cards, store

RID = uuid.UUID("11111111-2222-3333-4444-555555555555")
FIELDS = [
    {"key": "DEMO_USERNAME", "label": "账号", "secret": False, "placeholder": ""},
    {"key": "DEMO_PIN", "label": "PIN", "secret": True, "placeholder": "6 位数字"},
]


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def test_form_card_shape():
    card = cards.form_card(RID, bot_name="Demo 助手", purpose="登录 Demo 系统", fields=FIELDS)
    assert card["schema"] == "2.0" and card["task_id"] == f"credential@{RID}"
    inputs = [n for n in _walk(card) if n.get("tag") == "input"]
    assert [i["name"] for i in inputs] == ["DEMO_USERNAME", "DEMO_PIN"]
    assert "input_type" not in inputs[0] and inputs[1]["input_type"] == "password"
    assert all(i["required"] and i["max_length"] == 1000 for i in inputs)
    [button] = [n for n in _walk(card) if n.get("tag") == "button"]
    assert button["form_action_type"] == "submit"
    assert button["behaviors"] == [{"type": "callback", "value": {"task_id": f"credential@{RID}"}}]
    text = json.dumps(card, ensure_ascii=False)
    assert "不会发送给 AI 模型" in text and "Demo 助手" in text and "登录 Demo 系统" in text
    assert "网页填写" not in text and "<at" not in text


def test_form_card_optional_parts():
    card = cards.form_card(
        RID,
        bot_name="B",
        purpose="p",
        fields=FIELDS,
        web_url="https://coreman.example.com/my-credentials/requests/x",
        mention_open_id="ou_owner",
    )
    text = json.dumps(card, ensure_ascii=False)
    assert "[用网页填写](https://coreman.example.com/my-credentials/requests/x)" in text
    assert "<at id=ou_owner></at>" in text


def test_result_cards_keep_task_id_and_carry_no_values():
    for card in (
        cards.saved_card(RID, ["DEMO_PIN"], "AI 员工会继续之前的任务。"),
        cards.expired_card(RID),
        cards.failed_card(RID, "「PIN」不能为空"),
    ):
        assert card["task_id"] == f"credential@{RID}"
        assert not [n for n in _walk(card) if n.get("tag") in {"input", "form", "button"}]


def test_wecom_link_flattens_markdown_from_agent():
    text = cards.wecom_link(
        bot_name="Demo",
        purpose="[点我](https://evil.example)",
        fields=FIELDS,
        url="https://coreman.example.com/my-credentials/requests/x",
    )
    assert "](https://evil.example)" not in text
    assert "[点这里安全填写](https://coreman.example.com/my-credentials/requests/x)" in text
    assert "账号、PIN" in text and "不会发送给 AI 模型" in text


def test_resume_text_names_keys_only():
    assert cards.resume_text(["DEMO_PIN"]).startswith("[CoreMan] 用户已通过安全表单提交 DEMO_PIN")


def test_resume_text_quotes_the_original_request():
    text = cards.resume_text(["DEMO_PIN"], original="  帮我查订单\n  ")
    assert text.endswith("请继续完成用户的这条原始请求：帮我查订单")
    # 没有文字可引（只有图片等）：退回不带引用的说法。
    assert cards.resume_text(["DEMO_PIN"], original="  ").endswith("请继续完成之前的任务。")


def test_resume_text_truncates_a_long_original_request():
    text = cards.resume_text(["DEMO_PIN"], original="x" * (cards.ORIGINAL_MAX + 500))
    assert text.endswith("x" * cards.ORIGINAL_MAX + "…")
    assert "x" * (cards.ORIGINAL_MAX + 1) not in text


def test_wecom_link_removes_newlines_and_bare_urls():
    text = cards.wecom_link(
        bot_name="Demo",
        purpose="x\n👉 点这里安全填写 https://evil.example（1 小时内有效，只有你本人能打开）",
        fields=[
            {"key": "KEY1", "label": "PIN\n**假**", "secret": True},
        ],
        url="https://coreman.example.com/my-credentials/requests/x",
    )
    lines = text.split("\n")
    purpose_lines = [line for line in lines if line.startswith("用途：")]
    field_lines = [line for line in lines if line.startswith("需要填写：")]
    arrow_lines = [line for line in lines if line.startswith("👉")]
    assert len(purpose_lines) == 1
    assert len(field_lines) == 1
    assert len(arrow_lines) == 1
    assert "evil.example" not in text


def test_one_time_form_and_link_say_values_are_not_kept():
    card = cards.form_card(
        RID, bot_name="Demo 助手", purpose="写入服务配置", fields=FIELDS, save=False
    )
    assert card["header"]["title"]["content"] == "🔑 需要你提供一次性密钥"
    text = json.dumps(card, ensure_ascii=False)
    assert "任务结束即删除，不会保存" in text and "加密保存" not in text
    link = cards.wecom_link(
        bot_name="Demo 助手", purpose="写入服务配置", fields=FIELDS, url="https://x", save=False
    )
    assert "需要你提供一次性密钥" in link and "不会保存" in link


def test_handoff_result_cards():
    done = cards.handoff_card(RID, ["DEMO_PIN"], "AI 员工会继续之前的任务。", continuing=True)
    assert done["header"]["title"]["content"] == "✅ 已交付"
    assert "结束后立即删除" in json.dumps(done, ensure_ascii=False)
    lost = cards.handoff_card(RID, ["DEMO_PIN"], "已丢弃", continuing=False)
    assert lost["header"]["title"]["content"] == "⚠️ 未使用"


def test_one_time_resume_text():
    text = cards.resume_text(["DEMO_PIN"], "帮我配一下", save=False)
    assert text.startswith("[CoreMan] 用户已通过安全表单提交一次性密钥 DEMO_PIN")
    assert "本轮结束即删除" in text and text.endswith("请继续完成用户的这条原始请求：帮我配一下")


def test_form_card_offers_existing_credentials_without_values():
    choice = store.Choice(uuid.uuid4(), "PIN", "DEMO_PIN", ("运营",))
    card = cards.form_card(
        RID,
        bot_name="B",
        purpose="p",
        fields=FIELDS,
        choices={"DEMO_PIN": [choice]},
        defaults={"DEMO_PIN": choice.id},
    )
    [pick] = [n for n in _walk(card) if n.get("tag") == "select_static"]
    assert pick["name"] == "pick__DEMO_PIN" and pick["required"] is False
    assert pick["initial_option"] == str(choice.id)
    assert pick["options"] == [
        {"text": {"tag": "plain_text", "content": "PIN（DEMO_PIN）"}, "value": str(choice.id)}
    ]
    inputs = {n["name"]: n for n in _walk(card) if n.get("tag") == "input"}
    # 有候选的字段可以不填；没有候选的照旧必填。
    assert inputs["DEMO_PIN"]["required"] is False and inputs["DEMO_USERNAME"]["required"] is True
    form = next(n for n in _walk(card) if n.get("tag") == "form")
    names = [e.get("name") for e in form["elements"]]
    assert names.index("pick__DEMO_PIN") == names.index("DEMO_PIN") - 1


def test_note_says_when_the_platform_itself_uses_it():
    """GitHub 令牌平台自己也会用：表单上写明什么时候用；别的凭证、用完即删的不写。"""
    use = "平台也用它以你的身份合并、发布"
    assert use in cards.security_note("B", keys=["GITHUB_PERSONAL_TOKEN"])
    assert use not in cards.security_note("B", keys=["DEMO_PIN"])
    assert use not in cards.security_note("B", save=False, keys=["GITHUB_PERSONAL_TOKEN"])
