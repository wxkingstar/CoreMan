"""Daemon behaviour behind the deployment fixes: TLS wiring, socket self-healing, fatal errors."""

import json
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import runtime_daemon.daemon as module
from runtime_daemon.daemon import HEAL_DEFER_ROUNDS, SOCKET_FAILURE_LIMIT, RuntimeAgent
from runtime_daemon.lifecycle import EXIT_CONFIG, FatalConfigError
from tests.unit.runtime_daemon_support import make_daemon, make_pki

FAKE_DRIVER = """
import argparse, http.server, json, socketserver
parser = argparse.ArgumentParser()
for flag in ("--socket", "--parent-pid", "--sessions-dir", "--log-file"):
    parser.add_argument(flag)
args = parser.parse_args()

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"data": [{"id": "fake-model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        print("request", flush=True)

print("listening", flush=True)
socketserver.UnixStreamServer(args.socket, Handler).serve_forever()
"""


def fake_status(provider):
    return {
        "installed": provider == "claude",
        "version": "test",
        "login": "ready",
        "health": "unknown",
        "models": [],
        "detail": "",
    }


@pytest.fixture
def healing_daemon(tmp_path, monkeypatch):
    release = tmp_path / "release"
    driver = release / "runtime_daemon/bin/runtime-claude"
    driver.parent.mkdir(parents=True)
    driver.write_text("#!" + sys.executable + "\n" + FAKE_DRIVER)
    driver.chmod(0o700)
    daemon = make_daemon(tmp_path, release=str(release))
    # pytest paths exceed the sockaddr limit on macOS.
    daemon.socket_dir = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
    monkeypatch.setattr(module, "cli_status", fake_status)
    yield daemon
    for process in daemon.drivers.values():
        if process.poll() is None:
            process.kill()
            process.wait()
    for agent in daemon.agents.values():
        agent.stop.set()
    shutil.rmtree(daemon.socket_dir, ignore_errors=True)


async def test_discovery_restarts_a_driver_whose_socket_directory_was_cleaned(healing_daemon):
    daemon = healing_daemon
    await daemon.discover()
    assert daemon.capabilities["claude"]["models"] == ["fake-model"]
    first = daemon.drivers["claude"]
    # tmpfiles/tmpwatch remove idle entries while the driver process keeps running.
    shutil.rmtree(daemon.socket_dir)
    assert daemon.driver_fault("claude") == "socket missing"
    await daemon.discover()
    second = daemon.drivers["claude"]
    assert second is not first and first.poll() is not None and second.poll() is None
    assert daemon.capabilities["claude"]["models"] == ["fake-model"]
    assert daemon.socket_path("claude").is_socket()
    assert daemon.socket_dir.stat().st_mode & 0o777 == 0o700
    log = daemon.data_dir / "claude.log"
    assert log.stat().st_mode & 0o777 == 0o600
    assert log in daemon.log_rotator.targets


def sleeping_process() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


async def test_restart_waits_for_running_requests_but_not_forever(healing_daemon):
    daemon = healing_daemon
    process = sleeping_process()
    daemon.drivers["claude"] = process
    daemon.task_info["call-1"] = {"provider": "claude"}
    await daemon.heal_driver("claude")
    assert process.poll() is None and daemon.heal_deferrals["claude"] == 1
    daemon.heal_deferrals["claude"] = HEAL_DEFER_ROUNDS
    await daemon.heal_driver("claude")
    assert process.poll() is not None


def test_refused_connections_count_toward_a_restart(healing_daemon):
    daemon = healing_daemon
    daemon.drivers["claude"] = process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"]
    )
    stale = socket.socket(socket.AF_UNIX)
    stale.bind(str(daemon.socket_path("claude")))
    stale.close()  # the file stays, nothing listens
    assert daemon.driver_fault("claude") == ""
    daemon.socket_failures["claude"] = SOCKET_FAILURE_LIMIT
    assert daemon.driver_fault("claude") == "socket unreachable"
    process.kill()
    process.wait()
    assert daemon.driver_fault("claude") == ""


async def test_connect_errors_increment_the_failure_count(healing_daemon, monkeypatch):
    daemon = healing_daemon
    monkeypatch.setattr(daemon, "start_driver", lambda provider: None)
    # No driver will ever bind the socket: still retry once, but skip the 3-second wait.
    monkeypatch.setattr(module, "DRIVER_CONNECT_ATTEMPTS", 2)
    monkeypatch.setattr(module, "DRIVER_CONNECT_RETRY_SECONDS", 0)
    for expected in (1, 2):
        await daemon.discover()
        assert daemon.socket_failures["claude"] == expected
    assert daemon.capabilities["claude"]["detail"] == "AI API 启动中或不可用"


def test_runtime_agent_shares_the_daemon_trust_chain(tmp_path):
    daemon = make_daemon(tmp_path)
    daemon.trust_file = tmp_path / "trust.pem"
    agent = RuntimeAgent(daemon, "claude", "relay-claude")
    assert agent.http.verify == str(daemon.trust_file)
    assert agent.http.trust_env is False
    daemon.trust_file = None
    assert RuntimeAgent(daemon, "codex", "relay-codex").http.verify is True


def test_prepare_builds_trust_chain_and_private_socket_dir(tmp_path, monkeypatch):
    pki = make_pki(tmp_path / "pki")
    daemon = make_daemon(tmp_path, ca_file=str(pki.ca))
    socket_dir = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp")) / "run"
    monkeypatch.setattr(module, "choose_socket_dir", lambda data_dir, node_id: socket_dir)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    try:
        daemon.prepare()
        assert daemon.socket_dir == socket_dir
        assert socket_dir.stat().st_mode & 0o777 == 0o700
        assert daemon.trust_file == tmp_path / "trust.pem"
        assert pki.ca.read_bytes().strip() in daemon.trust_file.read_bytes()
        assert isinstance(daemon.tls_context, ssl.SSLContext)
        assert daemon.log_rotator.thread is not None
    finally:
        daemon.log_rotator.stop()
        daemon.lock_file.close()
        shutil.rmtree(socket_dir.parent, ignore_errors=True)


def enroll_daemon(tmp_path, status, body):
    daemon = make_daemon(tmp_path, install_token="link.token")
    daemon.config.pop("backends")
    daemon.http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(status, json=body)),
        base_url="http://coreman.test",
    )
    return daemon


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 410, 422])
async def test_rejected_enrollment_is_fatal(tmp_path, status):
    daemon = enroll_daemon(tmp_path, status, {"code": status, "message": "安装链接已过期"})
    async with daemon.http:
        with pytest.raises(FatalConfigError, match="安装链接已过期") as caught:
            await daemon.enroll()
    assert f"HTTP {status}" in str(caught.value)
    assert "install_token" in daemon.config and "backends" not in daemon.config


@pytest.mark.parametrize("status", [408, 500])
async def test_transient_enrollment_errors_still_restart(tmp_path, status):
    daemon = enroll_daemon(tmp_path, status, {"code": status, "message": "busy"})
    async with daemon.http:
        with pytest.raises(httpx.HTTPStatusError):
            await daemon.enroll()


@pytest.mark.parametrize(
    "service_status,code",
    [("systemd-user", EXIT_CONFIG), ("supervised", EXIT_CONFIG), ("launchd", 0)],
)
def test_main_records_fatal_state_and_stops_the_restart_loop(
    tmp_path, monkeypatch, service_status, code
):
    daemon = make_daemon(tmp_path, service_status=service_status)

    async def rejected(self):
        raise FatalConfigError("安装注册被 CoreMan 拒绝（HTTP 410：安装链接已过期）")

    monkeypatch.setattr(module.Daemon, "run", rejected)
    monkeypatch.setattr(module, "configure_logging", lambda *args, **kwargs: [])
    monkeypatch.setattr(sys, "argv", ["daemon", "--config", str(daemon.config_path)])
    with pytest.raises(SystemExit) as caught:
        module.main()
    assert caught.value.code == code
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["fatal"] is True and state["online"] is False
    assert "安装链接已过期" in state["error"]


def test_main_exits_nonzero_on_unexpected_errors(tmp_path, monkeypatch):
    daemon = make_daemon(tmp_path)

    async def crash(self):
        raise RuntimeError("boom")

    monkeypatch.setattr(module.Daemon, "run", crash)
    monkeypatch.setattr(module, "configure_logging", lambda *args, **kwargs: [])
    monkeypatch.setattr(sys, "argv", ["daemon", "--config", str(daemon.config_path)])
    with pytest.raises(SystemExit) as caught:
        module.main()
    assert caught.value.code == 1
    assert not (tmp_path / "state.json").exists()


def declare_capabilities(daemon, monkeypatch, provider: str, capabilities: dict) -> None:
    """Install only `provider`, whose fake driver declares `capabilities` on /health."""
    release = Path(daemon.config["release"]) / "runtime_daemon/bin"
    source = (release / "runtime-claude").read_text()
    source = source.replace(
        '{"data": [{"id": "fake-model"}]}',
        '{"data": [{"id": "fake-model"}], "capabilities": ' + repr(capabilities) + "}",
    )
    driver = release / ("runtime-" + provider)
    driver.write_text(source)
    driver.chmod(0o700)
    monkeypatch.setattr(
        module, "cli_status", lambda name: {**fake_status(name), "installed": name == provider}
    )


@pytest.mark.parametrize("provider", ["claude", "codex", "opencode"])
@pytest.mark.parametrize(
    "flag",
    [
        "feishu_personal_tools_v1",
        "feishu_group_docs_v1",
        "feishu_work_docs_v1",
        "wecom_personal_tools_v1",
        "owner_session_view_v1",
    ],
)
@pytest.mark.parametrize("advertised", [None, False, "true", True])
async def test_personal_capability_comes_only_from_driver_health(
    healing_daemon, monkeypatch, advertised, flag, provider
):
    daemon = healing_daemon
    declare_capabilities(daemon, monkeypatch, provider, {flag: advertised})
    await daemon.discover()
    assert daemon.capabilities[provider][flag] is (advertised is True)


def test_both_drivers_declare_additive_personal_tools():
    for provider in module.PROVIDERS:
        assert "feishu_personal_tools_v1" in module.DRIVER_CAPABILITIES[provider]
        assert "wecom_personal_tools_v1" in module.DRIVER_CAPABILITIES[provider]
        assert "feishu_group_docs_v1" in module.DRIVER_CAPABILITIES[provider]
        assert "feishu_work_docs_v1" in module.DRIVER_CAPABILITIES[provider]
        assert "owner_session_view_v1" in module.DRIVER_CAPABILITIES[provider]
    assert "resume_fallback_v1" in module.DRIVER_CAPABILITIES["claude"]
    assert "resume_fallback_v1" in module.DRIVER_CAPABILITIES["codex"]
    assert "system_mcp_v1" in module.DRIVER_CAPABILITIES["claude"]
    assert "system_mcp_v1" in module.DRIVER_CAPABILITIES["codex"]
    assert {"resume_fallback_v1", "system_mcp_v1"} <= set(module.DRIVER_CAPABILITIES["opencode"])
    for provider in module.PROVIDERS:
        assert "session_fork_v1" in module.DRIVER_CAPABILITIES[provider]
        assert "turn_steer_v1" in module.DRIVER_CAPABILITIES[provider]
        assert "turn_steer_media_v1" in module.DRIVER_CAPABILITIES[provider]


def test_the_platform_keeps_every_capability_the_drivers_declare():
    """心跳里平台不认识的字段会被丢掉：节点声明了、平台没登记，就等于没有这个能力。"""
    from coreman.api.routers.runtime_protocol import Capability

    declared = {flag for flags in module.DRIVER_CAPABILITIES.values() for flag in flags}
    assert declared <= set(Capability.model_fields)


@pytest.mark.parametrize("advertised", [None, "true", True])
async def test_tool_trace_capability_is_forwarded_for_claude_only(
    healing_daemon, monkeypatch, advertised
):
    """工具轨迹的操作对象只有 Claude 驱动要补：它声明了才上报；别的驱动声明了也不转发。"""
    daemon = healing_daemon
    declare_capabilities(daemon, monkeypatch, "claude", {"tool_trace_v1": advertised})
    await daemon.discover()
    assert daemon.capabilities["claude"]["tool_trace_v1"] is (advertised is True)
    declare_capabilities(daemon, monkeypatch, "codex", {"tool_trace_v1": True})
    await daemon.discover()
    assert "tool_trace_v1" not in daemon.capabilities["codex"]


async def test_opencode_waits_for_its_relay_then_starts_an_agent(healing_daemon, monkeypatch):
    """注册早于 OpenCode 支持的节点：装上 CLI 先照常上报，心跳补来 relay 后再起 Agent。"""
    daemon = healing_daemon
    declare_capabilities(daemon, monkeypatch, "opencode", {"system_mcp_v1": True})
    saved = []
    monkeypatch.setattr(daemon, "save", lambda: saved.append(dict(daemon.config["backends"])))
    await daemon.discover()
    assert daemon.capabilities["opencode"]["installed"] is True
    assert daemon.capabilities["opencode"]["system_mcp_v1"] is True
    assert "opencode" not in daemon.agents
    daemon.add_backends({"opencode": {"relay_id": "relay-opencode"}, "other": {"relay_id": "x"}})
    daemon.add_backends({"claude": {"relay_id": "replaced"}, "opencode": "bad"})
    assert daemon.config["backends"]["opencode"] == {"relay_id": "relay-opencode"}
    assert daemon.config["backends"]["claude"] == {"relay_id": "relay-claude"}
    assert len(saved) == 1 and "other" not in daemon.config["backends"]
    await daemon.discover()
    assert daemon.agents["opencode"].relay_id == "relay-opencode"


@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_retired_restricted_capability_is_never_forwarded(
    healing_daemon, monkeypatch, provider
):
    # Old servers trust only the restricted flag; dropping it keeps personal credentials away.
    daemon = healing_daemon
    declare_capabilities(daemon, monkeypatch, provider, {"feishu_personal_restricted_v1": True})
    await daemon.discover()
    assert "feishu_personal_restricted_v1" not in daemon.capabilities[provider]
    assert daemon.capabilities[provider]["feishu_personal_tools_v1"] is False


@pytest.mark.parametrize(
    "reply,expected",
    [
        (httpx.Response(200, json={"capabilities": {"owner_session_view_v1": True}}), True),
        (httpx.Response(200, json={"status": "healthy"}), None),
        (httpx.Response(503, text="Codex CLI not available"), None),
        (httpx.Response(200, text="not json"), None),
        (httpx.ConnectError("gone"), None),
    ],
)
async def test_codex_capabilities_are_optional(reply, expected):
    def handle(request):
        if isinstance(reply, Exception):
            raise reply
        return reply

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://runtime"
    ) as client:
        declared = await module.optional_capabilities(client)
    assert declared.get("owner_session_view_v1") is expected


@pytest.mark.parametrize("advertised", [None, False, "true", True])
async def test_background_sessions_capability_comes_from_claude_health(
    healing_daemon, monkeypatch, advertised
):
    """后台阶段会话：只有 claude 驱动 /health 顶层的 live_sessions 是 true 才声明。"""
    daemon = healing_daemon
    release = Path(daemon.config["release"]) / "runtime_daemon/bin/runtime-claude"
    source = release.read_text().replace(
        '{"data": [{"id": "fake-model"}]}',
        '{"data": [{"id": "fake-model"}], "live_sessions": ' + repr(advertised) + "}",
    )
    release.write_text(source)
    await daemon.discover()
    assert daemon.capabilities["claude"]["claude_background_sessions_v1"] is (advertised is True)
    assert "claude_background_sessions_v1" not in daemon.capabilities["codex"]


async def test_discovery_declares_seat_quota_probe_only_where_quota_exists(
    healing_daemon, monkeypatch
):
    daemon = healing_daemon
    await daemon.discover()
    assert daemon.capabilities["claude"]["seat_quota_probe_v1"] is True
    # 没装的 AI 不声明。
    assert "seat_quota_probe_v1" not in daemon.capabilities["codex"]
    # OpenCode 没有额度数据。
    declare_capabilities(daemon, monkeypatch, "opencode", {})
    await daemon.discover()
    assert daemon.capabilities["opencode"]["seat_quota_probe_v1"] is False


async def test_discovery_keeps_seats_visible_and_does_not_overwrite_a_login(
    healing_daemon, monkeypatch
):
    daemon = healing_daemon
    await daemon.discover()
    previous = daemon.capabilities["claude"]["seats"]
    signed_in = [*previous, {"id": "aaaaaaaaaaaa", "login": "ready", "account": "b@example.com"}]
    read = daemon.seat_states

    def during_probe(provider, *args):
        states = read(provider, *args)
        if provider == "claude":
            assert daemon.heartbeat_body()[provider].get("seats") == previous
            daemon.capabilities[provider]["seats"] = signed_in
        return states

    monkeypatch.setattr(daemon, "seat_states", during_probe)
    await daemon.discover()
    assert daemon.heartbeat_body()["claude"]["seats"] == signed_in


async def test_antigravity_does_not_declare_seat_quota_probe(healing_daemon, monkeypatch):
    declare_capabilities(healing_daemon, monkeypatch, "antigravity", {})
    await healing_daemon.discover()
    assert healing_daemon.capabilities["antigravity"]["seat_quota_probe_v1"] is False


@pytest.mark.parametrize(
    "provider,expected",
    [("claude", True), ("codex", True), ("opencode", True), ("antigravity", False)],
)
async def test_state_mirror_capability_is_declared_by_the_daemon_per_backend(
    healing_daemon, monkeypatch, provider, expected
):
    """会话状态镜像是守护进程自己的能力，不看驱动；Antigravity 的会话不随换机迁移，不声明。"""
    declare_capabilities(healing_daemon, monkeypatch, provider, {})
    await healing_daemon.discover()
    assert healing_daemon.capabilities[provider]["state_mirror_v1"] is expected


@pytest.mark.parametrize("reason", ["assistant-only", "switched-off"])
async def test_node_can_stay_out_of_state_mirroring(healing_daemon, reason):
    # 助理专用实例只跑沙箱里的轮次；config.json 里 state_mirror 为 false 的节点由运维排除在外。
    if reason == "assistant-only":
        healing_daemon.assistant_only = True
    else:
        healing_daemon.config["state_mirror"] = False
    await healing_daemon.discover()
    assert healing_daemon.capabilities["claude"]["state_mirror_v1"] is False


async def test_node_without_the_directory_primitives_stays_out_of_state_mirroring(
    healing_daemon, monkeypatch
):
    from runtime_daemon import state_mirror

    monkeypatch.setattr(state_mirror, "SUPPORTED", False)
    await healing_daemon.discover()
    assert healing_daemon.capabilities["claude"]["state_mirror_v1"] is False


@pytest.mark.parametrize("provider", ["claude", "codex", "opencode", "antigravity"])
async def test_delta_sync_capability_is_declared_by_the_daemon_for_every_backend(
    healing_daemon, monkeypatch, provider
):
    """增量同步是守护进程自己的能力，只跟工作目录有关，四种后端都一样。"""
    declare_capabilities(healing_daemon, monkeypatch, provider, {})
    await healing_daemon.discover()
    assert healing_daemon.capabilities[provider]["workspace_delta_v1"] is True


async def test_file_storage_is_offered_except_on_assistant_only_nodes(healing_daemon):
    await healing_daemon.discover()
    assert healing_daemon.capabilities["claude"]["workspace_files_v1"] is True
    healing_daemon.assistant_only = True
    await healing_daemon.discover()
    assert healing_daemon.capabilities["claude"]["workspace_files_v1"] is False


async def test_ping_of_a_daemon_instance_reports_delta_sync(healing_daemon):
    await healing_daemon.discover()
    assert healing_daemon.agents["claude"].dispatch({"type": "ping"})["workspace_delta"] == 1


@pytest.mark.parametrize("reason", ["assistant-only", "switched-off", "no-primitives"])
async def test_node_can_stay_out_of_delta_sync(healing_daemon, monkeypatch, reason):
    # 助理专用实例不碰目录里的东西；config.json 里 workspace_delta 为 false 的节点由运维排除在外；
    # 缺少按目录描述符操作接口的平台上不做。
    from runtime_daemon import delta

    if reason == "assistant-only":
        healing_daemon.assistant_only = True
    elif reason == "switched-off":
        healing_daemon.config["workspace_delta"] = False
    else:
        monkeypatch.setattr(delta, "SUPPORTED", False)
    await healing_daemon.discover()
    assert healing_daemon.capabilities["claude"]["workspace_delta_v1"] is False
    assert healing_daemon.agents["claude"].dispatch({"type": "ping"})["workspace_delta"] == 0
    assert healing_daemon.agents["claude"].delta_sync is False


@pytest.mark.parametrize("provider", ["claude", "codex", "opencode", "antigravity"])
async def test_env_capability_is_declared_by_the_daemon_for_every_backend(
    healing_daemon, monkeypatch, provider
):
    """依赖目录的带走只跟工作目录有关，四种后端都一样。"""
    declare_capabilities(healing_daemon, monkeypatch, provider, {})
    await healing_daemon.discover()
    assert healing_daemon.capabilities[provider]["workspace_env_v1"] is True


@pytest.mark.parametrize("running", [False, True])
async def test_dev_preview_is_declared_with_its_setup_guide(healing_daemon, running):
    """隧道在跑才声明预览；搭建约定由 coreman-dev guide 打印，一起声明，平台就不再写进提示词。"""
    healing_daemon.dev_preview = SimpleNamespace(capability=lambda: running)
    await healing_daemon.discover()
    capability = healing_daemon.capabilities["claude"]
    assert capability["dev_preview_v1"] is running
    assert capability["dev_preview_guide_v1"] is running


async def test_ping_of_a_daemon_instance_reports_the_env_capability(healing_daemon):
    await healing_daemon.discover()
    ping = healing_daemon.agents["claude"].dispatch({"type": "ping"})
    assert ping["workspace_env"] == 1 and set(ping["platform"]) == {"os", "arch", "libc"}


@pytest.mark.parametrize(
    "reason", ["assistant-only", "switched-off", "no-delta-sync", "no-primitives"]
)
async def test_node_can_stay_out_of_env_carry(healing_daemon, monkeypatch, reason):
    # 助理专用实例不碰目录里的东西；config.json 里 workspace_env 为 false 的节点由运维排除在外；
    # 带走是增量同步的一个参数，不参与增量同步的节点也就不参与。
    from runtime_daemon import delta

    if reason == "assistant-only":
        healing_daemon.assistant_only = True
    elif reason == "switched-off":
        healing_daemon.config["workspace_env"] = False
    elif reason == "no-delta-sync":
        healing_daemon.config["workspace_delta"] = False
    else:
        monkeypatch.setattr(delta, "SUPPORTED", False)
    await healing_daemon.discover()
    assert healing_daemon.capabilities["claude"]["workspace_env_v1"] is False
    assert healing_daemon.agents["claude"].dispatch({"type": "ping"})["workspace_env"] == 0
    assert healing_daemon.agents["claude"].env_sync is False


async def test_env_can_be_switched_off_without_leaving_delta_sync(healing_daemon):
    healing_daemon.config["workspace_env"] = False
    await healing_daemon.discover()
    assert healing_daemon.capabilities["claude"]["workspace_delta_v1"] is True
    assert healing_daemon.agents["claude"].dispatch({"type": "ping"})["workspace_delta"] == 1
