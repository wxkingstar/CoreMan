"""个人助理的一轮从守护进程走到沙箱里的驱动：起进程、等就绪、转发、停沙箱、收尾都是真的。

bubblewrap 只有 Linux 有，这里在 PATH 里放一个同名的替身：它按收到的挂载参数找到主机上的目录，
自己当驱动，在挂进去的 socket 上应答。平台只有转录接口是替身。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import fcntl
import json
import os
import shlex
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

from runtime_daemon import assistant_turns, sandbox, transcripts
from runtime_daemon import daemon as daemon_module
from tests.unit.test_assistant_turns import TRANSFER, Platform, unpacked

TRANSCRIPT = "config/projects/-work/s1.jsonl"
SEAT = "a1b2c3d4e5f6"
RELEASE = Path(__file__).resolve().parents[2]
# 替身按 plan.json 行事：先怎么回就绪探测、连哪些地址、回什么、收到 SIGTERM 怎么办。
STUB = r"""
import fcntl, http.server, json, os, signal, socket, socketserver, subprocess, sys, time
from pathlib import Path

box = Path(sys.argv[1])
plan = json.loads((box / "plan.json").read_text())
argv = sys.argv[2:]
options = argv[: argv.index("--")]
mounts = {options[i + 2]: options[i + 1] for i, o in enumerate(options) if o.endswith("bind")}
turn = {name: Path(mounts["/turn/" + name]) for name in ("run", "tmp", "config")}

if plan.get("on_term") == "ignore":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
elif plan.get("on_term") == "note":
    def note(*_):
        (box / "terminated").touch()
        os._exit(0)
    signal.signal(signal.SIGTERM, note)
# 自己和子进程一起占着这把锁：两个都没了，锁才放开。
alive = os.open(box / "alive", os.O_RDWR | os.O_CREAT)
fcntl.flock(alive, fcntl.LOCK_EX)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], pass_fds=[alive])


def die():
    # 沙箱有自己的进程空间：第一个进程没了，里面的都跟着没。
    child.kill()
    child.wait()
    os._exit(1)


credential = mounts.get("/turn/config/.credentials.json")
log = os.stat(turn["config"].parent / "driver.log")
(box / "started.tmp").write_text(json.dumps({
    "argv": argv,
    # 只报变量名，值只给点了名的：漏进来的可能是本机真的密钥，不能写进文件和失败输出。
    "names": sorted(os.environ),
    "env": {name: os.environ.get(name) for name in plan.get("show", [])},
    "pid": os.getpid(),
    "child": child.pid,
    "group": os.getpgid(0),
    "session": os.getsid(0),
    "stdin": sys.stdin.read(),
    "logged": [os.path.samestat(os.fstat(fd), log) for fd in (1, 2)],
    "credential": credential and json.loads(Path(credential).read_text()),
}))
os.rename(box / "started.tmp", box / "started.json")
if plan.get("dies") == "at_startup":
    die()


def through_egress(target):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(20)
        conn.connect(str(turn["run"] / "e.sock"))
        conn.sendall(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
        return int(conn.recv(1024).split(b" ")[1])


class Driver(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def reply(self, status, body, kind="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def note(self):
        with (box / "requests").open("a") as out:
            out.write(self.command + " " + self.path + "\n")

    def do_GET(self):
        self.note()
        early = plan.get("before_ready", [])
        if self.path != "/v1/models":
            return self.reply(404, b"{}")
        if not early:
            return self.reply(200, b'{"data": []}')
        status = early.pop(0)
        if status == "drop":
            self.close_connection = True
        else:
            self.reply(status, b"{}")

    def do_POST(self):
        self.note()
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        transcript = turn["config"] / "projects/-work/s1.jsonl"
        seen = {"body": body, "restored": transcript.exists() and transcript.read_text()}
        seen["egress"] = {target: through_egress(target) for target in plan.get("connect", [])}
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text('{"turn":"new"}\n')
        (turn["tmp"] / "report.txt").write_text("data")
        (box / "seen.json").write_text(json.dumps(seen))
        if "status" in plan:
            return self.reply(plan["status"], plan["reply"].encode())
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.chunk(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n')
        if plan.get("dies") == "mid_reply":
            die()
        while plan.get("hold") and not (box / "go").exists():
            time.sleep(0.01)
        self.chunk(b"data: [DONE]\n\n")
        self.chunk(b"")

    def chunk(self, data):
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
        self.wfile.flush()


class Server(socketserver.UnixStreamServer):
    # BaseHTTPRequestHandler 按（主机，端口）取对端地址，Unix socket 没有。
    def get_request(self):
        conn, _ = super().get_request()
        return conn, ("sandbox", 0)


Server(str(turn["run"] / "d.sock"), Driver).serve_forever()
"""


class Uploads(Platform):
    """收到上传时可以当场做一件事：那一刻流已经转完，本轮目录还没删。"""

    during_upload = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        # 平台只认本轮的交接编号，报错了编号等于没传。
        if request.url.path != f"/api/runtime/assistant-transcripts/{TRANSFER}":
            return httpx.Response(410)
        if request.method == "PUT" and self.during_upload is not None:
            self.during_upload()
        return super().handler(request)


class Node:
    def __init__(self, tmp_path: Path) -> None:
        self.box = tmp_path / "box"
        self.box.mkdir()
        self.projects = tmp_path / "projects"
        self.workdir = self.projects / "assistant-1"
        self.workdir.mkdir(parents=True)
        self.login = tmp_path / "home" / ".claude"
        self.save_login(self.login)
        config = tmp_path / "node" / "config.json"
        config.parent.mkdir()
        config.write_text(
            json.dumps(
                {
                    "workspace_root": str(self.projects),
                    "home": str(tmp_path / "home"),
                    "api_url": "https://coreman.example.com",
                    "node_id": "n1",
                    "node_token": "synthetic-node-token",
                    "assistant_only": True,
                }
            )
        )
        self.daemon = daemon_module.Daemon(config)
        self.daemon.socket_dir = Path(tempfile.mkdtemp(dir="/tmp"))
        self.daemon.agents["claude"] = daemon_module.RuntimeAgent(self.daemon, "claude", "relay-1")
        self.turns = self.daemon.assistant
        self.turns.ready["claude"] = True
        self.turns.extensions.add("claude")
        self.platform = Uploads()
        self.daemon.http = httpx.AsyncClient(
            transport=httpx.MockTransport(self.platform.handler),
            base_url="https://coreman.example.com",
        )
        self.sent: dict[str, list[dict]] = {}

        async def send_frames(identity, frames):
            self.sent.setdefault(identity, []).extend(frames)

        self.daemon.send_frames = send_frames

    @staticmethod
    def save_login(directory: Path, token: str = "synthetic-access") -> None:
        directory.mkdir(parents=True)
        oauth = {
            "accessToken": token,
            "refreshToken": "synthetic-refresh",
            "expiresAt": (time.time() + 86400) * 1000,
        }
        (directory / ".credentials.json").write_text(json.dumps({"claudeAiOauth": oauth}))

    def plan(self, **plan) -> None:
        (self.box / "plan.json").write_text(json.dumps(plan))

    async def call(self, identity: str, path: str, body: dict) -> list[dict]:
        await self.daemon.execute(
            {
                "id": identity,
                "provider": "claude",
                "method": "POST",
                "path": path,
                "body": base64.b64encode(json.dumps(body).encode()).decode(),
            }
        )
        return self.sent[identity]

    async def turn(self, restore: bool = False, **extra) -> list[dict]:
        body = {
            "sandbox": True,
            "assistant_extensions": {"version": 1, "skills": []},
            "transcript": {"transfer": TRANSFER, "restore": restore},
            "working_dir": "assistant-1",
            "session_id": "s1",
            "stream": True,
            "messages": [{"role": "user", "content": "hi"}],
            **extra,
        }
        async with asyncio.timeout(30):
            return await self.call("turn", "/v1/chat/completions", body)

    async def file(self, path: str = "report.txt") -> dict:
        """平台取本轮产出的文件前先问一次大小与摘要。"""
        frames = await self.call(f"file-{len(self.sent)}", "/", self.file_request(path))
        return json.loads(output(frames))

    @staticmethod
    def file_request(path: str = "report.txt") -> dict:
        return {
            "type": "workspace-personal",
            "action": "inspect",
            "path": path,
            "working_dir": "assistant-1",
            "assistant_turn": TRANSFER,
        }

    def read(self, name: str) -> dict:
        return json.loads((self.box / name).read_text())

    def running(self) -> bool:
        """沙箱里还有没有进程活着（它们都不在了，锁才拿得到）。"""
        with (self.box / "alive").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
        return False

    async def until(self, condition) -> None:
        async with asyncio.timeout(20):
            while not condition():  # noqa: ASYNC110
                await asyncio.sleep(0.01)

    async def assert_cleaned_up(self) -> None:
        """进程、本轮目录、socket 目录和名额都放掉了。"""
        await self.until(lambda: not self.running())
        assert list(self.turns.turns_dir.iterdir()) == []
        assert list(self.daemon.socket_dir.iterdir()) == []
        assert self.turns.active == set()


def output(frames: list[dict]) -> bytes:
    return b"".join(base64.b64decode(frame["data"]) for frame in frames)


def refusal(frames: list[dict]) -> str:
    assert frames[0]["status_code"] == 503 and frames[-1]["done"] is True
    return json.loads(output(frames))["error"]["code"]


@pytest.fixture
async def node(tmp_path, monkeypatch):
    for key in (
        *assistant_turns.PROXY_ENV_KEYS,
        *sandbox.PASSTHROUGH_ENV,
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    # 机器忙时替身起得慢，多等一会儿。
    monkeypatch.setattr(assistant_turns, "SOCKET_WAIT_SECONDS", 20)
    built = Node(tmp_path)
    commands = tmp_path / "commands"
    commands.mkdir()
    (built.box / "stub.py").write_text(STUB)
    built.plan()
    stub = shlex.join([sys.executable, "-I", str(built.box / "stub.py"), str(built.box)])
    (commands / "bwrap").write_text(f'#!/bin/sh\nexec {stub} "$@"\n')
    (commands / "claude").write_bytes(b"\x7fELF")
    for command in commands.iterdir():
        command.chmod(0o755)
    monkeypatch.setenv("PATH", f"{commands}:{os.environ['PATH']}")
    yield built
    if (built.box / "started.json").exists():
        for name in ("pid", "child"):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(built.read("started.json")[name], signal.SIGKILL)
    if built.turns.background:
        await asyncio.wait(set(built.turns.background), timeout=5)
    shutil.rmtree(built.daemon.socket_dir, ignore_errors=True)


def mounts(argv: list[str]) -> set[tuple[str, str, str]]:
    return {
        (flag, argv[i + 1], argv[i + 2])
        for i, flag in enumerate(argv)
        if flag in ("--bind", "--ro-bind")
    }


# ---- 起沙箱 ---------------------------------------------------------------------


@contextlib.contextmanager
def standard_input(path: Path):
    """让守护进程自己的标准输入里有内容：漏给沙箱就看得出来。"""
    path.write_text("from the daemon")
    saved = os.dup(0)
    try:
        with path.open() as handle:
            os.dup2(handle.fileno(), 0)
        yield
    finally:
        os.dup2(saved, 0)
        os.close(saved)


async def test_the_sandbox_gets_only_its_own_environment_and_mounts(node, monkeypatch, tmp_path):
    monkeypatch.setenv("NODE_DEPLOY_KEY", "synthetic-node-secret")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:synthetic-pass@192.0.2.1:3128")
    monkeypatch.setenv("TZ", "UTC")
    expected = sandbox.sandbox_env("claude", {"TZ": "UTC"}, {})
    node.plan(show=list(expected))
    extra = tmp_path / "shared-tools"
    extra.mkdir()
    node.daemon.config["assistant_sandbox_ro_paths"] = [str(extra)]
    with standard_input(tmp_path / "input"):
        await node.turn()
    started = node.read("started.json")
    # 替身是 shell 脚本、在 macOS 上还会多一项系统变量：这几个不是守护进程给的。
    added = {"PWD", "OLDPWD", "SHLVL", "_", "LC_CTYPE", "__CF_USER_TEXT_ENCODING"}
    assert set(started["names"]) - added == set(expected)
    assert started["env"] == expected
    argv = started["argv"]
    assert not any(
        secret in " ".join(argv) for secret in ("synthetic-access", "synthetic-node", "192.0.2.1")
    )
    # 工作目录只出现在 /files，AI 所在的 /work 是空的：项目里的配置和钩子不会被自动加载。
    given = mounts(argv)
    root = Path(next(source for _, source, target in given if target == "/turn/config")).parent
    assert ("--bind", str(node.workdir), "/files") in given
    assert not any(target == "/work" for _, _, target in given)
    assert argv[argv.index("/work") - 1] == "--tmpfs"
    assert ("--ro-bind", str(root / "skills"), "/turn/config/skills") in given
    assert (
        "--ro-bind",
        str(root / "secrets" / "credential"),
        "/turn/config/.credentials.json",
    ) in given
    # 只给访问令牌，刷新令牌不进沙箱。
    assert started["credential"]["claudeAiOauth"].keys() == {"accessToken", "expiresAt"}
    commands = node.box.parent / "commands"
    # 只读带进去的：发布目录、Python 本体、AI 命令行、节点配置里另加的目录。
    readable = (RELEASE, sys.base_prefix, commands, extra)
    assert {("--ro-bind", str(p), str(p)) for p in readable} <= given
    assert argv[argv.index("--") + 1 :] == sandbox.bridge_command(
        sys.executable,
        RELEASE / "runtime_daemon" / "sandbox_bridge.py",
        sandbox.driver_command(RELEASE / "runtime_daemon" / "bin" / "runtime-claude"),
    )
    # 自成一个会话（停的时候整组发信号），输入是空的，输出都进本轮自己的日志。
    assert started["pid"] == started["group"] == started["session"]
    assert started["stdin"] == "" and started["logged"] == [True, True]


async def test_a_node_logged_in_by_variable_hands_over_just_that_variable(node, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "synthetic-api-key")
    node.plan(show=["ANTHROPIC_API_KEY"])
    await node.turn()
    started = node.read("started.json")
    assert started["env"]["ANTHROPIC_API_KEY"] == "synthetic-api-key"
    assert "synthetic-api-key" not in " ".join(started["argv"])
    assert started["credential"] is None


async def test_only_this_turns_addresses_are_reachable_each_by_its_own_proxy(node, monkeypatch):
    routed: list[tuple[str, str]] = []

    async def proxy(name: str) -> tuple[asyncio.AbstractServer, str]:
        async def handle(reader, writer):
            head = await reader.readuntil(b"\r\n\r\n")
            routed.append((name, head.split(b" ")[1].decode()))
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        return server, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    control, control_url = await proxy("control")
    ai, ai_url = await proxy("ai")
    node.daemon.config["control_proxy"] = control_url
    node.daemon.config["assistant_egress_hosts"] = {
        "claude": ["model.example.com"],
        "codex": ["other-model.example.com"],
    }
    monkeypatch.setenv("HTTPS_PROXY", ai_url)
    allowed = {
        "coreman.example.com:443": "control",
        "tools.example.com:443": "control",
        "model.example.com:443": "ai",
    }
    # 换了模型地址就不再放行原来的；不是平台给的变量，值里写了地址也不放行。
    refused = ["api.anthropic.com:443", "other-model.example.com:443", "notes.example.com:443"]
    node.plan(connect=[*allowed, *refused])
    try:
        await node.turn(
            env_vars={
                "COREMAN_SYSTEMS_MCP_URL": "https://tools.example.com/mcp",
                "NOTES_URL": "https://notes.example.com/",
            }
        )
    finally:
        control.close()
        ai.close()
    assert node.read("seen.json")["egress"] == {
        **dict.fromkeys(allowed, 200),
        **dict.fromkeys(refused, 403),
    }
    assert routed == [(name, target) for target, name in allowed.items()]


# ---- 等就绪 ---------------------------------------------------------------------


async def test_the_message_is_sent_only_once_the_driver_lists_models(node):
    node.plan(before_ready=["drop", 503])
    frames = await node.turn()
    assert output(frames).endswith(b"data: [DONE]\n\n")
    assert (node.box / "requests").read_text().splitlines() == [
        *["GET /v1/models"] * 3,
        "POST /v1/chat/completions",
    ]


async def test_a_driver_that_dies_at_startup_is_refused_right_away(node, monkeypatch):
    # 等的上限远大于用例自己的时限：干等就会超时。
    monkeypatch.setattr(assistant_turns, "SOCKET_WAIT_SECONDS", 60)
    node.plan(dies="at_startup")
    assert refusal(await node.turn()) == "sandbox_start_failed"
    assert node.platform.uploads == [("unchanged", b"")]


# ---- 停沙箱 ---------------------------------------------------------------------


async def test_a_finished_turn_asks_the_sandbox_to_quit_and_leaves_no_process(node):
    node.plan(on_term="note")
    frames = await node.turn()
    assert output(frames).endswith(b"data: [DONE]\n\n")
    assert (node.box / "terminated").exists()
    await node.assert_cleaned_up()


async def test_a_sandbox_that_ignores_the_request_is_killed(node, monkeypatch):
    monkeypatch.setattr(assistant_turns, "STOP_SECONDS", 0.2)
    node.plan(on_term="ignore")
    frames = await node.turn()
    assert output(frames).endswith(b"data: [DONE]\n\n")
    await node.assert_cleaned_up()


async def test_stopping_a_reply_stops_the_sandbox_and_keeps_the_conversation(node):
    node.plan(hold=True)
    turn = asyncio.create_task(node.turn())
    await node.until((node.box / "seen.json").exists)
    assert node.running()
    turn.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn
    await node.until(lambda: not node.turns.active)
    await node.assert_cleaned_up()
    [(status, bundle)] = node.platform.uploads
    assert status == "ok" and unpacked(bundle) == {TRANSCRIPT: b'{"turn":"new"}\n'}


# ---- 回给平台的内容 -------------------------------------------------------------


async def test_the_reply_starts_with_the_seat_in_use(node):
    seats = {"claude": {"active": SEAT, "items": {SEAT: {"label": "second"}}}}
    node.daemon.config["seats"] = seats
    node.save_login(node.daemon.data_dir / "seats" / "claude" / SEAT, "synthetic-seat-access")
    frames = await node.turn()
    first, reply, done, rest = output(frames).split(b"\n\n")
    assert json.loads(first.removeprefix(b"data: ")) == {
        "x_runtime": {"seat_id": SEAT},
        "choices": [],
    }
    assert reply == b'data: {"choices":[{"delta":{"content":"hi"}}]}'
    assert (done, rest) == (b"data: [DONE]", b"")
    assert frames[0]["status_code"] == 200
    assert frames[0]["content_type"] == "text/event-stream"
    # 用的也是这个席位的登录。
    login = node.read("started.json")["credential"]["claudeAiOauth"]
    assert login["accessToken"] == "synthetic-seat-access"


async def test_a_driver_error_is_handed_back_as_is(node):
    error = json.dumps({"error": {"message": "会话正忙"}}, ensure_ascii=False)
    node.plan(status=500, reply=error)
    frames = await node.turn()
    assert frames[0]["status_code"] == 500
    assert frames[0]["content_type"] == "application/json"
    assert output(frames).decode() == error
    assert frames[-1]["done"] is True and not frames[-1].get("error")
    # 已经写下的转录照样上传，下一条还能接着聊。
    [(status, bundle)] = node.platform.uploads
    assert status == "ok" and unpacked(bundle) == {TRANSCRIPT: b'{"turn":"new"}\n'}
    await node.assert_cleaned_up()


# ---- 出错时的收尾 ---------------------------------------------------------------


async def test_a_driver_that_crashes_mid_reply_still_hands_over_the_transcript(node):
    node.plan(dies="mid_reply")
    frames = await node.turn()
    assert frames[-1]["error"] == "execution_failed"
    assert b"[DONE]" not in output(frames)
    [(status, bundle)] = node.platform.uploads
    assert status == "ok" and unpacked(bundle) == {TRANSCRIPT: b'{"turn":"new"}\n'}
    await node.assert_cleaned_up()


async def test_a_crashed_turn_that_cannot_upload_waits_for_the_sweep(node):
    node.platform.upload_status = 500
    node.plan(dies="mid_reply")
    await node.turn()
    [left] = node.turns.turns_dir.iterdir()
    assert (left / TRANSCRIPT).exists() and not (left / "secrets").exists()
    node.platform.upload_status = 200
    await node.turns.sweep()
    assert [status for status, _ in node.platform.uploads] == ["ok", "ok"]
    await node.assert_cleaned_up()


async def test_a_damaged_transcript_is_dropped_and_the_message_still_answered(node):
    node.platform.download = (200, b"not an archive")
    frames = await node.turn(restore=True)
    assert output(frames).endswith(b"data: [DONE]\n\n")
    assert node.platform.events == ["download", "upload"]
    assert node.read("seen.json")["restored"] is False
    [(status, bundle)] = node.platform.uploads
    assert status == "ok" and unpacked(bundle) == {TRANSCRIPT: b'{"turn":"new"}\n'}


async def test_a_full_disk_refuses_the_turn_and_keeps_the_last_transcript(
    node, monkeypatch, caplog
):
    create = sandbox.TurnLayout.create

    def full(self):
        create(self)
        raise OSError(errno.ENOSPC, "No space left on device", str(self.root))

    monkeypatch.setattr(sandbox.TurnLayout, "create", full)
    with caplog.at_level("WARNING", logger="coreman-runtime"):
        assert refusal(await node.turn(restore=True)) == "sandbox_start_failed"
    # 告诉平台转录没动：下一条消息还能接着原来的会话。
    assert node.platform.uploads == [("unchanged", b"")]
    assert "OSError" in caplog.text and str(node.turns.turns_dir) not in caplog.text
    await node.assert_cleaned_up()


async def test_a_read_error_while_packing_leaves_the_turn_for_the_sweep(node, monkeypatch):
    pack, failed = transcripts.pack, []

    def flaky(*args):
        if not failed:
            failed.append(True)
            raise OSError(errno.EIO, "Input/output error")
        return pack(*args)

    monkeypatch.setattr(transcripts, "pack", flaky)
    frames = await node.turn()
    assert output(frames).endswith(b"data: [DONE]\n\n")
    assert failed and node.platform.uploads == []
    [left] = node.turns.turns_dir.iterdir()
    assert (left / TRANSCRIPT).exists() and not (left / "secrets").exists()
    await node.turns.sweep()
    [(status, bundle)] = node.platform.uploads
    assert status == "ok" and unpacked(bundle) == {TRANSCRIPT: b'{"turn":"new"}\n'}
    await node.assert_cleaned_up()


# ---- 本轮的文件 -----------------------------------------------------------------


async def test_files_of_a_turn_can_be_fetched_only_while_it_runs(node):
    node.plan(hold=True)
    (node.workdir / "private.txt").write_text("notes")
    after: list[dict] = []
    agent = node.daemon.agents["claude"]
    node.platform.during_upload = lambda: after.append(agent.dispatch(node.file_request()))
    turn = asyncio.create_task(node.turn())
    await node.until((node.box / "seen.json").exists)
    found = await node.file()
    assert found["success"] is True and found["size"] == len("data")
    # 只看得到本轮的临时目录，工作目录里的文件不在其中。
    assert await node.file("private.txt") == {"success": False}
    (node.box / "go").touch()
    await turn
    # 回答一结束就不认这一轮了，哪怕目录还没删。
    assert after == [{"success": False}]
    assert await node.file() == {"success": False}
