"""平台设置 max_context_tokens 经过开流（opening.py）与定时任务（cron_handler.py）进入请求体。

两条路径都从 ctx.settings_store 读设置、规整后交给 ChatRequest：配置了合法值就随请求发给驱动，
没配置（或越界）就是 None，序列化出的请求体里不带这个字段。这里用内存里的假会话与假设置，
不连数据库，也不用起 Postgres。
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest

from coreman.core.api_tasks import service as api_tasks_service
from coreman.core.assistants.kinds import BOT_HELP_KIND
from coreman.core.chat import sessions
from coreman.core.cron.precheck import PrecheckResult
from coreman.core.knowledge import memory
from coreman.core.prompting import Speaker
from coreman.core.relay import custom_providers
from coreman.core.relay.client import ChatRequest
from coreman.runtime.worker import cron_handler as cron_module
from coreman.runtime.worker.chat import (
    api as chat_api,
)
from coreman.runtime.worker.chat import (
    cloud_proxy,
    credentials,
    personal,
    wecom_personal,
    work_tools,
)
from coreman.runtime.worker.chat import (
    opening as opening_module,
)
from coreman.runtime.worker.chat.models import Intake
from coreman.runtime.worker.chat.opening import OpenStage
from coreman.runtime.worker.cron_handler import CronRunHandler


class _Stop(BaseException):
    """ChatRequest 记下参数后中止流程，跳过开流之后的步骤。"""


class FakeSettings:
    """只认 max_context_tokens，其余键回落到调用方给的默认值。"""

    def __init__(self, value: int | None) -> None:
        self.value = value

    async def get(self, key: str, *, default: Any = None) -> Any:
        if key == "max_context_tokens":
            return self.value
        return default


class FakeSession:
    """按模型类返回预置对象的最小会话替身。"""

    def __init__(self, rows: dict[str, Any]) -> None:
        self.rows = rows
        self.committed = False

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def get(self, model: Any, *args: Any, **kwargs: Any) -> Any:
        return self.rows.get(getattr(model, "__name__", str(model)))

    async def scalar(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        # 按 select(...) 的主实体类名取预置行；没有预置就返回 None。
        descriptions = getattr(statement, "column_descriptions", None)
        if descriptions:
            entity = descriptions[0].get("entity")
            if entity is not None:
                return self.rows.get(getattr(entity, "__name__", str(entity)))
        return None

    async def commit(self) -> None:
        self.committed = True


def _recorder(monkeypatch: pytest.MonkeyPatch, module: Any) -> dict[str, Any]:
    """把模块里的 ChatRequest 换成记录参数的真实序列化，并抛 _Stop 结束流程。"""
    captured: dict[str, Any] = {}
    real = ChatRequest

    def fake(**kwargs: Any) -> ChatRequest:
        captured.update(kwargs)
        captured["body"] = real(**kwargs).to_body()
        raise _Stop

    monkeypatch.setattr(module, "ChatRequest", fake)
    return captured


async def _noop(*args: Any, **kwargs: Any) -> None:
    return None


def _set_opening_environment(
    monkeypatch: pytest.MonkeyPatch,
    *,
    bot: SimpleNamespace,
    relay: SimpleNamespace,
    task: SimpleNamespace,
    ctx: SimpleNamespace,
    session: FakeSession,
) -> None:
    async def lock_bot(_session: Any, _bot_id: Any) -> Any:
        return bot

    async def resolve_turn_model(*args: Any, **kwargs: Any) -> tuple[Any, None, None]:
        return relay, None, None

    async def session_info(*args: Any, **kwargs: Any) -> sessions.SessionInfo:
        return sessions.SessionInfo(uuid.uuid4(), False, False)

    async def live_mode(*args: Any, **kwargs: Any) -> None:
        return None

    async def mount_for(*args: Any, **kwargs: Any) -> None:
        return None

    async def supported(*args: Any, **kwargs: Any) -> bool:
        return False

    async def system_access(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            issued=[], subject="", note="", env={}, prompt="", delivered=frozenset()
        )

    async def record_issues(*args: Any, **kwargs: Any) -> None:
        return None

    async def effective_env(*args: Any, **kwargs: Any) -> dict[str, str]:
        return {}

    async def stored_only(
        _session: Any, _ctx: Any, _intake: Any, extra: str, env: dict[str, str]
    ) -> tuple[str, dict[str, str], frozenset[str]]:
        return extra, env, frozenset()

    async def cloud_configure(*args: Any, **kwargs: Any) -> dict[str, str]:
        return cast(dict[str, str], kwargs.get("env", {}))

    async def offered(*args: Any, **kwargs: Any) -> bool:
        return False

    async def prompt_dir(*args: Any, **kwargs: Any) -> str:
        return ""

    async def system_prompt(*args: Any, **kwargs: Any) -> str:
        return "sys"

    async def provider_config(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(opening_module, "lock_bot", lock_bot)
    monkeypatch.setattr(chat_api, "resolve_turn_model", resolve_turn_model)
    monkeypatch.setattr(OpenStage, "_session_info", session_info)
    monkeypatch.setattr(OpenStage, "_live_mode", live_mode)
    monkeypatch.setattr(OpenStage, "_system_prompt", system_prompt)
    monkeypatch.setattr(
        "coreman.runtime.worker.chat.opening.catalog_policy.mount_for", mount_for
    )
    monkeypatch.setattr(opening_module, "mcp_runtime_supported", supported)
    monkeypatch.setattr(opening_module, "build_system_access", system_access)
    monkeypatch.setattr(opening_module, "record_issues", record_issues)
    monkeypatch.setattr(opening_module, "build_env", lambda **kw: {})
    monkeypatch.setattr(opening_module, "effective_env", effective_env)
    monkeypatch.setattr(opening_module, "attest_private_turn", lambda env, **kw: {})
    monkeypatch.setattr(opening_module, "deletion_reply", lambda payload: "delete?")
    monkeypatch.setattr("coreman.runtime.worker.chat.opening.mcp_pool.mount", _noop)
    monkeypatch.setattr(opening_module, "files_enabled", lambda: False)
    monkeypatch.setattr(opening_module, "build_turn_context", lambda **kw: "")
    monkeypatch.setattr(opening_module, "identity_tag", lambda *a: "tag")
    monkeypatch.setattr(opening_module, "collect_secrets", lambda env: frozenset())
    monkeypatch.setattr(credentials, "stored_only", stored_only)
    monkeypatch.setattr(cloud_proxy, "configure", cloud_configure)
    monkeypatch.setattr(personal, "mounted", lambda env: False)
    monkeypatch.setattr(wecom_personal, "mounted", lambda env: False)
    monkeypatch.setattr(memory, "prompt_dir", prompt_dir)
    monkeypatch.setattr(
        "coreman.runtime.worker.chat.opening.workspace_files.offered", offered
    )
    monkeypatch.setattr(custom_providers, "resolve_provider_config", provider_config)
    # 会话里按类名取到 relay 与 task；lock_bot 已被替换，不会查 Bot。
    session.rows.setdefault("RelayServer", relay)
    session.rows.setdefault("Task", task)
    assert ctx.task is task


async def _run_opening(
    monkeypatch: pytest.MonkeyPatch, setting: int | None
) -> dict[str, Any]:
    bot_id, relay_id, node_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    bot = SimpleNamespace(
        id=bot_id,
        kind="standard",
        enabled=True,
        platform="wecom",
        model="vllm/claude-sonnet-4-6",
        working_dir="/data/work/sales",
        relay_server_id=relay_id,
        dev_mode=False,
        workspace_env_note="",
        owner_id=None,
        sse_timeout_seconds=600,
        verbosity_level=4,
        rich_cards=False,
        bot_key="sales_bot",
        unprompted_system_tokens=False,
    )
    relay = SimpleNamespace(
        id=relay_id,
        name="r1",
        is_active=True,
        model_provider="claude",
        runtime_node_id=node_id,
    )
    task = SimpleNamespace(
        id=1,
        kind=BOT_HELP_KIND,
        payload={api_tasks_service.SILENT_KEY: True},
        cancel_requested_at=None,
        status="running",
        claimed_at=None,
        run_after=None,
        inbound_event_id=None,
    )
    inbound = SimpleNamespace(
        id=uuid.uuid4(),
        kind="message",
        payload={},
        reply_context={},
        platform="wecom",
        bot_id=None,
        chat_id="chat-1",
        chat_type="single",
    )
    speaker = Speaker("wx-user", None, None, None)
    intake = Intake(
        bot=cast(Any, bot),
        relay=cast(Any, relay),
        inbound=cast(Any, inbound),
        speaker=speaker,
        chat_id="chat-1",
        chat_type="single",
        session_key="sess-1",
        text="hello",
        message_type="text",
    )
    session = FakeSession({})
    store = FakeSettings(setting)
    ctx = SimpleNamespace(
        task=task,
        session_factory=lambda: session,
        settings_store=store,
        public_base_url="http://coreman.test",
        log=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None),
        locale="zh",
        clock=lambda: 0.0,
        cipher=object(),
        business_token_providers=(),
        external_jwt_key=None,
        issued_ahead=None,
        turn_notes=[],
        trigger_note="",
        group_history=None,
        cancel_event=asyncio.Event(),
        handoff_summarizer=None,
        private_turn=False,
        personal_tools_turn=False,
        secrets=frozenset(),
    )
    _set_opening_environment(
        monkeypatch, bot=bot, relay=relay, task=task, ctx=ctx, session=session
    )
    captured = _recorder(monkeypatch, opening_module)
    with pytest.raises(_Stop):
        await OpenStage()._open(
            cast(Any, session), cast(Any, ctx), intake, cast(Any, relay), 0.0
        )
    return captured


def _set_cron_environment(
    monkeypatch: pytest.MonkeyPatch,
    *,
    bot: SimpleNamespace,
    relay: SimpleNamespace,
    job: SimpleNamespace,
    actor: SimpleNamespace,
    run: SimpleNamespace,
    session: FakeSession,
) -> None:
    async def precheck(*args: Any, **kwargs: Any) -> PrecheckResult:
        return PrecheckResult(True, "", "ok")

    async def mount_for(*args: Any, **kwargs: Any) -> None:
        return None

    async def supported(*args: Any, **kwargs: Any) -> bool:
        return False

    async def system_access(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(issued=[], subject="", note="", env={}, prompt="")

    async def effective_env(*args: Any, **kwargs: Any) -> dict[str, str]:
        return {}

    async def operator(*args: Any, **kwargs: Any) -> Speaker:
        return Speaker("wx-user", actor.id, actor.login_name, actor.display_name)

    async def configure_cron(*args: Any, **kwargs: Any) -> tuple[Any, Any, frozenset[str]]:
        return kwargs.get("extra", ""), kwargs.get("env", {}), frozenset()

    async def cloud_configure(*args: Any, **kwargs: Any) -> dict[str, str]:
        return cast(dict[str, str], kwargs.get("env", {}))

    async def load_segments(*args: Any, **kwargs: Any) -> list[Any]:
        return []

    async def prompt_dir(*args: Any, **kwargs: Any) -> str:
        return ""

    async def offered(*args: Any, **kwargs: Any) -> bool:
        return False

    async def provider_config(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(cron_module, "run_precheck_in_thread", precheck)
    monkeypatch.setattr(
        "coreman.runtime.worker.cron_handler.catalog_policy.mount_for", mount_for
    )
    monkeypatch.setattr(cron_module, "mcp_runtime_supported", supported)
    monkeypatch.setattr(cron_module, "build_system_access", system_access)
    monkeypatch.setattr(cron_module, "record_issues", _noop)
    monkeypatch.setattr(cron_module, "effective_env", effective_env)
    monkeypatch.setattr("coreman.runtime.worker.cron_handler.mcp_pool.mount", _noop)
    monkeypatch.setattr(cron_module, "build_env", lambda **kw: {})
    monkeypatch.setattr(cron_module, "build_system_prompt", lambda **kw: "sys")
    monkeypatch.setattr(cron_module, "load_segments", load_segments)
    monkeypatch.setattr(cron_module, "build_turn_context", lambda **kw: "")
    monkeypatch.setattr(cron_module, "identity_tag", lambda *a: "tag")
    monkeypatch.setattr(cron_module, "collect_secrets", lambda env: frozenset())
    monkeypatch.setattr(cron_module, "sanitize_user_input", lambda text: text)
    monkeypatch.setattr(cron_module, "with_reply_images", lambda text, *a: text)
    monkeypatch.setattr(cron_module, "rich_cards_prompt", lambda *a: "")
    monkeypatch.setattr(cron_module, "require_operator", operator)
    monkeypatch.setattr(cron_module, "resolve_provider_config", provider_config)
    monkeypatch.setattr(work_tools, "mount", lambda *a, **k: False)
    monkeypatch.setattr(credentials, "configure_cron", configure_cron)
    monkeypatch.setattr(cloud_proxy, "configure", cloud_configure)
    monkeypatch.setattr(memory, "prompt_dir", prompt_dir)
    monkeypatch.setattr("coreman.runtime.worker.cron_handler.workspace_files.offered", offered)
    assert bot.platform == "wecom"


async def _run_cron(monkeypatch: pytest.MonkeyPatch, setting: int | None) -> dict[str, Any]:
    bot_id, user_id, relay_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    actor = SimpleNamespace(
        id=user_id, login_name="owner", display_name="Owner", status="active", source="local"
    )
    bot = SimpleNamespace(
        id=bot_id,
        kind="standard",
        enabled=True,
        platform="wecom",
        model="vllm/claude-sonnet-4-6",
        working_dir="/data/work/sales",
        relay_server_id=relay_id,
        dev_mode=False,
        effort_level=None,
        verbosity_level=4,
        system_prompt="你是销售",
        merged_system_prompt="你是销售",
        sse_timeout_seconds=600,
        rich_cards=False,
        bot_key="sales_bot",
    )
    relay = SimpleNamespace(
        id=relay_id,
        name="r1",
        is_active=True,
        model_provider="claude",
        runtime_node_id=None,
    )
    job = SimpleNamespace(
        id=uuid.uuid4(),
        enabled=True,
        bot_id=bot_id,
        running_task_id=1,
        expires_at=None,
        execution_mode="ai",
        created_by=uuid.uuid4(),
    )
    run = SimpleNamespace(status="running", executed_by=user_id, prompt="", private=False)
    task = SimpleNamespace(
        id=1,
        kind="cron_run",
        bot_id=bot_id,
        user_id=user_id,
        payload={"cron_job_id": str(job.id), "config": {"prompt": "每日汇报"}},
    )
    session = FakeSession({"CronJob": job, "Bot": bot, "User": actor, "CronRun": run})
    session.rows["RelayServer"] = relay
    ctx = SimpleNamespace(
        task=task,
        session_factory=lambda: session,
        settings_store=FakeSettings(setting),
        cipher=object(),
        external_jwt_key=None,
        business_token_providers=(),
        public_base_url="http://coreman.test",
        turn_notes=[],
        secrets=frozenset(),
        locale="zh",
        log=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None),
    )
    _set_cron_environment(
        monkeypatch, bot=bot, relay=relay, job=job, actor=actor, run=run, session=session
    )
    captured = _recorder(monkeypatch, cron_module)
    with pytest.raises(_Stop):
        await CronRunHandler()._run(cast(Any, ctx))
    return captured


async def test_opening_forwards_configured_context_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = await _run_opening(monkeypatch, 500_000)
    assert captured["max_context_tokens"] == 500_000
    assert captured["body"]["max_context_tokens"] == 500_000


async def test_opening_omits_context_limit_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = await _run_opening(monkeypatch, None)
    assert captured["max_context_tokens"] is None
    assert "max_context_tokens" not in captured["body"]


async def test_opening_ignores_out_of_range_context_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = await _run_opening(monkeypatch, 149_999)
    assert captured["max_context_tokens"] is None
    assert "max_context_tokens" not in captured["body"]


async def test_cron_forwards_configured_context_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = await _run_cron(monkeypatch, 500_000)
    assert captured["max_context_tokens"] == 500_000
    assert captured["body"]["max_context_tokens"] == 500_000


async def test_cron_omits_context_limit_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = await _run_cron(monkeypatch, None)
    assert captured["max_context_tokens"] is None
    assert "max_context_tokens" not in captured["body"]


async def test_cron_ignores_out_of_range_context_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = await _run_cron(monkeypatch, 149_999)
    assert captured["max_context_tokens"] is None
    assert "max_context_tokens" not in captured["body"]
