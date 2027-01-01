"""定时任务：独立 Relay 会话、执行者当前授权、原子留痕与结果入队。"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core import workspace_files
from coreman.core.assistants.records import is_assistant
from coreman.core.auth.system_access import build_system_access, mcp_runtime_supported
from coreman.core.auth.token_issues import record_issues
from coreman.core.bots import auto_switch, auto_switch_act
from coreman.core.bus import tasks
from coreman.core.chat import chat_logs
from coreman.core.chat import human_collaboration as human
from coreman.core.chat.bot_collaboration import issue_capability
from coreman.core.chat.chat_logs import ChatLogEntry
from coreman.core.chat.collaboration_tools import CRON_POLICY
from coreman.core.chat.rate_limit import (
    RATE_LIMITED_CODE,
    RATE_LIMITED_MESSAGE,
    ends_with_rate_limit,
    is_rate_limited,
)
from coreman.core.chat.redaction import collect_secrets
from coreman.core.cloud_proxy import resume as approval_resume
from coreman.core.cron import outcome, quiet
from coreman.core.cron.access import require_operator
from coreman.core.cron.delivery import enqueue_result
from coreman.core.cron.precheck import PrecheckError, PrecheckResult, run_precheck_in_thread
from coreman.core.db import outage
from coreman.core.db.models import (
    CHAT_LOG_RUNNING,
    Bot,
    CronJob,
    CronRun,
    FeishuPersonalGrant,
    HumanCollaboration,
    RelayServer,
    RuntimeNode,
    Task,
    User,
    WecomPersonalBinding,
)
from coreman.core.db.models.cloud_proxy import CloudPendingApproval
from coreman.core.errors import ApiError
from coreman.core.feishu_personal import policy
from coreman.core.i18n.messages import msg
from coreman.core.knowledge import mcp_pool, memory
from coreman.core.knowledge.installation import effective_env
from coreman.core.personal_schedules import require_personal
from coreman.core.pricing import estimate
from coreman.core.prompting import (
    build_env,
    build_system_prompt,
    build_turn_context,
    identity_tag,
    load_segments,
    sanitize_user_input,
)
from coreman.core.prompting.rich_cards import rich_cards_prompt, with_reply_images
from coreman.core.relay.accounts import active_seat, note_limit_hit
from coreman.core.relay.client import ChatRequest, IncompleteResultError, RelayError
from coreman.core.relay.custom_providers import (
    CustomProviderError,
    is_ext_model,
    resolve_provider_config,
)
from coreman.core.relay.models import backend_of
from coreman.core.relay.sse import (
    ActualModelEvent,
    AskUserQuestionEvent,
    FinishEvent,
    ImageDelta,
    McpStatusEvent,
    RelayErrorEvent,
    RuntimeObservationEvent,
    SseEvent,
    TextDelta,
    ToolUseStart,
    UsageEvent,
    paragraph_gap,
)
from coreman.core.runtime_nodes import dev_preview
from coreman.core.settings_schema import normalized_context_limit
from coreman.core.systems_catalog import confirm as systems_confirm
from coreman.core.systems_catalog import policy as catalog_policy
from coreman.core.timeutils import parse_ts, utcnow
from coreman.core.wecom_personal import policy as wecom_policy
from coreman.runtime.worker.chat.capacity import SWITCHES_KEY, WAIT_SINCE_KEY
from coreman.runtime.worker.chat.personal import feishu_guidance
from coreman.runtime.worker.chat.reply_images import ReplyImages
from coreman.runtime.worker.chat.wecom_personal import guidance as wecom_guidance
from coreman.runtime.worker.context import TaskContext
from coreman.runtime.worker.mcp_status import log_mcp_status

# 结果正文上限（字符）：超出只保留前面这些并附截断提示，任务照常算成功。它同时约束
# cron_runs.reply 的大小；各投递渠道另按自己的分片与条数上限再截一次（见 cron.delivery）。
RESULT_MAX_CHARS = 100_000


class CronStreamError(ValueError):
    """这一轮没有拿到可交付的结果。

    `code` 进 error_code 与统计口径；`detail` 是给人看的原因（relay 回传的原话）；`partial`、
    `usage`、`tools` 是失败前已经拿到的部分，照样留进执行记录。
    """

    def __init__(
        self,
        code: str,
        detail: str | None = None,
        partial: str = "",
        usage: UsageEvent | None = None,
        tools: list[str] | None = None,
    ) -> None:
        super().__init__(code)
        self.code, self.detail, self.partial = code, detail, partial
        self.usage, self.tools = usage, list(tools or [])


# 撞限后记一条自动切换记录，最多等这么久（秒）。
OBSERVE_TIMEOUT_SECONDS = 5


class CronRunHandler:
    kind = "cron_run"

    async def run(self, ctx: TaskContext) -> None:
        # 周期心跳由 WorkerService 的心跳循环统一写；外部调用前那一次显式收取取消见 _run。
        from coreman.runtime.worker.reminder_handler import run_fixed

        if await run_fixed(ctx):
            return
        if await self._wait_for_capacity(ctx):
            return
        await self._run(ctx)

    @staticmethod
    def _unavailable(
        ctx: TaskContext,
        resuming: bool,
        job: CronJob,
        bot: Bot,
        actor: User,
        run: CronRun,
    ) -> bool:
        """这次执行该被拒（任务、员工、执行人或执行记录已不可用；四者都已读到）。"""
        return (
            # 续跑属于已经开始的那次执行：一次性任务跑完即停用、任务到期都不拦它。
            (not resuming and not job.enabled)
            or job.bot_id != ctx.task.bot_id
            or job.running_task_id != ctx.task.id
            or not bot.enabled
            or run.status != "running"
            or run.executed_by != actor.id
            or (not resuming and job.expires_at is not None and job.expires_at <= utcnow())
        )

    async def _will_run(self, ctx: TaskContext) -> bool:
        """这次执行确定要往下走（不会因任务停用、过期、执行人不在而被拒）：换运行时或排队等额度
        只为会真的执行的任务做。读不出来按「不确定」处理，照常往下走让原有检查去拒。"""
        try:
            async with ctx.session_factory() as session:
                job = await session.get(CronJob, uuid.UUID(ctx.task.payload["cron_job_id"]))
                bot = await session.get(Bot, ctx.task.bot_id)
                actor = await session.get(User, ctx.task.user_id) if ctx.task.user_id else None
                run = await session.scalar(select(CronRun).where(CronRun.task_id == ctx.task.id))
                if job is None or bot is None or actor is None or run is None:
                    return False
                return not self._unavailable(ctx, False, job, bot, actor, run)
        except Exception:  # noqa: BLE001
            return False

    async def _wait_for_capacity(self, ctx: TaskContext) -> bool:
        """执行前：员工当前席位的账号已知用完就先换运行时（全平台自动切换为「开」时才做）。

        换席位当场完成，照常执行。换实例或哪儿都没余量时把这次执行放回队列，返回 True：这期间
        到点的下一次按「上一次还在执行」跳过，所以等过了下一次触发时间也只补跑这一次。等过了
        上限、自动切换没开、自动切换出错或超时、没能放回队列，都照常执行（撞限就按失败收尾，
        和以前一样）。换了什么、在等什么都记在自动切换记录里（`auto_switch_events`）。
        """
        payload = ctx.task.payload
        if payload.get("human_collaboration_id") or payload.get("approval_external_id"):
            # 续跑要回到原执行的会话，不在这里换。
            return False
        try:
            # 档位不是「开」时什么都不做：不为它多查库、也不起后台任务。
            if await auto_switch.mode(ctx.settings_store) != "on":
                return False
        except Exception:  # noqa: BLE001 读不到档位就照常执行
            ctx.log.warning("auto_switch_mode_unreadable", exc_info=True)
            return False
        if not await self._will_run(ctx):
            return False
        now = utcnow()
        switches = int(payload.get(SWITCHES_KEY) or 0)
        act = await auto_switch_act.ensure_within(
            auto_switch_act.TURN_BUDGET_SECONDS,
            ctx.session_factory,
            ctx.settings_store,
            ctx.cipher,
            bot_id=ctx.task.bot_id,
            trigger="pre_turn",
            now=now,
            switches=switches,
        )
        if act.kind not in ("relay", "wait"):
            return False
        since = parse_ts(payload.get(WAIT_SINCE_KEY)) or now
        if now - since > auto_switch_act.WAIT_MAX:
            return False
        patch: dict[str, Any] = {WAIT_SINCE_KEY: since.isoformat()}
        if act.kind == "relay":
            seconds = auto_switch_act.RELAY_WAIT_SECONDS
            patch[SWITCHES_KEY] = switches + (1 if act.started else 0)
        else:
            if act.resume_at is None:
                return False
            seconds = (act.resume_at - now).total_seconds()
        try:
            async with ctx.session_factory() as session:
                deferred = await tasks.defer(session, ctx.task.id, seconds=seconds)
                if deferred:
                    current = await tasks.get(session, ctx.task.id)
                    if current is not None:
                        current.payload = {**current.payload, **patch}
                await session.commit()
        except Exception:  # noqa: BLE001 没放回去：任务还在手上，照常执行
            ctx.log.warning("auto_switch_before_cron_failed", exc_info=True)
            return False
        ctx.log.info("auto_switch_before_cron", outcome=act.kind, deferred=deferred)
        return deferred

    async def _after_limit_hit(
        self, ctx: TaskContext, relay_id: uuid.UUID, seat_id: str | None
    ) -> None:
        """这次执行撞了限（已经按失败收尾）：记进自动切换记录。「只记录」时记下此刻会换到哪；
        「开」时直接换，下一次执行和这台节点上别的轮次就不会再撞。这次执行本身不重跑。
        出错或超时只记日志。"""
        try:
            mode = await auto_switch.mode(ctx.settings_store)
            if mode == "on":
                await auto_switch_act.ensure_within(
                    auto_switch_act.TURN_BUDGET_SECONDS,
                    ctx.session_factory,
                    ctx.settings_store,
                    ctx.cipher,
                    bot_id=ctx.task.bot_id,
                    trigger="limit_hit",
                    now=utcnow(),
                    hit=True,
                    hit_seat=seat_id,
                    hit_relay_id=relay_id,
                )
            elif mode == "observe":

                async def record() -> None:
                    async with ctx.session_factory() as session:
                        bot = await session.get(Bot, ctx.task.bot_id)
                        if bot is None:
                            return
                        await auto_switch.observe(
                            session,
                            bot,
                            relay_id=relay_id,
                            seat_id=seat_id,
                            trigger="limit_hit",
                            mode=mode,
                            now=utcnow(),
                        )
                        await session.commit()

                await asyncio.wait_for(record(), timeout=OBSERVE_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 只是记录与换运行时，不能影响已经收尾的这次执行
            ctx.log.warning("auto_switch_after_cron_failed", exc_info=True)

    async def _run(self, ctx: TaskContext) -> None:
        config = ctx.task.payload.get("config", {})
        if not isinstance(config, dict):
            config = {}
        meta: dict[str, Any] = {}
        usage: UsageEvent | None = None
        tools: list[str] = []
        reply = ""
        status, error = "failed", None
        detail: str | None = None
        session_id = uuid.uuid4()
        execution_model: str | None = None
        execution_relay_id: uuid.UUID | None = None
        # 开始执行时节点的当前席位：流里不带席位，撞限按它记（执行期间席位可能被换走）。
        execution_seat_id: str | None = None
        # 同事答复后的续跑：不重跑执行前检查，沿用原执行的 Relay 会话，不再挂载求助工具。
        asked_id = ctx.task.payload.get("human_collaboration_id")
        # Tower 决定回来后的续跑：同样不重跑执行前检查，回到提交审批的那个 Relay 会话。
        approval_id = ctx.task.payload.get("approval_external_id")
        resuming = bool(asked_id or approval_id)
        collaborating = False
        try:
            started = time.monotonic()
            if asked_id:
                result = PrecheckResult(True, "", "collaboration_reply")
            elif approval_id:
                result = PrecheckResult(True, "", "approval_resume")
            else:
                # precheck 只接收非敏感快照，不注入 bot env / token / 任意 Python 对象。
                # 解释器在独立线程里跑：同进程其它任务的心跳、SSE 消费与取消传导不能跟着停摆。
                result = await run_precheck_in_thread(
                    config.get("precheck_script"),
                    {
                        "now": utcnow().isoformat(),
                        "scheduled_at": ctx.task.payload.get("scheduled_at"),
                        "bot_id": str(ctx.task.bot_id),
                        "user_id": str(ctx.task.user_id),
                        "job_name": config.get("name"),
                    },
                    float(config.get("precheck_timeout_seconds", 30)),
                )
            meta = {"elapsed_ms": int((time.monotonic() - started) * 1000), "reason": result.reason}
            if not result.trigger:
                await self._finish(ctx, "skipped", "", None, meta, None, [], session_id)
                return
            async with ctx.session_factory() as session:
                asked = (
                    await session.get(HumanCollaboration, uuid.UUID(asked_id)) if asked_id else None
                )
                if asked_id and (
                    asked is None
                    or asked.status != "resuming"
                    or asked.resume_task_id != ctx.task.id
                ):
                    raise ApiError(409, 409, "collaboration_inactive")
                if asked is not None and asked.relay_session_id is not None:
                    session_id = asked.relay_session_id
                if approval_id:
                    pending = await session.get(CloudPendingApproval, str(approval_id))
                    if (
                        pending is None
                        or pending.resume_task_id != ctx.task.id
                        or pending.status not in approval_resume.RESUME_STATUSES
                    ):
                        raise ApiError(409, 409, "approval_resume_inactive")
                    session_id = (
                        approval_resume.parse_uuid(pending.origin_relay_session_id) or session_id
                    )
                job_id = uuid.UUID(ctx.task.payload["cron_job_id"])
                job = await session.get(CronJob, job_id)
                bot = await session.scalar(
                    select(Bot).where(Bot.id == ctx.task.bot_id).with_for_update()
                )
                actor = await session.get(User, ctx.task.user_id) if ctx.task.user_id else None
                run = await session.scalar(select(CronRun).where(CronRun.task_id == ctx.task.id))
                if (
                    job is None
                    or bot is None
                    or actor is None
                    or run is None
                    or self._unavailable(ctx, resuming, job, bot, actor, run)
                ):
                    raise ApiError(403, 403, "job_or_actor_unavailable")
                if is_assistant(bot):
                    # 助理不能有定时任务（创建处都拒绝）；万一有，也不派。
                    raise ApiError(403, 403, "assistant_unsupported")
                if job.execution_mode == "personal_ai":
                    speaker = await require_personal(session, job, bot, actor)
                else:
                    speaker = await require_operator(session, bot, actor)
                relay = (
                    await session.get(RelayServer, bot.relay_server_id)
                    if bot.relay_server_id
                    else None
                )
                if relay is None or not relay.is_active:
                    raise ApiError(409, 409, "relay_unavailable")
                execution_model, execution_relay_id = bot.model, relay.id
                execution_seat_id = active_seat(
                    await session.get(RuntimeNode, relay.runtime_node_id)
                    if relay.runtime_node_id
                    else None,
                    relay.model_provider,
                )
                access = await build_system_access(
                    session,
                    ctx.cipher,
                    bot=bot,
                    speaker=speaker,
                    issuer=str(await ctx.settings_store.get("jwt_issuer", default="coreman")),
                    external_key=ctx.external_jwt_key,
                    providers=ctx.business_token_providers,
                    catalog=await catalog_policy.mount_for(
                        session,
                        relay=relay,
                        model=bot.model,
                        task_id=ctx.task.id,
                        public_base_url=ctx.public_base_url,
                        ttl_seconds=bot.sse_timeout_seconds,
                    ),
                    mcp_supported=await mcp_runtime_supported(
                        session, relay=relay, model=bot.model
                    ),
                )
                await record_issues(
                    session,
                    access.issued,
                    purpose="cron",
                    subject=access.subject or "",
                    task_id=ctx.task.id,
                    bot_id=bot.id,
                    user_id=speaker.user_id,
                )
                env = build_env(
                    bot_key=bot.bot_key,
                    platform=bot.platform,
                    chat_id=f"cron:{job.id}",
                    chat_type="cron",
                    platform_user_id=speaker.platform_user_id,
                    session_id=str(session_id),
                    speaker=speaker,
                    bot_env=await effective_env(session, ctx.cipher, bot),
                )
                env.update(access.env)
                # 平台统一授权（账号池）的 MCP 技能：经平台代理调用，每轮挂载。
                await mcp_pool.mount(
                    session,
                    env,
                    cipher=ctx.cipher,
                    bot=bot,
                    public_base_url=ctx.public_base_url,
                    mcp_supported=await mcp_runtime_supported(
                        session, relay=relay, model=bot.model
                    ),
                )
                # 会变的本轮状态进本轮块（与对话同一口径），规则进 system prompt。
                ctx.turn_notes = [access.note]
                # 求助入口只由平台逐次签发，机器人或技能自带的同名变量一律丢弃。
                env = {
                    k: v
                    for k, v in env.items()
                    if not k.startswith(("COREMAN_COLLABORATION_", "COREMAN_BOT_HELP_"))
                }
                backend = backend_of(bot.model, relay.model_provider)
                # 续跑的指令里带着同事的原话：与对话续跑一致，不挂本人的飞书或企业微信个人工具。
                personal_prompt = (
                    ""
                    if asked is not None
                    else await self._personal_tools(
                        session, ctx, job, bot, actor, relay, backend, config, env
                    )
                )
                if (
                    personal_prompt and policy.self_only(config, actor.id)
                ) or job.execution_mode == "personal_ai":
                    # 只发本人、用了本人授权的执行只给本人看；结果本来就发给别人的不算私密。
                    run.private = True
                if asked is not None:
                    # 续跑沿用原执行的会话，Codex 不会重读 system prompt：阶段说明只能进本轮块。
                    ctx.turn_notes.append(human.CRON_RESUME_POLICY)
                elif bot.platform == "feishu" and await human.has_partners(session, bot.id):
                    env["COREMAN_COLLABORATION_URL"] = (
                        ctx.public_base_url.rstrip("/") + "/api/runtime/collaboration/mcp"
                    )
                    env["COREMAN_COLLABORATION_TOKEN"] = issue_capability(
                        ctx.cipher, task_id=ctx.task.id, user_id=str(actor.id)
                    )
                    personal_prompt += CRON_POLICY
                    collaborating = True
                if asked is None:
                    from coreman.core.work_tasks import tools as work_task_tools
                    from coreman.runtime.worker.chat import work_tools

                    if work_tools.mount(
                        env,
                        cipher=ctx.cipher,
                        bot=bot,
                        task_id=ctx.task.id,
                        actor_id=actor.id,
                        kind="cron",
                        public_base_url=ctx.public_base_url,
                        mcp_supported=await mcp_runtime_supported(
                            session, relay=relay, model=bot.model
                        ),
                    ):
                        personal_prompt += work_task_tools.CRON_POLICY
                personal_secrets: frozenset[str] = frozenset()
                if asked is None:
                    # 本人创建的定时任务算本人触发：注入执行人的个人凭证并下发索取令牌。
                    from coreman.runtime.worker.chat import credentials

                    personal_prompt, env, personal_secrets = await credentials.configure_cron(
                        session,
                        ctx,
                        bot=bot,
                        actor_id=actor.id,
                        job_id=job.id,
                        extra=personal_prompt,
                        env=env,
                    )
                from coreman.runtime.worker.chat import cloud_proxy

                env = await cloud_proxy.configure(
                    session,
                    ctx,
                    bot=bot,
                    user_id=actor.id,
                    origin_kind="cron",
                    env=env,
                    cron_job_id=job.id,
                    # 挂起单记下本次的 Relay 会话，审批续跑才能回到它
                    relay_session_id=session_id,
                )
                # 定时执行同样带着本人的业务系统令牌与个人工具凭据，出站闸门一视同仁。
                ctx.secrets = collect_secrets(env) | personal_secrets
                if resuming:
                    # 续跑的指令在排任务时已写进执行记录：同事答复的 JSON，或审批结果。
                    prompt = run.prompt
                else:
                    prompt = str(config["prompt"])
                    if result.prompt_appendix:
                        prompt += "\n\n" + result.prompt_appendix
                run.prompt = prompt
                tag = identity_tag(ctx.cipher, session_id)
                try:
                    provider_config = await resolve_provider_config(
                        session, relay, bot.model, ctx.cipher
                    )
                except CustomProviderError as exc:
                    # 外部供应商不可用（未绑定/已停用/旧节点）时绝不静默回退到订阅账号。
                    raise CronStreamError("external_provider_unavailable", str(exc)) from exc
                request = ChatRequest(
                    model=bot.model,
                    backend=backend,
                    working_dir=bot.working_dir,
                    session_id=str(session_id),
                    env_vars=env,
                    effort=bot.effort_level,
                    max_context_tokens=normalized_context_limit(
                        await ctx.settings_store.get("max_context_tokens", default=None)
                    ),
                    worktree=bot.dev_mode,
                    worktree_on_demand=bot.dev_mode,
                    user_content=sanitize_user_input(prompt),
                    turn_context=build_turn_context(tag=tag, speaker=speaker, notes=ctx.turn_notes),
                    provider_config=provider_config,
                    system_prompt=build_system_prompt(
                        segments=await load_segments(ctx.settings_store),
                        backend=backend,
                        verbosity_level=bot.verbosity_level,
                        tag=tag,
                        systems_prompt=access.prompt,
                        bot_prompt=(
                            config.get("system_prompt")
                            or bot.merged_system_prompt
                            or bot.system_prompt
                            or ""
                        ),
                        scheduled=True,
                        extra=with_reply_images(personal_prompt, bot.platform, backend),
                        output_format=rich_cards_prompt(bot.platform, bot.rich_cards),
                        dev_mode=bot.dev_mode,
                        memory_dir=await memory.prompt_dir(
                            session, relay, backend, bot.working_dir
                        ),
                        dev_preview=await dev_preview.rule(session, relay, backend)
                        if bot.dev_mode
                        else "",
                        file_storage=await workspace_files.offered(session, bot, relay, backend),
                    ),
                )
                # 与对话同一口径：调用模型之前先写进行中的记录，与执行记录的私密标记同一事务。
                await chat_logs.open_turn(
                    session,
                    self._log_entry(
                        ctx.task,
                        bot,
                        actor,
                        run,
                        status=CHAT_LOG_RUNNING,
                        relay_session_id=session_id,
                        relay_server_id=relay.id,
                        model=bot.model,
                    ),
                )
                await session.commit()
            # 身份验证后、外部调用前再次收取取消；独立会话不改写用户的 chat_sessions。
            await ctx.heartbeat()
            if ctx.cancel_event.is_set():
                raise asyncio.CancelledError()
            client = ctx.relay_client_factory(relay)
            gen = client.chat_stream(request, total_timeout=float(bot.sse_timeout_seconds))
            stop = asyncio.create_task(ctx.cancel_event.wait())
            consume = asyncio.create_task(self._consume(ctx, gen, bot))
            # 登记求助后由平台断流，不依赖模型自己停下，也不让它继续消耗。
            handoff = asyncio.create_task(
                self._handoff(ctx) if collaborating else asyncio.Event().wait()
            )
            try:
                # 兜底：正常由 chat_stream 的 total_timeout 先到期并给出分类错误；
                # 不再额外封顶 2 小时，与对话一样允许到 sse_timeout_seconds 上限。
                async with asyncio.timeout(bot.sse_timeout_seconds + 60):
                    ready, _ = await asyncio.wait(
                        {stop, consume, handoff}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if stop in ready:
                        raise asyncio.CancelledError()
                    if handoff in ready and consume not in ready:
                        # 说明文字在收尾时按求助账本生成。
                        reply, status = "", "success"
                    else:
                        reply, usage, tools, truncated = consume.result()
                        if ends_with_rate_limit(reply):
                            # 驱动按正文回传的额度告示：不是这次执行的结果。
                            raise CronStreamError(
                                RATE_LIMITED_CODE, RATE_LIMITED_MESSAGE, reply, usage, tools
                            )
                        if truncated:
                            ctx.log.warning("cron_result_truncated", limit=RESULT_MAX_CHARS)
                            reply += msg(
                                "cron_result_truncated", ctx.locale, limit=RESULT_MAX_CHARS
                            )
                        reply, unmet = outcome.split(reply)
                        if unmet is None:
                            status = "success"
                        else:
                            status, error, detail = "incomplete", "cron_incomplete", unmet
            finally:
                stop.cancel()
                consume.cancel()
                handoff.cancel()
                await asyncio.gather(stop, consume, handoff, return_exceptions=True)
                await gen.aclose()
                await client.aclose()
        except PrecheckError as exc:
            status, error = "failed_precheck", str(exc)
            meta["error"] = error
        except CronStreamError as exc:
            status, error, detail = "failed", exc.code, exc.detail
            reply, usage, tools = exc.partial, exc.usage, exc.tools
            if is_rate_limited(f"{detail or ''}\n{reply or ''}"):
                # 驱动按出错回传的额度告示：推送里只说额度用完，不贴英文原文。
                error, detail = RATE_LIMITED_CODE, RATE_LIMITED_MESSAGE
        except asyncio.CancelledError:
            status, error = "failed", "cancelled"
            # 进程强制取消仍尝试原子结单；事务失败则由看护补齐。
        except TimeoutError:
            status, error = "failed", "timeout"
        except RelayError as exc:
            # 原话说得清是超时、断线还是节点不在，留给负责人看；超时与上面的兜底时限记成同一种。
            timed_out = isinstance(exc.__cause__, TimeoutError | httpx.TimeoutException)
            status, error = "failed", "timeout" if timed_out else type(exc).__name__
            detail = ctx.redact(str(exc))
        except Exception as exc:
            status, error = "failed", type(exc).__name__
        # 一个事务写完全部收尾，写过的由任务与执行的状态挡住：库短暂不可用时等它恢复再写。
        limit_recorded = await outage.settle(
            lambda: self._finish(
                ctx,
                status,
                reply,
                error,
                meta,
                usage,
                tools,
                session_id,
                execution_model,
                execution_relay_id,
                detail=detail,
                seat_id=execution_seat_id,
            ),
            what="cron_finish",
        )
        if limit_recorded and execution_relay_id is not None:
            await self._after_limit_hit(ctx, execution_relay_id, execution_seat_id)

    async def _personal_tools(
        self,
        session: AsyncSession,
        ctx: TaskContext,
        job: CronJob,
        bot: Bot,
        actor: User,
        relay: RelayServer,
        backend: str,
        config: dict[str, Any],
        env: dict[str, str],
    ) -> str:
        """本人创建、本人执行的任务，可以以本人身份用飞书或企业微信。

        只发本人的任务可用本人的全部授权；结果还发给别人的飞书任务只能用云文档、表格、多维表格
        与知识库工具（`Scope.shared_run`），企业微信仍只限只发本人的任务。

        返回要追加到 system prompt 的规则；授权范围等状态写进 ctx.turn_notes。

        不满足就原样跳过，任务照常运行：授权撤销或运行时太旧不该让定时任务失败。
        """
        private = policy.self_only(config, actor.id)
        if (
            bot.platform not in ("feishu", "wecom")
            or job.created_by != actor.id
            or (bot.platform == "wecom" and not private)
            or config.get("execution_mode", "ai") not in policy.PERSONAL_JOB_MODES
            or relay.runtime_node_id is None
        ):
            return ""
        node = await session.get(RuntimeNode, relay.runtime_node_id, populate_existing=True)
        if bot.platform == "wecom":
            return await self._wecom_tools(session, ctx, bot, actor, node, backend, env)
        grant = await session.get(FeishuPersonalGrant, (bot.id, actor.id), populate_existing=True)
        if (
            node is None
            or not node.is_active
            or not policy.runtime_supported(node.capabilities, backend)
            or grant is None
            or grant.status != "connected"
            or not grant.token_enc
        ):
            return ""
        try:
            await policy.scheduled_scope(session, ctx.task.id, str(actor.id))
        except ValueError:
            return ""
        base_url = ctx.public_base_url.rstrip("/")
        env[policy.PREFIX + "URL"] = base_url + "/api/runtime/feishu-personal/mcp"
        env[policy.PREFIX + "TOKEN"] = policy.issue_capability(
            ctx.cipher,
            task_id=ctx.task.id,
            user_id=str(actor.id),
            context_epoch=grant.context_epoch,
            base_session_id=None,
            ttl_seconds=bot.sse_timeout_seconds + policy.CAPABILITY_GRACE,
        )
        rules, note = feishu_guidance(grant, base_url, scheduled=True, shared=not private)
        ctx.turn_notes.append(note)
        return rules

    @staticmethod
    async def _wecom_tools(
        session: AsyncSession,
        ctx: TaskContext,
        bot: Bot,
        actor: User,
        node: RuntimeNode | None,
        backend: str,
        env: dict[str, str],
    ) -> str:
        binding = await session.get(WecomPersonalBinding, actor.id, populate_existing=True)
        if (
            node is None
            or not node.is_active
            or not wecom_policy.runtime_supported(node.capabilities, backend)
            or binding is None
            or binding.status != "bound"
            or not binding.enabled
        ):
            return ""
        try:
            await wecom_policy.scheduled_scope(session, ctx.task.id, str(actor.id))
        except ValueError:
            return ""
        env[wecom_policy.PREFIX + "URL"] = (
            ctx.public_base_url.rstrip("/") + "/api/runtime/wecom-personal/mcp"
        )
        env[wecom_policy.PREFIX + "TOKEN"] = wecom_policy.issue_capability(
            ctx.cipher,
            task_id=ctx.task.id,
            user_id=str(actor.id),
            context_epoch=binding.context_epoch,
            base_session_id=None,
            ttl_seconds=bot.sse_timeout_seconds + wecom_policy.CAPABILITY_GRACE,
        )
        rules, note = wecom_guidance(binding, scheduled=True)
        ctx.turn_notes.append(note)
        return rules

    @staticmethod
    async def _handoff(ctx: TaskContext) -> None:
        """每秒看一次任务记录：求助登记成功后返回，由调用方关闭模型流。"""
        while True:
            await asyncio.sleep(1)
            async with ctx.session_factory() as session:
                task = await session.get(Task, ctx.task.id)
                if task is not None and task.payload.get("collaboration_handoff"):
                    return

    async def _consume(
        self, ctx: TaskContext, gen: AsyncGenerator[SseEvent, None], bot: Bot
    ) -> tuple[str, UsageEvent | None, list[str], bool]:
        """收完整条流再判定；返回 (正文, 用量, 工具, 是否截断过)。

        与 chat 同一口径：relay 回传的错误优先（保留原话），其次是零事件流，最后才是
        「未确认终态」；连接失败、超时这类通用异常原样抛出。

        正文超过 `RESULT_MAX_CHARS` 只保留前面部分、继续把流收完：终态与用量还在后面，
        长报表不能因为多写了几行就整轮判失败、白烧 token。
        """
        parts: list[str] = []
        errors: list[str] = []
        size = 0
        truncated = False
        events = 0
        usage = None
        finished = False
        tools: list[str] = []
        after_tool = False
        images = ReplyImages(bot, ctx.cipher)
        try:
            async for event in gen:
                if isinstance(event, ActualModelEvent | RuntimeObservationEvent):
                    continue
                if isinstance(event, McpStatusEvent):
                    log_mcp_status(ctx.log, event)
                    continue
                if isinstance(event, AskUserQuestionEvent):
                    raise CronStreamError(
                        "interactive_answer_required",
                        # 提问前写的正文同样进执行记录与 chat_logs，和下面的 reply 过同一道闸门。
                        partial=ctx.redact("".join(parts).strip()) or "",
                        usage=usage,
                        tools=tools,
                    )
                if isinstance(event, RelayErrorEvent):
                    errors.append(event.text)
                    continue
                if isinstance(event, FinishEvent):
                    finished = event.reason in ("stop", "end_turn", "completed")
                    continue
                events += 1
                if isinstance(event, TextDelta | ImageDelta):
                    text = (
                        event.text
                        if isinstance(event, TextDelta)
                        else await images.markdown(event, "".join(parts))
                    )
                    if after_tool:
                        # 与对话链路一致：工具前后的两条 assistant 消息之间空一行。
                        text, after_tool = paragraph_gap("".join(parts), text) + text, False
                    room = RESULT_MAX_CHARS - size
                    if len(text) > room:
                        truncated = True
                    if room > 0:
                        parts.append(text[:room])
                    size += min(len(text), max(room, 0))
                elif isinstance(event, UsageEvent):
                    usage = event
                elif isinstance(event, ToolUseStart):
                    after_tool = True
                    if event.name not in tools:
                        tools.append(event.name)
        except RelayError as exc:
            if not errors and not isinstance(exc, IncompleteResultError):
                raise
            finished = False
        finally:
            await images.aclose()
        # 模型产出在这唯一一处成形，之后分头走推送、cron_runs.reply 与 chat_logs：
        # 在这里过出站闸门，三条路就都干净了（对话链路的对应位置是 chat/classify）。
        reply = ctx.redact("".join(parts).strip()) or ""
        if errors:
            detail = ctx.redact("".join(errors).strip()[:2000]) or ""
            raise CronStreamError("x_relay_error", detail, reply, usage, tools)
        if not finished:
            code = "incomplete_result" if events else "empty_stream"
            raise CronStreamError(code, partial=reply, usage=usage, tools=tools)
        if not reply:
            raise CronStreamError("empty_result", usage=usage, tools=tools)
        return reply, usage, tools, truncated

    async def _finish(
        self,
        ctx: TaskContext,
        status: str,
        reply: str,
        error: str | None,
        meta: dict[str, Any],
        usage: UsageEvent | None,
        tools: list[str],
        relay_session_id: uuid.UUID,
        execution_model: str | None = None,
        execution_relay_id: uuid.UUID | None = None,
        *,
        detail: str | None = None,
        seat_id: str | None = None,
    ) -> bool:
        """收尾；返回这次是否把执行记成了撞限失败（提前返回、被取消的都不算）。"""
        unlogged: ChatLogEntry | None = None
        limited = False
        async with ctx.session_factory() as session:
            # 求助账本先于 job 加锁，与收取答复、调度看护同一锁序（账本 → job → task → run）。
            asked_id = ctx.task.payload.get("human_collaboration_id")
            asked = await session.scalar(
                select(HumanCollaboration)
                .where(
                    HumanCollaboration.id == uuid.UUID(asked_id)
                    if asked_id
                    else HumanCollaboration.source_task_id == ctx.task.id
                )
                .with_for_update()
            )
            # 全部路径遵循 job → task → run 锁序，且终态、记录、出站在同一提交中。
            job = await session.scalar(
                select(CronJob)
                .where(CronJob.id == uuid.UUID(ctx.task.payload["cron_job_id"]))
                .with_for_update()
            )
            task = await session.scalar(
                select(Task).where(Task.id == ctx.task.id).with_for_update()
            )
            run = await session.scalar(
                select(CronRun).where(CronRun.task_id == ctx.task.id).with_for_update()
            )
            if (
                task is None
                or task.status not in tasks.ACTIVE
                or run is None
                or run.status != "running"
            ):
                return False
            if task.cancel_requested_at is not None:
                status, error, reply, detail = "failed", "cancelled", "", None
            if (
                error == RATE_LIMITED_CODE
                and execution_relay_id is not None
                # 外部供应商的限流不是节点订阅账号的。
                and not is_ext_model(execution_model or "")
            ):
                # 撞限也是一次观测：给跑这次执行的席位的账号记下「已用完」。
                # _consume 不带回流里的席位帧，所以按开始执行时的当前席位记（`seat_id`）。
                await note_limit_hit(session, execution_relay_id, seat_id)
                limited = True
            if asked is not None and not asked_id and asked.status == "pending":
                # 这次执行登记了求助：干净交接后才发出问题，推送内容换成等待说明。
                if status == "success":
                    asked.relay_session_id = relay_session_id
                    await human.send_ask(session, asked)
                    helper = await session.get(User, asked.helper_user_id)
                    reply = human.cron_handoff_text(
                        helper.display_name if helper else "同事", asked.question
                    )
                else:
                    await human.close(
                        session, asked, "cancelled", "定时执行未正常结束", notify=False
                    )
            elif asked is not None and asked_id and asked.status == "resuming":
                asked.status = "completed" if status == "success" else "failed"
                asked.error = None if status == "success" else (error or status)
            now = utcnow()
            run.status, run.reply = status, reply or None
            run.error_message = f"{error}: {detail}" if error and detail else error
            run.precheck_meta, run.finished_at = meta, now
            if usage:
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "cache_read_tokens",
                    "cache_creation_tokens",
                ):
                    setattr(run, key, getattr(usage, key))
            if job and job.running_task_id == task.id:
                job.running_task_id = None
                job.last_status = status
                if job.schedule_kind == "once":
                    job.enabled = False
            task_status = (
                "succeeded"
                if status in {"success", "skipped", "incomplete"}
                else (
                    "cancelled"
                    if error == "cancelled"
                    else "timed_out"
                    if error == "timeout"
                    else "failed"
                )
            )
            await tasks.finish(
                session,
                task.id,
                status=task_status,
                error_code=error,
                error_message=detail,
                result={"cron_run_id": run.id, "status": status},
                only_active=True,
                bot_id=task.bot_id,
            )
            bot = await session.get(Bot, task.bot_id)
            actor = await session.get(User, task.user_id) if task.user_id else None
            if bot is not None:
                config = task.payload.get("config", {})
                before = (
                    await quiet.streak(session, job, now, run.id)
                    if job is not None and error != "cancelled"
                    else quiet.Streak(0, False, None)
                )
                body = quiet.body(reply)
                # 人点的「立即运行」，和答应过会推送结果的续跑，都要有回音。
                scheduled = run.trigger_kind == "scheduled"
                recovered = bool(before.failures) and (
                    # 执行前检查跳过的没有调用模型：只说明检查本身恢复了。
                    before.last_status == "failed_precheck"
                    if status == "skipped"
                    else status == "success" and not body and scheduled
                )
                if recovered:
                    # 没有内容要推送，但人最后听到的还是「失败」：说一声已经好了。
                    content = msg(
                        "cron_recovered",
                        ctx.locale,
                        name=run.job_name,
                        bot=bot.name,
                        count=before.failures,
                    )
                    run.delivery = await self._push(ctx, session, bot, job, run, config, content)
                    run.delivery = {**run.delivery, "recovered": before.failures}
                elif status == "success" and not body and scheduled:
                    run.delivery = {"quiet": quiet.NOTHING}
                elif status in quiet.FAILED and error != "cancelled" and scheduled and before.told:
                    run.delivery = {"quiet": quiet.REPEATED}
                elif status != "skipped" and error != "cancelled":
                    if status in {"success", "incomplete"}:
                        # 头尾标明是哪个定时任务、跑了多久：主动推送和对话回复长得一样，
                        # 不加标记用户会把它当成某次对话的回答。cron_runs.reply 仍存原文。
                        seconds = max(0, int((now - run.started_at).total_seconds()))
                        content = (
                            msg(
                                "cron_push_header",
                                ctx.locale,
                                name=run.job_name,
                                bot=bot.name,
                                seconds=seconds,
                            )
                            + (
                                msg("cron_incomplete_notice", ctx.locale, reason=detail)
                                if status == "incomplete"
                                else ""
                            )
                            + (
                                msg(
                                    "cron_recovered_notice",
                                    ctx.locale,
                                    count=before.failures,
                                )
                                if before.failures and status == "success"
                                else ""
                            )
                            + (
                                body
                                if body or status == "incomplete"
                                else msg("cron_nothing_to_report", ctx.locale)
                            )
                            + msg("cron_push_footer", ctx.locale)
                        )
                    else:
                        content = quiet.failure_text(
                            job,
                            before,
                            name=run.job_name,
                            bot=bot.name,
                            reason=detail or error or status,
                            locale=ctx.locale,
                        )
                    run.delivery = await self._push(ctx, session, bot, job, run, config, content)
                    if status in quiet.FAILED:
                        run.delivery = quiet.mark_told(run.delivery, job)
                    if status == "incomplete" and job is not None:
                        await self._tell_owner(ctx, session, bot, job, run, config, detail)
                # 这次执行暂存的业务系统写操作：跑完了就把确认卡私聊发给执行人，到下次执行前有效；
                # 没跑完（失败、取消）整批作废。
                await systems_confirm.release(
                    session,
                    ctx.cipher,
                    bot_id=bot.id,
                    task_id=task.id,
                    send=status in {"success", "incomplete"},
                    ttl=systems_confirm.scheduled_ttl(job.next_run_at if job else None, now),
                )
                run.cost_usd = await estimate(
                    session,
                    model=execution_model,
                    at=run.started_at,
                    input_tokens=run.input_tokens,
                    output_tokens=run.output_tokens,
                    cache_read_tokens=run.cache_read_tokens,
                    cache_creation_tokens=run.cache_creation_tokens,
                )
                if status == "skipped":
                    # 执行前检查跳过：没调用模型，不算一轮对话，只留运行记录。
                    await session.commit()
                    return limited
                # 调用过模型的执行已有进行中的记录，这里原地改成终态；没开始的（检查失败等）补一行。
                entry = self._log_entry(
                    task,
                    bot,
                    actor,
                    run,
                    status="success" if status == "success" else "error",
                    relay_session_id=relay_session_id,
                    relay_server_id=execution_relay_id,
                    model=execution_model,
                    response_at=now,
                    response_content=reply,
                    tools_used=tools,
                    error_code=error,
                    error_message=detail,
                    input_tokens=run.input_tokens,
                    output_tokens=run.output_tokens,
                    cache_read_tokens=run.cache_read_tokens,
                    cache_creation_tokens=run.cache_creation_tokens,
                    cost_usd=None if run.cost_usd is None else float(run.cost_usd),
                )
                if not await chat_logs.finish_turn(session, entry):
                    unlogged = entry
            await session.commit()
        if unlogged is not None:
            # 同事务里没写成（已记告警）：交给写入端事后补写，别让记录停在进行中。
            ctx.chat_logs.submit_finish(unlogged)
        return limited

    @staticmethod
    async def _push(
        ctx: TaskContext,
        session: AsyncSession,
        bot: Bot,
        job: CronJob | None,
        run: CronRun,
        config: dict[str, Any],
        content: str,
    ) -> dict[str, Any]:
        return await enqueue_result(
            session,
            bot=bot,
            config=config,
            run_id=run.id,
            content=content,
            cipher=ctx.cipher,
            locale=ctx.locale,
            fallback_user_id=job.created_by if job else None,
        )

    @staticmethod
    async def _tell_owner(
        ctx: TaskContext,
        session: AsyncSession,
        bot: Bot,
        job: CronJob,
        run: CronRun,
        config: dict[str, Any],
        reason: str | None,
    ) -> None:
        """未完成：推送已带原因；创建者不在私聊接收人里时（只发群、邮件等），另私聊告诉他。

        没配任何接收人时结果本来就按私聊兜底推给创建者，不重复发。
        """
        recipients = {str(uid) for uid in config.get("target_users") or []}
        has_channel = bool(
            recipients
            or config.get("target_chats")
            or config.get("notify_emails")
            or config.get("notify_webhook")
        )
        if not has_channel or str(job.created_by) in recipients:
            return
        sent = await enqueue_result(
            session,
            bot=bot,
            config={"target_users": [str(job.created_by)]},
            run_id=f"{run.id}:incomplete",
            content=msg(
                "cron_incomplete_owner", ctx.locale, name=run.job_name, bot=bot.name, reason=reason
            ),
            cipher=ctx.cipher,
            locale=ctx.locale,
        )
        delivery = dict(run.delivery or {})
        delivery["owner_notice"] = sent
        run.delivery = delivery

    @staticmethod
    def _log_entry(
        task: Task,
        bot: Bot,
        actor: User | None,
        run: CronRun,
        *,
        status: str,
        relay_session_id: uuid.UUID,
        relay_server_id: uuid.UUID | None,
        model: str | None,
        **terminal: Any,
    ) -> ChatLogEntry:
        """定时执行的对话记录：开始时写进行中的一行，结束时按同一口径写终态。"""
        return ChatLogEntry(
            bot_id=bot.id,
            bot_key=bot.bot_key,
            platform=bot.platform,
            chat_type="cron",
            message_type="text",
            status=status,
            request_at=run.started_at,
            task_id=task.id,
            user_id=task.user_id,
            user_login=actor.login_name if actor else None,
            user_name=actor.display_name if actor else None,
            relay_session_id=relay_session_id,
            relay_server_id=relay_server_id,
            model=model,
            message_content=run.prompt,
            **terminal,
        )
