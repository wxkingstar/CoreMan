"""受管技能从节点收到请求到脚本退出：解包、起沙箱、转发口、入口、收输出和中途停下都是真的。

bubblewrap 只有 Linux 有，这里在 PATH 里放一个同名的替身：它按收到的挂载参数把沙箱里的路径换成
主机上的，再原样起转发口和入口。真起 bubblewrap 的用例在 test_assistant_skill_run。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import fcntl
import hashlib
import io
import json
import os
import shlex
import signal
import socket
import sys
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from runtime_daemon import assistant_skill_run as skills
from runtime_daemon import daemon as daemon_module
from runtime_daemon import egress, sandbox

# box/open 里列出这一次哪些地方没隔离好，默认处处都隔离好。
STUB = r"""
import fcntl, json, os, sys
from pathlib import Path

box, argv = Path(sys.argv[1]), sys.argv[2:]
split = argv.index("--")
options, command = argv[:split], argv[split + 1 :]
mounts = {options[i + 2]: options[i + 1] for i, o in enumerate(options) if o == "--ro-bind"}
opened = json.loads((box / "open").read_text())
(box / "started").write_text(str(os.getpid()))
# 占着锁直到退出；入口另占一次，两边都没了锁才放开。
alive = os.open(box / "alive", os.O_RDWR | os.O_CREAT)
os.set_inheritable(alive, True)
fcntl.flock(alive, fcntl.LOCK_SH)


def outside(path):
    for target, source in mounts.items():
        if path == target or path.startswith(target + "/"):
            return source + path[len(target):]
    return path


split = command.index("--")
bridge, entry = command[:split], command[split + 1 :]
assert entry[1:] == ["-I", "-S", "/entry.py"]
entry = [sys.executable, "-I", "-S", str(box / "enter.py"), str(box), mounts["/skill"],
         mounts["/entry.py"]]
bridge = [sys.executable, *(outside(arg) for arg in bridge[1:])]
if "egress" in opened:
    bridge[bridge.index("--upstream") + 1] = str(box / "nowhere")
if "--chdir" in options:
    os.chdir(outside(options[options.index("--chdir") + 1]))
os.execv(sys.executable, entry if "bridge" in opened else [*bridge, "--", *entry])
"""
# 在真正的入口外面垫一层：/skill 换成主机上的目录，并补上只有真沙箱才有的几处现象。
ENTER = r"""
import fcntl, json, os, resource, runpy, socket, sys
from types import SimpleNamespace

box, package, entry = sys.argv[1:]
opened = json.load(open(box + "/open"))
alive = open(box + "/alive")
fcntl.flock(alive, fcntl.LOCK_SH)
run_path, exists = runpy.run_path, os.path.exists
setrlimit, getrlimit, asked = resource.setrlimit, resource.getrlimit, {}


def limit(kind, value):
    if kind == resource.RLIMIT_AS and sys.platform == "darwin":
        # macOS 的内核不接受收紧地址空间，只记下入口要求的值。
        asked[kind] = value
    elif kind != resource.RLIMIT_NPROC or "processes" not in opened:
        setrlimit(kind, value)


def skill_path(path, **options):
    assert path.startswith("/skill/"), path
    return run_path(package + path[len("/skill"):], **options)


resource.setrlimit = limit
resource.getrlimit = lambda kind: asked.get(kind) or getrlimit(kind)
os.statvfs = lambda path: SimpleNamespace(f_flag=0 if "package" in opened else os.ST_RDONLY)
socket.if_nameindex = lambda: [(1, "lo"), (2, "eth0")] if "network" in opened else [(1, "lo")]
inside = {"/files": "files", "/work": "work", "/turn/config": "config"}
os.path.exists = lambda path: inside[path] in opened if path in inside else exists(path)
runpy.run_path = skill_path
if "output" in opened:
    print("unexpected")
run_path(entry, run_name="__main__")
"""
REPORT = """
import json, os, resource, socket, sys

LIMITS = ("CORE", "CPU", "AS", "FSIZE", "NOFILE", "NPROC")
host, port = os.environ["HTTPS_PROXY"].removeprefix("http://").split(":")


def connect(name):
    with socket.create_connection((host, int(port)), 10) as conn:
        conn.sendall(f"CONNECT {name}:443 HTTP/1.1\\r\\n\\r\\n".encode())
        return conn.recv(64).split(b" ")[1].decode()


print("progress", file=sys.stderr)
print(json.dumps({
    "args": sys.argv[1:],
    "token": os.environ["ACCESS_TOKEN"][::-1],
    "home": os.environ["HOME"],
    "node_variables": [name for name in os.environ if name.startswith("NODE_")],
    "same_proxy": os.environ["https_proxy"] == os.environ["HTTPS_PROXY"],
    "hosts": {name: connect(name) for name in ("api.example.com", "other.example.com")},
    "in_package": os.path.exists("SKILL.md"),
    "limits": {name: resource.getrlimit(getattr(resource, "RLIMIT_" + name)) for name in LIMITS},
}))
"""


def skill(script: str, **extra) -> dict:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name, text in (("SKILL.md", "---\nname: report\n---\n"), ("tools/run.py", script)):
            entry = tarfile.TarInfo(name)
            entry.size = len(text.encode())
            archive.addfile(entry, io.BytesIO(text.encode()))
    data = buf.getvalue()
    return {
        "release_id": "12345678-abcd-1234-1234-123456789abc",
        "name": "report",
        "archive": base64.b64encode(data).decode(),
        "sha256": hashlib.sha256(data).hexdigest(),
        "entrypoint": "tools/run.py",
        "args": [],
        "domains": ["api.example.com"],
        "env": {},
        **extra,
    }


class Box:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir()
        self.leave_open()

    def leave_open(self, *places: str) -> None:
        (self.path / "open").write_text(json.dumps(places))

    def has(self, name: str) -> bool:
        return (self.path / name).exists()

    def running(self) -> bool:
        with (self.path / "alive").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    @staticmethod
    def wait(condition, seconds: float = 30) -> None:
        deadline = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < deadline
            time.sleep(0.01)

    def slow_script(self) -> str:
        """说一声开始，过几秒没人拦就说一声做完了。"""
        return (
            "import pathlib, time\n"
            f"box = pathlib.Path({str(self.path)!r})\n"
            "(box / 'begun').touch()\n"
            "time.sleep(8)\n"
            "(box / 'completed').touch()\n"
        )


@pytest.fixture
def box(tmp_path, monkeypatch):
    built = Box(tmp_path / "box")
    (built.path / "enter.py").write_text(ENTER)
    (built.path / "stub.py").write_text(STUB)
    commands = tmp_path / "commands"
    commands.mkdir()
    stub = shlex.join([sys.executable, "-I", str(built.path / "stub.py"), str(built.path)])
    (commands / "bwrap").write_text(f'#!/bin/sh\nexec {stub} "$@"\n')
    (commands / "bwrap").chmod(0o755)
    monkeypatch.setenv("PATH", f"{commands}:{os.environ['PATH']}")
    # 真沙箱有自己的网络，转发口固定；这里和别的用例共用本机的端口，换成空着的一个。
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(sandbox, "BRIDGE_PORT", port)
    monkeypatch.setattr(sandbox, "PROXY_URL", f"http://127.0.0.1:{port}")
    yield built
    if built.has("started") and built.running():
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(int((built.path / "started").read_text()), signal.SIGKILL)


# ---- 执行 -----------------------------------------------------------------------


def test_a_skill_gets_its_arguments_and_variables_under_tight_limits(box, monkeypatch):
    monkeypatch.setenv("NODE_DEPLOY_KEY", "synthetic-node-secret")
    request = skill(
        REPORT, args=["--name", "两个 词", "$literal"], env={"ACCESS_TOKEN": "synthetic-test-only"}
    )
    # 域名解析与连公网是外部的：给一个公网地址，实际连到本机。
    outside = socket.create_server(("127.0.0.1", 0))

    async def resolve(host, port):
        return ["1.1.1.1"]

    async def dial(address, port):
        return await asyncio.open_connection(*outside.getsockname())

    monkeypatch.setattr(egress, "_resolve", resolve)
    monkeypatch.setattr(egress, "_dial", dial)
    with outside:
        result = skills.run(request, threading.Event())
    assert result.get("ok") is True, result
    megabyte = 1024 * 1024
    assert json.loads(result["output"]) == {
        "args": ["--name", "两个 词", "$literal"],
        # 原样打印变量的值会让整份输出被丢弃，倒过来核对。
        "token": "synthetic-test-only"[::-1],
        "home": "/tmp",
        "node_variables": [],
        # 出网只能经转发口，只放行这个技能登记的域名。
        "same_proxy": True,
        "hosts": {"api.example.com": "200", "other.example.com": "403"},
        # 当前目录就是技能包，脚本按相对路径读得到自带的文件；写到错误输出的不算结果。
        "in_package": True,
        "limits": {
            "CORE": [0, 0],
            "CPU": [15, 15],
            "AS": [256 * megabyte] * 2,
            "FSIZE": [8 * megabyte] * 2,
            "NOFILE": [64, 64],
            "NPROC": [0, 0],
        },
    }


def test_a_cancelled_skill_stops_at_once(box):
    cancelled = threading.Event()
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(skills.run, skill(box.slow_script()), cancelled)
        box.wait(lambda: box.has("begun"))
        cancelled.set()
        assert running.result(timeout=30) == {"error": "cancelled"}
    box.wait(lambda: not box.running())
    assert not box.has("completed")


def test_a_skill_past_its_time_is_killed_not_waited_for(box, monkeypatch):
    monkeypatch.setattr(skills, "TIMEOUT", 0.5)
    assert skills.run(skill(box.slow_script()), threading.Event()) == {"error": "skill_timeout"}
    box.wait(lambda: not box.running())
    assert not box.has("completed")


# ---- 节点自检 -------------------------------------------------------------------


async def test_the_probe_passes_in_a_sealed_sandbox(box):
    assert await skills.probe() is True


@pytest.mark.parametrize(
    "place",
    [
        *("package", "processes", "network", "bridge", "egress"),
        *("files", "work", "config", "output"),
    ],
)
async def test_the_probe_fails_when_any_part_is_left_open(box, place):
    """技能包可写、不限进程数、有别的网卡、没有转发口、接不到放行代理、看得到助理的文件、工作目录或登录、输出不对。"""
    box.leave_open(place)
    assert await skills.probe() is False
    assert box.has("started")


async def test_the_probe_fails_without_bubblewrap(box, monkeypatch):
    monkeypatch.setenv("PATH", str(box.path))
    assert await skills.probe() is False


@pytest.fixture
def assistant_node(tmp_path, monkeypatch):
    config = tmp_path / "node" / "config.json"
    config.parent.mkdir()
    (tmp_path / "projects").mkdir()
    config.write_text(
        json.dumps(
            {
                "workspace_root": str(tmp_path / "projects"),
                "home": str(tmp_path / "home"),
                "api_url": "https://coreman.example.com",
                "node_id": "n1",
                "assistant_only": True,
            }
        )
    )
    daemon = daemon_module.Daemon(config)
    daemon.socket_dir = tmp_path / "sockets"
    monkeypatch.setattr(
        daemon_module, "cli_status", lambda provider, env=None: {"installed": False}
    )
    return daemon


async def capabilities(daemon, monkeypatch, extensions: set[str]) -> dict:
    # 助理轮次的自检要真的 bubblewrap，这里给定结果；技能执行的自检照跑。
    tested = sandbox.SelfTestResult(dict.fromkeys(sandbox.PROVIDERS, True), "", extensions)
    monkeypatch.setattr(sandbox, "self_test", lambda inputs: tested)
    await daemon.assistant.refresh_capability()
    await daemon.discover()
    return daemon.heartbeat_body()["claude"]


@pytest.mark.parametrize(("places", "able"), [([], True), (["network"], False)])
async def test_a_node_offers_to_run_skills_only_after_its_own_check(
    box, assistant_node, monkeypatch, places, able
):
    box.leave_open(*places)
    reported = await capabilities(assistant_node, monkeypatch, {"claude"})
    assert reported["assistant_extensions_v1"] is True
    assert reported["assistant_skill_run_v1"] is able


async def test_a_node_that_cannot_load_skills_does_not_check_running_them(
    box, assistant_node, monkeypatch
):
    reported = await capabilities(assistant_node, monkeypatch, set())
    assert reported["assistant_sandbox_v1"] is True
    assert reported["assistant_skill_run_v1"] is False
    assert not box.has("started")
