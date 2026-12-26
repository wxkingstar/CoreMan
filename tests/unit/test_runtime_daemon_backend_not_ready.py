"""节点探测各后端：一个后端的驱动没就绪，别的后端照常可用，节点照常起来，下一轮再补上它。"""

from pathlib import Path

import httpx
import pytest

import runtime_daemon.daemon as module
from tests.unit.runtime_daemon_support import make_daemon

# claude 排在最前面：它把探测打断的话，后面的后端一个也轮不到。
INSTALLED = ("claude", "codex")


def cli_status(provider: str, env: dict | None = None) -> dict:
    return {
        "installed": provider in INSTALLED,
        "version": "test",
        "login": "ready",
        "health": "unknown",
        "models": [],
        "detail": "",
    }


@pytest.fixture
def troubles() -> dict:
    """（后端，地址）→ 这个地址暂时怎么出错；没列的照常回答。"""
    return {}


@pytest.fixture
def node(tmp_path, monkeypatch, troubles):
    daemon = make_daemon(tmp_path, release=str(tmp_path / "release"))
    daemon.socket_dir = tmp_path

    def driver(uds: str):
        provider = next(p for p in INSTALLED if daemon.socket_path(p) == Path(uds))

        def answer(request: httpx.Request) -> httpx.Response:
            trouble = troubles.get((provider, request.url.path))
            if isinstance(trouble, Exception):
                raise trouble
            if trouble is not None:
                return trouble
            if request.url.path == "/v1/models":
                return httpx.Response(200, json={"data": [{"id": provider + "-model"}]})
            return httpx.Response(200, json={"capabilities": {"turn_steer_v1": True}})

        return httpx.MockTransport(answer)

    monkeypatch.setattr(module, "cli_status", cli_status)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", driver)
    return daemon


def assert_ready(node, provider: str) -> None:
    """心跳报出这个后端的模型与能力，没有故障说明；手上的 Agent 用的也是这个模型。"""
    beat = node.heartbeat_body()[provider]
    assert (beat["models"], beat["turn_steer_v1"], beat["detail"]) == (
        [provider + "-model"],
        True,
        "",
    )
    assert node.agents[provider].model == provider + "-model"


@pytest.mark.parametrize(
    "path,trouble",
    [
        ("/v1/models", httpx.Response(503, text="CLI not available")),
        ("/v1/models", httpx.ReadTimeout("no answer")),
        ("/v1/models", httpx.RemoteProtocolError("server disconnected")),
        ("/v1/models", httpx.Response(200, text="starting")),
        ("/health", httpx.Response(503, text="CLI not available")),
    ],
    ids=["refused", "hangs", "hangs-up", "not-json", "cli-not-available"],
)
async def test_one_backend_not_ready_does_not_hold_up_the_others(
    node, monkeypatch, troubles, path, trouble
):
    monkeypatch.setattr(node, "start_driver", lambda provider: None)
    troubles["claude", path] = trouble
    await node.discover()
    assert_ready(node, "codex")
    beat = node.heartbeat_body()["claude"]
    assert beat["installed"] is True and "启动中或不可用" in beat["detail"]
    # 发给它的请求照样收下，交给驱动去回；不能说成「没安装」。
    node.validate_command({"provider": "claude", "method": "GET", "path": "/health", "body": ""})
    # 就绪以后，下一轮探测把它补上。
    troubles.clear()
    await node.discover()
    assert_ready(node, "claude")
    assert_ready(node, "codex")


async def test_a_backend_whose_driver_cannot_be_started_does_not_hold_up_the_others(
    node, monkeypatch
):
    """安装包里缺了一个驱动程序：真的去拉起它会失败，别的后端不受影响。"""
    start = node.start_driver
    monkeypatch.setattr(
        node, "start_driver", lambda provider: start(provider) if provider == "claude" else None
    )
    await node.discover()
    assert_ready(node, "codex")
    beat = node.heartbeat_body()["claude"]
    assert beat["installed"] is True and "启动中或不可用" in beat["detail"]
