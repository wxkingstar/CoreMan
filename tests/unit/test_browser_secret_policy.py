"""浏览器取到的密钥：请求形状、确认卡与续接文案。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from coreman.core.personal_credentials import cards, policy
from coreman.core.personal_credentials.policy import CredentialError

DELIVER = {"system": "demo", "operation_id": "setDemoSecret", "field": "secret"}
BODY = {"source": {"browser_secret": "bsec_abcdefgh123"}, "purpose": "设置", "deliver": DELIVER}
SOURCE: dict[str, Any] = {
    "browser_secret": "bsec_abcdefgh123",
    "label": "Demo 授权码",
    "length": 16,
    "origin": "https://mail.example.com/settings",
    "agent": "agent:demo",
    "session_id": "123",
    "device": "Laptop",
    "possibly_exposed": False,
}


def test_a_browser_request_only_delivers() -> None:
    assert policy.is_browser_request(BODY) and not policy.is_browser_request({"fields": []})
    parsed = policy.parse_browser_request(BODY)
    assert parsed.source.browser_secret == "bsec_abcdefgh123"
    assert parsed.deliver.field == "secret"


@pytest.mark.parametrize(
    ("change", "needle"),
    [
        ({"fields": [{"key": "X", "label": "x"}]}, "不能同时使用"),
        ({"save": False}, "不能同时使用"),
        ({"deliver": None}, "deliver"),
        ({"source": {"browser_secret": "bsec_../../x"}}, "source"),
        ({"source": {"browser_secret": "tok_abcdefgh"}}, "source"),
        ({"source": {"browser_secret": "bsec_abcdefgh123", "extra": 1}}, "source"),
        ({"deliver": {**DELIVER, "body": {"secret": "x"}}}, "不能包含"),
    ],
)
def test_bad_browser_requests_are_refused(change: dict[str, Any], needle: str) -> None:
    with pytest.raises(CredentialError) as err:
        policy.parse_browser_request({**BODY, **change})
    assert err.value.code == "invalid_fields" and needle in err.value.message


def card(**source: Any) -> dict[str, Any]:
    return cards.confirm_card(
        uuid.uuid4(),
        bot_name="Demo 助手",
        purpose="设置授权码",
        source={**SOURCE, **source},
        target="「Demo」的「设置授权码」",
        details="操作 demo.setDemoSecret，其余参数：无",
        expires=cards.expiry_text(
            datetime(2026, 1, 1, 0, 10, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC)
        ),
    )


def test_the_confirm_card_has_no_input_and_never_claims_safety() -> None:
    shown = json.dumps(card(), ensure_ascii=False)
    assert '"input"' not in shown and '"form"' not in shown
    assert "确认提交" in shown and "取消" in shown and '"decision": "confirm"' in shown
    assert "标签由 AI 员工填写" in shown and "只说明是从这个页面读到的" in shown
    assert "agent:demo" in shown and "浏览器会话 123" in shown
    assert "10 分钟内有效" in shown and "00:10 UTC" in shown
    assert cards.EXPOSED_WARNING not in shown
    assert "安全" not in shown
    assert cards.EXPOSED_WARNING in json.dumps(card(possibly_exposed=True), ensure_ascii=False)


def test_the_wecom_link_flattens_agent_text() -> None:
    text = cards.wecom_confirm_link(
        bot_name="Demo 助手",
        purpose="设置",
        source={**SOURCE, "label": "[点我](https://evil.example.com)"},
        target="「Demo」的「设置」",
        details="无",
        url="https://coreman.example.com/my-credentials/requests/1",
        expires="5 分钟内有效。",
    )
    assert "evil.example.com" not in text and "[点我]" not in text
    assert "[点这里查看并确认](https://coreman.example.com/my-credentials/requests/1)" in text


@pytest.mark.parametrize(
    ("error", "capture"),
    [
        ("browser_secret_gone", True),
        ("browser_secret_unavailable", True),
        ("browser_secret_config", False),
    ],
)
def test_the_resume_text_says_when_to_capture_again(error: str, capture: bool) -> None:
    stored = {
        "system": "demo",
        "operation_id": "setDemoSecret",
        "source": SOURCE,
        "outcome": {"ok": False, "status": None, "error": error, "maybe_sent": False},
    }
    text = cards.delivered_resume_text(stored, "帮我设置")
    assert "确认卡" in text and cards.NOT_SENT[error] in text
    assert ("secret.capture" in text) is capture


def test_the_expiry_text_never_says_zero_minutes() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    assert cards.expiry_text(now + timedelta(seconds=20), now).startswith("1 分钟")
