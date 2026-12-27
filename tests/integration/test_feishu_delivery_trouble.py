"""飞书投递遇到麻烦时：失去租约就闭嘴、单条出错不拖累别的、卡片发不出换成普通消息、图片认得全。"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy import update as sa_update
from structlog.testing import capture_logs

from coreman.core.bus import outbox, streams
from coreman.core.chat import background_runs
from coreman.core.db.models import (
    BackgroundRun,
    Bot,
    BotLease,
    FeishuDelivery,
    OutboxItem,
    TaskStream,
)
from coreman.core.db.session import make_session_factory
from coreman.core.platforms.feishu import FeishuError
from coreman.runtime.gateway_feishu import transport as feishu_transport
from coreman.runtime.gateway_feishu.cards import BACKGROUND_PANEL_ID
from coreman.runtime.gateway_feishu.images import RemoteImages
from coreman.runtime.gateway_feishu.transport import FeishuTransport, LeaseLost
from tests.integration.assistant_helpers import SECRET, seed_assistant
from tests.integration.test_assistant_sealed_deliveries import _assistant_transport, _streaming
from tests.integration.test_feishu_transport import (
    RICH_ANSWER,
    FakeAPI,
    ImageAPI,
    card_puts,
    finish,
    seed,
    tags_of,
)

pytestmark = pytest.mark.usefixtures("runtime_settings")
MESSAGES = "/open-apis/im/v1/messages"


@pytest.fixture(autouse=True)
def _no_call_spacing(monkeypatch):
    monkeypatch.setattr("coreman.runtime.gateway_feishu.transport.CALL_SPACING_SECONDS", 0)


def _transport(factory, api, bot, generation, **kwargs) -> FeishuTransport:
    return FeishuTransport(
        factory, api, bot_id=bot.id, instance_id="old", generation=generation, **kwargs
    )


async def _queue(factory, bot, key, payload, *, target=None):
    async with factory() as session:
        item = await outbox.add(
            session,
            bot_id=bot.id,
            platform="feishu",
            kind="send",
            dedupe_key=key,
            target=target or {"chat_id": "oc1"},
            payload=payload,
        )
        await session.commit()
        return item.id


async def _due(factory, model, **where):
    """把退避时间拨到现在：不真等。"""
    field = "retry_at" if model is FeishuDelivery else "not_before"
    async with factory() as session:
        await session.execute(
            sa_update(model).filter_by(**where).values({field: datetime.now(UTC)})
        )
        await session.commit()


def _posts(api):
    return [b for _, path, b in api.calls if path == MESSAGES and b["msg_type"] == "post"]


# ---- 租约 ---------------------------------------------------------------


@pytest.mark.parametrize("lost", ["disabled", "stale_heartbeat"])
async def test_disabled_bot_or_stale_lease_sends_nothing(db_session, db_engine, lost):
    """机器人停用、租约心跳断了超过 30 秒：子进程还没被停掉，也不许再说话。"""
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    item_id = await _queue(factory, bot, "notice", {"text": "notice"})
    async with factory() as session:
        if lost == "disabled":
            await session.execute(sa_update(Bot).where(Bot.id == bot.id).values(enabled=False))
        else:
            await session.execute(
                sa_update(BotLease)
                .where(BotLease.bot_id == bot.id)
                .values(heartbeat_at=func.now() - timedelta(seconds=31))
            )
        await session.commit()
    with pytest.raises(LeaseLost):
        await _transport(factory, api, bot, generation).round()
    assert api.calls == []
    async with factory() as session:
        assert (await session.get(OutboxItem, item_id)).status == "pending"


# ---- 出站箱 --------------------------------------------------------------


async def test_a_notice_that_crashes_steps_aside_and_finally_fails(db_session, db_engine):
    """内容缺字段的一条引发程序异常：计一次失败排到以后，后面的照发；次数用完就判失败。"""
    bot, row, generation = await seed(db_session)

    class Api(FakeAPI):
        async def call(self, method, path, **kwargs):
            if path.endswith("/reactions"):
                return {"data": {"reaction_id": "reaction1"}}
            return await super().call(method, path, **kwargs)

    factory, api = make_session_factory(db_engine), Api()
    async with factory() as session:
        # 只有思考、还没有正文：「打字中」表情一直留着，等这一条发出去或判失败才撤。
        await streams.update(session, row.task_id, pending_text="")
        await session.commit()
    broken = {"_mention_open_ids": ["ou_1"], "_typing_task_id": row.task_id}  # 缺 markdown
    broken_id = await _queue(factory, bot, "broken", broken)
    healthy_id = await _queue(factory, bot, "healthy", {"text": "healthy"})
    transport = _transport(factory, api, bot, generation)

    await transport.round()
    async with factory() as session:
        item = await session.get(OutboxItem, broken_id)
        assert (item.status, item.attempts, item.last_error) == ("pending", 1, "KeyError")
        assert item.not_before > datetime.now(UTC)
        assert (await session.get(OutboxItem, healthy_id)).status == "sent"
    assert not [path for method, path, _ in api.calls if method == "DELETE"]

    for _ in range(outbox.MAX_ATTEMPTS - 1):
        await _due(factory, OutboxItem, id=broken_id)
        await transport.round()
    async with factory() as session:
        item = await session.get(OutboxItem, broken_id)
        assert (item.status, item.attempts) == ("failed", outbox.MAX_ATTEMPTS)
    assert [path for method, path, _ in api.calls if method == "DELETE"] == [
        f"{MESSAGES}/om_in/reactions/reaction1"
    ]


async def test_backlog_beyond_one_round_asks_to_be_called_again_at_once(db_session, db_engine):
    """一轮最多发 20 条：没发完要告诉调用方接着来，不能等下一次兜底轮询。"""
    bot, _row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    for index in range(feishu_transport.OUTBOX_PER_ROUND + 1):
        await _queue(factory, bot, f"notice-{index}", {"text": f"notice {index}"})

    async def waiting() -> int:
        async with factory() as session:
            return await outbox.count_pending(session)

    transport = _transport(factory, api, bot, generation)
    assert await transport.round() is True
    assert await waiting() == 1
    assert await transport.round() is False
    assert await waiting() == 0


async def test_background_progress_waits_until_the_reply_card_is_final(db_session, db_engine):
    """后台进展先于终稿到：卡片上还没有后台区块，这条留在队列里，定稿之后再更新。"""
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = _transport(factory, api, bot, generation)
    await transport.round()
    run = BackgroundRun(
        bot_id=bot.id,
        session_key="oc1",
        relay_session_id=uuid.uuid4(),
        origin_task_id=row.task_id,
        owner_platform_user_id="ou_1",
        platform="feishu",
        chat_id="oc1",
        chat_type="group",
        tasks=[{"id": "a", "description": "导出", "kind": "agent", "status": "running"}],
        deadline=datetime.now(UTC) + timedelta(hours=1),
        card_ref={"task_id": row.task_id},
    )
    db_session.add(run)
    await db_session.flush()
    await background_runs.queue_card(db_session, run, "t1")
    await db_session.commit()

    def panels():
        return [p for _, p, _ in api.calls if p.endswith(f"/elements/{BACKGROUND_PANEL_ID}")]

    async def item():
        async with factory() as session:
            return await session.scalar(
                select(OutboxItem).where(OutboxItem.payload.has_key("_background_card"))
            )

    await transport.round()
    queued = await item()
    assert (queued.status, queued.attempts) == ("pending", 1) and not panels()

    async with factory() as session:
        await streams.complete(
            session,
            row.task_id,
            final_text="已在后台开始 1 项",
            activity={"background": background_runs.view(run)},
        )
        await session.commit()
    await transport.round()
    await _due(factory, OutboxItem, id=queued.id)
    await transport.round()
    assert (await item()).status == "sent" and len(panels()) == 1


# ---- 流式卡片 --------------------------------------------------------------


async def test_card_refused_six_times_is_replaced_by_a_plain_message(db_session, db_engine):
    """飞书一直报普通错误码：前五次只退避重试，第六次起改发普通消息，用户看得到完整答案。"""
    bot, row, generation = await seed(db_session)

    class NoCards(FakeAPI):
        async def call(self, method, path, **kwargs):
            if "/cardkit/" in path:
                raise FeishuError(999)
            return await super().call(method, path, **kwargs)

    factory, api = make_session_factory(db_engine), NoCards()
    transport = _transport(factory, api, bot, generation)
    await finish(factory, row, "完整的答案")
    for attempt in range(1, 7):
        await transport.round()
        async with factory() as session:
            delivery = await session.get(FeishuDelivery, row.task_id)
            assert (delivery.failures, delivery.fallback) == (attempt, attempt == 6)
            assert delivery.retry_at > datetime.now(UTC)
        assert _posts(api) == []
        await _due(factory, FeishuDelivery, task_id=row.task_id)
    await transport.round()
    [post] = _posts(api)
    assert post["receive_id"] == "oc1" and "完整的答案" in post["content"]
    async with factory() as session:
        assert (await session.get(TaskStream, row.task_id)).finish_pushed_at is not None


async def test_card_being_clicked_is_retried_soon_and_not_counted_as_a_failure(
    db_session, db_engine
):
    """200810：有人正在点这张卡。过 2 秒再推就好，不能攒成失败、提前降级成普通消息。"""
    bot, row, generation = await seed(db_session)

    class Clicked(FakeAPI):
        busy = False

        async def call(self, method, path, **kwargs):
            if self.busy and path.endswith("/content"):
                raise FeishuError(200810)
            return await super().call(method, path, **kwargs)

    factory, api = make_session_factory(db_engine), Clicked()
    transport = _transport(factory, api, bot, generation)
    await transport.round()
    api.busy = True
    async with factory() as session:
        await streams.update(session, row.task_id, pending_text="hello again")
        await session.commit()
    before = datetime.now(UTC)
    await transport.round()
    async with factory() as session:
        delivery = await session.get(FeishuDelivery, row.task_id)
        assert (delivery.failures, delivery.last_error) == (0, None)
        assert before < delivery.retry_at <= datetime.now(UTC) + timedelta(seconds=2)
    api.busy = False
    await _due(factory, FeishuDelivery, task_id=row.task_id)
    await transport.round()
    written = [b["content"] for _, p, b in api.calls if p.endswith("/elements/answer/content")]
    assert written[-1] == "hello again"


async def test_text_refused_mid_stream_pauses_the_body_until_the_final_card(db_session, db_engine):
    """流式中途正文飞书不收：不再反复推正文、不算失败，思考照常更新，收尾整张卡换成完整答案。"""
    bot, row, generation = await seed(db_session)

    class RefusesBody(FakeAPI):
        refused: list[str] = []

        async def call(self, method, path, **kwargs):
            if path.endswith("/elements/answer/content"):
                self.refused = [*self.refused, kwargs["json"]["content"]]
                raise FeishuError(300305)
            return await super().call(method, path, **kwargs)

    factory, api = make_session_factory(db_engine), RefusesBody()
    transport = _transport(factory, api, bot, generation)
    for body, thinking in (("第一句", "step 1"), ("第一句，第二句", "step 2")):
        async with factory() as session:
            await streams.update(session, row.task_id, pending_text=body, thinking_md=thinking)
            await session.commit()
        await transport.round()
        async with factory() as session:
            delivery = await session.get(FeishuDelivery, row.task_id)
            assert (delivery.failures, delivery.retry_at) == (0, None)
    assert api.refused == ["第一句"]
    thoughts = [b["content"] for _, p, b in api.calls if p.endswith("/elements/thinking/content")]
    assert "step 2" in thoughts[-1]
    await finish(factory, row, "第一句，第二句，结论")
    await transport.round()
    [final] = card_puts(api)
    assert "第一句，第二句，结论" in json.dumps(final, ensure_ascii=False)
    async with factory() as session:
        assert (await session.get(TaskStream, row.task_id)).finish_pushed_at is not None


# ---- 富卡片自检 --------------------------------------------------------------


@pytest.fixture
def failing_check(monkeypatch):
    """编译照常进行，自检报出问题：说明文字里带着卡片内容的片段。"""
    real = feishu_transport.compile_reply

    def compiled_with_problems(*args, **kwargs):
        result = real(*args, **kwargs)
        result.problems = [f"body.elements[{index}]: {SECRET}" for index in range(7)]
        return result

    monkeypatch.setattr(feishu_transport, "compile_reply", compiled_with_problems)


async def test_card_failing_its_own_check_is_sent_as_a_plain_card(
    db_session, db_engine, failing_check
):
    """自检不过的富卡片不发出去：回复和通知都换成普通卡，内容完整；日志写明哪里不对。"""
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = _transport(factory, api, bot, generation)
    await transport.round()
    await finish(factory, row, RICH_ANSWER)
    await _queue(factory, bot, "cron:1", {"markdown": RICH_ANSWER}, target={"chat_id": "oc2"})
    with capture_logs() as logs:
        await transport.round()
    [reply] = card_puts(api)
    [notice] = [
        json.loads(b["content"])
        for _, path, b in api.calls
        if path == MESSAGES and b["receive_id"] == "oc2"
    ]
    for card in (reply, notice):
        assert "chart" not in tags_of(card)
        shown = json.dumps(card, ensure_ascii=False)
        assert "GMV 比上周" in shown and "近 3 天" in shown and "```card" not in shown
    invalid = [entry for entry in logs if entry["event"] == "feishu_rich_card_invalid"]
    assert len(invalid) == 2
    for entry in invalid:
        assert len(entry["problems"]) == 5 and SECRET in entry["problems"][0]


@pytest.mark.usefixtures("assistant_master", "failing_check")
async def test_assistant_card_check_logs_only_how_many_problems(db_session, db_engine):
    """个人助理的自检说明里有所有者的内容：日志只写几条，不写是什么。"""
    bot, _owner = await seed_assistant(db_session)
    task_id, generation = await _streaming(db_session, bot)
    factory, api = make_session_factory(db_engine), FakeAPI()
    transport = _assistant_transport(factory, api, bot, generation)
    await transport.round()
    async with factory() as session:
        await streams.complete(session, task_id, final_text=RICH_ANSWER, bot_id=bot.id)
        await session.commit()
    with capture_logs() as logs:
        await transport.round()
    [invalid] = [entry for entry in logs if entry["event"] == "feishu_rich_card_invalid"]
    assert invalid["problem_count"] == 7
    assert SECRET not in str(logs)
    [final] = card_puts(api)
    assert "近 3 天" in json.dumps(final, ensure_ascii=False)


# ---- 图片 --------------------------------------------------------------


@pytest.mark.parametrize(
    ("head", "kind"),
    [
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "jpeg"),
        (b"GIF87a\x01\x00\x01\x00", "gif"),
        (b"GIF89a\x01\x00\x01\x00", "gif"),
        (b"RIFF\x24\x00\x00\x00WEBPVP8 ", "webp"),
        (b"BM\x46\x00\x00\x00", "bmp"),
        (b"II*\x00\x08\x00\x00\x00", "tiff"),
        (b"MM\x00*\x00\x00\x00\x08", "tiff"),
        (b"\x00\x00\x01\x00\x01\x00", "ico"),
    ],
)
async def test_every_supported_image_format_is_uploaded_as_what_it_is(head, kind):
    """按文件头认格式：地址里没有扩展名、响应头也不可信。"""
    data = head + b"\x00" * 16
    uploads = []

    async def upload(name, body, mime):
        uploads.append((name, body, mime))
        return "img_v3_up"

    remote = RemoteImages(
        upload, transport=httpx.MockTransport(lambda _: httpx.Response(200, content=data))
    )
    url = "https://oss.example/picture"
    assert await remote.localize(f"![图]({url})") == f"![图](img_v3_up)\n[查看原图]({url})"
    assert uploads == [(f"image.{kind}", data, f"image/{kind}")]


async def test_riff_file_that_is_not_webp_stays_a_link():
    """RIFF 也是音频、视频的容器：不是 WebP 的不当图片上传。"""
    uploads = []

    async def upload(*args):
        uploads.append(args)
        return "img_v3_up"

    wav = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16
    remote = RemoteImages(
        upload, transport=httpx.MockTransport(lambda _: httpx.Response(200, content=wav))
    )
    text = "![图](https://oss.example/picture)"
    assert await remote.localize(text) == text and uploads == []


async def test_picture_inside_a_card_block_is_uploaded_and_shown(db_session, db_engine):
    """商品卡这类区块里的图片：回复和通知里都用 image_key 直接显示，不剩一个链接；只传一次。"""
    bot, row, generation = await seed(db_session)
    factory, api = make_session_factory(db_engine), ImageAPI()
    jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 16
    transport = _transport(
        factory,
        api,
        bot,
        generation,
        image_transport=httpx.MockTransport(lambda _: httpx.Response(200, content=jpeg)),
    )
    await transport.round()
    url = "https://oss.example/bag"
    block = json.dumps({"title": "经典托特包", "image": url, "code": "SKU-1024"})
    answer = f"```card:item\n{block}\n```"
    await finish(factory, row, answer)
    await _queue(factory, bot, "cron:1", {"markdown": answer}, target={"chat_id": "oc2"})
    await transport.round()
    [upload] = [body for _, path, body in api.calls if path == "/open-apis/im/v1/images"]
    assert upload["files"]["image"] == ("image.jpeg", jpeg, "image/jpeg")
    [final] = card_puts(api)
    [notice] = [
        json.loads(b["content"])
        for _, path, b in api.calls
        if path == MESSAGES and b["receive_id"] == "oc2"
    ]
    for card in (final, notice):
        shown = json.dumps(card, ensure_ascii=False)
        assert '"img_key": "img_v3_up"' in shown and url not in shown
