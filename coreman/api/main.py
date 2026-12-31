"""coreman-api 入口：管理 API + 基础设施 API + SPA。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from starlette.middleware.gzip import GZipMiddleware

from coreman import __version__
from coreman.api.errors import install_error_handlers
from coreman.api.request_id import RequestIdMiddleware
from coreman.api.routers import (
    alert_settings,
    announcements,
    approval_callback,
    audit_logs,
    auth,
    auth_feishu,
    auth_oidc,
    auth_wecom,
    auto_switch,
    batch_alert,
    bot_alert_sources,
    bot_group_observe,
    bot_memories,
    bot_skills,
    bots,
    bots_extra,
    chat_logs,
    cloud_proxy,
    cron_jobs,
    departments,
    dev,
    docs_site,
    escalations,
    feishu_apps,
    feishu_docs,
    feishu_link_preview,
    feishu_open,
    feishu_personal,
    github_webhook,
    health,
    health_report,
    infra_memories,
    infra_notify,
    infra_org,
    infra_push,
    infra_relay,
    infra_system_test,
    infrastructure_admin,
    metrics,
    model_catalog,
    model_providers,
    notification_settings,
    oauth,
    objects,
    onboarding,
    personal_credentials,
    personal_schedules,
    platform_apps,
    provider_bindings,
    relay_agent,
    relay_servers,
    repo_gates,
    runtime,
    runtime_evacuate,
    runtime_nodes,
    runtime_protocol,
    runtime_rebalance,
    runtime_seats,
    self_reminders,
    session_states,
    skill_catalog,
    skill_local,
    skill_mcp_pool,
    statistics,
    system_access_admin,
    system_batches,
    systems_catalog,
    teams,
    tower_callback,
    users,
    wecom_app_callback,
    wecom_bots,
    wecom_personal,
    work_feishu,
    work_task_tools,
    work_tasks,
    workspace_archives,
    workspace_files,
    workspace_usage,
)
from coreman.api.routers import settings as settings_router
from coreman.api.spa import mount_spa
from coreman.core import pricing
from coreman.core.bus.notify import RUNTIME_CHANNELS, Listener, asyncpg_dsn
from coreman.core.config import Settings, get_settings
from coreman.core.db.session import make_engine, make_session_factory
from coreman.core.logging import configure_logging, get_logger
from coreman.core.runtime_nodes import transport as runtime_transport
from coreman.core.settings_store import SettingsStore


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(service="api", instance=cfg.instance_name or "api", level=cfg.log_level)
        app.state.settings = cfg
        app.state.engine = make_engine(cfg.database_url)
        app.state.session_factory = make_session_factory(app.state.engine)
        app.state.settings_store = SettingsStore(app.state.session_factory)
        app.state.cipher = cfg.build_cipher()
        background_tasks: set[asyncio.Task[Any]] = set()
        app.state.background_tasks = background_tasks
        # 反向通道：节点长轮询与响应帧的消费靠这条 LISTEN 连接唤醒，并共用本进程的连接池。
        app.state.runtime_listener = Listener(asyncpg_dsn(cfg.database_url), RUNTIME_CHANNELS)
        await app.state.runtime_listener.start()
        runtime_transport.configure(app.state.session_factory, app.state.runtime_listener)
        # 内置价目表随发布更新：启动后给还没有成本的历史记录补算一次。
        backfill = asyncio.create_task(pricing.backfill_on_startup(app.state.session_factory))
        background_tasks.add(backfill)
        backfill.add_done_callback(background_tasks.discard)
        get_logger(__name__).info("api_started", version=__version__)
        try:
            yield
        finally:
            await asyncio.gather(*app.state.background_tasks, return_exceptions=True)
            runtime_transport.configure(None)
            await app.state.runtime_listener.stop()
            await app.state.engine.dispose()

    app = FastAPI(
        title="CoreMan",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    install_error_handlers(app)
    # 工作任务详情等接口的 JSON 可达 1MB 以上且前端会轮询，不压缩时传输时间远大于处理时间。
    # Starlette 只在请求声明支持 gzip 时压缩，并跳过 SSE、zip/gzip、图片、206 分段与已压缩的响应；
    # 流式响应逐块 Z_SYNC_FLUSH，不会被攒着不发。
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)
    # 后加的在外层：压缩过的应答、各错误处理器的应答都带上请求标识。
    app.add_middleware(RequestIdMiddleware)
    app.include_router(alert_settings.router)
    app.include_router(health.router)
    app.include_router(docs_site.router)
    app.include_router(metrics.router)
    app.include_router(objects.router)
    app.include_router(infrastructure_admin.public_router)
    app.include_router(infrastructure_admin.router)
    app.include_router(system_access_admin.router)
    app.include_router(infra_org.router)
    app.include_router(infra_memories.router)
    app.include_router(workspace_archives.router)
    app.include_router(workspace_files.router)
    app.include_router(session_states.router)
    app.include_router(workspace_usage.router)
    from coreman.api.routers import bot_collaboration, bot_collaboration_admin

    app.include_router(bot_collaboration.router)
    app.include_router(bot_collaboration_admin.router)
    app.include_router(escalations.router)
    app.include_router(wecom_app_callback.router)
    app.include_router(infra_notify.router)
    app.include_router(infra_push.router)
    from coreman.api.routers import api_tasks, bot_api_access, infra_work_tasks

    app.include_router(api_tasks.router)
    app.include_router(infra_work_tasks.router)
    app.include_router(bot_api_access.router)
    app.include_router(infra_system_test.router)
    app.include_router(systems_catalog.router)
    app.include_router(cloud_proxy.router)
    app.include_router(tower_callback.router)
    app.include_router(approval_callback.router)
    app.include_router(github_webhook.router)
    app.include_router(feishu_link_preview.router)
    app.include_router(feishu_open.router)
    app.include_router(systems_catalog.admin_router)
    app.include_router(infra_relay.router)
    app.include_router(oauth.router)
    app.include_router(auth.public_router)
    app.include_router(auth.admin_router)
    app.include_router(auth_wecom.router)
    app.include_router(auth_feishu.router)
    app.include_router(auth_oidc.router)
    app.include_router(platform_apps.router)
    app.include_router(platform_apps.runs_router)
    from coreman.api.routers import (
        assistant_extensions,
        assistants_admin,
        knowledge_browse,
        knowledge_edit,
    )
    from coreman.api.routers import knowledge as knowledge_admin

    app.include_router(assistants_admin.router)
    app.include_router(assistant_extensions.router)
    app.include_router(knowledge_admin.router)
    app.include_router(knowledge_edit.router)
    app.include_router(knowledge_browse.router)

    from coreman.api.routers import (
        me_advice,
        me_assistant,
        me_assistant_followups,
        me_assistant_notes,
        me_assistant_transfer,
    )

    app.include_router(me_advice.router)
    app.include_router(me_assistant.router)
    app.include_router(me_assistant_followups.router)
    app.include_router(me_assistant_notes.router)
    app.include_router(me_assistant_transfer.router)
    app.include_router(users.router)
    app.include_router(teams.router)
    app.include_router(departments.router)
    app.include_router(model_catalog.router)
    app.include_router(model_providers.router)
    app.include_router(relay_servers.router)
    app.include_router(provider_bindings.router)
    app.include_router(relay_agent.router)
    from coreman.api.routers import bot_workspace

    app.include_router(bot_workspace.router)
    app.include_router(bots.router)
    app.include_router(bot_memories.router)
    app.include_router(bot_group_observe.router)
    app.include_router(bot_alert_sources.router)
    app.include_router(work_tasks.router)
    app.include_router(work_task_tools.router)
    app.include_router(repo_gates.router)
    app.include_router(skill_catalog.router)
    app.include_router(skill_mcp_pool.admin_router)
    app.include_router(skill_mcp_pool.router)
    app.include_router(skill_local.router)
    app.include_router(skill_local.public_router)
    app.include_router(statistics.router)
    app.include_router(health_report.router)
    app.include_router(bot_skills.router)
    app.include_router(bots_extra.router)
    app.include_router(settings_router.router)
    app.include_router(onboarding.router)
    app.include_router(audit_logs.router)
    app.include_router(auto_switch.router)
    app.include_router(system_batches.router)
    app.include_router(batch_alert.router)
    app.include_router(chat_logs.router)
    app.include_router(cron_jobs.router)
    app.include_router(self_reminders.router)
    app.include_router(personal_schedules.router)
    app.include_router(personal_credentials.router)
    app.include_router(notification_settings.router)
    app.include_router(announcements.router)
    app.include_router(runtime.router)
    app.include_router(runtime_nodes.router)
    app.include_router(runtime_protocol.router)
    app.include_router(runtime_seats.router)
    app.include_router(runtime_evacuate.router)
    app.include_router(runtime_rebalance.router)
    app.include_router(feishu_personal.router)
    app.include_router(feishu_docs.router)
    app.include_router(work_feishu.router)
    app.include_router(feishu_apps.router)
    app.include_router(wecom_bots.router)
    app.include_router(wecom_personal.router)
    if cfg.coreman_env == "dev":
        # 注入接口只在开发环境存在：生产里连路由都不注册，不是靠角色挡。
        app.include_router(dev.router)
    # 必须最后挂载：spa 的 /{full_path:path} 兜底路由会遮蔽其后注册的所有 GET 路由
    mount_spa(app, Path(cfg.web_dist_dir))
    return app


def __getattr__(name: str) -> FastAPI:
    if name == "app":
        return create_app()
    raise AttributeError(name)
