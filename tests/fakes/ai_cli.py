"""假的 AI 命令行：扮演 claude、codex、opencode、agy，按 Go 驱动现在用到的协议应答。

`install` 把它装成四个命令。每一轮都一样：先说「Looking.」，再用一次工具，最后说这是会话里的
第几个回答；提示词里有 HOLD 就停在第一句之后，等工作目录里出现 go-on 文件，或者等着被叫停。
会话存在 HOME 下，换个进程还能接着聊。收到了什么记在 HOME/cli-log，一行一个 JSON，四家用同一套字段。
"""

import json
import os
import queue
import signal
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

COMMANDS = ("claude", "codex", "opencode", "agy")
# 一轮的用量。Claude 的分模型用量和 Codex 的用量是会话累计值，另外两家只报这一轮。
FRESH, CACHED, WRITTEN, OUTPUT = 300, 1200, 40, 25

stop = threading.Event()


def install(bin_dir: Path) -> None:
    bin_dir.mkdir(parents=True)
    for command in COMMANDS:
        path = bin_dir / command
        # 不经过 sh：它会把 PWD 改成进程的工作目录，驱动传错了也看不出来。
        path.write_text(f"#!{sys.executable} -IS\n{Path(__file__).read_text()}")
        path.chmod(0o700)


def say(**message: object) -> None:
    print(json.dumps(message), flush=True)


def note(event: str, **fields: object) -> None:
    line = {"event": event, "pid": os.getpid(), "driver": os.getppid(), "dir": os.getcwd()}
    with open(Path(os.environ["HOME"], "cli-log"), "a") as log:
        log.write(json.dumps({**line, **fields}) + "\n")


def conversation(session: str) -> Path:
    return Path(os.environ["HOME"], f"conversation-{session}")


def hear(session: str, prompt: str, **seen: object) -> int:
    """记下这一轮收到的，返回这是会话里的第几轮。"""
    path = conversation(session)
    turn = json.loads(path.read_text())["turn"] + 1 if path.exists() else 1
    path.write_text(json.dumps({"turn": turn, "rules": seen["rules"]}))
    note("turn", session=session, resumed=turn > 1, prompt=prompt, **seen)
    return turn


def held(prompt: str) -> bool:
    """HOLD 时停住；被叫停返回真。"""
    while "HOLD" in prompt and not Path("go-on").exists():
        if stop.wait(0.02):
            note("stopped")
            return True
    return False


def option(name: str) -> str:
    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv else ""


def requests(stop_method: str) -> "queue.SimpleQueue[dict | None]":
    """标准输入上的 JSON-RPC 请求；叫停的那条一到就生效，不等前面的处理完。"""
    inbox: queue.SimpleQueue[dict | None] = queue.SimpleQueue()

    def listen() -> None:
        for line in sys.stdin:
            message = json.loads(line)
            if message.get("method") == stop_method:
                stop.set()
            inbox.put(message)
        inbox.put(None)

    threading.Thread(target=listen, daemon=True).start()
    return inbox


def claude() -> None:
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    session, model = option("--session-id"), option("--model")
    if not session:
        session = option("--resume")
        if not conversation(session).exists():
            sys.exit(f"No conversation found with session ID: {session}")
    elif conversation(session).exists():
        sys.exit(f"Error: Session ID {session} is already in use.")
    rules = option("--append-system-prompt")
    if option("--resume") and option("--system-prompt-snapshot") != "off":
        rules = json.loads(conversation(session).read_text())["rules"]  # 默认沿用会话第一轮的
    prompt = json.loads(sys.stdin.readline())["message"]["content"]
    turn = hear(
        session,
        prompt,
        model=model,
        cwd=os.getcwd(),
        rules=rules,
        setting=os.environ.get("DEMO_SETTING"),
    )

    def stream(kind: str, **fields: object) -> None:
        say(type="stream_event", event={"type": kind, **fields})

    def text(value: str) -> None:
        stream("content_block_delta", index=0, delta={"type": "text_delta", "text": value})

    say(type="system", subtype="init", session_id=session)
    stream("message_start", message={"model": model})
    text("Looking.")
    stopped = held(prompt)
    if not stopped:
        call = {"command": "make test", "description": "Run the tests"}
        block = {"type": "tool_use", "id": "call_1", "name": "Bash"}
        delta = {"type": "input_json_delta", "partial_json": json.dumps(call)}
        stream("content_block_start", index=1, content_block=block)
        stream("content_block_delta", index=1, delta=delta)
        stream("content_block_stop", index=1)
        text(f"Answer {turn}.")
    total = {
        "inputTokens": FRESH * turn,
        "outputTokens": OUTPUT * turn,
        "cacheReadInputTokens": CACHED * turn,
        "cacheCreationInputTokens": WRITTEN * turn,
    }
    say(
        type="result",
        subtype="error_during_execution" if stopped else "success",
        result="",
        modelUsage={model: total},
    )
    if not stopped:
        sys.stdin.read()  # 答完不自己走：驱动关掉标准输入才退出


def codex() -> None:
    inbox = requests("turn/interrupt")
    thread, seen, loaded = "", {}, False

    def tell(method: str, **params: object) -> None:
        say(method=method, params={"threadId": thread, **params})

    def item(state: str, **fields: object) -> None:
        tell(f"item/{state}", item=fields)

    while request := inbox.get():
        method, params = request.get("method"), request.get("params") or {}
        if "id" not in request:
            continue
        if method in ("thread/start", "thread/resume"):
            thread = params.get("threadId") or str(uuid.uuid4())
            if method == "thread/resume" and not conversation(thread).exists():
                say(id=request["id"], error={"message": f"no rollout found for thread id {thread}"})
                continue
            # 驱动会留着进程接下一句。会话没退订就再续，回得一样，用的却还是上一轮的设置。
            if not loaded:
                if seen:
                    tell("thread/status/changed", status={"type": "notLoaded"})
                seen = {
                    "model": params["model"],
                    "cwd": params["cwd"],
                    "rules": params["developerInstructions"],
                    "setting": params["config"]["shell_environment_policy.set"].get("DEMO_SETTING"),
                }
                loaded = True
            say(id=request["id"], result={"thread": {"id": thread}})
        elif method in ("initialize", "turn/interrupt", "thread/unsubscribe"):
            loaded = loaded and method != "thread/unsubscribe"
            say(id=request["id"], result={})
        elif method == "thread/backgroundTerminals/list":
            say(id=request["id"], result={"data": []})
        elif method != "turn/start":
            say(id=request["id"], error={"code": -32601, "message": f"unknown method {method}"})
        else:
            say(id=request["id"], result={"turn": {"id": "turn-1"}})
            prompt = params["input"][0]["text"]
            turn = hear(params["threadId"], prompt, **seen)
            # 会话记录：驱动找得到它，才会把进程留给下一句。
            home = Path(os.environ.get("CODEX_HOME") or Path(os.environ["HOME"], ".codex"))
            rollout = home / "sessions/2026/01/01" / f"rollout-demo-{thread}.jsonl"
            rollout.parent.mkdir(parents=True, exist_ok=True)
            rollout.write_text(f"{turn}\n")
            item("completed", type="agentMessage", id="m1", text="Looking.")
            stopped = held(prompt)
            if not stopped:
                call = {"type": "commandExecution", "id": "call_1", "command": "make test"}
                item("started", **call, status="inProgress")
                item("completed", **call, status="completed", exitCode=0)
                item("completed", type="agentMessage", id="m2", text=f"Answer {turn}.")
            total = {
                "inputTokens": (FRESH + CACHED) * turn,
                "cachedInputTokens": CACHED * turn,
                "outputTokens": OUTPUT * turn,
            }
            tell("thread/tokenUsage/updated", tokenUsage={"total": total})
            status = "interrupted" if stopped else "completed"
            tell("turn/completed", turn={"id": "turn-1", "status": status})


def opencode_run() -> None:
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    session, prompt = option("--session") or f"ses_{uuid.uuid4().hex}", sys.stdin.read()
    [rules] = json.loads(os.environ["OPENCODE_CONFIG_CONTENT"])["instructions"]
    turn = hear(
        session,
        prompt,
        model=option("--model"),
        cwd=os.environ["PWD"],  # 2.x 按 PWD 认项目目录，不看进程的工作目录
        rules=Path(rules).read_text(),
        setting=os.environ.get("DEMO_SETTING"),
    )

    def event(kind: str, **part: object) -> None:
        say(type=kind, sessionID=session, part=part)

    event("step_start")
    event("text", text="Looking.")
    if held(prompt):
        return
    call = {"command": "make test", "description": "Run the tests"}
    event("tool_use", tool="bash", callID="call_1", state={"status": "completed", "input": call})
    event("text", text=f"Answer {turn}.")
    cache = {"read": CACHED, "write": WRITTEN}
    event("step_finish", reason="stop", tokens={"input": FRESH, "output": OUTPUT, "cache": cache})


def opencode_serve() -> None:
    """2.x 每轮另起的私有服务：驱动连上事件流才开跑，关掉标准输入就退出。"""

    class Events(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'data: {"type":"server.connected"}\n\n')
            self.wfile.flush()
            threading.Event().wait()

        def log_message(self, *args: object) -> None: ...

    server = ThreadingHTTPServer(("127.0.0.1", 0), Events)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    note("serve")
    say(url=f"http://127.0.0.1:{server.server_port}")
    sys.stdin.read()
    note("stopped")


def agy() -> None:
    inbox = requests("session/cancel")
    session, seen = "", {}

    def update(kind: str, **fields: object) -> None:
        body = {"sessionId": session, "update": {"sessionUpdate": kind, **fields}}
        say(jsonrpc="2.0", method="session/update", params=body)

    def text(value: str) -> None:
        update("agent_message_chunk", content={"type": "text", "text": value})

    def answer(**reply: object) -> None:
        say(jsonrpc="2.0", id=request["id"], **reply)

    while request := inbox.get():
        method, params = request.get("method"), request.get("params") or {}
        if "id" not in request:
            continue
        if method in ("session/new", "session/resume"):
            session = params.get("sessionId") or str(uuid.uuid4())
            if method == "session/resume" and not conversation(session).exists():
                answer(error={"code": -32000, "message": f"Failed to read session {session}"})
                continue
            extra = (params.get("_meta") or {}).get("antigravity") or {}
            rules = (extra.get("systemPrompt") or {}).get("append")
            if method == "session/resume":
                # 续聊不再收系统提示词：沿用开会话时那份，除非附加目录里放了新的。
                rules = json.loads(conversation(session).read_text())["rules"]
                for extra_dir in params.get("additionalDirectories", []):
                    changed = Path(extra_dir, "AGENTS.md")
                    rules = changed.read_text().splitlines()[-1] if changed.exists() else rules
            seen = {
                "cwd": params["cwd"],
                "rules": rules,
                "setting": os.environ.get("DEMO_SETTING"),
            }
            answer(result={"sessionId": session})
        elif method == "session/set_config_option" and params["configId"] == "model":
            seen["model"] = params["value"]
            current = {"id": "model", "currentValue": params["value"]}
            update("config_option_update", configOptions=[current])
            answer(result={})
        elif method == "initialize":
            answer(result={"protocolVersion": 1})
        elif method != "session/prompt":
            answer(error={"code": -32601, "message": f"Method not found: {method}"})
        else:
            prompt = params["prompt"][0]["text"]
            turn = hear(params["sessionId"], prompt, **seen)
            text("Looking.")
            if held(prompt):
                answer(result={"stopReason": "cancelled"})
                continue
            call = {"CommandLine": "make test", "toolSummary": "Run the tests"}
            tool = {"toolCallId": "call_1", "name": "run_command", "rawInput": call}
            update("tool_call", status="in_progress", **tool)
            update("tool_call_update", status="completed", **tool)
            text(f"Answer {turn}.")
            usage = {
                "inputTokens": FRESH,
                "outputTokens": OUTPUT,
                "cachedReadTokens": CACHED,
                "cachedWriteTokens": WRITTEN,
            }
            answer(result={"stopReason": "end_turn", "usage": usage})


def main() -> None:
    command = Path(sys.argv[0]).name
    match command, *sys.argv[1:]:
        case _, "--version":
            print("9.9.9")
        case "claude", "auth", "status", *_:
            say(loggedIn=True)
        case "codex", "login", "status":
            print("Logged in")
        case "opencode", "auth", "list", *_:
            print("opencode-go  key  stored")
        case "opencode", "models", *_:
            print("opencode-go/demo-large\nopencode-go/demo-small")
        case "agy", "models":
            print("demo-large\tDemo Large\ndemo-small\tDemo Small")
        case "agy", "-p", "/usage", *_:
            say(status="SUCCESS", command={"data": {}})
        case "claude", *_:
            claude()
        case "codex", "app-server":
            codex()
        case "opencode", "serve", "--stdio", *_:
            opencode_serve()
        case "opencode", "run", *_:
            opencode_run()
        case "agy", "acp", *_:
            agy()
        case _:
            sys.exit(f"{command}: 不认识的命令 {sys.argv[1:]}")


if __name__ == "__main__":
    main()
