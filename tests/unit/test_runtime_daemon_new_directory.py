"""新员工的第一条消息：工作目录还不存在，交给驱动之前先建好；之后的消息接着用同一个。"""

import base64
import json
from pathlib import Path

import httpx
import pytest

from runtime_daemon.agent import Agent
from tests.unit.runtime_daemon_support import make_daemon


@pytest.mark.parametrize("name", ["demo-bot", "team-a/demo-bot"])
async def test_the_first_message_of_a_new_bot_finds_its_directory(tmp_path, monkeypatch, name):
    daemon = make_daemon(tmp_path)
    daemon.socket_dir = tmp_path
    root = Path(daemon.config["workspace_root"])
    daemon.agents["claude"] = Agent(
        root=root, home=tmp_path, api_url="http://localhost", token="x" * 32, relay_id="relay-1"
    )
    asked, answers = [], []

    def driver(call: httpx.Request) -> httpx.Response:
        # 驱动直接在这个目录里起 CLI，收到请求时目录就得在。
        working_dir = json.loads(call.content)["working_dir"]
        asked.append((working_dir, Path(working_dir).is_dir()))
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    async def send_frames(identity, frames) -> None:
        answers.append((identity, frames))

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(driver))
    monkeypatch.setattr(daemon, "send_frames", send_frames)

    for call in ("first", "second"):
        body = {
            "working_dir": name,
            "session_id": "session-1",
            "messages": [{"role": "user", "content": "hello"}],
        }
        await daemon.execute(
            {
                "id": call,
                "provider": "claude",
                "method": "POST",
                "path": "/v1/chat/completions",
                "body": base64.b64encode(json.dumps(body).encode()).decode(),
            }
        )
        reply = b"".join(
            base64.b64decode(frame["data"])
            for identity, frames in answers
            if identity == call
            for frame in frames
        )
        assert reply == b"data: [DONE]\n\n", f"{call} 这条消息没有交给驱动"
    assert asked == [(str(root / name), True)] * 2
