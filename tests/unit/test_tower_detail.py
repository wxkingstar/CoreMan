"""审批单的结构化内容 `detail`：各种单生成什么、边界输入、出错时不拖累审批单。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from coreman.core.assistants.approvals import detail, dispatching, proxied, tower
from coreman.core.assistants.approvals.content import Facts
from coreman.core.db.models import Bot
from coreman.core.systems_catalog import member_tower_text

CFG = tower.Config("https://tower.example.com", "sender-key", "target-key", "https://c.example.com")
MEMBER: dict[str, Any] = {
    "system": "shop",
    "system_name": "示例商城",
    "operation_id": "updateItem",
    "summary": "修改商品",
    "method": "PATCH",
    "path": "/api/items/{id}",
    "risk": "write",
    "path_params": {"id": "318"},
    "query": None,
    "headers": None,
    "body": {"price": 20, "status": "on", "api_key": "sk-very-secret"},
    "note": {
        "title": "商品 318 改价为 20",
        "target": "蓝色帆布包",
        "changes": [{"field": "价格", "key": "price", "before": 25, "after": 20}],
        "impact": "新订单按 20 计价",
        "rollback": "把价格改回 25",
    },
}


def _message(text: str = "周四下班前发你。", **kw: Any) -> Any:
    calls = [{"arguments": {"message_id": "om_2", "text": text, "uuid": "u1"}, "chat_id": "oc_1"}]
    facts = [Facts("p2p", target="李四", quoted_by="李四", quoted_text="什么时候给报价？")]
    return detail.personal("feishu_reply_message", calls, facts, **kw)


def _section(found: Any, title: str) -> Any:
    return next(one for one in found["sections"] if one.get("title") == title)


def test_a_message_shows_the_quote_the_text_and_the_assistants_notes() -> None:
    found = _message(commitments="周四前给报价", unverified="对方要含税价", background="报价跟进")
    assert found and detail.valid(found)
    assert (found["type"], found["where"], found["approve"]) == ("chat", "私聊 → 李四", "回复消息")
    assert found["undo"]["level"] == "care"
    assert _section(found, "回复 李四")["text"] == "什么时候给报价？"
    assert _section(found, "要发的内容")["text"] == "周四下班前发你。"
    assert found["sections"][-1]["style"] == "promise"
    assert found["know"] == [
        {"title": "助理有没核实的推断", "unverified": True, "text": "对方要含税价"}
    ]
    # 重试编号、目标消息编号这类技术参数不进卡片。
    assert "u1" not in json.dumps(found) and "om_2" not in json.dumps(found)


def test_long_and_multiline_text_is_kept_whole_and_hidden_characters_are_visible() -> None:
    found = _message("第一行\r\n第二行\u202e反转\n" + "长" * 3000, unverified="疑" * 480)
    assert found and detail.valid(found)
    whole = next(one for one in found["more"] if one["title"] == "要发的内容")["text"]
    assert whole.startswith("第一行\n第二行\\u202E反转\n") and whole.endswith("长" * 3000)
    assert next(one for one in found["more"] if one["title"] == detail.DOUBTS)["text"] == "疑" * 480


def test_a_long_recipient_name_is_never_cut() -> None:
    name = "很长的群名" * 20
    calls = [{"arguments": {"text": "好", "receive_id": "oc_1"}, "chat_id": "oc_1"}]
    found = detail.personal("feishu_send_message", calls, [Facts("group", target=name)])
    assert found and "where" not in found and detail.valid(found)
    assert _section(found, "发给")["items"][0]["title"] == name


def test_rejecting_a_feishu_approval_keeps_an_acceptable_button() -> None:
    calls = [{"arguments": {"instance_code": "i1", "task_id": "t1", "comment": "缺发票"}}]
    found = detail.personal("feishu_approval_reject", calls, [Facts("approval")])
    assert found and found["approve"] == "把这条飞书审批拒绝掉" and detail.valid(found)


def test_a_batch_lists_every_item_and_needs_all_of_them() -> None:
    one, two = _message(unverified="对方要含税价"), _message("好的", commitments="周四前给报价")
    found = detail.batch(["私聊 → 李四", "私聊 → 王五"], [one, two])
    assert found and detail.valid(found)
    [steps, promises] = found["sections"]
    assert [item["text"] for item in steps["items"]] == ["周四下班前发你。", "好的"]
    assert promises["items"] == [{"title": "周四前给报价", "tag": "第 2 项"}]
    assert found["know"][1]["title"] == "第 1 项：助理有没核实的推断"
    # 旧的暂存没有 `detail`：整张不带，不漏掉其中一项。
    assert detail.batch(["a", "b"], [one, None]) is None


def test_a_dispatch_names_the_employee_and_what_cannot_be_limited() -> None:
    bot = Bot(name="数据助手", bot_key="data-bot")
    found = dispatching.detail(bot, "把 3 个过期活动下线\n再告诉我结果")
    assert found and found["type"] == "delegate" and detail.valid(found)
    assert found["where"] == "数据助手（data-bot）"
    assert _section(found, "交给它的事")["text"] == "把 3 个过期活动下线\n再告诉我结果"
    long = dispatching.detail(Bot(name="名" * 100, bot_key="x"), "长" * 4000)
    assert long and detail.valid(long) and _section(long, "交给谁")["text"] == "名" * 100 + "（x）"


def test_proxied_requests_hide_credentials_and_say_nobody_explained_the_impact() -> None:
    arguments = {
        "system": "shop",
        "method": "POST",
        "url": "https://shop.example.com/api/items?access_token=abc123",
        "path_params": None,
        "query": {"access_token": "abc123"},
        "body": {"name": "帆布包", "auth": {"password": "hunter2hunter2"}},
    }
    system = proxied._system_detail("示例商城", "新增商品", arguments, {}, "发起背景：交回事项")
    cloud = proxied._cloud_detail("alidns", {"Action": "AddDomainRecord", "RR": "www"}, (), "")
    mcp = proxied._mcp_detail(
        "示例 MCP", {"tool": "create", "arguments": {"token": "abc123"}, "unattended": False}, ""
    )
    skill = proxied._skill_detail(
        {"skill": "report", "entrypoint": "run", "args": ["--token", "abc123"], "domains": []}
    )
    for found in (system, cloud, mcp, skill):
        assert found and detail.valid(found)
        assert "abc123" not in json.dumps(found) and "hunter2" not in json.dumps(found)
        assert {"title": "助理没有说明这次操作的影响", "unverified": True} in found["know"]
    assert system and system["approve"] == "新增商品"
    assert system["know"][0]["title"] == "这是助理在你不在场时发起的"


def test_a_member_write_marks_what_the_ai_said_and_hides_credentials() -> None:
    found = member_tower_text.detail_of(MEMBER, client="Claude Code")
    assert found and found["type"] == "biz" and detail.valid(found, "write")
    assert found["where"] == "示例商城 · 蓝色帆布包［id=318］"
    assert (found["impact"], found["approve"]) == ("AI 说：新订单按 20 计价", "修改商品")
    assert found["undo"] == {"text": "AI 说：把价格改回 25", "level": "care"}
    changes = _section(found, "改动（改前的值由 AI 读取）")["items"]
    assert changes[0] == {"title": "price", "before": "25", "after": "20"}
    assert "very-secret" not in json.dumps(found)


def test_a_bare_or_oversized_member_write_still_fits() -> None:
    bare = {**MEMBER, "method": "DELETE", "body": None, "note": None, "summary": ""}
    found = member_tower_text.detail_of(bare, client="c")
    assert found and detail.valid(found, "irreversible")
    assert found["approve"] == "执行这次删除" and found["undo"]["level"] == "care"
    assert found["know"] == [{"title": "AI 没有说明影响", "unverified": True}]
    big = {
        **MEMBER,
        "body": {f"f{i}": "长\n" * 900 for i in range(40)},
        "note": {"target": "名" * 200, "impact": "影\n响" * 90, "rollback": "退" * 300},
    }
    found = member_tower_text.detail_of(big, client="c" * 100)
    assert found and detail.valid(found, "write")
    assert _section(found, "对象")["items"][0]["text"] == "名" * 200
    assert found["know"][0]["title"] == "还有 28 项没列在这里"


def test_a_failing_builder_leaves_the_request_without_detail() -> None:
    assert detail.personal("feishu_reply_message", [], []) is None


@pytest.mark.parametrize(
    "bad",
    [
        {"where": "a\nb"},
        {"tip": "长" * 61},
        {"approve": "取消订单"},
        {"undo": {"text": "能改回", "level": "ok"}},
        {"sections": [{"kind": "list", "items": []}]},
        {"more": [{"title": "t", "text": "<" * 8000}] * 2},
    ],
)
def test_what_tower_would_refuse_is_found_first(bad: dict[str, Any]) -> None:
    assert detail.valid({"type": "biz", "tip": "批准后立即执行"}, "irreversible")
    assert not detail.valid({"type": "biz", **bad}, "irreversible")


async def _submit(
    monkeypatch: pytest.MonkeyPatch, replies: list[httpx.Response], found: Any
) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return replies.pop(0)

    monkeypatch.setattr(tower, "transport", httpx.MockTransport(handle))
    try:
        await tower.submit(
            CFG,
            external_id="e",
            requester="r",
            caller="c",
            abstract="a",
            content="x",
            body=b"{}",
            expires_at=datetime(2026, 11, 15, tzinfo=UTC),
            detail=found,
        )
    except tower.TowerError as exc:
        seen.append({"raised": exc.code})
    return seen


@pytest.mark.parametrize("code", ["invalid_detail", "invalid_body"])
async def test_a_tower_that_refuses_detail_gets_the_same_request_without_it(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    replies = [
        httpx.Response(400, json={"error": code}),
        httpx.Response(201, json={"approval_id": "apv-1"}),
    ]
    first, second = await _submit(monkeypatch, replies, {"type": "biz"})
    assert first.pop("detail") == {"type": "biz"} and first == second


async def test_other_refusals_and_invalid_detail_are_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = [httpx.Response(400, json={"error": "invalid_content"})]
    assert len(await _submit(monkeypatch, refused, {"type": "biz"})) == 2  # 一次请求加报错
    again = [httpx.Response(400, json={"error": "invalid_body"}) for _ in range(2)]
    assert (await _submit(monkeypatch, again, {"type": "biz"}))[2] == {"raised": "invalid_body"}
    ok = [httpx.Response(201, json={"approval_id": "apv-1"})]
    [sent] = await _submit(monkeypatch, ok, {"type": "biz", "where": "a\nb"})
    assert "detail" not in sent
