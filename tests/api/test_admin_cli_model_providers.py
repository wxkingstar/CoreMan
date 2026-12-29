"""管理命令：外部模型供应商与 AI 实例的绑定。"""

from __future__ import annotations

import json

from sqlalchemy import select

from coreman.core.db.models import ModelProvider, RelayProviderBinding
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.fakes.runtime_node import add_node, add_node_relay


async def test_provider_and_binding_lifecycle(cli, db_session, tmp_path, monkeypatch):  # noqa: F811
    node = await add_node(
        db_session,
        name="node-1",
        capabilities={
            "opencode": {"installed": True, "login": "ready", "custom_provider_v1": True}
        },
    )
    relay = await add_node_relay(db_session, node=node, provider="opencode")
    await db_session.commit()
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "alice")
    key, headers = tmp_path / "key", tmp_path / "headers.json"
    key.write_text("sk-secret-123456\n")
    headers.write_text('{"X-Tenant": "tenant-secret-a"}')

    async def ok(*argv: str) -> str:
        code, out, err = await cli(*argv, "--as", "ops")
        assert code == 0, err
        assert "sk-secret-123456" not in out and "tenant-secret-a" not in out
        return out

    async def refused(*argv: str) -> str:
        code, _, err = await cli(*argv, "--as", "ops")
        assert code == 1
        return err

    create = (
        *("model-providers", "create", "gw", "--name", "网关"),
        *("--endpoint", "openai_chat=https://gw.example.com/v1", "--api-key-file", str(key)),
        *("--headers-file", str(headers), "--model", "m1=模型一", "--model", "m2"),
    )
    code, _, _ = await cli(*create, "--as", "alice")
    assert code == 1
    await ok(*create)
    assert "gw" in await ok("model-providers", "list")
    shown = json.loads(await ok("model-providers", "show", "gw", "--json"))
    assert shown["models"] == [
        {"id": "m1", "display_name": "模型一"},
        {"id": "m2", "display_name": None},
    ]

    await ok("model-providers", "set", "gw", "--name", "新网关")
    # 改地址要重新给密钥和请求头。
    moved = ("model-providers", "set", "gw", "--endpoint", "openai_chat=https://new.example.com/v1")
    assert "--headers-file" in await refused(*moved)
    await ok(*moved, "--api-key-file", str(key), "--headers-file", str(headers))
    row = await db_session.scalar(select(ModelProvider))
    assert row.display_name == "新网关"
    assert row.endpoints == {"openai_chat": "https://new.example.com/v1"}

    async def probe(*_args, protocol=None, model_id=None):  # type: ignore[no-untyped-def]
        return {
            "ok": model_id == "m2",
            "protocol": protocol or "openai_chat",
            "model_id": model_id or "m1",
            "status_code": 200,
            "latency_ms": 1,
            "message": "已测试",
        }

    monkeypatch.setattr("coreman.api.routers.model_providers.probe_provider", probe)
    await ok("model-providers", "test", "gw", "--protocol", "openai_chat", "--model", "m2")
    await refused("model-providers", "test", "gw")

    at = ("node-1", "opencode")
    await ok("runtimes", "provider-bind", *at, "gw", "--model", "m1")
    assert "opencode/ext/gw/m1" in await ok("runtimes", "providers", *at)
    await ok("runtimes", "provider-set", *at, "gw", "--model", "m2", "--active", "off")
    binding = await db_session.scalar(select(RelayProviderBinding))
    assert (binding.allowed_models, binding.is_active) == (["m2"], False)
    await ok("runtimes", "subscription-models", *at, "off")
    await db_session.refresh(relay)
    assert relay.allow_subscription_models is False

    assert "--yes" in await refused("runtimes", "provider-unbind", *at, "gw")
    assert "解除绑定" in await refused("model-providers", "delete", "gw", "--yes")
    await ok("runtimes", "provider-unbind", *at, "gw", "--yes")
    await ok("model-providers", "delete", "gw", "--yes")
    assert await db_session.scalar(select(ModelProvider.id)) is None
