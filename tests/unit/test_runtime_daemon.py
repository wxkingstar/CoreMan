import asyncio
import base64
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from runtime_daemon.agent import COMMAND_CANCEL, Agent, OperationError, run_command
from runtime_daemon.daemon import Daemon
from runtime_daemon.install_service import systemd_quote


@pytest.mark.parametrize("silence,cancelled", [(5, False), (12, False), (25, False), (45, True)])
async def test_control_lease_does_not_cancel_short_outages(daemon, monkeypatch, silence, cancelled):
    import runtime_daemon.daemon as module

    daemon.control_deadline = 40
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: silence))
    active = asyncio.create_task(asyncio.sleep(60))
    daemon.tasks["one"] = active
    watcher = asyncio.create_task(daemon.watch_control_lease())
    try:
        await asyncio.sleep(0.03)
        assert active.cancelled() == cancelled
        assert ("one" in daemon.abandoned) == cancelled
    finally:
        daemon.stopping.set()
        watcher.cancel()
        active.cancel()
        await asyncio.gather(watcher, active, return_exceptions=True)


async def test_control_lease_loss_is_logged_once_with_last_poll_error(daemon, monkeypatch, caplog):
    import runtime_daemon.daemon as module

    caplog.set_level("WARNING", logger="coreman-runtime")
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    daemon.note_poll_failure("ConnectTimeout")
    clock.now = 12.0
    daemon.note_poll_failure("ReadTimeout")
    daemon.control_ok_at, daemon.control_deadline = 0.0, 40
    clock.now = 45.0
    daemon.tasks["one"] = asyncio.create_task(asyncio.sleep(60))
    watcher = asyncio.create_task(daemon.watch_control_lease())
    try:
        await asyncio.sleep(0.6)
    finally:
        daemon.stopping.set()
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
    messages = [r.getMessage() for r in caplog.records]
    assert messages.count("Control poll failed: ConnectTimeout") == 1
    lost = [m for m in messages if m.startswith("Control lease lost")]
    assert lost == [
        "Control lease lost: no successful poll for 45s (last error: ReadTimeout); "
        "cancelling 1 running request(s)"
    ]


@pytest.mark.parametrize(
    "silence,database_outage,cancelled",
    [(45, False, True), (45, True, False), (115, True, False), (125, True, True)],
)
async def test_database_outage_holds_the_control_lease_longer(
    daemon, monkeypatch, silence, database_outage, cancelled
):
    """平台回「库暂时不可用」的 503：在跑的调用从上次轮询成功起保留到 CONTROL_DB_OUTAGE_SECONDS，
    平台那边的消费者同样在等库恢复；别的失败照旧 CONTROL_LEASE_SECONDS 就取消。"""
    import runtime_daemon.daemon as module

    daemon.control_ok_at, daemon.control_deadline = 0.0, module.CONTROL_LEASE_SECONDS
    if database_outage:
        daemon.hold_control_lease()
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: silence))
    active = asyncio.create_task(asyncio.sleep(60))
    daemon.tasks["one"] = active
    watcher = asyncio.create_task(daemon.watch_control_lease())
    try:
        await asyncio.sleep(0.03)
        assert active.cancelled() == cancelled
    finally:
        daemon.stopping.set()
        watcher.cancel()
        active.cancel()
        await asyncio.gather(watcher, active, return_exceptions=True)


def test_only_the_marked_503_counts_as_a_database_outage():
    import runtime_daemon.daemon as module
    from coreman.core.db import outage

    # 节点不依赖平台的包，标记头各写一份：两边必须一致。
    assert (module.UNAVAILABLE_HEADER, "database") == (
        outage.UNAVAILABLE_HEADER,
        outage.UNAVAILABLE_VALUE,
    )
    marked = {outage.UNAVAILABLE_HEADER: outage.UNAVAILABLE_VALUE}
    assert module.database_unavailable(httpx.Response(503, headers=marked))
    assert not module.database_unavailable(httpx.Response(503))
    assert not module.database_unavailable(httpx.Response(500, headers=marked))


@pytest.mark.parametrize("marked,delay", [(True, 2.0), (False, 10.0)])
async def test_heartbeat_is_retried_soon_during_a_database_outage(daemon, marked, delay):
    """库恢复后心跳尽快补上：平台按心跳判节点在不在线。"""
    import runtime_daemon.daemon as module

    headers = {module.UNAVAILABLE_HEADER: "database"} if marked else {}
    response = httpx.Response(503, headers=headers, request=httpx.Request("POST", "http://x"))
    pauses = []

    async def api(path, body, *, retry=False, budget=None):
        raise httpx.HTTPStatusError("unavailable", request=response.request, response=response)

    async def pause(seconds):
        pauses.append(seconds)
        daemon.stopping.set()

    async def refresh_live(force=False):
        return None

    daemon.api, daemon.pause, daemon.refresh_live = api, pause, refresh_live
    await daemon.heartbeat_loop()
    assert pauses == [delay]


async def test_frame_retry_deadline_includes_inflight_request(daemon, monkeypatch):
    import httpx

    import runtime_daemon.daemon as module

    async def stalled(*args, **kwargs):
        await asyncio.sleep(60)

    daemon.http = SimpleNamespace(post=stalled)
    monkeypatch.setattr(module, "FRAME_RETRY_SECONDS", 0.03)
    started = time.monotonic()
    with pytest.raises(httpx.ReadTimeout):
        await daemon.api("/frames", {"seq": 1}, retry=True)
    assert time.monotonic() - started < 0.5


@pytest.fixture
def daemon(tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"workspace_root": str(root), "api_url": "http://localhost"}))
    node = Daemon(path)
    node.agents["claude"] = Agent(
        root=root, api_url="http://localhost", token="x" * 32, relay_id="test", home=tmp_path
    )
    return node


def command(data, path="/v1/chat/completions"):
    return {
        "id": "test",
        "provider": "claude",
        "method": "POST",
        "path": path,
        "body": base64.b64encode(json.dumps(data).encode()).decode(),
    }


@pytest.mark.parametrize("provider", ["claude", "codex", "opencode"])
@pytest.mark.parametrize("age", [10, 901, 3599, 3601])
@pytest.mark.parametrize("hour", [0, 8, 9, 23])
def test_provider_idle_fallback_preserves_existing_cadence(
    daemon, monkeypatch, provider, age, hour
):
    from runtime_daemon import agent as module
    from runtime_daemon.daemon import RuntimeAgent

    daemon.config["node_token"] = "test-token"
    runtime = RuntimeAgent(daemon, provider, "test-relay")
    wall = 1800000000
    runtime.probe_model = ""  # 已收到过心跳
    runtime.last_model_check = wall - age
    calls = []
    runtime.start_background = lambda name, action: calls.append(name)

    class Stop:
        stopped = False
        rounds = 0

        def is_set(self):
            return self.stopped

        def wait(self, _):
            self.rounds += 1
            self.stopped = self.rounds >= 3

    runtime.stop = Stop()

    class InlineThread:
        def __init__(self, *, target, **_):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(module.threading, "Thread", InlineThread)
    monkeypatch.setattr(module.time, "time", lambda: wall)
    monkeypatch.setattr(
        module.time, "localtime", lambda: time.struct_time((2026, 11, 4, hour, 0, 0, 2, 308, -1))
    )
    runtime.start_schedules()
    expected = (age >= 900) if provider == "claude" else (9 <= hour <= 23 and age >= 3600)
    assert ("health-check" in calls) is expected
    assert calls.count("health-check") == int(expected)


@pytest.mark.parametrize(
    ("heartbeat", "expected"),
    [
        ({"opencode": "opencode/default"}, "opencode/default"),
        # 旧服务端的心跳不带 probe_models：收到心跳后沿用驱动发现的第一个。
        (None, "opencode/first-discovered"),
    ],
)
def test_first_health_check_after_restart_waits_for_server_model(
    daemon, monkeypatch, heartbeat, expected
):
    """定时检查在第一次心跳之前就启动：没拿到平台指定的模型时不能用列表第一个去探测。"""
    import runtime_daemon.agent as module
    from runtime_daemon.daemon import RuntimeAgent

    daemon.config["node_token"] = "test-token"
    runtime = RuntimeAgent(daemon, "opencode", "test-relay")
    runtime.model = "opencode/first-discovered"
    daemon.agents["opencode"] = runtime
    probed = []
    runtime.start_background = lambda name, action: (
        probed.append(runtime.probe_model or runtime.model) if name == "health-check" else None
    )

    class Stop:
        rounds = 0

        def is_set(self):
            return self.rounds >= 4

        def wait(self, _):
            self.rounds += 1
            if self.rounds == 2:
                assert probed == []
                daemon.apply_probe_models(heartbeat)

    runtime.stop = Stop()

    class InlineThread:
        def __init__(self, *, target, **_):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(module.threading, "Thread", InlineThread)
    monkeypatch.setattr(
        module.time, "localtime", lambda: time.struct_time((2026, 11, 4, 12, 0, 0, 2, 308, -1))
    )
    runtime.start_schedules()
    assert probed == [expected]


def test_recent_activity_only_suppresses_matching_seat(daemon):
    current = time.time() - 10
    daemon.apply_model_activity(
        {"claude": {"observed_at": "2026-01-01T00:00:00Z", "seat_id": "retired"}}
    )
    assert not getattr(daemon.agents["claude"], "last_model_check", 0)
    from datetime import datetime

    daemon.apply_model_activity(
        {
            "claude": {
                "observed_at": datetime.fromtimestamp(current, UTC).isoformat(),
                "seat_id": daemon.seats.active("claude"),
            }
        }
    )
    assert daemon.agents["claude"].last_model_check == pytest.approx(current, abs=1e-6, rel=0)


def test_heartbeat_reports_the_package_version(daemon, monkeypatch):
    """心跳带的是包的版本（发布包里含构建的提交号），节点列表的版本列由它更新。"""
    import runtime_daemon.daemon as module

    monkeypatch.setattr(module, "__version__", "0.2.0+0123456789ab")
    assert daemon.heartbeat_body()["version"] == "0.2.0+0123456789ab"


def test_root_change_is_durable_and_updates_agents(daemon, tmp_path):
    target = str(tmp_path / "new-projects")
    daemon.apply_root_change({"id": "change-1", "path": target, "status": "pending"})
    assert daemon.agents["claude"].root == Path(target)
    saved = json.loads(daemon.config_path.read_text())
    assert saved["workspace_root"] == target
    assert saved["root_change_result"] == {"id": "change-1", "path": target, "status": "applied"}
    assert (
        Daemon(daemon.config_path).heartbeat_body()["root_change_result"]
        == saved["root_change_result"]
    )


def test_root_change_rejects_symlink_and_keeps_old_root(daemon, tmp_path):
    old = daemon.config["workspace_root"]
    (tmp_path / "link").symlink_to(tmp_path / "projects")
    daemon.apply_root_change({"id": "bad", "path": str(tmp_path / "link"), "status": "pending"})
    assert daemon.config["workspace_root"] == old
    assert daemon.agents["claude"].root == Path(old)
    assert daemon.config["root_change_result"]["status"] == "failed"


def test_root_change_symlink_loop_does_not_kill_heartbeats(daemon, tmp_path):
    old = daemon.config["workspace_root"]
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    daemon.apply_root_change({"id": "loop", "path": str(loop), "status": "pending"})
    assert daemon.config["workspace_root"] == old
    assert daemon.heartbeat_body()["root_change_result"]["status"] == "failed"


def test_root_change_write_failure_does_not_ack_or_change_agents(daemon, tmp_path, monkeypatch):
    old = daemon.config["workspace_root"]

    def unwritable():
        raise OSError("read-only disk")

    monkeypatch.setattr(daemon, "save", unwritable)
    daemon.apply_root_change(
        {"id": "write-failure", "path": str(tmp_path / "new"), "status": "pending"}
    )
    assert daemon.config["workspace_root"] == old
    assert daemon.agents["claude"].root == Path(old)
    assert "root_change_result" not in daemon.config


def test_root_change_flushes_config_and_parent_before_ack(daemon, tmp_path, monkeypatch):
    import os
    import stat

    synced = []
    original = os.fsync

    def sync(fd):
        synced.append("directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
        original(fd)

    monkeypatch.setattr(os, "fsync", sync)
    daemon.apply_root_change(
        {"id": "durable", "path": str(tmp_path / "durable"), "status": "pending"}
    )
    assert synced == ["file", "directory"]
    assert daemon.heartbeat_body()["root_change_result"]["status"] == "applied"


def test_root_change_replayed_after_restart_is_not_applied_again(daemon, tmp_path):
    target = str(tmp_path / "new")
    change = {"id": "once", "path": target, "status": "pending"}
    daemon.apply_root_change(change)
    restarted = Daemon(daemon.config_path)
    # The root is now temporarily unwritable/non-directory, but an old request
    # is only acknowledged again, never re-executed or changed into a failure.
    Path(target).rmdir()
    Path(target).write_text("blocked")
    restarted.apply_root_change(change)
    assert restarted.config["root_change_result"]["status"] == "applied"


async def test_root_change_waits_for_active_work(daemon, tmp_path):
    old = daemon.config["workspace_root"]
    active = asyncio.create_task(asyncio.sleep(60))
    daemon.tasks["busy"] = active
    try:
        daemon.apply_root_change(
            {"id": "later", "path": str(tmp_path / "new"), "status": "pending"}
        )
        assert daemon.config["workspace_root"] == old
        assert "root_change_result" not in daemon.config
    finally:
        active.cancel()
        await asyncio.gather(active, return_exceptions=True)


def test_workspace_and_identity_protection(daemon, tmp_path):
    root = Path(daemon.config["workspace_root"])
    result = daemon.validate_command(
        command({"working_dir": str(root / "hello world"), "session_id": "test-1"})
    )
    assert result["working_dir"] == str(root / "hello world")
    (root / "escape").symlink_to(tmp_path)
    for payload in [
        {"working_dir": str(root / "escape/x")},
        {"working_dir": str(root / "hello"), "env_vars": {"HOME": "/root"}},
        {"working_dir": str(root / "hello"), "session_id": "../../secret"},
        {"working_dir": str(root / "hello"), "add_dirs": [str(tmp_path)]},
    ]:
        with pytest.raises((ValueError, OperationError)):
            daemon.validate_command(command(payload))
    with pytest.raises(ValueError):
        daemon.validate_command(command({}, path="http://example.test/"))
    # 控制类变量整单拒绝，错误里点名键（不含值），便于管理员定位要删的配置。
    payload = {
        "working_dir": str(root / "hello"),
        "env_vars": {"ANTHROPIC_BASE_URL": "https://secret.example", "LD_PRELOAD": "/x.so"},
    }
    with pytest.raises(ValueError, match="ANTHROPIC_BASE_URL, LD_PRELOAD") as excinfo:
        daemon.validate_command(command(payload))
    assert "secret.example" not in str(excinfo.value)
    ok = {"working_dir": str(root / "hello"), "env_vars": {"COREMAN_BOT_KEY": "b", "DB": "1"}}
    assert daemon.validate_command(command(ok))["env_vars"] == ok["env_vars"]


async def test_management_cancel_kills_child_process_group(tmp_path):
    cancelled = threading.Event()
    token = COMMAND_CANCEL.set(cancelled)
    try:
        task = asyncio.create_task(
            asyncio.to_thread(
                run_command, [sys.executable, "-c", "import time; time.sleep(30)"], timeout=60
            )
        )
        await asyncio.sleep(0.2)
        started = time.monotonic()
        cancelled.set()
        with pytest.raises(OperationError):
            await task
        assert time.monotonic() - started < 5
    finally:
        COMMAND_CANCEL.reset(token)


def test_systemd_quote_escapes_specifiers():
    assert systemd_quote('a b%"') == '"a b%%\\""'


def test_cli_detection_keeps_unknown_distinct(monkeypatch):
    from runtime_daemon.daemon import cli_status

    monkeypatch.setattr("runtime_daemon.daemon.shutil.which", lambda _: "/fake/codex")
    responses = iter(
        [
            SimpleNamespace(stdout="codex test", stderr="", returncode=0),
            SimpleNamespace(stdout="", stderr="not logged in", returncode=1),
        ]
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: next(responses))
    assert cli_status("codex")["login"] == "required"


def test_cli_status_reports_login_account(monkeypatch, tmp_path):
    from runtime_daemon.daemon import cli_status

    payload = base64.urlsafe_b64encode(json.dumps({"email": "dev@example.com"}).encode()).decode()
    (tmp_path / "auth.json").write_text(
        json.dumps({"tokens": {"id_token": f"h.{payload.rstrip('=')}.s"}})
    )
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr("runtime_daemon.daemon.shutil.which", lambda _: "/fake/cli")
    responses = iter(
        [
            SimpleNamespace(stdout="codex test", stderr="", returncode=0),
            SimpleNamespace(stdout="Logged in using ChatGPT", stderr="", returncode=0),
            SimpleNamespace(stdout="2.0 (Claude Code)", stderr="", returncode=0),
            SimpleNamespace(
                stdout=json.dumps({"loggedIn": True, "email": "ops@example.com"}),
                stderr="",
                returncode=0,
            ),
        ]
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: next(responses))
    assert cli_status("codex")["account"] == "dev@example.com"
    assert cli_status("claude")["account"] == "ops@example.com"


def test_no_persistent_claude_modes_in_release_source():
    root = Path(__file__).parents[2] / "runtime_daemon/drivers/cmd/relay-claude"
    assert not list(root.glob("channel*"))
    assert not list(root.glob("v3*"))
    source = (root / "main.go").read_text()
    assert "channelv3" not in source
    assert "newChanManager" not in source
    assert '"socket"' in source


@pytest.mark.parametrize(
    "provider,mode,model",
    # Claude 交给驱动选默认模型，不用模型列表第一个。
    [("claude", "plan", None), ("codex", "read-only", "test-model")],
)
@pytest.mark.parametrize(
    "content,expected",
    [
        ("OK", True),
        ("OK.", True),
        ("ok!", True),
        (" ( Ok！ ) ", True),
        ("", False),
        ("Some other reply", False),
        ("OK, ready", False),
        ("ΟΚ", False),
        ("ｏｋ", False),
        ("OK", False),
        ("!" * 1000 + "OK", False),
    ],
)
def test_health_probe_uses_provider_permission_mode(
    daemon, monkeypatch, provider, mode, model, content, expected
):
    from runtime_daemon.daemon import RuntimeAgent

    daemon.socket_dir = daemon.data_dir
    daemon.config["node_token"] = "test-token"
    daemon.config["home"] = str(daemon.data_dir)
    captured = []

    class LocalClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, path):
            return SimpleNamespace(status_code=200)

        def post(self, path, json):
            captured.append(json)
            return SimpleNamespace(
                status_code=200, json=lambda: {"choices": [{"message": {"content": content}}]}
            )

    monkeypatch.setattr("runtime_daemon.daemon.httpx.Client", LocalClient)
    agent = RuntimeAgent(daemon, provider, "test-relay")
    agent.model = "test-model"
    reports = []
    monkeypatch.setattr(agent, "report", lambda endpoint, body: reports.append(body))
    agent.health_check()
    assert captured[0]["permission_mode"] == mode
    assert captured[0].get("model") == model
    assert reports[0]["status"] == ("healthy" if expected else "unknown")
    assert reports[0]["reply_verified"] is expected
    assert reports[0]["check_kind"] == "model"
    assert reports[0]["driver_status"] == "healthy"
    assert reports[0]["requested_model"] == model


@pytest.mark.parametrize(
    "body,expected",
    [
        ({"total_requests": 1, "rate_limits": {"seven_day": {"used_percentage": 6}}}, True),
        ({"total_requests": 0, "rate_limits": None}, False),
        # 旧驱动的 /v1/stats 没有该字段。
        ({"total_requests": 0}, False),
    ],
)
def test_claude_limits_come_from_driver_stats(daemon, monkeypatch, body, expected):
    from runtime_daemon.daemon import RuntimeAgent

    daemon.socket_dir = daemon.data_dir
    daemon.config["node_token"] = "test-token"
    paths = []

    class LocalClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, path):
            paths.append(path)
            return httpx.Response(200, json=body, request=httpx.Request("GET", path))

    monkeypatch.setattr("runtime_daemon.daemon.httpx.Client", LocalClient)
    agent = RuntimeAgent(daemon, "claude", "test-relay")
    assert agent.claude_limits() == (body["rate_limits"] if expected else None)
    assert paths == ["/v1/stats"]


@pytest.mark.parametrize("blocked_at", ["driver", "report"])
def test_quota_io_leaves_driver_lock_free(daemon, monkeypatch, blocked_at):
    from runtime_daemon.daemon import RuntimeAgent

    daemon.socket_dir = daemon.data_dir
    daemon.config["node_token"] = "test-token"
    agent = RuntimeAgent(daemon, "claude", "test-relay")
    entered, release = threading.Event(), threading.Event()
    reports = []

    def block(stage):
        if blocked_at == stage:
            entered.set()
            assert release.wait(5)

    def read(path):
        assert path == daemon.socket_path("claude", 0)
        block("driver")
        return {"observed_at": "t1", "seven_day": {"used_percentage": 6}}

    def report(endpoint, body):
        block("report")
        reports.append(body["rate_limits"])

    monkeypatch.setattr(agent, "claude_limits", read)
    monkeypatch.setattr(agent, "report", report)
    with ThreadPoolExecutor(max_workers=1) as executor:
        probe = executor.submit(agent.probe_rate_limits)
        try:
            assert entered.wait(5)
            acquired = daemon.driver_lock.acquire(timeout=0.5)
            assert acquired
            daemon.driver_lock.release()
        finally:
            release.set()
        probe.result(timeout=5)
    assert reports[0]["seat_id"] == "default"


def test_quota_read_from_retired_generation_is_not_reported(daemon, monkeypatch):
    from runtime_daemon.daemon import RuntimeAgent

    daemon.socket_dir = daemon.data_dir
    daemon.config["node_token"] = "test-token"
    agent = RuntimeAgent(daemon, "claude", "test-relay")
    reports = []

    def read(path):
        assert path == daemon.socket_path("claude", 0)
        with daemon.driver_lock:
            daemon.driver_gen["claude"] += 1
        return {"observed_at": "t1", "seven_day": {"used_percentage": 6}}

    monkeypatch.setattr(agent, "claude_limits", read)
    monkeypatch.setattr(agent, "report", lambda *args: reports.append(args))
    agent.probe_rate_limits()
    assert reports == []


@pytest.mark.parametrize("key", ["HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"])
def test_configured_proxy_overrides_the_service_environment(daemon, monkeypatch, key):
    """Everything the CLIs do inherits this environment, so all four variables must agree."""
    from runtime_daemon.daemon import PROXY_ENV_KEYS

    for name in PROXY_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(key, "http://198.51.100.7:3128")
    daemon.config["proxy"] = "http://127.0.0.1:18080"
    daemon.apply_proxy()
    assert [os.environ[name] for name in PROXY_ENV_KEYS] == ["http://127.0.0.1:18080"] * 4
    assert daemon.proxy == {"source": "coreman", "url": "http://127.0.0.1:18080", "pending": False}


@pytest.mark.parametrize("key", ["HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"])
def test_without_configured_proxy_the_environment_is_kept_and_reported(daemon, monkeypatch, key):
    from runtime_daemon.daemon import PROXY_ENV_KEYS

    for name in PROXY_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(key, " http://198.51.100.7:3128 ")
    daemon.apply_proxy()
    assert daemon.proxy == {
        "source": "environment",
        "url": "http://198.51.100.7:3128",
        "pending": False,
    }
    # An inherited proxy is reported, never rewritten: the other variables stay as they were.
    assert [name for name in PROXY_ENV_KEYS if name in os.environ] == [key]


def test_no_proxy_anywhere_is_reported_as_none(daemon, monkeypatch):
    from runtime_daemon.daemon import PROXY_ENV_KEYS

    for name in PROXY_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    daemon.config["proxy"] = "   "
    daemon.apply_proxy()
    assert daemon.proxy == {"source": "none", "url": "", "pending": False}


def test_proxy_edited_in_config_is_pending_until_the_daemon_restarts(daemon, monkeypatch):
    from runtime_daemon.daemon import PROXY_ENV_KEYS

    for name in PROXY_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    daemon.config["proxy"] = "http://127.0.0.1:18080"
    daemon.apply_proxy()
    daemon.save()
    assert daemon.proxy_state()["pending"] is False
    edited = {**json.loads(daemon.config_path.read_text()), "proxy": "http://127.0.0.1:18081"}
    daemon.config_path.write_text(json.dumps(edited))
    assert daemon.proxy_state() == {
        "source": "coreman",
        "url": "http://127.0.0.1:18080",
        "pending": True,
    }
    # An unreadable config.json only costs the pending flag, never the heartbeat.
    daemon.config_path.write_text("{ not json")
    assert daemon.proxy_state()["pending"] is False


@pytest.mark.parametrize(
    "url,shown",
    [
        ("http://user:s3cret@proxy.example:3128", "http://proxy.example:3128"),
        ("http://p%40ss:w@rd@[::1]:8080/", "http://[::1]:8080/"),
        ("proxy.example:3128", "proxy.example:3128"),
        ("http://proxy.example:3128", "http://proxy.example:3128"),
    ],
)
def test_reported_proxy_never_carries_credentials(daemon, monkeypatch, url, shown):
    """The console shows where traffic goes; the password stays on the node."""
    from runtime_daemon.daemon import PROXY_ENV_KEYS

    for name in PROXY_ENV_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("https_proxy", url)
    daemon.apply_proxy()
    assert daemon.proxy["url"] == shown
    assert os.environ["https_proxy"] == url
    daemon.config["proxy"] = url
    daemon.apply_proxy()
    assert daemon.proxy["url"] == shown
    assert os.environ["HTTPS_PROXY"] == url
    # Redaction is display-only: the pending check still compares the real values.
    daemon.save()
    assert daemon.proxy_state()["pending"] is False


@pytest.mark.parametrize(
    "status_code,body,expected",
    [
        (200, {"choices": [{"message": {"content": "OK, no OAuth token needed"}}]}, ""),
        (500, {"error": {"message": "codex: model not supported"}}, "codex: model not supported"),
        (
            200,
            {"choices": [{"message": {"content": "Not logged in"}}], "x_relay_error": True},
            "Not logged in",
        ),
        (502, {}, "HTTP 502"),
        (200, [], "HTTP 200"),
    ],
)
def test_probe_error_only_reads_the_error(status_code, body, expected):
    """正常回复里出现认证相关字样不算失败；失败时带回错误原文。"""
    from runtime_daemon.daemon import probe_error

    assert probe_error(status_code, body) == expected


@pytest.mark.parametrize(
    "response,status,detail",
    [
        (
            {"error": {"message": "codex: model not supported"}},
            "down",
            "codex: model not supported",
        ),
        ({"error": {"message": "Failed to authenticate"}}, "auth_fail", "Failed to authenticate"),
        # 账号停用、令牌吊销时 auth status 仍报已登录，只能靠推理检查认出来。
        (
            {"error": {"message": "API Error: 400 This organization has been disabled."}},
            "auth_fail",
            "API Error: 400 This organization has been disabled.",
        ),
        (
            {"error": {"message": "Your account is on hold and can't use Claude Code."}},
            "auth_fail",
            "Your account is on hold and can't use Claude Code.",
        ),
        (
            {"error": {"message": "OAuth token revoked · Please run /login"}},
            "auth_fail",
            "OAuth token revoked · Please run /login",
        ),
    ],
)
def test_health_probe_uses_server_model_and_reports_detail(
    daemon, monkeypatch, response, status, detail
):
    from runtime_daemon.daemon import RuntimeAgent

    daemon.socket_dir = daemon.data_dir
    daemon.config["node_token"] = "test-token"
    daemon.config["home"] = str(daemon.data_dir)
    captured = []

    class LocalClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, path):
            return SimpleNamespace(status_code=200)

        def post(self, path, json):
            captured.append(json)
            return SimpleNamespace(status_code=500, json=lambda: response)

    monkeypatch.setattr("runtime_daemon.daemon.httpx.Client", LocalClient)
    agent = RuntimeAgent(daemon, "codex", "test-relay")
    daemon.agents["codex"] = agent
    agent.model = "codex/gpt-5.5"
    daemon.apply_probe_models({"codex": "codex/gpt-6.1-sol"})
    reports = []
    monkeypatch.setattr(agent, "report", lambda endpoint, body: reports.append(body))
    agent.health_check()
    assert captured[0]["model"] == "codex/gpt-6.1-sol"
    assert (reports[0]["status"], reports[0]["detail"]) == (status, detail)


def test_health_probe_discards_result_when_driver_replaced(daemon, monkeypatch):
    from runtime_daemon.daemon import RuntimeAgent

    daemon.socket_dir = daemon.data_dir
    daemon.config["node_token"] = "test-token"
    daemon.config["home"] = str(daemon.data_dir)
    agent = RuntimeAgent(daemon, "codex", "test-relay")
    agent.model = "test-model"

    class LocalClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, path):
            return SimpleNamespace(status_code=200)

        def post(self, path, json):
            daemon.driver_gen["codex"] += 1
            return SimpleNamespace(
                status_code=200, json=lambda: {"choices": [{"message": {"content": "OK"}}]}
            )

    reports = []
    monkeypatch.setattr("runtime_daemon.daemon.httpx.Client", LocalClient)
    monkeypatch.setattr(agent, "report", lambda endpoint, body: reports.append(body))
    agent.health_check()
    assert reports == []
    assert not getattr(agent, "last_model_check", 0)
