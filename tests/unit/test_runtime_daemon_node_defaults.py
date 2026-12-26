"""节点自己的几处判断：读不到会话表、预览配置写错、定时任务默认开、运行环境识别、导入令牌。"""

import fcntl
import json
import os
import platform
import sys
import textwrap
import threading
import time
from pathlib import Path

import httpx
import pytest

import runtime_daemon.daemon as module
from runtime_daemon import lifecycle
from runtime_daemon.agent import OperationError
from runtime_daemon.devpreview import DevPreview
from runtime_daemon.live import FAILURE_LIMIT
from runtime_daemon.seats import DEFAULT
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.test_runtime_daemon_health import enroll_daemon, fake_status, healing_daemon
from tests.unit.test_runtime_daemon_live import FakeDrivers, daemon, session, sleeping_process

# 夹具要在本模块里可见；写进 __all__ 免得被当成没用到的 import。
__all__ = ["daemon", "healing_daemon"]

# ---- 驱动偶尔读不到后台会话表 ----


async def test_a_briefly_unreachable_driver_keeps_its_background_sessions(daemon, monkeypatch):
    drivers = FakeDrivers(monkeypatch, {"claude.sock": [session("old-1")], "claude-1.sock": []})
    old = sleeping_process()
    daemon.retired.append(("claude", 0, old))
    daemon.driver_gen["claude"] = 1
    daemon.drivers["claude"] = sleeping_process()
    await daemon.refresh_live(force=True)
    assert daemon.live_table.ids() == ["old-1"]

    drivers.lists["claude.sock"] = httpx.ConnectError("busy")
    daemon.slots_freed.clear()
    for _ in range(FAILURE_LIMIT - 1):
        await daemon.refresh_live(force=True)
        # 会话照样上报、照样占槽位，正在跑后台任务的旧驱动不停。
        assert daemon.heartbeat_body()["live_sessions"] == ["old-1"]
        assert daemon.occupied_slots() == 1 and not daemon.slots_freed.is_set()
        assert daemon.retired and old.poll() is None

    # 一直读不到才按没有处理：坏掉的旧驱动不能永远留着。
    await daemon.refresh_live(force=True)
    assert daemon.live_table.ids() == [] and daemon.slots_freed.is_set()
    assert daemon.retired == []
    old.wait(timeout=10)


async def test_only_failures_in_a_row_count_against_a_driver(daemon, monkeypatch):
    drivers = FakeDrivers(monkeypatch, {"claude.sock": [session("a")]})
    daemon.drivers["claude"] = sleeping_process()
    replies = [[session("a")], *[httpx.ReadTimeout("busy")] * (FAILURE_LIMIT - 1)] * 2
    for reply in replies:
        drivers.lists["claude.sock"] = reply
        await daemon.refresh_live(force=True)
        assert daemon.live_table.ids() == ["a"]


async def test_an_unreachable_driver_does_not_hide_the_other_generations(daemon, monkeypatch):
    down = httpx.ConnectError("busy")
    drivers = FakeDrivers(monkeypatch, {"claude.sock": down, "claude-1.sock": [session("new-1")]})
    old = sleeping_process()
    daemon.retired.append(("claude", 0, old))
    daemon.live_table.sessions[0] = [session("old-1")]
    daemon.driver_gen["claude"] = 1
    daemon.drivers["claude"] = sleeping_process()
    await daemon.refresh_live(force=True)
    assert daemon.live_table.ids() == ["old-1", "new-1"]

    # 两代各数各的失败次数：都读不到时，先后都会清空。
    drivers.lists["claude-1.sock"] = down
    for _ in range(FAILURE_LIMIT):
        await daemon.refresh_live(force=True)
    assert daemon.live_table.ids() == [] and daemon.retired == []
    old.wait(timeout=10)


async def test_a_failed_read_does_not_show_that_a_replaced_driver_is_done(daemon, monkeypatch):
    """最后一轮刚结束，可能留下了后台任务：要真的读到会话表，才能停掉换下来的驱动。"""
    drivers = FakeDrivers(
        monkeypatch, {"claude.sock": httpx.ConnectError("busy"), "claude-1.sock": []}
    )
    old = sleeping_process()
    daemon.retired.append(("claude", 0, old))
    daemon.driver_gen["claude"] = 1
    daemon.drivers["claude"] = sleeping_process()
    daemon.live_table.call_ended[0] = time.monotonic()
    for _ in range(FAILURE_LIMIT - 1):
        await daemon.refresh_live(force=True)
        assert daemon.retired and old.poll() is None
    drivers.lists["claude.sock"] = []
    await daemon.refresh_live(force=True)
    assert daemon.retired == []
    old.wait(timeout=10)


async def test_a_waiting_switch_does_not_stop_a_driver_that_missed_one_answer(daemon, monkeypatch):
    drivers = FakeDrivers(monkeypatch, {"claude.sock": [session("a")]})
    daemon.drivers["claude"] = sleeping_process()
    await daemon.refresh_live(force=True)
    drivers.lists["claude.sock"] = httpx.ConnectError("busy")
    with (daemon.data_dir / lifecycle.SWITCH_LOCK).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert not await daemon.leave_for_switch()
        assert not daemon.leaving
        drivers.lists["claude.sock"] = []
        assert await daemon.leave_for_switch()


# ---- 开发环境预览配置写错 ----

PREVIEW = {
    "domain": "dev.example.com",
    "tunnel_server": "tunnel.dev.example.com",
    "token_file": "token",
    "env_file": "env",
}


def not_installed(monkeypatch):
    monkeypatch.setattr(
        module, "cli_status", lambda provider: {**fake_status(provider), "installed": False}
    )


@pytest.mark.parametrize(
    "raw",
    [
        "dev.example.com",
        {**PREVIEW, "domain": ""},
        {**PREVIEW, "port_range": 42000},
        {**PREVIEW, "port_range": ["low", "high"]},
    ],
    ids=["not-an-object", "missing-domain", "single-port", "ports-not-numbers"],
)
async def test_a_wrong_preview_section_only_switches_previews_off(
    tmp_path, monkeypatch, caplog, raw
):
    not_installed(monkeypatch)
    caplog.set_level("WARNING", logger="coreman-runtime")
    node = make_daemon(tmp_path, dev_preview=raw)
    assert node.dev_preview is None
    assert [r for r in caplog.records if "dev_preview 配置无效" in r.getMessage()]
    # 其余照常：能上报心跳，只是不声明预览。
    await node.discover()
    assert node.heartbeat_body()["claude"]["dev_preview_v1"] is False
    assert node.heartbeat_body()["claude"]["memory_layout_v1"] is True


def test_a_valid_preview_section_is_used(tmp_path):
    node = make_daemon(tmp_path, dev_preview=PREVIEW)
    assert isinstance(node.dev_preview, DevPreview)


# ---- 定时任务 ----


@pytest.fixture
def scheduled(healing_daemon, monkeypatch):
    """两个后端都已安装；只记下排了哪些后台任务，不真的去读额度、清理磁盘。"""
    release = Path(healing_daemon.config["release"]) / "runtime_daemon/bin"
    (release / "runtime-codex").write_text((release / "runtime-claude").read_text())
    (release / "runtime-codex").chmod(0o700)
    monkeypatch.setattr(
        module,
        "cli_status",
        lambda name: {**fake_status(name), "installed": name in ("claude", "codex")},
    )
    jobs: list[tuple[str, str]] = []
    cleaned = threading.Condition()

    def record(self, name, function):
        with cleaned:
            jobs.append((self.provider, name))
            cleaned.notify_all()
        return {"success": True}

    begun: list[str] = []
    begin = module.RuntimeAgent.start_schedules

    def start(self):
        begun.append(self.provider)
        begin(self)

    monkeypatch.setattr(module.RuntimeAgent, "start_background", record)
    monkeypatch.setattr(module.RuntimeAgent, "start_schedules", start)
    healing_daemon.jobs, healing_daemon.begun, healing_daemon.cleaned = jobs, begun, cleaned
    return healing_daemon


async def test_schedules_run_unless_the_config_turns_them_off(scheduled):
    # 安装脚本不写 schedules，线上的节点全靠默认值。
    del scheduled.config["schedules"]
    await scheduled.discover()
    await scheduled.discover()
    assert scheduled.begun == ["claude", "codex"]
    wanted = {(p, "node-cleanup") for p in ("claude", "codex")} | {("claude", "health-check")}
    with scheduled.cleaned:
        assert scheduled.cleaned.wait_for(lambda: wanted <= set(scheduled.jobs), timeout=10)


async def test_schedules_can_be_turned_off(scheduled):
    scheduled.config["schedules"] = False
    await scheduled.discover()
    assert set(scheduled.agents) == {"claude", "codex"}
    assert scheduled.begun == [] and scheduled.jobs == []


# ---- 注册时上报的运行环境 ----


@pytest.fixture
def machine(monkeypatch):
    """换掉容器标记文件与两个根目录的 stat，本机是什么系统都一样。"""
    facts = {"container_file": None, "root": (1, 2), "init_root": (1, 2)}
    read_text, stat = Path.read_text, Path.stat

    def fake_read(path, *args, **kwargs):
        if str(path) != "/run/systemd/container":
            return read_text(path, *args, **kwargs)
        if facts["container_file"] is None:
            raise FileNotFoundError(str(path))
        return facts["container_file"]

    def fake_stat(path, *args, **kwargs):
        known = {"/": "root", "/proc/1/root": "init_root"}.get(str(path))
        if known is None:
            return stat(path, *args, **kwargs)
        if facts[known] is None:
            raise PermissionError(str(path))
        device, inode = facts[known]
        return os.stat_result((0o40755, inode, device, 1, 0, 0, 0, 0, 0, 0))

    def use(system="Linux", env="", **changed):
        monkeypatch.setattr(platform, "system", lambda: system)
        monkeypatch.setenv("container", env)
        facts.update(changed)

    monkeypatch.setattr(Path, "read_text", fake_read)
    monkeypatch.setattr(Path, "stat", fake_stat)
    return use


async def enrolled_environment(tmp_path, **config) -> str:
    sent = []

    def answer(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"code": 0, "data": {"backends": {}}})

    node = enroll_daemon(tmp_path, 200, {})
    node.config.update(config)
    await node.http.aclose()
    node.http = httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="http://coreman.test"
    )
    async with node.http:
        await node.enroll()
    return sent[0]["environment"]


@pytest.mark.parametrize(
    "facts,expected",
    [
        ({"env": "systemd-nspawn"}, "nspawn"),
        ({"container_file": "systemd-nspawn\n"}, "nspawn"),
        # 标记文件是空的：仍以环境变量为准。
        ({"container_file": "", "env": "systemd-nspawn"}, "nspawn"),
        # 别的容器不是 nspawn。
        ({"env": "docker"}, "host"),
        # nspawn 里两个根目录也不同：先认出容器，不能报成 chroot。
        ({"container_file": "systemd-nspawn\n", "init_root": (9, 9)}, "nspawn"),
        ({"init_root": (1, 3)}, "chroot"),
        ({"init_root": (3, 2)}, "chroot"),
        ({}, "host"),
        ({"init_root": None}, "host"),
        ({"system": "Darwin", "init_root": (9, 9)}, "host"),
    ],
    ids=[
        "nspawn-env",
        "nspawn-file",
        "nspawn-empty-file",
        "other-container",
        "nspawn-before-chroot",
        "other-inode",
        "other-device",
        "same-root",
        "root-unreadable",
        "macos",
    ],
)
async def test_enrollment_reports_where_the_node_runs(tmp_path, machine, facts, expected):
    machine(**facts)
    assert await enrolled_environment(tmp_path) == expected


async def test_an_environment_given_in_the_config_is_reported_as_is(tmp_path, machine):
    machine()
    assert await enrolled_environment(tmp_path, environment="nspawn") == "nspawn"


# ---- 导入长期令牌 ----

PASTED = "sk-ant-oat01-" + "N" * 48
CURRENT = "sk-ant-oat01-" + "C" * 48


@pytest.fixture
def recording_claude(tmp_path, monkeypatch):
    """假的 claude：记下拿到的环境，并且只认粘贴的那个令牌。"""
    record = tmp_path / "claude-env.json"
    bindir = tmp_path / "cli"
    bindir.mkdir()
    script = bindir / "claude"
    script.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(
            f"""
            import json, os, sys
            json.dump(dict(os.environ), open({str(record)!r}, "w"))
            ok = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") == {PASTED!r}
            result = "OK" if ok else "Invalid token"
            print(json.dumps({{"type": "result", "subtype": "success", "result": result}}))
            """
        )
    )
    script.chmod(0o700)
    monkeypatch.setenv("PATH", f"{bindir}:/usr/bin:/bin")
    return record


# 会让 CLI 改用别的登录或别的服务地址的变量。
EXISTING_LOGIN = {
    "ANTHROPIC_API_KEY": "existing-key",
    "ANTHROPIC_AUTH_TOKEN": "existing-token",
    "ANTHROPIC_BASE_URL": "https://gateway.example.com",
    "CLAUDE_CODE_USE_BEDROCK": "1",
}
# 出网要用的设置：少了它们，需要代理或私有证书的节点上好令牌也验证不过。
NETWORK = {
    "HTTPS_PROXY": "http://192.0.2.1:3128",
    "HTTP_PROXY": "http://192.0.2.1:3128",
    "NO_PROXY": "internal.example.com",
    "https_proxy": "http://192.0.2.1:3128",
    "http_proxy": "http://192.0.2.1:3128",
    "no_proxy": "internal.example.com",
    "NODE_EXTRA_CA_CERTS": "/etc/ssl/private-ca.pem",
    "SSL_CERT_FILE": "/etc/ssl/cert.pem",
}


@pytest.mark.parametrize("active", [True, False], ids=["current-seat", "spare-seat"])
def test_a_pasted_token_is_checked_without_the_logins_already_on_the_node(
    tmp_path, monkeypatch, recording_claude, active
):
    """带着节点原有的登录去验证，失效的令牌也会显示通过，并替换掉能用的登录。"""
    for name, value in {**EXISTING_LOGIN, **NETWORK}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", CURRENT)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "current-login"))
    node = make_daemon(tmp_path)
    monkeypatch.setattr(node, "_start_driver", lambda provider: None)
    node.capabilities["claude"] = {"installed": True, "login": "ready"}
    agent = module.RuntimeAgent(node, "claude", "relay-claude")
    spare = agent.dispatch({"type": "seat-create", "label": "B"})["seat_id"]
    seat = DEFAULT if active else spare
    request = {"type": "seat-login-complete", "method": "import_token", "seat_id": seat}

    assert agent.dispatch({**request, "token": PASTED})["success"] is True
    seen = json.loads(recording_claude.read_text())
    assert seen["CLAUDE_CODE_OAUTH_TOKEN"] == PASTED and not EXISTING_LOGIN.keys() & seen.keys()
    # 配置目录与 HOME 都是一次性的空目录，读不到任何席位里的登录，用完删掉。
    scratch = Path(seen["CLAUDE_CONFIG_DIR"])
    assert seen["HOME"] == str(scratch) and scratch.name.startswith("coreman-claude-")
    assert not scratch.exists()
    assert {name: seen.get(name) for name in NETWORK} == NETWORK

    stale = "sk-ant-oat01-" + "X" * 48
    with pytest.raises(OperationError, match="验证未通过"):
        agent.dispatch({**request, "token": stale})
    assert node.seats.env("claude", seat)["CLAUDE_CODE_OAUTH_TOKEN"] == PASTED
    agent.stop.set()
