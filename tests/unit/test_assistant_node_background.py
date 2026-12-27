"""助理专用实例的后台工作：启动后自动清扫和自检、按间隔重复，自检查全该关上的目录。

沙箱自检走真的判断逻辑，只把起 bubblewrap 的那一步换成替身，不要求本机是 Linux。
"""

from __future__ import annotations

import asyncio
import functools
import json
import shutil
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest

from runtime_daemon import assistant_skill_run, assistant_turns, sandbox
from runtime_daemon import daemon as module
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.test_assistant_sandbox import ALL_GOOD, fake_runner

SELF_TEST = sandbox.self_test
TRANSFER = "ab" * 16


@pytest.fixture
async def node(tmp_path, monkeypatch):
    """一台目录权限都收紧、只装了 claude 的助理专用实例；`node.probes` 是自检起沙箱的命令。"""
    # 换席位会写进程环境：先登记原值，用例结束还原。
    for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    bin_dir = tmp_path / "opt" / "claude"
    bin_dir.mkdir(parents=True)
    (bin_dir / "claude").write_text("#!/bin/sh\n")
    (bin_dir / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    data, home = tmp_path / "data", tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    data.mkdir()
    daemon = make_daemon(data, assistant_only=True, home=str(home), release=str(tmp_path / "rel"))
    for private in (data, home, data / "projects"):
        private.chmod(0o700)
    daemon.socket_dir = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
    runner, daemon.probes = fake_runner(ALL_GOOD)
    monkeypatch.setattr(
        sandbox,
        "self_test",
        functools.partial(SELF_TEST, system_name="Linux", bwrap="/usr/bin/bwrap", runner=runner),
    )

    async def no_skill_run():
        return False

    monkeypatch.setattr(assistant_skill_run, "probe", no_skill_run)
    monkeypatch.setattr(module, "cli_status", lambda provider, env=None: {"installed": False})
    daemon.requests = []

    def platform(request: httpx.Request) -> httpx.Response:
        daemon.requests.append(
            (request.method, request.url.path, request.headers.get("X-Transcript-Status"))
        )
        return httpx.Response(200, json={"code": 0})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(platform), base_url="https://coreman.example.com"
    ) as daemon.http:
        yield daemon
        await asyncio.wait_for(daemon.assistant.stop(), 5)
    shutil.rmtree(daemon.socket_dir, ignore_errors=True)


async def until(condition) -> None:
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110 自检与清扫在线程里做，没有可等的事件
            await asyncio.sleep(0.005)


async def advertised(node) -> bool:
    await node.discover()
    return node.heartbeat_body()["claude"]["assistant_sandbox_v1"]


async def test_starting_an_assistant_node_sweeps_leftovers_and_advertises_the_sandbox(node):
    # 上一次异常退出留下的一轮：转录还没传上去。
    node.assistant.turns_dir.mkdir(mode=0o700)
    left = node.assistant.turns_dir / "left"
    transcript = left / "config/projects/-work/s1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text('{"turn":"old"}\n')
    meta = {"provider": "claude", "transfer": TRANSFER, "session_id": "s1"}
    (left / "meta.json").write_text(json.dumps(meta))
    assert await advertised(node) is False

    node.start_assistant()
    await until(lambda: node.assistant.capability("claude"))
    # 自检通过之后心跳才声明能力，平台才会把助理的轮次派过来；没装的 AI 不声明。
    assert await advertised(node) is True
    assert node.heartbeat_body()["codex"]["assistant_sandbox_v1"] is False
    assert node.requests == [("PUT", f"/api/runtime/assistant-transcripts/{TRANSFER}", "ok")]
    assert not left.exists()


async def test_running_daemon_becomes_ready_for_assistants_by_itself(node, monkeypatch):
    """从守护进程的入口跑起来，不用谁再叫一声；关停之后后台循环也停。"""
    monkeypatch.setattr(module, "choose_socket_dir", lambda *_a: node.socket_dir)

    async def api(path, body=None, **_kw):
        await asyncio.sleep(0)
        return {"commands": []}

    monkeypatch.setattr(node, "api", api)
    running = asyncio.create_task(node.run())
    try:
        await until(lambda: node.assistant.capability("claude") or running.done())
        assert node.assistant.capability("claude") is True
    finally:
        node.stopping.set()
        await asyncio.wait_for(running, 10)
        node.lock_file.close()
    assert node.assistant.loop_task.done()


class Clock:
    """后台循环看到的时间：睡眠立即返回并把时钟拨过去；拨到 `until` 之后停在那里不再往下走。"""

    def __init__(self, until: float) -> None:
        self.now = 0.0
        self.until = until
        self.parked = asyncio.Event()

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if self.now + seconds > self.until:
            self.parked.set()
            await asyncio.Event().wait()
        self.now += seconds


async def test_sweep_and_self_test_repeat_on_their_own_intervals(node, monkeypatch):
    clock = Clock(until=3900)
    monkeypatch.setattr(assistant_turns, "time", NS(monotonic=clock.monotonic, time=time.time))
    background = NS(**{**vars(asyncio), "sleep": clock.sleep})
    monkeypatch.setattr(assistant_turns, "asyncio", background)
    done: list[tuple[float, str]] = []

    def step(name: str, fails_at: float):
        async def run() -> None:
            done.append((clock.now, name))
            if clock.now == fails_at:
                raise OSError("disk")

        return run

    # 清扫、自检各失败一次：之后照样按点继续。
    monkeypatch.setattr(node.assistant, "sweep", step("sweep", 600))
    monkeypatch.setattr(node.assistant, "refresh_capability", step("test", 0))
    node.start_assistant()
    await asyncio.wait_for(clock.parked.wait(), 5)
    assert done == [
        (0, "sweep"),
        (0, "test"),
        (600, "sweep"),
        (1200, "sweep"),
        (1800, "sweep"),
        (1800, "test"),
        (2400, "sweep"),
        (3000, "sweep"),
        (3600, "sweep"),
        (3600, "test"),
    ]
    await asyncio.wait_for(node.assistant.stop(), 2)
    assert node.assistant.loop_task.done()


@pytest.mark.parametrize("opened", ["home", "data_dir", "workspace_root"])
async def test_a_directory_open_to_others_keeps_the_node_out(node, opened):
    """家目录、数据目录、工作根目录任何一个别的系统用户进得来，就不声明能跑助理。"""
    await node.assistant.refresh_capability()
    assert await advertised(node) is True
    path = {
        "home": Path(node.config["home"]),
        "data_dir": node.data_dir,
        "workspace_root": Path(node.config["workspace_root"]),
    }[opened]
    path.chmod(0o750)
    await node.assistant.refresh_capability()
    assert await advertised(node) is False
    assert node.assistant.code == "private_dir_check_failed"


async def test_self_test_probes_every_login_directory_of_the_active_seats(node, tmp_path):
    home = Path(node.config["home"])
    tools = tmp_path / "tools"
    tools.mkdir()
    node.config["assistant_sandbox_ro_paths"] = [str(tools), "relative/tools"]
    seats = {provider: node.seats.create(provider, "B") for provider in ("claude", "codex")}
    for provider, seat in seats.items():
        node.seats.activate(provider, seat)
    await node.assistant.refresh_capability()
    assert node.assistant.capability("claude") is True
    # 探测命令的最后一个参数是要在沙箱里核对的清单。
    probe = next(c for c in node.probes if "-I" in c and '"hidden"' in c[-1])
    spec = json.loads(probe[-1])
    root = Path(node.config["workspace_root"])
    assert {Path(p) for p in spec["hidden"]} == {
        root,
        node.data_dir / "config.json",
        home / ".claude",
        home / ".codex",
        *(node.seats.directory(provider, seat) for provider, seat in seats.items()),
    }
    # 真实一轮会挂的只读目录都要在场：发布目录、运维另配的目录（只认绝对路径）、CLI 本体。
    assert {str(tmp_path / "rel"), str(tools), str(tmp_path / "opt/claude")} <= set(spec["ro"])
    assert not any("relative/tools" in p for p in spec["ro"])
