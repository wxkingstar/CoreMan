"""`coreman feishu-cards preview`：不加 --apply 只校验；加了才发，且只发给点名的那一位。"""

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.cli import main
from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.crypto import Cipher
from coreman.core.db.models import Bot, User, UserIdentity
from coreman.core.feishu_cards import compile as card_compiler
from coreman.core.feishu_cards import preview, samples
from coreman.core.feishu_cards.samples import SAMPLE_IMAGE_URL, SAMPLES
from coreman.runtime.gateway_feishu.cards import STREAMING_CONFIG
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("runtime_settings", "db_engine")


class FakeFeishu:
    """飞书服务端：记下建了哪些卡片、发给了谁、流式期间改了什么。"""

    def __init__(self) -> None:
        self.apps: list[str] = []
        self.cards: dict[str, dict[str, Any]] = {}
        self.sent: list[tuple[str, str, str]] = []
        # 卡片实体上的后续操作：（方法, 路径最后一段, 请求体）。
        self.edits: list[tuple[str, str, dict[str, Any]]] = []
        self.reject: dict[str, str] = {}

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path in self.reject:
            return httpx.Response(200, json={"code": 230099, "msg": self.reject[path]})
        if path.endswith("/images"):
            # 用途不对的图片，飞书不让放进卡片。
            if b'name="image_type"\r\n\r\nmessage\r\n' not in request.content:
                return httpx.Response(200, json={"code": 234001, "msg": "invalid image_type"})
            return self._ok({"image_key": "img_v3_sample"})
        body = json.loads(request.content)
        if path.endswith("/tenant_access_token/internal"):
            self.apps.append(body["app_id"])
            token = {"code": 0, "tenant_access_token": "synthetic", "expire": 7200}
            return httpx.Response(200, json=token)
        if path == CARDS:
            card_id = f"card_{len(self.cards) + 1}"
            self.cards[card_id] = json.loads(body["data"])
            return self._ok({"card_id": card_id})
        if path == MESSAGES:
            content = json.loads(body["content"])
            id_type = parse_qs(request.url.query.decode())["receive_id_type"][0]
            self.sent.append((id_type, body["receive_id"], content["data"]["card_id"]))
            return self._ok({"message_id": "om_1"})
        self.edits.append((request.method, path.removeprefix(f"{CARDS}/"), body))
        return self._ok({})

    @staticmethod
    def _ok(data: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "data": data})


CARDS = "/open-apis/cardkit/v1/cards"
MESSAGES = "/open-apis/im/v1/messages"
# 一张卡（28KB）放不下的正文。
LONG_TEXT = "很长的一段说明。\n\n" * 2000


@pytest.fixture
def feishu(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeFeishu]:
    async def no_wait(_seconds: float) -> None:
        return None

    # 命令在两次请求之间会停一下照顾飞书限频，测试不用等。
    monkeypatch.setattr(preview, "asyncio", SimpleNamespace(sleep=no_wait))
    fake = FakeFeishu()
    with respx.mock(assert_all_called=False) as router:
        router.route(host="open.feishu.cn").mock(side_effect=fake.answer)
        yield fake


async def add_bot(session: AsyncSession, key: str, **kw: Any) -> None:
    owner = User(display_name=f"{key} 的创建者")
    session.add(owner)
    await session.flush()
    credentials = {"app_id": f"cli_{key}", "app_secret": "synthetic"}
    fields = {"platform": "feishu", **kw}
    session.add(
        Bot(
            bot_key=key,
            name=key,
            created_by=owner.id,
            model="vllm/test",
            working_dir="/d",
            credentials_enc=encrypt_json(Cipher(MASTER), credentials, CREDENTIALS_AAD),
            **fields,
        )
    )
    await session.commit()


async def add_member(
    session: AsyncSession, login: str, name: str, *, platform: str = "feishu", **kw: Any
) -> None:
    user = User(login_name=login, display_name=name, **kw)
    session.add(user)
    await session.flush()
    session.add(UserIdentity(user_id=user.id, platform=platform, platform_user_id=f"fs_{login}"))
    await session.commit()


async def run(*argv: str) -> int:
    # 命令入口自己开事件循环，放到线程里跑。
    return await asyncio.to_thread(main, ["feishu-cards", "preview", *argv])


async def test_without_apply_the_samples_are_checked_but_nobody_gets_a_message(
    db_session: AsyncSession, feishu: FakeFeishu, capsys: pytest.CaptureFixture[str]
) -> None:
    await add_bot(db_session, "demo_bot")
    await add_member(db_session, "alice", "Alice")
    # --stream 也不例外：流式要先把卡片发出去才能打字。
    for extra in ([], ["--stream"]):
        feishu.cards.clear()
        assert await run("--to", "alice", *extra) == 0
        assert len(feishu.cards) >= len(SAMPLES)
        assert not any(c["config"].get("streaming_mode") for c in feishu.cards.values())
        assert feishu.sent == [] and feishu.edits == []
        out = capsys.readouterr().out
        assert all(f"[{name}]" in out for name in SAMPLES)
        assert "没有发送" in out and "--apply" in out


async def test_apply_sends_every_card_to_the_named_member_only(
    db_session: AsyncSession, feishu: FakeFeishu, tmp_path: Path
) -> None:
    await add_bot(db_session, "demo_bot")
    await add_member(db_session, "alice", "Alice")
    await add_member(db_session, "bob", "Bob")
    reply = tmp_path / "reply.md"
    reply.write_text(
        '```card:people\n{"users": ["bob"]}\n```\n\n'
        f"![样图]({SAMPLE_IMAGE_URL})\n\n"
        '```card:actions\n{"buttons": [{"text": "继续分析", "reply": true}]}\n```\n\n'
        f"{LONG_TEXT}",
        encoding="utf-8",
    )
    # 登录名和姓名都能指到同一个人。
    for to in ("alice", "Alice"):
        feishu.cards.clear()
        feishu.sent.clear()
        assert await run("--to", to, "--file", str(reply), "--apply") == 0
        assert len(feishu.cards) > 1  # 一张放不下，有续卡
        assert feishu.sent == [("user_id", "fs_alice", card_id) for card_id in feishu.cards]
    first = json.dumps(feishu.cards["card_1"], ensure_ascii=False)
    # 和线上一样：人名换成飞书身份，图片先上传，回复按钮只认接收人。
    assert '"fs_bob"' in first and "img_v3_sample" in first
    assert '"requester": "fs_alice"' in first
    assert not any(c["config"].get("streaming_mode") for c in feishu.cards.values())


@pytest.mark.parametrize(
    ("to", "matched"),
    [("张三", 2), ("nobody", 0), ("left", 0), ("other_platform", 0)],
)
async def test_nothing_happens_unless_exactly_one_member_matches(
    to: str,
    matched: int,
    db_session: AsyncSession,
    feishu: FakeFeishu,
    capsys: pytest.CaptureFixture[str],
) -> None:
    await add_bot(db_session, "demo_bot")
    await add_member(db_session, "zhang_a", "张三")
    await add_member(db_session, "zhang_b", "张三")
    await add_member(db_session, "left", "离职的人", status="disabled")
    await add_member(db_session, "other_platform", "只有企业微信", platform="wecom")
    assert await run("--to", to, "--sample", "item", "--apply") == 1
    assert f"匹配到 {matched} 个" in capsys.readouterr().err
    assert feishu.apps == [] and feishu.sent == []


async def test_bot_must_be_named_when_several_could_send(
    db_session: AsyncSession, feishu: FakeFeishu, capsys: pytest.CaptureFixture[str]
) -> None:
    await add_member(db_session, "alice", "Alice")
    await add_bot(db_session, "bot_a")
    await add_bot(db_session, "bot_off", enabled=False)
    await add_bot(db_session, "bot_wecom", platform="wecom")
    # 停用的和别的平台的不算，只剩一个时不用指定。
    assert await run("--to", "alice", "--sample", "item") == 0
    assert feishu.apps == ["cli_bot_a"]
    await add_bot(db_session, "bot_b")
    capsys.readouterr()
    for argv in ([], ["--bot", "bot_off"], ["--bot", "bot_wecom"]):
        assert await run("--to", "alice", "--sample", "item", "--apply", *argv) == 1
        err = capsys.readouterr().err
        assert "--bot" in err and "bot_a" in err and "bot_b" in err
        assert "bot_off" not in err and "bot_wecom" not in err
    assert feishu.apps == ["cli_bot_a"] and feishu.sent == []
    assert await run("--to", "alice", "--sample", "item", "--bot", "bot_b", "--apply") == 0
    assert feishu.apps == ["cli_bot_a", "cli_bot_b"] and feishu.sent


async def test_unknown_sample_lists_the_choices(
    feishu: FakeFeishu, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await run("--to", "alice", "--sample", "nope", "--apply") == 2
    err = capsys.readouterr().err
    assert "nope" in err and all(name in err for name in SAMPLES)
    assert feishu.apps == []


async def test_stream_plays_the_same_flow_as_a_real_reply(
    db_session: AsyncSession, feishu: FakeFeishu
) -> None:
    await add_bot(db_session, "demo_bot")
    await add_member(db_session, "alice", "Alice")
    assert await run("--to", "alice", "--sample", "item", "--stream", "--apply") == 0
    # 只发一张：先是流式卡片，结束时在原地换成富卡片。
    assert feishu.sent == [("user_id", "fs_alice", "card_1")] and len(feishu.cards) == 1
    config = feishu.cards["card_1"]["config"]
    assert config["streaming_mode"] is True

    def defaults(raw: dict[str, Any]) -> dict[str, Any]:
        return {k: v["default"] if isinstance(v, dict) else v for k, v in raw.items()}

    # 打字参数和线上不一致，预览看到的就不是线上的效果。
    assert defaults(config["streaming_config"]) == defaults(STREAMING_CONFIG)
    # 新内容插在思考面板后面，一开始就得有它。
    ids = [e.get("element_id") for e in feishu.cards["card_1"]["body"]["elements"]]
    assert ids == ["thinking_panel", "answer"]
    assert [body["sequence"] for _, _, body in feishu.edits] == [*range(1, len(feishu.edits) + 1)]
    typed = [
        b["content"] for _, path, b in feishu.edits if path == "card_1/elements/answer/content"
    ]
    assert typed[-1] == "这件商品流量不差，问题在价格："
    actions = [
        action
        for _, path, body in feishu.edits
        if path == "card_1/batch_update"
        for action in json.loads(body["actions"])
    ]
    assert "经典托特包" in json.dumps(actions, ensure_ascii=False)
    # 照着卡片当前的样子增删：不重复插入，也不删不存在的。
    on_card = set(ids)
    for action in actions:
        params = action["params"]
        if action["action"] == "delete_elements":
            assert on_card >= set(params["element_ids"])
            on_card -= set(params["element_ids"])
        else:
            added = [e["element_id"] for e in params["elements"]]
            assert params["target_element_id"] in on_card and not on_card & set(added)
            on_card |= set(added)
    (_, off_path, off), (method, path, done) = feishu.edits[-2:]
    assert off_path == "card_1/settings"
    closed = json.loads(off["settings"])["config"]
    assert closed["streaming_mode"] is False
    assert (method, path) == ("PUT", "card_1")
    final = done["card"]["data"]
    # 会话列表里的预览文案，关流式时就换掉「生成中」。
    assert closed["summary"] == json.loads(final)["config"]["summary"]
    assert "建议调到 $4,099" in final and not json.loads(final)["config"].get("streaming_mode")


async def test_streaming_types_to_the_last_word(
    db_session: AsyncSession, feishu: FakeFeishu, tmp_path: Path
) -> None:
    await add_bot(db_session, "demo_bot")
    await add_member(db_session, "alice", "Alice")
    reply = tmp_path / "reply.md"
    text = "这是一段要逐字打出来的正文，" * 20 + "全文结束"
    reply.write_text(text, encoding="utf-8")
    assert await run("--to", "alice", "--file", str(reply), "--stream", "--apply") == 0
    typed = [body["content"] for _, path, body in feishu.edits if path.endswith("/content")]
    assert len(typed) > 1 and typed[-1] == text
    # 打字机效果要求每次都是在上一次后面接着写。
    assert all(b.startswith(a) for a, b in zip(typed, typed[1:], strict=False))


async def test_only_the_first_sample_is_streamed(
    db_session: AsyncSession, feishu: FakeFeishu
) -> None:
    await add_bot(db_session, "demo_bot")
    await add_member(db_session, "alice", "Alice")
    assert await run("--to", "alice", "--stream", "--apply") == 0
    streamed = [bool(c["config"].get("streaming_mode")) for c in feishu.cards.values()]
    assert len(streamed) >= len(SAMPLES) and streamed == [True, *[False] * (len(streamed) - 1)]
    assert [card_id for _, _, card_id in feishu.sent] == list(feishu.cards)


async def test_follow_up_cards_are_sent_once_after_the_streamed_one(
    db_session: AsyncSession, feishu: FakeFeishu, tmp_path: Path
) -> None:
    await add_bot(db_session, "demo_bot")
    await add_member(db_session, "alice", "Alice")
    reply = tmp_path / "reply.md"
    reply.write_text(f"{LONG_TEXT}全文结束", encoding="utf-8")
    assert await run("--to", "alice", "--file", str(reply), "--stream", "--apply") == 0
    streamed = [bool(c["config"].get("streaming_mode")) for c in feishu.cards.values()]
    assert len(streamed) > 1 and streamed == [True, *[False] * (len(streamed) - 1)]
    assert [card_id for _, _, card_id in feishu.sent] == list(feishu.cards)
    # 流式那张以整卡替换后的内容为准；几张接起来正好是全文，不重复也不缺。
    final = json.loads(feishu.edits[-1][2]["card"]["data"])
    shown = [
        "\n".join(str(e.get("content", "")) for e in card["body"]["elements"])
        for card in (final, *list(feishu.cards.values())[1:])
    ]
    assert sum(text.count("很长的一段说明。") for text in shown) == 2000
    assert "全文结束" in shown[-1]


async def test_feishu_refusals_are_printed_and_fail_the_command(
    db_session: AsyncSession, feishu: FakeFeishu, capsys: pytest.CaptureFixture[str]
) -> None:
    await add_bot(db_session, "demo_bot")
    await add_member(db_session, "alice", "Alice")
    feishu.reject = {CARDS: "unknown property foo"}
    for extra in ([], ["--stream"]):
        assert await run("--to", "alice", "--sample", "item", "--apply", *extra) == 1
        out = capsys.readouterr().out
        assert "unknown property foo" in out and "校验通过" not in out
        assert feishu.sent == []
    feishu.reject = {MESSAGES: "user not in scope"}
    for extra in ([], ["--stream"]):
        assert await run("--to", "alice", "--sample", "item", "--apply", *extra) == 1
        assert "user not in scope" in capsys.readouterr().out
    # 流式卡片没发出去，就不再往上打字。
    assert feishu.edits == []
    # 打完字换不成富卡片，也算失败。
    feishu.cards.clear()
    feishu.reject = {f"{CARDS}/card_1": "card too large"}
    assert await run("--to", "alice", "--sample", "item", "--apply", "--stream") == 1
    out = capsys.readouterr().out
    assert "card too large" in out and "整卡替换" not in out


async def test_self_check_problems_fail_the_command(
    db_session: AsyncSession,
    feishu: FakeFeishu,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await add_bot(db_session, "demo_bot")
    await add_member(db_session, "alice", "Alice")
    reply = tmp_path / "reply.md"
    reply.write_text(LONG_TEXT, encoding="utf-8")
    # 分卡上限放宽过头：飞书这边放行了，自检仍要指出这张卡超过体积。
    monkeypatch.setattr(card_compiler, "MAX_CARD_BYTES", 90_000)
    assert await run("--to", "alice", "--file", str(reply)) == 1
    assert "自检" in capsys.readouterr().out
    # 前面一条有问题，后面的都合格，整个命令也要算失败。
    monkeypatch.setattr(samples, "SAMPLES", {"long": LONG_TEXT, "short": "没问题。"})
    assert await run("--to", "alice") == 1
    assert "[short]" in capsys.readouterr().out
