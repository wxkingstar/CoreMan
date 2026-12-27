"""节点进程的主循环：带着自己的身份连平台，一轮接一轮领活，断过网、平台重启过都接着领。

节点单独起一个进程，跑真的入口：主循环卡死时由用例杀掉它并报错，用例自己不会跟着挂住。
"""

import base64
import collections
import http.server
import json
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from runtime_daemon.lifecycle import remove_socket_dirs
from tests.unit.runtime_daemon_support import make_daemon

ROOT = Path(__file__).resolve().parents[2]
# 入口照旧，只把出错后的等待（2 秒）缩到几十毫秒。
NODE = """
from runtime_daemon import daemon

wait = daemon.Daemon.pause
daemon.Daemon.pause = lambda self, seconds: wait(self, seconds / 50)
daemon.main()
"""
DROPPED = 0


def ping(call: str) -> dict:
    body = base64.b64encode(b'{"type": "ping"}').decode()
    return {"id": call, "provider": "claude", "method": "POST", "path": "/", "body": body}


class Platform:
    """假平台：没带节点身份的请求一律拒绝；领取依次用 `polls` 里排好的回答，用完就挂住。

    排的是数字就回那个状态码（DROPPED 是不回答直接断开），是文字就派一条以它为编号的活。
    """

    def __init__(self, identity: dict[str, str], polls: list[int | str]) -> None:
        self.polls = collections.deque(polls)
        self.replies: dict[str, bytes] = collections.defaultdict(bytes)
        self.finished: set[str] = set()
        self.refused: list[str] = []
        self.closing = threading.Event()
        platform = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 - http.server naming
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if any(self.headers.get(name) != value for name, value in identity.items()):
                    platform.refused.append(self.path)
                    self.answer(401)
                elif self.path == "/api/runtime/poll":
                    self.poll()
                else:
                    if self.path.endswith("/frames"):
                        platform.record(self.path.split("/")[-2], body["frames"])
                    self.answer(200)

            def poll(self):
                if not platform.polls:
                    platform.closing.wait(60)
                    return
                turn = platform.polls.popleft()
                if isinstance(turn, str):
                    self.answer(200, commands=[ping(turn)], cancelled=[], protocol=2)
                elif turn != DROPPED:
                    self.answer(turn)

            def answer(self, status, **data):
                raw = json.dumps({"code": 0, "data": data}).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def record(self, call: str, frames: list[dict]) -> None:
        for frame in frames:
            self.replies[call] += base64.b64decode(frame["data"])
            if frame.get("done"):
                self.finished.add(call)

    def close(self) -> None:
        self.closing.set()
        self.server.shutdown()
        self.server.server_close()


def test_a_node_keeps_claiming_through_a_dropped_connection_and_a_platform_restart(tmp_path):
    node_id, token = str(uuid.uuid4()), "t" * 43
    identity = {"X-Runtime-ID": node_id, "Authorization": "Bearer " + token}
    platform = Platform(identity, [DROPPED, 502, "first", "second"])
    cli = tmp_path / "bin/claude"
    cli.parent.mkdir()
    cli.write_text("#!/bin/sh\necho '{\"loggedIn\": true}'\n")
    cli.chmod(0o700)
    # 安装目录是空的：派的活只要节点自己回话，用不上驱动。
    release = str(tmp_path / "release")
    config = make_daemon(
        tmp_path, api_url=platform.url, node_id=node_id, node_token=token, release=release
    ).config_path
    output = tmp_path / "output"
    with output.open("wb") as log:
        node = subprocess.Popen(
            [sys.executable, "-c", NODE, "--config", str(config)],
            cwd=ROOT,
            env={"HOME": str(tmp_path), "PATH": f"{cli.parent}:/usr/bin:/bin"},
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.monotonic() + 30
        while platform.finished != {"first", "second"}:
            assert not platform.refused, "请求没带节点的身份，平台不认"
            assert node.poll() is None, f"节点自己退出了：{output.read_text()}"
            assert time.monotonic() < deadline, f"派的活没有做完：{output.read_text()}"
            time.sleep(0.01)
    finally:
        node.kill()
        node.wait()
        platform.close()
        # 临时目录的路径太长时，套接字放在 /tmp 下，不随用例的目录一起清掉。
        remove_socket_dirs(tmp_path, node_id)
    assert all(b"pong" in reply for reply in platform.replies.values())
