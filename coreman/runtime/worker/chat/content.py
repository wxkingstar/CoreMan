"""组装内容阶段：开流之后下载媒体、拼 content parts；拿不到就把这一轮就地结掉。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from coreman.core.bus import tasks
from coreman.core.chat import chat_logs
from coreman.core.chat.content import BuiltContent, ContentBuilder
from coreman.core.db import outage
from coreman.core.i18n.messages import msg
from coreman.core.prompting import (
    sanitize_parts,
    sanitize_user_input,
)
from coreman.core.wecom.media import MediaFetcher
from coreman.core.work_tasks import recover
from coreman.runtime.worker.chat import lead_in, queued_batch
from coreman.runtime.worker.chat.base import ChatStageBase
from coreman.runtime.worker.chat.models import Outcome, Prepared, Verdict
from coreman.runtime.worker.chat.records import log_entry, recorded
from coreman.runtime.worker.context import TaskContext


def _with_recall(parts: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """原任务的说明接在引用内容后面；没有引用块（父消息没读到）就单独作为一段文字。"""
    if any(p.get("type") == "quote" for p in parts):
        return [
            {**p, "text": f"{p.get('text') or ''}\n\n{text}".strip()}
            if p.get("type") == "quote"
            else p
            for p in parts
        ]
    return [*parts, {"type": "text", "text": text}]


@dataclass(frozen=True)
class Sources:
    """一条消息要交给 `ContentBuilder` 的东西：补过引用、附件的 parts 和文字，下载用的客户端。"""

    parts: list[dict[str, Any]]
    text: str
    fetcher: MediaFetcher
    # 自己临时建的那份自己收；WorkerService 传下来的那份归它管，不能在这里关。
    owned: bool


async def _recall(ctx: TaskContext, pre: Prepared, parent_id: str) -> Any:
    """私聊里引用了业务系统 API 任务推来的消息：把原任务带进这一轮（同一会话只带一次）。"""
    from coreman.core.api_tasks import recall
    from coreman.core.timeutils import utcnow

    async with ctx.session_factory() as session:
        found = await recall.recall(
            session,
            bot_id=pre.intake.bot.id,
            chat_id=pre.intake.chat_id,
            user_id=pre.intake.speaker.user_id,
            parent_id=parent_id,
            session_key=pre.intake.session_key,
            relay_session_id=pre.info.relay_session_id,
            cipher=ctx.cipher,
            base_url=ctx.public_base_url,
            now=utcnow(),
            store=ctx.tmp_store,
        )
        await session.commit()
    return found


async def gather(ctx: TaskContext, pre: Prepared, parts: list[dict[str, Any]]) -> Sources:
    """补上引用的内容、先发的附件和被引用的业务系统任务。中途插话的那条消息也走这里（见
    `steering`），所以只看 `pre.intake` 里的消息。"""
    reply_context = pre.intake.inbound.reply_context
    parent_id = reply_context.get("parent_id")
    has_parent = "parent_id" in reply_context and parent_id is not None and parent_id != ""
    # Resuming after a colleague's reply: its attachments live on that reply message, and
    # the origin text is already inside the prepared JSON, so the origin quote is not re-read.
    media_message_id = ctx.task.payload.get("human_reply_message_id")
    # 合并转发、用户发的卡片、表情包、视频等：网关不解析，这里按引用同一套渲染读成文字。
    self_render = reply_context.get("self_render")
    if pre.intake.bot.platform == "feishu" and self_render and not media_message_id:
        parent_id, has_parent = self_render, True
    if pre.intake.bot.platform == "feishu" and has_parent and not media_message_id:
        from coreman.runtime.worker.chat.feishu_quote import enrich

        async with ctx.session_factory() as session:
            enriched = await enrich(
                session,
                bot=pre.intake.bot,
                cipher=ctx.cipher,
                chat_id=pre.intake.chat_id,
                parent_id=parent_id,
                parts=parts,
                text=pre.intake.text,
            )
        parts, enriched_text = enriched.parts, enriched.text
        if self_render:
            # 不是引用别人的话，是这条消息本身：前缀换成「发来的消息」。
            parts = [{**p, "self": True} if p.get("type") == "quote" else p for p in parts]
        quoted_message_id = enriched.media_message_id
    else:
        enriched_text, quoted_message_id = pre.intake.text, None
    lead_in_ids: set[str] = set()
    if (
        not media_message_id
        and not ctx.task.payload.get("api_client")
        and lead_in.wants_lead_in(pre.intake.inbound, parts)
    ):
        # 飞书里文件不能和 @ 发在同一条：先发的附件消息带进这一轮。
        async with ctx.session_factory() as session:
            found = await lead_in.find(session, pre.intake.inbound)
        if found:
            ctx.log.info("lead_in_attachments", count=len(found))
            lead_in_ids = {str(p["ref"]["message_id"]) for p in found}
            parts = [
                *parts,
                {"type": "text", "text": msg("lead_in_attachments", ctx.locale)},
                *found,
            ]
    recalled = (
        await _recall(ctx, pre, parent_id)
        if pre.intake.bot.platform == "feishu"
        and pre.intake.private
        and has_parent
        and not self_render
        and not media_message_id
        and isinstance(parent_id, str)
        else None
    )
    # 上次断开前中途插进来的附件（见 `queued_batch.apply`）：也在各自的消息上。
    merged = ctx.task.payload.get(queued_batch.MERGED) or []
    lead_in_ids |= {
        str((p.get("ref") or {}).get("message_id") or "")
        for entry in merged
        for p in entry.get("media") or []
    } - {""}
    if recalled is not None:
        parts = _with_recall(parts, recalled.text) + recalled.parts
    if (
        pre.intake.bot.platform == "feishu"
        and pre.intake.chat_type == "group"
        and not pre.intake.private
    ):
        from coreman.runtime.worker.chat.feishu_docs import remember_links

        async with ctx.session_factory() as session:
            await remember_links(session, ctx.task.id, enriched_text, parts)
            await session.commit()

    fetcher: MediaFetcher
    owned = pre.intake.bot.platform == "feishu" or ctx.media_fetcher is None
    if ctx.task.payload.get("api_client") and ctx.task.payload.get("api_task_id"):
        # 业务系统发起的任务：图片是它上传的，从上传记录里取，不找飞书要。
        from coreman.core.api_tasks.uploads import UploadFetcher

        fetcher = UploadFetcher(  # type: ignore[assignment]
            ctx.session_factory, str(ctx.task.payload["api_task_id"])
        )
    elif pre.intake.bot.platform == "feishu":
        from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json
        from coreman.core.platforms.feishu import FeishuClient
        from coreman.core.platforms.feishu_media import FeishuMediaFetcher

        credentials = decrypt_json(ctx.cipher, pre.intake.bot.credentials_enc, CREDENTIALS_AAD)
        fetcher = FeishuMediaFetcher(
            FeishuClient(credentials.get("app_id", ""), credentials.get("app_secret", "")),
            message_id=media_message_id or pre.intake.inbound.platform_msg_id,
            quoted_message_id=quoted_message_id,
            extra_message_ids=lead_in_ids,
        )
    else:
        fetcher = ctx.media_fetcher or MediaFetcher()

    if recalled is not None and recalled.parts:
        # 带进来的原任务图片从上传记录取，其余照旧找平台下载。
        from coreman.core.api_tasks.recall import RecallFetcher

        fetcher = RecallFetcher(fetcher, ctx.session_factory)  # type: ignore[assignment]
    return Sources(parts, enriched_text, fetcher, owned)


class ContentStage(ChatStageBase):
    """组装发给模型的内容。"""

    @staticmethod
    def _user_content(built: BuiltContent) -> str | list[dict[str, Any]]:
        """纯文本保持字符串（与既有的纯文本请求体一致），含媒体才用 content parts。"""
        if all(p.get("type") == "text" for p in built.parts):
            return sanitize_user_input("\n".join(str(p["text"]) for p in built.parts))
        return sanitize_parts(built.parts)

    async def _build_content(
        self, ctx: TaskContext, pre: Prepared, parts: list[dict[str, Any]]
    ) -> BuiltContent | None:
        """开流之后再下载：提示行要写进思考区给用户看，流不存在就没处写。

        返回 None = 这一轮到此为止（已经回过用户、结过任务、落过日志）。媒体下载失败记
        失败任务；「暂不支持」与「语音没转写出来」沿用既有口径：答过了就算这轮答完了。
        """
        sources = await gather(ctx, pre, parts)
        fetcher = sources.fetcher

        async def on_hint(text: str) -> None:
            # 一有提示就刷出去：攒到 build 之后再写，用户在下载那十几秒里只能看到空白。
            pre.writer.set_thinking_line(text)
            await pre.writer.flush(force=True)

        try:
            transcriber = ctx.transcriber if pre.intake.bot.platform == "feishu" else None
            builder = ContentBuilder(
                fetcher,
                locale=ctx.locale,
                platform=pre.intake.bot.platform,
                on_hint=on_hint,
                transcriber=transcriber,
            )
            build_task = asyncio.create_task(builder.build(sources.parts, text=sources.text))
            stopping = asyncio.create_task(ctx.cancel_event.wait())
            try:
                while True:
                    ready, _ = await asyncio.wait(
                        {build_task, stopping},
                        timeout=self.TICK_SECONDS,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    reason = (
                        (ctx.cancel_reason or "cancelled") if ctx.cancel_event.is_set() else None
                    )
                    if not reason and await pre.supervisor.tick(ctx.clock()) == "expired":
                        reason = "hard_ttl"
                    if reason:
                        build_task.cancel()
                        await asyncio.gather(build_task, return_exceptions=True)
                        await self._finalize(ctx, pre, Outcome(cancelled=True, reason=reason))
                        return None
                    if build_task in ready:
                        built = build_task.result()
                        break
            finally:
                build_task.cancel()
                stopping.cancel()
                await asyncio.gather(build_task, stopping, return_exceptions=True)
        finally:
            if sources.owned:
                await fetcher.aclose()
        if built.failed is None:
            if pre.intake.bot.platform == "feishu" and built.message_type == "voice":
                # 先把听到的话写在回复最前面：识别错了一眼就能看出来。
                heard = msg("voice_heard", ctx.locale, text=built.text.replace("\n", " "))
                pre.writer.add_text(f"<font color='grey'>{heard}</font>\n\n")
                await pre.writer.flush(force=True)
            return built
        ctx.log.info("content_rejected", code=built.failed_code, message_type=built.message_type)
        failed = built.failed_code == "media_failed"
        # 凑一份与 `_finalize` 同构的判定，收尾三件事（抢终态、送终稿、落日志）才好照它的
        # 规矩来：媒体下载失败记失败任务，「暂不支持」与「语音没转写出来」沿用既有口径。
        verdict = Verdict(
            "error" if failed else "success",
            "failed" if failed else "succeeded",
            "media_failed" if failed else None,
            built.failed if failed else None,
            built.failed,
        )
        entry = log_entry(
            ctx,
            pre.intake,
            status=verdict.log_status,
            relay_session_id=pre.info.relay_session_id,
            response_content=verdict.final_text,
            error_code=verdict.error_code,
            error_message=verdict.error_message,
            content=built,
        )
        reason, committing = built.failed, False

        async def record() -> tuple[bool, bool]:
            """记终态；返回是不是这一轮写的、对话记录写成了没有。"""
            nonlocal committing
            async with ctx.session_factory() as session:
                turn = await tasks.get(session, ctx.task.id)
                if committing and turn is not None and recorded(turn, verdict):
                    # 上一遍提交时断开、其实已经写进去了。
                    return True, True
                owned = await tasks.finish(
                    session,
                    ctx.task.id,
                    status=verdict.task_status,
                    error_code=verdict.error_code,
                    error_message=verdict.error_message,
                    only_active=True,
                    bot_id=ctx.task.bot_id,
                )
                logged = owned and await chat_logs.finish_turn(session, entry)
                if owned and (turn := await tasks.get(session, ctx.task.id)) is not None:
                    # 任务会话的一轮：附件没取到的过一会儿重来，看不了的停下等人。
                    await recover.lost(
                        session,
                        turn,
                        error_code=built.failed_code,
                        reason=reason,
                        now=datetime.now(UTC),
                        base_url=ctx.public_base_url,
                    )
                committing = owned
                await session.commit()
            return owned, logged

        owned, logged = await outage.settle(record, what="content_rejected")
        if not owned:
            # reaper 已经替这一轮收过尾、也告诉过用户了，再改终稿、再补日志只会自相矛盾。
            ctx.log.warning("task_already_finalized", status=verdict.task_status)
            return None
        if not logged:
            ctx.chat_logs.submit_finish(entry)
        pre.writer.thinking.add_end(msg("thinking_end", ctx.locale))
        done = await pre.writer.complete(verdict.final_text)
        # 下载几十兆要十几秒，这期间网关多半已经排空过这条流：那时没人再跟流，终稿得自己推。
        await self._push_if_proactive(ctx, pre, verdict, done, plain=True)
        return None
