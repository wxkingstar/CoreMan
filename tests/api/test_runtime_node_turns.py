"""一轮对话从平台经真的节点走到 AI 命令行，再原路回来：四种后端各跑一遍。

节点按安装后的样子跑：守护进程单独一个进程，由它拉起现编的 Go 驱动。只有 AI 命令行是假的，按各家
现在的协议应答；平台这边用 worker 发对话的同一个客户端，请求和响应都经过库里的反向通道。
"""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import uuid
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from sqlalchemy import select

from coreman.core.db.models import RelayServer, RuntimeCall, RuntimeNode
from coreman.core.relay.client import ChatRequest, RelayClient
from coreman.core.relay.sse import (
    FinishEvent,
    RuntimeObservationEvent,
    SseEvent,
    TextDelta,
    ThinkingDelta,
    ToolUseStart,
    UsageEvent,
)
from runtime_daemon.antigravity import cli_binary
from runtime_daemon.lifecycle import remove_socket_dirs
from tests.api.conftest import login_as

RUNTIME = Path(__file__).parents[2] / "runtime_daemon"
PROVIDERS = ("claude", "codex", "opencode", "antigravity")

# 四个命令行合在一个脚本里，按文件名决定扮演谁。提示词里有 WAIT 就说一句话、然后一直等到被叫停。
# 被叫停时在 cli-notes 里记一笔：直接被强杀的留不下这一行。开头那句话报出收到的规则和工作目录。
FAKE_CLI = r"""
import json, os, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

name, args = os.path.basename(sys.argv[0]), sys.argv[1:]

def note(what):
    with open(os.path.join(os.environ["HOME"], "cli-notes"), "a") as notes:
        notes.write(what + "\n")

def looking(rules, folder):
    told = "with" if "Follow the team rules." in rules else "without"
    return f"Looking at {os.path.basename(folder)} {told} the rules."

def say(message):
    print(json.dumps(message), flush=True)

def claude():
    def block(kind, **fields):
        say({"type": "stream_event", "event": {"type": "content_block_" + kind, **fields}})
    def text(value):
        block("delta", index=0, delta={"type": "text_delta", "text": value})
    def result(subtype):
        say({"type": "result", "subtype": subtype, "result": "", "usage": {
            "input_tokens": 300, "output_tokens": 25,
            "cache_read_input_tokens": 1200, "cache_creation_input_tokens": 40}})
    prompt = sys.stdin.readline()
    say({"type": "system", "subtype": "init", "session_id": "demo"})
    try:
        text(looking(" ".join(args), os.getcwd()))
        while "WAIT" in prompt:
            time.sleep(0.05)
    except KeyboardInterrupt:
        note("stopped")
        return result("error_during_execution")
    block("start", index=1, content_block={"type": "tool_use", "id": "call_1", "name": "Bash"})
    block("delta", index=1, delta={"type": "input_json_delta", "partial_json": json.dumps(
        {"command": "make test", "description": "Run the tests"})})
    block("stop", index=1)
    text("All green.")
    result("success")

def codex():
    def tell(method, **params):
        say({"method": method, "params": {"threadId": "thread-1", **params}})
    def completed(status):
        tell("turn/completed", turn={"id": "turn-1", "status": status})
    answers = {"initialize": {}, "thread/start": {"thread": {"id": "thread-1"}},
               "turn/start": {"turn": {"id": "turn-1"}}, "turn/interrupt": {}}
    for line in sys.stdin:
        request = json.loads(line)
        method = request.get("method")
        if "id" not in request:
            continue
        if method not in answers:
            say({"id": request["id"], "error": {"code": -32601, "message": "unknown " + method}})
            continue
        say({"id": request["id"], "result": answers[method]})
        if method == "thread/start":
            thread = request["params"]
        if method == "turn/interrupt":
            note("stopped")
            completed("interrupted")
        if method != "turn/start":
            continue
        first = looking(thread["developerInstructions"], thread["cwd"])
        tell("item/completed", item={"type": "agentMessage", "id": "m1", "text": first})
        if "WAIT" in line:
            continue
        tool = {"type": "commandExecution", "id": "call_1", "command": "make test"}
        tell("item/started", item={**tool, "status": "inProgress"})
        tell("item/completed", item={**tool, "status": "completed", "exitCode": 0})
        tell("item/completed", item={"type": "agentMessage", "id": "m2", "text": "All green."})
        tell("thread/tokenUsage/updated", tokenUsage={
            "total": {"inputTokens": 1500, "cachedInputTokens": 1200, "outputTokens": 25}})
        completed("completed")

def opencode():
    def event(kind, **part):
        say({"type": kind, "sessionID": "ses_1", "part": part})
    prompt = sys.stdin.read()
    rules = ""
    for path in json.loads(os.environ["OPENCODE_CONFIG_CONTENT"]).get("instructions", []):
        with open(path) as file:
            rules += file.read()
    event("step_start")
    try:
        event("text", type="text", text=looking(rules, os.getcwd()))
        while "WAIT" in prompt:
            time.sleep(0.05)
    except KeyboardInterrupt:
        return note("stopped")
    event("tool_use", type="tool", tool="bash", callID="call_1", state={
        "status": "completed", "input": {"command": "make test", "description": "Run the tests"}})
    event("text", type="text", text="All green.")
    event("step_finish", reason="stop", tokens={
        "input": 300, "output": 25, "cache": {"read": 1200, "write": 40}})

def opencode_server():
    class Events(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'data: {"type":"server.connected"}\n\n')
            self.wfile.flush()
            threading.Event().wait()
        def log_message(self, *args): ...
    server = ThreadingHTTPServer(("127.0.0.1", 0), Events)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    say({"url": f"http://127.0.0.1:{server.server_port}"})
    sys.stdin.read()

def agy():
    for line in sys.stdin:
        request = json.loads(line)
        method, session = request.get("method"), {"sessionId": "session-1"}
        def update(kind, **fields):
            say({"jsonrpc": "2.0", "method": "session/update",
                 "params": {**session, "update": {"sessionUpdate": kind, **fields}}})
        def text(value):
            update("agent_message_chunk", content={"type": "text", "text": value})
        def answer(**result):
            say({"jsonrpc": "2.0", "id": request["id"], "result": result})
        if method == "session/new":
            opened = request["params"]
            answer(**session)
        elif method == "session/prompt":
            text(looking(json.dumps(opened.get("_meta")), opened["cwd"]))
            if "WAIT" in line:
                while json.loads(sys.stdin.readline()).get("method") != "session/cancel":
                    pass
                note("stopped")
                answer(stopReason="cancelled")
                continue
            tool = {"toolCallId": "call_1", "name": "run_command",
                    "rawInput": {"CommandLine": "make test", "toolSummary": "Run the tests"}}
            update("tool_call", status="in_progress", **tool)
            update("tool_call_update", status="completed", **tool)
            text("All green.")
            answer(stopReason="end_turn", usage={"inputTokens": 300, "outputTokens": 25,
                                                 "cachedReadTokens": 1200, "cachedWriteTokens": 40})
        elif "id" in request:
            answer()

if "--version" in args:
    print("9.9.9")
elif args[:2] == ["auth", "status"]:
    say({"loggedIn": True})
elif args[:2] == ["login", "status"]:
    print("Logged in")
elif args[:2] == ["auth", "list"]:
    print("opencode-go  key  stored")
elif args[:1] == ["models"]:
    print("opencode-go/demo" if name == "opencode" else "demo\tDemo")
elif "/usage" in args:
    say({"status": "SUCCESS", "command": {"data": {}}})
else:
    {"serve": opencode_server}.get(args[0], globals()[name])()
"""


@pytest.fixture(scope="session")
def release(tmp_path_factory) -> Path:
    """装到节点上的那一份：守护进程源码加现编的驱动。"""
    go = shutil.which("go")
    if go is None:
        # CI 上跳过等于没有这条用例：真链路没有别的自动检查。
        (pytest.fail if os.environ.get("CI") else pytest.skip)("编译驱动需要 Go")
    root = tmp_path_factory.mktemp("release") / "runtime_daemon"
    shutil.copytree(RUNTIME, root, ignore=lambda *_: {"drivers", "bin", "dist", "__pycache__"})
    commands = [f"./cmd/relay-{provider}" for provider in PROVIDERS]
    built = root / "built"
    build = [go, "build", "-buildvcs=false", "-o", f"{built}/", *commands]
    subprocess.run(build, cwd=RUNTIME / "drivers", check=True)
    (root / "bin").mkdir()
    for provider in PROVIDERS:
        (built / f"relay-{provider}").rename(root / "bin" / f"runtime-{provider}")
    return root.parent


async def until(what: str, probe: Callable[[], Any], process: subprocess.Popen | None = None):
    """等到 probe 给出真值；`probe` 可以是协程函数。节点进程提前退出就不再等。"""
    for _ in range(600):
        value = probe()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        assert process is None or process.poll() is None, "节点进程退出了"
        await asyncio.sleep(0.05)
    raise AssertionError(f"没等到：{what}")


def start_daemon(config: Path, release: Path) -> subprocess.Popen:
    home = config.parent
    with (home / "output").open("ab") as output:
        return subprocess.Popen(
            [sys.executable, "-m", "runtime_daemon.daemon", "--config", str(config)],
            cwd=release,
            env={"HOME": str(home), "PATH": f"{home / 'bin'}:/usr/bin:/bin"},
            stdout=output,
            stderr=subprocess.STDOUT,
        )


def wait_daemon(process: subprocess.Popen, config: Path) -> int:
    """等守护进程自己收完尾，返回退出码；等不到就强杀。"""
    try:
        return process.wait(20)
    finally:
        process.kill()
        # 临时目录的路径太长时，套接字放在 /tmp 下，不随用例的目录一起清掉。
        remove_socket_dirs(config.parent, json.loads(config.read_text()).get("node_id", ""))


@asynccontextmanager
async def running(app, config: Path, release: Path, listening: socket.socket):
    """平台的接口和节点的守护进程都跑起来，出去时都停干净。"""
    server = uvicorn.Server(
        # 收场时节点正挂着长轮询，不等它自己到点。
        uvicorn.Config(app, lifespan="off", log_level="critical", timeout_graceful_shutdown=0)
    )
    # 服务停止时会关掉交给它的套接字；给一份副本，下次还用这个端口。
    serving = asyncio.create_task(server.serve(sockets=[listening.dup()]))
    process = start_daemon(config, release)
    try:
        yield process
    finally:
        process.terminate()
        server.should_exit = True
        await serving
        code = await asyncio.to_thread(wait_daemon, process, config)
    assert code == 0, (config.parent / "output").read_text()


@dataclass
class Node:
    provider: str
    home: Path
    projects: Path
    client: RelayClient
    model: str

    def turn(self, prompt: str) -> AsyncGenerator[SseEvent, None]:
        return self.client.chat_stream(
            ChatRequest(
                model=self.model,
                system_prompt="Follow the team rules.",
                user_content=prompt,
                working_dir=str(self.projects / "demo"),
                session_id=str(uuid.uuid4()),
                backend=self.provider,
            ),
            total_timeout=30,
            read_timeout=30,
        )


@pytest.fixture
async def node(request, release, app, client, db_session, tmp_path) -> AsyncGenerator[Node, None]:
    """只装了一种 AI 的节点，已经注册上线、收得到对话。"""
    provider = request.param
    home, projects = tmp_path / "home", tmp_path / "projects"
    cli = home / "bin" / cli_binary(provider)
    cli.parent.mkdir(parents=True)
    projects.mkdir()
    cli.write_text(f"#!{sys.executable}\n{FAKE_CLI}")
    cli.chmod(0o700)

    await login_as(client, db_session, role="platform_admin")
    link = await client.post(
        "/api/admin/runtime-nodes/install-links", json={"workspace_root": str(projects)}
    )
    config = home / "config.json"
    with socket.create_server(("127.0.0.1", 0)) as listening:
        config.write_text(
            json.dumps(
                {
                    "api_url": f"http://127.0.0.1:{listening.getsockname()[1]}",
                    "install_token": link.json()["data"]["url"].split("/install/")[1].split("/")[0],
                    "workspace_root": str(projects),
                    "release": str(release),
                    "schedules": False,
                }
            )
        )
        # 第一次启动只为注册。OpenCode 和 Antigravity 的登记由平台在心跳里补建，运行中的节点每分钟
        # 才看一次；重启过的节点马上就能接活。
        async with running(app, config, release, listening) as process:
            await until(
                "平台给这个后端建好登记",
                lambda: provider in json.loads(config.read_text()).get("backends", {}),
                process,
            )

        async def models() -> list[str]:
            await db_session.rollback()
            capabilities = await db_session.scalar(select(RuntimeNode.capabilities))
            return ((capabilities or {}).get(provider) or {}).get("models") or []

        async with running(app, config, release, listening) as process:
            model = (await until("节点报上可用模型", models, process))[0]
            relay = await db_session.scalar(
                select(RelayServer).where(RelayServer.model_provider == provider)
            )
            relay_client = RelayClient.for_relay(relay)
            yield Node(provider, home, projects, relay_client, model)
            await relay_client.aclose()


def heard(events: list[SseEvent]) -> list[SseEvent]:
    """工具的参数和结果另有一份排好版的文字，走思考过程；这里只看正文、工具、收尾和用量。"""
    return [event for event in events if not isinstance(event, ThinkingDelta)]


def full_turn(provider: str) -> list[SseEvent]:
    """假命令行做完一轮，平台该收到的全部事件。"""
    # Codex 不给命令写说明，也不报写入缓存的用量。
    tool, summary, written = {
        "claude": ("Bash", "Run the tests", 40),
        "codex": ("shell", "make test", 0),
        "opencode": ("bash", "Run the tests", 40),
        "antigravity": ("run_command", "Run the tests", 40),
    }[provider]
    return [
        RuntimeObservationEvent(seat_id="default", state_mirror=False),
        TextDelta("Looking at demo with the rules."),
        ToolUseStart(tool, "call_1", summary, command="make test", target="make test"),
        TextDelta("All green."),
        FinishEvent("stop"),
        UsageEvent(300, 25, 1200, written),
    ]


@pytest.mark.parametrize("node", PROVIDERS, indirect=True)
async def test_turn_reaches_the_platform_in_full(node):
    events = [event async for event in node.turn("Check the build.")]
    assert heard(events) == full_turn(node.provider)


@pytest.mark.parametrize("node", PROVIDERS, indirect=True)
async def test_stopping_a_turn_stops_the_cli(node, db_session):
    """用户点停止：平台关掉这条流，节点上的命令行要跟着停，节点接着能做下一轮。"""
    turn = node.turn("WAIT for me.")
    # 命令行这时还没做完：能收到这句话，说明正文是边出边送的。
    assert [await anext(turn), await anext(turn)] == full_turn(node.provider)[:2]
    await turn.aclose()
    await until("命令行被叫停", (node.home / "cli-notes").exists)
    assert await db_session.scalar(select(RuntimeCall.status)) == "cancelled"

    events = [event async for event in node.turn("Check the build.")]
    assert heard(events) == full_turn(node.provider)
