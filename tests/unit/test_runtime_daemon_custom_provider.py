from __future__ import annotations

import base64
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from runtime_daemon import agent as agent_module
from runtime_daemon import daemon as module
from runtime_daemon.daemon import Daemon


@pytest.fixture
def node(tmp_path):
    root = tmp_path / "projects"
    (root / "bot-1").mkdir(parents=True)
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"workspace_root": str(root), "api_url": "http://localhost"}))
    daemon = Daemon(path)
    daemon.socket_dir = Path(tempfile.mkdtemp(dir="/tmp"))
    for provider, relay_id in (("claude", "relay-1"), ("opencode", "relay-2")):
        daemon.agents[provider] = agent_module.Agent(
            root=root,
            home=tmp_path / "home",
            api_url="http://localhost",
            token="synthetic-test-token-123456789",
            relay_id=relay_id,
        )
    return daemon


def command(data, provider="opencode", path="/v1/chat/completions"):
    return {
        "id": "test",
        "provider": provider,
        "method": "POST",
        "path": path,
        "body": base64.b64encode(json.dumps(data).encode()).decode(),
    }


def provider_config():
    return {
        "slug": "my-gw",
        "protocol": "anthropic",
        "base_url": "https://gateway.example.com",
        "api_key": "sk-live-secret",
        "model_id": "claude-sonnet-4-6",
        "extra_headers": {"Authorization": "Bearer header-secret"},
    }


def test_driver_capabilities_advertise_custom_provider():
    assert "custom_provider_v1" in module.DRIVER_CAPABILITIES["opencode"]
    for provider in ("claude", "codex", "antigravity"):
        assert "custom_provider_v1" not in module.DRIVER_CAPABILITIES[provider]


async def test_assistant_only_never_reports_custom_provider(node, monkeypatch):
    monkeypatch.setattr(module, "cli_status", lambda provider, env=None: {"installed": False})
    node.assistant_only = True
    await node.discover()
    for provider in ("claude", "codex", "opencode", "antigravity"):
        assert node.capabilities[provider]["custom_provider_v1"] is False


def test_validate_command_passes_provider_config_to_driver(node, tmp_path):
    cfg = provider_config()
    node.trust_file = tmp_path / "trust.pem"
    payload = {"working_dir": "bot-1", "env_vars": {}, "provider_config": cfg}
    out = node.validate_command(command(payload))
    assert out["provider_config"] == {**cfg, "ca_file": str(node.trust_file)}
    # Without a custom trust bundle the driver gets exactly the platform config.
    node.trust_file = None
    out = node.validate_command(command(payload))
    assert out["provider_config"] == cfg


@pytest.mark.parametrize("key", ["assistant_only", "sandbox"])
def test_validate_command_blocks_provider_config_in_assistant_sandbox(node, key):
    cfg = provider_config()
    payload = {"working_dir": "bot-1", "env_vars": {}, "provider_config": cfg}
    if key == "assistant_only":
        node.assistant_only = True
    else:
        payload["sandbox"] = True
    with pytest.raises(ValueError, match="自定义模型供应商"):
        node.validate_command(command(payload))


@pytest.mark.parametrize("provider", ["antigravity", "codex", "claude"])
def test_validate_command_blocks_provider_config_for_unsupported_backend(node, provider):
    root = Path(node.config["workspace_root"])
    node.agents[provider] = agent_module.Agent(
        root=root,
        home=Path(node.config["workspace_root"]).parent / "home",
        api_url="http://localhost",
        token="synthetic-test-token-123456789",
        relay_id=f"relay-{provider}",
    )
    payload = {"working_dir": "bot-1", "env_vars": {}, "provider_config": provider_config()}
    with pytest.raises(ValueError, match="不支持自定义模型供应商"):
        node.validate_command(command(payload, provider=provider))


def test_validate_command_rejects_provider_config_off_chat_path(node):
    payload = {"working_dir": "bot-1", "env_vars": {}, "provider_config": provider_config()}
    with pytest.raises(ValueError):
        node.validate_command(command(payload, path="/"))


def test_redact_provider_config_masks_secrets():
    data = {"model": "m", "provider_config": provider_config()}
    out = module.redact_provider_config(data)
    assert out["provider_config"]["api_key"] == "[REDACTED]"
    assert out["provider_config"]["extra_headers"] == "[REDACTED]"
    assert out["provider_config"]["base_url"] == "https://gateway.example.com"
    assert data["provider_config"]["api_key"] == "sk-live-secret"


def test_start_driver_env_has_no_provider_trust_variable(node, tmp_path, monkeypatch):
    """Driver/CLI environments stay identical when no external provider is used.

    The node trust bundle is attached only to a request carrying provider_config
    (see validate_command), never to every driver environment.
    """
    captured: dict = {}

    def fake_popen(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs["env"]
        return SimpleNamespace(poll=lambda: None)

    monkeypatch.setattr(module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(node.log_rotator, "watch", lambda path: None)
    monkeypatch.setenv("SSL_CERT_FILE", "/host/ca.pem")
    node.trust_file = tmp_path / "trust.pem"

    for provider in ("claude", "codex", "opencode"):
        node._start_driver(provider)
        env = captured["env"]
        assert "COREMAN_CA_FILE" not in env
        assert env["SSL_CERT_FILE"] == "/host/ca.pem"

