"""一轮做到一半被打断时给用户的收尾说明：各处同一个句式，下一步和实际接不接得上一致。

句式是「发生了什么 + 已完成的内容在哪 + 下一步」。运行时有过输出的，会话里记着做到了哪，
下一步统一是回复「继续」；一点输出都没有的，会话里可能连这条消息都没有，统一请对方重新发送。
"""

import uuid
from types import SimpleNamespace as NS

import pytest

from coreman.core.chat import liveness
from coreman.core.i18n.messages import MESSAGES, msg
from coreman.core.relay.client import RelayInterruptedError
from coreman.runtime.worker.background import BackgroundPusher
from coreman.runtime.worker.chat_handler import ChatTaskHandler, Outcome, Verdict

LOCALES = ["zh", "ja"]


def _classify(text: str, out: Outcome, *, locale: str = "zh", elapsed: float = 7200.0) -> Verdict:
    """分类只看 Outcome 与已经写出的正文；硬超时的时长从看护器计时的起点算。"""
    pre = NS(
        writer=NS(pending_text=text),
        session_url="http://fake/s",
        relay=NS(name="test"),
        relay_label="test",
        supervisor=NS(started_at=0.0),
    )
    ctx = NS(locale=locale, redact=lambda value: value, clock=lambda: elapsed)
    return ChatTaskHandler()._classify(ctx, pre, out)


@pytest.mark.parametrize("locale", LOCALES)
def test_closing_is_what_happened_then_where_then_next_step(locale: str) -> None:
    what, kept = msg("interrupt_worker_lost", locale), msg("interrupt_kept_above", locale)
    resume, resend = msg("interrupt_continue", locale), msg("interrupt_resend", locale)
    closing = liveness.interrupt_closing
    assert closing(
        "interrupt_worker_lost", locale, resumable=True, kept="interrupt_kept_above"
    ) == (what + kept + resume)
    assert closing("interrupt_worker_lost", locale, resumable=True) == what + resume
    # 接不上的不说「继续」，也没有「保留在上面」可言。
    assert closing(
        "interrupt_worker_lost", locale, resumable=False, kept="interrupt_kept_above"
    ) == (what + resend)


@pytest.mark.parametrize("locale", LOCALES)
def test_interrupted_run_with_output_says_reply_continue(locale: str) -> None:
    out = Outcome(
        saw_event=True,
        text_events=1,
        error=RelayInterruptedError("运行时中断: execution_failed", code="execution_failed"),
    )
    verdict = _classify("写到一半", out, locale=locale)
    assert (verdict.log_status, verdict.task_status) == ("error", "failed")
    assert verdict.error_code == "run_interrupted"
    assert verdict.final_text == (
        msg("interrupt_run", locale, relay="test")
        + msg("interrupt_kept_partial", locale)
        + msg("interrupt_continue", locale)
        + msg("interrupt_run_repeat", locale)
    )
    # 这条分支的终稿不带已经流出的正文，所以不能说「保留在上面」。
    assert "写到一半" not in verdict.final_text
    assert msg("interrupt_kept_above", locale) not in verdict.final_text


@pytest.mark.parametrize("locale", LOCALES)
def test_interrupted_run_without_any_output_asks_to_resend(locale: str) -> None:
    out = Outcome(
        error=RelayInterruptedError("运行时中断: connection_lost", code="connection_lost")
    )
    verdict = _classify("", out, locale=locale)
    assert verdict.error_code == "run_interrupted"
    assert verdict.final_text == (
        msg("interrupt_run", locale, relay="test")
        + msg("interrupt_resend", locale)
        + msg("interrupt_run_repeat", locale)
    )
    assert msg("interrupt_continue", locale) not in verdict.final_text


@pytest.mark.parametrize("locale", LOCALES)
def test_stuck_turn_keeps_the_text_and_says_reply_continue(locale: str) -> None:
    out = Outcome(saw_event=True, tool_events=1, cancelled=True, reason="stuck_timeout")
    what = msg("interrupt_stuck", locale, minutes=liveness.STUCK_STOP_SECONDS // 60)
    resume = msg("interrupt_continue", locale)
    verdict = _classify("写到一半\n", out, locale=locale)
    assert (verdict.log_status, verdict.task_status) == ("timeout", "timed_out")
    assert verdict.error_code == "stuck_timeout"
    assert verdict.final_text == f"写到一半\n\n{what}{msg('interrupt_kept_above', locale)}{resume}"
    # 只调过工具、没写正文：没有「保留在上面」那一句，下一步照旧。
    assert _classify("", out, locale=locale).final_text == what + resume


@pytest.mark.parametrize("locale", LOCALES)
def test_hard_timeout_puts_the_notice_after_the_text_with_the_elapsed_time(locale: str) -> None:
    out = Outcome(saw_event=True, text_events=1, cancelled=True, reason="hard_ttl")
    verdict = _classify("写到一半", out, locale=locale, elapsed=7260.0)
    assert (verdict.log_status, verdict.task_status) == ("timeout", "timed_out")
    assert verdict.error_code == "hard_ttl"
    assert verdict.final_text == (
        "写到一半\n\n"
        + msg("interrupt_hard_ttl", locale, minutes=121)
        + msg("interrupt_kept_above", locale)
        + msg("interrupt_continue", locale)
    )


@pytest.mark.parametrize("locale", LOCALES)
def test_hard_timeout_without_text_still_says_what_to_do(locale: str) -> None:
    what = msg("interrupt_hard_ttl", locale, minutes=120)
    ran = Outcome(saw_event=True, tool_events=3, cancelled=True, reason="hard_ttl")
    assert _classify("", ran, locale=locale).final_text == what + msg("interrupt_continue", locale)
    # 到点时运行时还没有任何输出（如卡在下载附件）：会话里没有这条消息，请对方重发。
    silent = Outcome(cancelled=True, reason="hard_ttl")
    assert _classify("", silent, locale=locale).final_text == what + msg("interrupt_resend", locale)


def test_other_cancellations_do_not_promise_that_continue_works() -> None:
    """重置会话、接口取消这类被取消的轮次：会话可能已经换新，不能说回复「继续」。"""
    out = Outcome(saw_event=True, text_events=1, cancelled=True, reason="api_cancel")
    verdict = _classify("写到一半", out)
    assert (verdict.task_status, verdict.error_code) == ("cancelled", "api_cancel")
    assert verdict.final_text == "写到一半"
    assert msg("interrupt_continue") not in _classify("", out).final_text


@pytest.mark.parametrize("locale", LOCALES)
def test_hard_timeout_push_says_how_long_it_ran_and_what_to_do(locale: str) -> None:
    pusher = BackgroundPusher(
        task_id=7,
        bot_id=uuid.uuid4(),
        platform="wecom",
        chat_id="zs",
        verbosity_level=4,
        session_url="http://r/session/1",
        locale=locale,
    )
    what = msg("interrupt_hard_ttl", locale, minutes=120)
    link = msg("session_link_suffix", locale, url="http://r/session/1")
    assert pusher.expired_message(120, resumable=True) == msg(
        "bg_ttl_expired", locale, notice=what + msg("interrupt_continue", locale), link=link
    )
    assert pusher.expired_message(120, resumable=False) == msg(
        "bg_ttl_expired", locale, notice=what + msg("interrupt_resend", locale), link=link
    )


def test_group_mention_points_at_the_card_instead_of_its_own_next_step() -> None:
    """群里 @ 提问人的那一句只提醒：内容在哪、下一步怎么做，以卡片上的收尾说明为准。"""
    notice = liveness.interrupt_notice(liveness.REASON_HARD_TTL)
    assert notice == msg("interrupt_group_notice", reason=liveness.REASON_HARD_TTL)
    assert liveness.REASON_HARD_TTL in notice
    assert "再发一次" not in notice and "留在卡片里" not in notice


@pytest.mark.parametrize("locale", LOCALES)
@pytest.mark.parametrize(
    "key",
    [
        "background_stopped_notice",
        "background_switched_notice",
        "background_expired_notice",
        "background_lost_notice",
    ],
)
def test_stopped_background_work_uses_the_same_next_step_sentence(locale: str, key: str) -> None:
    assert MESSAGES[locale][key].endswith(msg("interrupt_continue", locale))
