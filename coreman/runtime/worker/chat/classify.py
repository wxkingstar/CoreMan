"""分类阶段：只看 Outcome 决定 chat_logs / tasks 状态与给用户的终稿。"""

from __future__ import annotations

from dataclasses import replace

from coreman.core.api_tasks.service import SILENT_ASK_CODE, SILENT_ASK_MESSAGE, SILENT_KEY
from coreman.core.bus import tasks
from coreman.core.chat.rate_limit import (
    RATE_LIMITED_CODE,
    RATE_LIMITED_MESSAGE,
    ends_with_rate_limit,
    is_rate_limited,
)
from coreman.core.db import outage
from coreman.core.i18n.messages import msg
from coreman.core.relay.client import (
    CREDENTIAL_EXPIRING,
    IncompleteResultError,
    RelayBusyError,
    RelayError,
    RelayInterruptedError,
    WorkspacePrepareError,
)
from coreman.core.relay.refusal import MODEL_REFUSED_CODE, MODEL_REFUSED_MESSAGE
from coreman.core.runtime_nodes.transport import NODE_DRAINING
from coreman.core.wecom.cards import question_brief
from coreman.runtime.worker.chat.base import ChatStageBase
from coreman.runtime.worker.chat.models import Outcome, Prepared, Verdict
from coreman.runtime.worker.context import TaskContext


class ClassifyStage(ChatStageBase):
    """流结束分类。"""

    def _classify(self, ctx: TaskContext, pre: Prepared, out: Outcome) -> Verdict:
        """流结束分类，并在这唯一的产出口过一遍出站密钥闸门。

        终稿会沿四条路出去：`writer.complete`、超时看护的完成/终止通知、`_push_if_proactive`
        的主动推送，以及 `chat_logs`。在这里过闸比在每条路上各加一次可靠——漏掉任何一条，
        一枚还活着的令牌就进了聊天记录。
        """
        verdict = self._classify_outcome(ctx, pre, out)
        if (
            is_rate_limited(verdict.final_text)
            if verdict.log_status == "error"
            else verdict.log_status == "success" and ends_with_rate_limit(verdict.final_text)
        ):
            # 终稿是「额度用完」的告示，不是这一轮该有的结果：按失败收尾，不配完成标记。
            # 驱动按正文回传（成功）和按出错回传的都走到这里，各类轮次不用各自再认一遍。
            # 成功的回答只看末尾：额度告示是运行时的最后一句，正文中间引用这句话不算。
            verdict = Verdict(
                "error",
                "failed",
                RATE_LIMITED_CODE,
                RATE_LIMITED_MESSAGE,
                verdict.final_text.removesuffix(msg("done_suffix", ctx.locale)),
            )
        if verdict.log_status == "ask_user" and ctx.task.payload.get(SILENT_KEY):
            # 静默执行的业务系统任务没有人能答题：不进 waiting_user、不开选择卡，按失败结束，
            # 题面留在回复里交给业务系统。
            verdict = replace(
                verdict,
                log_status="error",
                task_status="failed",
                error_code=SILENT_ASK_CODE,
                error_message=SILENT_ASK_MESSAGE,
            )
        return replace(verdict, final_text=ctx.redact(verdict.final_text) or "")

    def _classify_outcome(self, ctx: TaskContext, pre: Prepared, out: Outcome) -> Verdict:
        """流结束分类。

        relay 自带的错误与零事件流排在通用异常之前：驱动回错后不补 finish chunk、或整条流
        一个事件都没有时，客户端抛的是「未确认终态」，这时要按 relay 的原话 / 空回复分类，
        不能落成一句通用的「连接出现错误」，把原因文本和会话链接一起丢掉。
        """
        locale, text, url = ctx.locale, pre.writer.pending_text, pre.session_url
        if out.cancelled:
            return self._cancelled(ctx, pre, out, text)
        if out.collaboration_handoff:
            return Verdict("success", "succeeded", None, None, "")
        if out.refused:
            # 报错原文换成说得清的一句；拒答之前已经写出的部分照留。
            kept = text.replace(out.relay_error_text.strip(), "").strip()
            notice = msg("model_refused", locale)
            return Verdict(
                "error",
                "failed",
                MODEL_REFUSED_CODE,
                MODEL_REFUSED_MESSAGE,
                f"{kept}\n\n{notice}" if kept else notice,
            )
        if out.relay_error:
            return Verdict(
                "error",
                "failed",
                "x_relay_error",
                "运行时以正文回传了错误",
                text or msg("relay_error_text", locale),
            )
        unconfirmed = isinstance(out.error, IncompleteResultError)
        if (out.error is None or unconfirmed) and not out.ask_user and out.counted == 0:
            return Verdict(
                "error",
                "failed",
                "empty_stream",
                "运行时未返回任何事件",
                msg("empty_stream", locale, url=url),
            )
        if unconfirmed:
            return self._incomplete(ctx, pre, text)
        if isinstance(out.error, RelayBusyError):
            # 节点满载排队超时：还没开始执行，告诉用户是「忙」而不是「连接出错」。
            return Verdict(
                "error",
                "failed",
                "runtime_busy",
                f"RelayBusyError: {out.error}",
                msg("runtime_busy", locale, relay=pre.relay_label or pre.relay.name),
            )
        if isinstance(out.error, WorkspacePrepareError):
            # 节点没能准备好会话的工作目录：这一轮没开始，重试也是同样的结果，写明原因。
            return Verdict(
                "error",
                "failed",
                "workspace_prepare_failed",
                f"WorkspacePrepareError: {out.error}",
                msg(
                    "workspace_prepare_failed",
                    locale,
                    relay=pre.relay_label or pre.relay.name,
                    reason=str(out.error),
                ),
            )
        if isinstance(out.error, RelayInterruptedError):
            detail = msg("runtime_control_lost", locale) if out.error.code == "control_lost" else ""
            error_message = f"RelayInterruptedError: {out.error}"
            # 终稿不带已经流出的正文，所以说的是「修改可能保留了一部分」，不是「保留在上面」。
            final_text = self._interrupted(
                ctx,
                out,
                "interrupt_run",
                kept="interrupt_kept_partial",
                relay=pre.relay_label or pre.relay.name,
            ) + msg("interrupt_run_repeat", locale)
            if detail:
                error_message += f"; {detail}"
            return Verdict(
                "error",
                "failed",
                "run_interrupted",
                error_message,
                final_text,
            )
        if out.error is not None and outage.unavailable(out.error):
            # 平台的库连不上超过了等待上限：不是运行时的问题，别让用户去查节点。
            return Verdict(
                "error",
                "failed",
                outage.ERROR_CODE,
                f"{type(out.error).__name__}: {out.error}",
                msg("task_db_unavailable", locale, task_id=ctx.task.id),
            )
        if out.error is not None:
            name = type(out.error).__name__
            key = "relay_error"
            if isinstance(out.error, RelayError) and out.error.unavailable:
                # 节点离线、停用、在排空，或在换登录令牌：说清是哪一种，别笼统说「连接出错」。
                # 只换给用户看的这一句；错误码和原因照旧记，按它们做的重试与健康判断不变。
                key = {
                    NODE_DRAINING: "runtime_draining",
                    CREDENTIAL_EXPIRING: "credential_expiring",
                }.get(out.error.unavailable, "runtime_offline")
            return Verdict(
                "error",
                "failed",
                name,
                f"{name}: {out.error}",
                msg(key, locale, relay=pre.relay_label or pre.relay.name),
            )
        if out.ask_user:
            if not out.questions:
                # 问卷解析出来是空的：这一轮什么也问不出来，按失败收尾让用户换个说法。
                return Verdict(
                    "error",
                    "failed",
                    "ask_user_invalid",
                    "AskUserQuestion 参数无效",
                    text
                    + msg("ask_user_invalid", locale)
                    + msg("session_link_suffix", locale, url=url),
                )
            brief = question_brief(
                out.questions[0], index=0, total=len(out.questions), locale=locale
            )
            # 终稿带上首题的完整说明：卡片上的选项被截到 11 个字，只看卡片选不明白。
            return Verdict(
                "ask_user", "succeeded", None, None, f"{text}\n\n{brief}" if text else brief
            )
        if out.finish_reason not in {"stop", "end_turn", "completed"}:
            return self._incomplete(ctx, pre, text)
        if out.background and not out.live_joined:
            # 主回合结束、后台任务还在跑：不配 ✅，写明后台在做、做完逐条回复。
            from coreman.core.chat import background_runs

            n = len(background_runs.running(out.background_tasks))
            return Verdict(
                "success",
                "succeeded",
                None,
                None,
                text + msg("background_started_suffix", locale, n=n),
            )
        # 本人接着发的一轮、后台还有任务在跑：这一轮答完了，事情还没做完，不配 ✅。
        still_running = self._live_running_suffix(pre, out, locale)
        if out.live_joined:
            # 驱动在这条流里报了后台任务在这一轮里完成：CLI 多半把完成通知并进了这一轮（也可能
            # 另起一轮，由观察任务单独发），所以只说「可能」。
            from coreman.core.chat import background_runs

            merged = background_runs.finished_since(out.live_join_tasks, out.background_tasks)
            if merged and out.text_events:
                which = "、".join(background_runs.number(i) for i, _ in merged)
                note = msg("live_merged_note", locale, which=which)
                return Verdict(
                    "success",
                    "succeeded",
                    None,
                    None,
                    text + note + (still_running or msg("done_suffix", locale)),
                )
        if out.text_events == 0:
            body = (
                msg("no_text_with_tools", locale, n=out.tool_events, url=url)
                if out.tool_events
                else self._empty_success_text(ctx)
            )
            return Verdict("success", "succeeded", None, None, text + body + still_running)
        return Verdict(
            "success",
            "succeeded",
            None,
            None,
            text + (still_running or msg("done_suffix", locale)),
        )

    def _live_running_suffix(self, pre: Prepared, out: Outcome, locale: str) -> str:
        """本人接着发的一轮收尾时后台还在跑的项：写明还有几项、做完回复在哪条消息下。

        没有在跑的（不是这类轮次，或后台任务都在这一轮里结束了）返回空串，照常收尾。
        """
        if not out.live_joined:
            return ""
        from coreman.core.chat import background_runs

        n = len(background_runs.running(out.background_tasks))
        if not n:
            return ""
        if pre.live_origin:
            return msg("live_running_suffix", locale, n=n, origin=pre.live_origin)
        return msg("live_running_suffix_plain", locale, n=n)

    def _incomplete(self, ctx: TaskContext, pre: Prepared, text: str) -> Verdict:
        """没拿到确认终态：已经流出的正文照留（驱动常把失败原因写在里面），后面接一句错误说明。"""
        notice = msg("relay_error", ctx.locale, relay=pre.relay_label or pre.relay.name)
        return Verdict(
            "error",
            "failed",
            "incomplete_result",
            "未确认执行完成",
            f"{text.rstrip()}\n\n{notice}" if text.strip() else notice,
        )

    def _empty_success_text(self, ctx: TaskContext) -> str:
        """一个字也没说、一个工具也没调，却是正常收尾时给用户的交代。"""
        return msg("no_text_no_tools", ctx.locale)

    def _interrupted(
        self,
        ctx: TaskContext,
        out: Outcome,
        what: str,
        *,
        kept: str | None = None,
        **params: object,
    ) -> str:
        """被打断的轮次的收尾说明：运行时这一轮有过输出才说回复「继续」，否则请对方重发。"""
        from coreman.core.chat.liveness import interrupt_closing

        return interrupt_closing(what, ctx.locale, resumable=out.saw_event, kept=kept, **params)

    def _cancelled(self, ctx: TaskContext, pre: Prepared, out: Outcome, text: str) -> Verdict:
        reason = out.reason
        kept = "interrupt_kept_above" if text.strip() else None
        if reason == "collaboration_budget_exhausted":
            notice = "本轮调用已达到安全上限，为避免重复消耗已停止。尚未确认任务完成。"
            return Verdict(
                "stopped",
                "cancelled",
                reason,
                "协作调用达到安全上限",
                # 已经写出的进度照留，群里才看得出停在哪一步。
                f"{text.rstrip()}\n\n{notice}" if text.strip() else notice,
            )
        if reason == "stuck_timeout":
            from coreman.core.chat.liveness import STUCK_STOP_SECONDS

            notice = self._interrupted(
                ctx, out, "interrupt_stuck", kept=kept, minutes=STUCK_STOP_SECONDS // 60
            )
            return Verdict(
                "timeout",
                "timed_out",
                "stuck_timeout",
                "长时间没有动静，已自动停止",
                f"{text.rstrip()}\n\n{notice}" if text.strip() else notice,
            )
        if reason == "hard_ttl":
            # 运行了多久从看护器计时的起点算，和它判到点用的是同一个起点。
            minutes = int(ctx.clock() - pre.supervisor.started_at) // 60
            notice = self._interrupted(ctx, out, "interrupt_hard_ttl", kept=kept, minutes=minutes)
            return Verdict(
                "timeout",
                # 硬 TTL 是平台主动掐的超时，任务态要与「用户取消」分开，运营才看得出差别。
                "timed_out",
                "hard_ttl",
                "任务被取消（超时）",
                f"{text.rstrip()}\n\n{notice}" if text.strip() else notice,
            )
        if reason == "user_stop":
            return Verdict(
                "stopped",
                "cancelled",
                "user_stop",
                "用户主动停止",
                text + msg("task_stopped_suffix", ctx.locale),
            )
        if reason == "superseded":
            return Verdict(
                "stopped",
                "cancelled",
                "superseded",
                "已被新消息替代",
                text + msg("superseded_suffix", ctx.locale),
            )
        code, said = tasks.cancel_outcome(reason)
        if said:
            # 原因是写给人看的一句话（牵头方取消、上级任务结束、有人叫停）：是有人停的，不是超时。
            return Verdict("stopped", "cancelled", code, said, text or said)
        return Verdict(
            "timeout",
            "cancelled",
            code,
            "任务被取消（超时）",
            text or msg("worker_lost", ctx.locale),
        )
