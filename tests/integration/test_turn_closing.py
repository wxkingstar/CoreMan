"""一轮收尾那一刻：停止、网关交接、旧的后台阶段、记录没写成、额度用完、助理的处理标记。"""

import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.api_tasks import service
from coreman.core.assistants.kinds import HANDOVER_KIND
from coreman.core.bus import streams, tasks
from coreman.core.chat import background_runs, chat_logs
from coreman.core.db.models import (
    AssistantMark,
    BackgroundRun,
    ChatLog,
    ChatSession,
    FeishuPersonalGrant,
    InboundEvent,
    InteractionState,
    OutboxItem,
    Task,
    TaskStream,
)
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal import service as personal
from coreman.core.i18n.messages import msg
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.background_watch import BackgroundControlHandler
from tests.fakes.fake_relay import DONE, FINISH, SCENARIOS, USAGE, FakeRelay, _chunk, _text
from tests.integration import test_api_task_client_groups as api_groups
from tests.integration.lifecycle_helpers import APP_ID, CIPHER
from tests.integration.test_api_task_model_override import _setup as api_setup
from tests.integration.test_api_tasks import _claim, _run
from tests.integration.test_assistant_platform_turn_handler import (
    Handover,
    assistant,
    queued,
)
from tests.integration.test_assistant_platform_turn_handler import run as run_platform_turn
from tests.integration.test_background_runs import (
    OWNER,
    LiveRelay,
    claim_task,
    feishu_bot,
    feishu_task,
    main_turn_with_background,
    rebound,
    run_chat,
)
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.test_group_dispatch import _dispatch_turn, plan
from tests.integration.test_group_observe import _interjection_turn
from tests.integration.worker_helpers import build_ctx, seed_bot


class _Body(httpx.AsyncByteStream):
    def __init__(self, frames: list[str], last_moment: Callable[[], Awaitable[None]]) -> None:
        self.frames, self.last_moment = frames, last_moment

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for frame in self.frames:
            yield frame.encode()
        # 走到这里，前面每一帧都已经被处理完，流还没结束：收尾前的最后一刻。
        await self.last_moment()
        yield DONE.encode()


class LastMomentRelay(LiveRelay):
    """假节点：所有内容都交出去之后、流结束之前，先让 `last_moment` 发生。"""

    def __init__(self, frames: list[str], last_moment: Callable[[], Awaitable[None]]) -> None:
        super().__init__()
        assert frames[-1] == DONE
        self.body = _Body(frames[:-1], last_moment)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/chat/completions":
            return await super()._handle(request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=self.body)


# ---- 停止、网关交接 ----------------------------------------------------------------


async def test_a_stop_just_before_closing_also_stops_the_background_work(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """用户点停止时回答刚好说完：留下的后台命令也要停，不能回一句「已停止」却还在跑。"""
    bot, _ = await feishu_bot(db_session)
    task = await feishu_task(db_session, bot, "开工")

    async def stop() -> None:
        async with make_session_factory(db_engine)() as session:
            assert await tasks.request_cancel(session, task.id, "user_stop")
            await session.commit()

    relay = LastMomentRelay(main_turn_with_background(), stop)
    await run_chat(db_engine, task, relay)
    done = await db_session.get(Task, task.id, populate_existing=True)
    assert done is not None and (done.status, done.error_code) == ("cancelled", "user_stop")
    run_ = (await db_session.execute(select(BackgroundRun))).scalar_one()
    assert run_.close_requested_at is not None and run_.close_reason == "user"
    # 真的叫节点关掉那个进程。
    control = await db_session.scalar(
        select(Task.id).where(Task.kind == background_runs.CONTROL_KIND)
    )
    assert control is not None
    claimed = await claim_task(db_session, control, lane="fast")
    await BackgroundControlHandler().run(
        build_ctx(db_engine, claimed, relay_client_factory=relay.client)
    )
    assert relay.bodies("/live/close") == [
        {"session_id": str(run_.relay_session_id), "reason": "user"}
    ]


async def test_a_reply_handed_over_at_the_last_moment_only_pushes_what_is_missing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """最后一帧之后网关把流交出来，前一半已经送到用户眼前：只补后一半，并说明已经完成。"""
    seen, missing = "前一半已经在气泡里了。", "后一半还没送到。"
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "写一段")

    async def hand_over() -> None:
        async with make_session_factory(db_engine)() as session:
            row = await session.get(TaskStream, task.id)
            assert row is not None
            link = msg("session_link_prefix", url=row.session_url) if row.session_url else ""
            state = {"mode": "proactive", "offset": len(link + seen), "finish_suffix": ""}
            assert await streams.switch_to_proactive(session, task.id, state=state)
            await session.commit()

    frames = [_text(seen), _text(missing), FINISH, _chunk(None, usage=USAGE), DONE]
    relay = LastMomentRelay(frames, hand_over)
    await run_chat(db_engine, task, relay)
    final = (await stream_of(db_session, task.id)).final_text or ""
    assert seen + missing in final
    [item] = await db_session.scalars(select(OutboxItem))
    assert item.dedupe_key == f"{task.id}:send:final" and item.target == {"chat_id": "zs"}
    pushed = item.payload["markdown"]
    assert pushed.startswith(msg("bg_done_prefix") + missing)
    assert seen not in pushed


# ---- 会话里还挂着上一段后台阶段 ------------------------------------------------------


async def _runs(session: AsyncSession) -> list[BackgroundRun]:
    rows = select(BackgroundRun).order_by(BackgroundRun.id)
    return list(await session.scalars(rows.execution_options(populate_existing=True)))


async def test_background_work_from_a_restarted_process_takes_over_the_old_phase(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """原来的进程已经不在、节点直接起了新的：同一会话的旧阶段让位，新的一段记得下来。"""
    bot, _ = await feishu_bot(db_session)
    first = await feishu_task(db_session, bot, "开工")
    await run_chat(db_engine, first, LiveRelay(chats=[main_turn_with_background()]))
    # 请求要接进旧进程，回来的流里却没有「已接进去」：是新进程在答。
    relay = LiveRelay(chats=[main_turn_with_background()])
    second = await feishu_task(db_session, bot, "接着做")
    await run_chat(db_engine, second, relay)
    assert relay.bodies("/v1/chat/completions")[0]["live_join"] is True

    old, new = await _runs(db_session)
    assert old.relay_session_id == new.relay_session_id
    assert (old.state, old.close_reason) == ("finished", background_runs.REPLACED)
    assert (new.state, new.origin_task_id) == ("running", second.id)
    done = await db_session.get(Task, second.id, populate_existing=True)
    assert done is not None and done.status == "succeeded"
    # 开工那张卡片不再显示「进行中」。
    cards = [
        item.payload["_background_card"]
        for item in await db_session.scalars(select(OutboxItem).order_by(OutboxItem.id))
        if "_background_card" in item.payload
    ]
    assert (cards[-1]["task_id"], cards[-1]["state"]) == (first.id, "finished")


async def test_background_work_in_a_new_session_replaces_the_phase_on_the_previous_runtime(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    """换到另一台节点后开了新会话、又留下后台任务：旧的一段先结掉，这一轮照常收尾。"""
    bot, relay_row = await feishu_bot(db_session)
    first = await feishu_task(db_session, bot, "开工")
    await run_chat(db_engine, first, LiveRelay(chats=[main_turn_with_background()]))
    target = await rebound(db_session, bot, relay_row)
    second = await feishu_task(db_session, bot, "换个地方接着做")
    await run_chat(db_engine, second, LiveRelay(chats=[main_turn_with_background()]))

    old, new = await _runs(db_session)
    assert old.relay_session_id != new.relay_session_id
    assert old.state != "running" and old.ended_at is not None
    assert (new.state, new.origin_task_id) == ("running", second.id)
    assert (new.relay_server_id, new.owner_platform_user_id) == (target.id, OWNER)
    current = await db_session.get(ChatSession, (bot.id, "oc_chat"), populate_existing=True)
    assert current is not None and current.relay_session_id == new.relay_session_id
    done = await db_session.get(Task, second.id, populate_existing=True)
    assert done is not None and done.status == "succeeded"


# ---- 对话记录没和终态一起写成 ---------------------------------------------------------


@pytest.fixture
def first_record_fails(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """收尾事务里写对话记录时库报一次错，之后恢复正常。"""
    real, failed = chat_logs.estimate, []  # type: ignore[var-annotated]

    async def flaky(session: AsyncSession, **kwargs: Any) -> Any:
        if not failed:
            failed.append(True)
            await session.execute(text("SELECT 1 / 0"))
        return await real(session, **kwargs)

    monkeypatch.setattr(chat_logs, "estimate", flaky)
    return failed


async def _record(session: AsyncSession, task_id: int) -> ChatLog:
    rows = select(ChatLog).where(ChatLog.task_id == task_id)
    return (await session.scalars(rows.execution_options(populate_existing=True))).one()


async def test_a_record_that_failed_to_close_is_written_afterwards_as_the_user_saw_it(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    first_record_fails: list[bool],
) -> None:
    """事后补写的是用户实际看到的那一份：收尾后才接上的额度预警也在里面。"""
    nearly_out = {"five_hour": {"used_percentage": 97}, "observed_at": "2026-10-19T02:27:37Z"}
    script = [
        _text("好的"),
        FINISH,
        _chunk(None, usage=USAGE, extra={"x_rate_limits": nearly_out}),
        DONE,
    ]
    monkeypatch.setitem(SCENARIOS, "nearly_out_of_quota", lambda: script)
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")
    await run(db_engine, task, FakeRelay("nearly_out_of_quota"))
    assert first_record_fails
    final = (await stream_of(db_session, task.id)).final_text
    log = await _record(db_session, task.id)
    assert (log.status, log.message_content, log.output_tokens) == ("success", "你好", 20)
    assert log.latency_ms is not None and "97%" in (log.response_content or "")
    assert log.response_content == final


async def test_a_quota_notice_written_afterwards_keeps_the_runtimes_own_words(
    db_engine: AsyncEngine, db_session: AsyncSession, first_record_fails: list[bool]
) -> None:
    """额度用完时用户看到的是中文说明，记录里留运行时的原话供排查，补写时也一样。"""
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")
    await run(db_engine, task, FakeRelay("rate_limit"))
    assert first_record_fails
    assert msg("quota_exhausted") in ((await stream_of(db_session, task.id)).final_text or "")
    log = await _record(db_session, task.id)
    assert (log.status, log.error_code) == ("error", "rate_limited")
    assert "You've hit your limit" in (log.response_content or "")


async def test_a_silent_api_task_record_is_also_written_afterwards(
    db_engine: AsyncEngine, db_session: AsyncSession, first_record_fails: list[bool]
) -> None:
    _, _, client = await api_groups._setup(db_session)
    client.silent_writes = ["ops.restart"]
    await db_session.commit()
    row, _ = await api_groups._create(
        db_session, client, silent=True, allowed_writes=["ops.restart"]
    )
    task = await _claim(db_session)
    await _run(db_engine, task)
    assert first_record_fails
    log = await _record(db_session, task.id)
    assert log.status == "success" and "你好，世界" in (log.response_content or "")


async def test_group_turn_records_are_also_written_afterwards(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    first_record_fails: list[bool],
) -> None:
    _, stream, _, _ = await _interjection_turn(db_engine, db_session, "normal", monkeypatch)
    assert first_record_fails
    log = await _record(db_session, stream.task_id)
    assert log.status == "success" and "你好，世界" in (log.response_content or "")


async def test_dispatch_turn_records_are_also_written_afterwards(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    first_record_fails: list[bool],
) -> None:
    answer = plan(action="clarify", question="要看哪个渠道？")
    _, _, stream, _, _, _ = await _dispatch_turn(
        db_engine, db_session, monkeypatch, answer, mode="on"
    )
    assert first_record_fails
    log = await _record(db_session, stream.task_id)
    assert log.status == "success" and "要看哪个渠道？" in (log.response_content or "")


# ---- 业务系统任务的续接轮撞限 ---------------------------------------------------------


async def _follow_up(db_session: AsyncSession) -> Task:
    """求助、凭证、选择卡的续接轮：没有发起方标记，但仍在这件任务自己的会话里。"""
    bot, _, member, client, _ = await api_setup(db_session)
    row, _ = await service.create_for_client(
        db_session,
        client=client,
        subject="alice",
        bot_key="sales_bot",
        prompt="整理资料",
        request_id="req-follow-up",
        model=None,
    )
    first = await db_session.get(Task, row.task_id)
    assert first is not None
    first.status = "succeeded"
    event = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id=f"om_{uuid.uuid4().hex[:12]}",
        chat_id="p2p-alice",
        chat_type="single",
        sender_platform_user_id="ou_alice",
        kind="message",
        payload={"text": "继续"},
        reply_context={},
    )
    db_session.add(event)
    await db_session.flush()
    queued_ = await tasks.enqueue(
        db_session,
        tasks.NewTask(
            bot_id=bot.id,
            kind="chat",
            user_id=member.id,
            inbound_event_id=event.id,
            session_key=f"api:{row.id}",
            payload={},
        ),
    )
    await db_session.commit()
    task = await _claim(db_session)
    assert queued_ is not None and task.id == queued_.id
    return task


async def test_a_follow_up_turn_of_an_api_task_explains_that_the_quota_ran_out(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    task = await _follow_up(db_session)
    await _run(db_engine, task, relay=FakeRelay("rate_limit"))
    done = await db_session.get(Task, task.id, populate_existing=True)
    assert done is not None and (done.status, done.error_code) == ("failed", "rate_limited")
    # 发给人看的是中文说明，不是运行时的英文告示；也不给切换运行时的卡片。
    assert (await stream_of(db_session, task.id)).final_text == (
        msg("quota_exhausted") + msg("quota_exhausted_next") + msg("api_push_footer")
    )
    assert list(await db_session.scalars(select(InteractionState))) == []


async def test_a_follow_up_turn_keeps_what_was_written_and_says_when_the_quota_returns(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = [
        _text("资料整理了一半。"),
        _text("\n\n[codex error] You’ve hit your usage limit. Try again in 2 days."),
        FINISH,
        DONE,
    ]
    monkeypatch.setitem(SCENARIOS, "limit_with_reset", lambda: script)
    task = await _follow_up(db_session)
    before = utcnow() + timedelta(days=2)
    await _run(db_engine, task, relay=FakeRelay("limit_with_reset"))
    final = (await stream_of(db_session, task.id)).final_text or ""
    # 已经写出来的话照留；恢复时间按看的人的时区显示。
    head, tail = msg("quota_exhausted_at", time="@").split("@")
    assert final.startswith("资料整理了一半。\n\n" + head)
    assert final.endswith(tail + msg("quota_exhausted_next") + msg("api_push_footer"))
    shown = re.search(r"<local_datetime millisecond='(\d+)' format_type='time'>", final)
    assert shown is not None
    # 显示时截到整分钟。
    at = datetime.fromtimestamp(int(shown.group(1)) / 1000, UTC)
    assert before - timedelta(minutes=1) <= at <= utcnow() + timedelta(days=2)
    assert "usage limit" not in final


# ---- 助理的「处理中」表情 ------------------------------------------------------------

SCOPES = ["offline_access", "im:message"]


class Reactions:
    """飞书开放平台的替身：换令牌、撤表情；`refuse` 是撤表情时报的错误码，-1 表示请求直接抛错。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, refuse: int = 0) -> None:
        self.refuse = refuse
        self.lifted: list[tuple[str, str, str]] = []
        monkeypatch.setattr(personal, "_http", self._http)

    async def _http(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        if url == personal.TOKEN_URL:
            assert kwargs["data"]["refresh_token"] == "u-refresh"
            return {
                "access_token": "u-access-2",
                "refresh_token": "u-refresh-2",
                "expires_in": 7200,
                "scope": " ".join(SCOPES),
            }
        self.lifted.append(
            (method, url.removeprefix(personal.BASE), kwargs["headers"]["Authorization"])
        )
        if self.refuse == -1:
            raise RuntimeError("connection dropped")
        return {"code": self.refuse, "data": {}}


async def _marked_turn(
    session: AsyncSession, *, expires: timedelta
) -> tuple[Task, FeishuPersonalGrant, AssistantMark]:
    """助理的一轮，跑的时候给李四那条消息打过「处理中」；所有者的飞书令牌在 `expires` 后到期。"""
    bot, owner = await assistant(session)
    grant = await session.get(FeishuPersonalGrant, (bot.id, owner.id))
    assert grant is not None
    grant.app_fingerprint = personal._fingerprint(APP_ID, "app-secret")
    grant.scopes, grant.requested_scopes = list(SCOPES), list(SCOPES)
    grant.expires_at = utcnow() + expires
    task = await queued(session, bot, HANDOVER_KIND, {"note": "李四问报价"})
    mark = AssistantMark(
        bot_id=bot.id, message_id="om_li", chat_id="oc_li", reaction_id="r_1", task_id=task.id
    )
    session.add(mark)
    await session.commit()
    return task, grant, mark


@pytest.mark.usefixtures("assistant_master")
async def test_an_assistant_turn_lifts_the_mark_it_left_behind(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    feishu = Reactions(monkeypatch)
    task, _, mark = await _marked_turn(db_session, expires=timedelta(hours=1))
    done, _ = await run_platform_turn(db_engine, db_session, task, Handover())
    assert done.status == "succeeded"
    # 以所有者的身份撤掉，不用等下一次顺带检查；撤掉的不再记着。
    assert feishu.lifted == [("DELETE", "/im/v1/messages/om_li/reactions/r_1", "Bearer u-access")]
    left = select(func.count()).select_from(AssistantMark)
    assert await db_session.scalar(left.where(AssistantMark.message_id == mark.message_id)) == 0


@pytest.mark.parametrize("refuse", [230001, -1])
@pytest.mark.usefixtures("assistant_master")
async def test_a_mark_feishu_refuses_to_lift_is_kept_along_with_the_refreshed_token(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    refuse: int,
) -> None:
    """撤不掉的留着下次再试，这一轮照样算做完；这次换到的新令牌要存下来，旧的已经作废。"""
    feishu = Reactions(monkeypatch, refuse=refuse)
    task, grant, mark = await _marked_turn(db_session, expires=-timedelta(hours=1))
    done, _ = await run_platform_turn(db_engine, db_session, task, Handover())
    assert done.status == "succeeded"
    assert [bearer for _, _, bearer in feishu.lifted] == ["Bearer u-access-2"]
    await db_session.refresh(mark)
    await db_session.refresh(grant)
    assert grant.status == "connected" and grant.token_enc
    aad = personal._aad(grant, "token_enc")
    assert json.loads(CIPHER.decrypt(grant.token_enc, aad))["refresh_token"] == "u-refresh-2"
