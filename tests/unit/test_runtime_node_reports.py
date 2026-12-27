"""节点上的实例怎么向平台上报：请求本身、健康检查遇到故障时报什么、回收记忆时个别目录失败。"""

import io
import json
import shutil
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import requests

import runtime_daemon.daemon as module
from coreman.api.routers.runtime_protocol import new_relay
from coreman.core.crypto import Cipher
from runtime_daemon.agent import OperationError
from runtime_daemon.daemon import RuntimeAgent
from tests.unit.runtime_daemon_support import make_daemon

NODE_TOKEN = "synthetic-node-token-for-reports-0123456789"


class Platform(requests.adapters.BaseAdapter):
    """接在实例的 HTTP 会话下面的假平台：记下真正发出去的请求。"""

    def __init__(self, assigned=()):
        super().__init__()
        self.sent: list[requests.PreparedRequest] = []
        self.assigned = list(assigned)
        self.status, self.headers, self.body = 200, {}, {"code": 0, "data": {}}

    def send(self, request, **kwargs):
        self.sent.append(request)
        body = self.body
        if request.method == "GET":
            body = {"code": 0, "data": {"working_dirs": self.assigned, "has_more": False}}
        response = requests.Response()
        response.status_code, response.request, response.url = self.status, request, request.url
        response.headers.update(self.headers)
        response.raw = io.BytesIO(json.dumps(body).encode())
        return response

    def close(self):
        pass

    def bodies(self, endpoint: str) -> list[dict]:
        url = "https://coreman.example/api/infra/" + endpoint
        return [json.loads(r.body) for r in self.sent if r.method == "POST" and r.url == url]


@pytest.fixture
def daemon(tmp_path):
    daemon = make_daemon(
        tmp_path.resolve(), api_url="https://coreman.example/", node_token=NODE_TOKEN
    )
    # pytest 的目录超过 macOS 对 socket 路径的长度上限。
    daemon.socket_dir = Path(tempfile.mkdtemp(prefix="cm-", dir="/tmp"))
    yield daemon
    shutil.rmtree(daemon.socket_dir, ignore_errors=True)


def connect(daemon, provider="claude", **options) -> tuple[RuntimeAgent, Platform]:
    agent = RuntimeAgent(daemon, provider, "relay-" + provider)
    daemon.agents[provider] = agent
    platform = Platform(**options)
    agent.http.mount("https://", platform)
    return agent, platform


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_report_is_sent_as_the_relay_the_platform_registered(daemon, provider):
    agent, platform = connect(daemon, provider)
    platform.body = {"code": 0, "data": {"saved": True}}
    assert agent.report("relay/health", {"status": "healthy"})["data"] == {"saved": True}
    [request] = platform.sent
    assert (request.method, request.url) == (
        "POST",
        "https://coreman.example/api/infra/relay/health",
    )
    assert json.loads(request.body) == {"status": "healthy", "server_id": "relay-" + provider}
    # 平台登记这个实例时按节点令牌派生的那一枚：两边各算各的，算得不一样就全部 401。
    cipher = Cipher(b"k" * 32)
    app = SimpleNamespace(state=SimpleNamespace(cipher=cipher))
    node = SimpleNamespace(id=uuid.uuid4(), team_id=None, visibility="public", owner_id=None)
    relay = new_relay(SimpleNamespace(app=app), node, provider, NODE_TOKEN)
    expected = cipher.decrypt(relay.agent_token_enc, "relay_servers.agent_token_enc")
    assert request.headers["Authorization"] == "Bearer " + expected


@pytest.mark.parametrize(
    ("status", "body", "message"),
    [
        (403, {"code": 40300}, "上报失败（HTTP 403）"),
        (500, {}, "上报失败（HTTP 500）"),
        (200, {"code": 40400, "message": "实例不存在"}, "上报被拒绝"),
        (200, {}, "上报被拒绝"),
    ],
)
def test_a_refused_report_is_an_error(daemon, status, body, message):
    agent, platform = connect(daemon)
    platform.status, platform.body = status, body
    with pytest.raises(OperationError) as caught:
        agent.report("relay/health", {"status": "healthy"})
    assert str(caught.value) == message


def test_a_redirected_report_is_not_followed(daemon):
    """跟着跳转走，令牌和上报内容就会交给别的地址。"""
    agent, platform = connect(daemon)
    platform.status = 307
    platform.headers = {"Location": "https://elsewhere.example/api/infra/relay/health"}
    with pytest.raises(OperationError, match="HTTP 307"):
        agent.report("relay/health", {"status": "healthy"})
    assert [r.url for r in platform.sent] == ["https://coreman.example/api/infra/relay/health"]


def driver(monkeypatch, handler) -> list[httpx.Request]:
    """用 handler 顶替驱动 socket 对面的那一端。"""
    seen: list[httpx.Request] = []

    def respond(request):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(
        module.httpx, "HTTPTransport", lambda **options: httpx.MockTransport(respond)
    )
    return seen


@pytest.mark.parametrize("status", [404, 503])
def test_health_check_reports_a_driver_that_is_not_ready(daemon, monkeypatch, status):
    agent, platform = connect(daemon)
    agent.model = "demo-model"
    seen = driver(monkeypatch, lambda request: httpx.Response(status))
    assert agent.health_check() == "down"
    [report] = platform.bodies("relay/health")
    assert report["status"] == "down" and report["detail"] == f"驱动 /health 返回 HTTP {status}"
    assert report["driver_status"] is None and report["check_kind"] == "driver"
    # 平台据此知道坏的是哪个席位，才能换到别的席位。
    assert report["seat_id"] == daemon.seats.active("claude")
    # 驱动自己都没好，不再花一次模型请求。
    assert [request.url.path for request in seen] == ["/health"]


def test_health_check_reports_a_model_request_that_times_out(daemon, monkeypatch):
    agent, platform = connect(daemon)
    agent.model = "demo-model"

    def respond(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={})
        raise httpx.ReadTimeout("no answer", request=request)

    driver(monkeypatch, respond)
    assert agent.health_check() == "timeout"
    [report] = platform.bodies("relay/health")
    assert report["status"] == "timeout" and report["detail"] == "检查请求超时"
    # 驱动本身是好的，卡在模型那一步。
    assert report["driver_status"] == "healthy" and report["check_kind"] == "model"
    assert report["reply_verified"] is False


def test_health_check_reports_a_driver_answering_with_something_unreadable(daemon, monkeypatch):
    agent, platform = connect(daemon)
    agent.model = "demo-model"

    def respond(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={})
        return httpx.Response(200, text="<html>not json</html>")

    driver(monkeypatch, respond)
    assert agent.health_check() == "down"
    [report] = platform.bodies("relay/health")
    assert (report["status"], report["reply_verified"]) == ("down", False)


def test_health_check_reports_a_driver_it_cannot_reach(daemon):
    agent, platform = connect(daemon)
    agent.model = "demo-model"
    # 没有驱动在监听：真的去连一个不存在的 socket。
    assert not daemon.socket_path("claude").exists()
    assert agent.health_check() == "down"
    [report] = platform.bodies("relay/health")
    assert report["status"] == "down" and report["detail"].startswith("ConnectError")
    assert report["driver_status"] is None and report["reply_verified"] is False


async def test_heartbeat_reply_is_put_into_effect(daemon, monkeypatch):
    """改主目录、补后端、检查用的模型、最近使用时间都只经心跳回包下发。"""
    agent, platform = connect(daemon, "codex")
    agent.model = "demo/first-in-the-list"
    new_root = daemon.data_dir / "moved-projects"
    reply = {
        "root_change": {"id": "change-1", "path": str(new_root), "status": "pending"},
        "backends": {"opencode": {"relay_id": "relay-opencode"}},
        "probe_models": {"codex": "demo/chosen-by-the-platform"},
        "model_activity": {
            "codex": {
                "seat_id": daemon.seats.active("codex"),
                "observed_at": "2026-01-02T03:04:05Z",
            }
        },
    }
    beats = []

    def answer(request):
        assert request.url.path == "/api/runtime/heartbeat"
        beats.append(json.loads(request.content))
        if len(beats) == 2:
            daemon.stopping.set()
        return httpx.Response(200, json={"code": 0, "data": reply})

    async def pause(seconds):
        return None

    monkeypatch.setattr(daemon, "pause", pause)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(answer), base_url="https://coreman.example"
    ) as daemon.http:
        await daemon.heartbeat_loop()
    assert beats[0]["root_change_result"] is None
    # 下一次心跳就把结果带回去，后台不再停在「等待节点」。
    assert beats[1]["root_change_result"] == {
        "id": "change-1",
        "path": str(new_root),
        "status": "applied",
    }
    assert agent.workspace("demo-bot") == new_root / "demo-bot"
    saved = json.loads(daemon.config_path.read_text())
    assert saved["workspace_root"] == str(new_root)
    assert saved["backends"]["opencode"] == {"relay_id": "relay-opencode"}
    # 2026-01-02T03:04:05Z：定时检查据此认出刚有人用过，不重复花一次请求。
    assert agent.last_model_check == 1767323045

    seen = driver(monkeypatch, lambda request: httpx.Response(200, json={}))
    agent.health_check()
    assert json.loads(seen[-1].content)["model"] == "demo/chosen-by-the-platform"
    [report] = platform.bodies("relay/health")
    assert report["requested_model"] == "demo/chosen-by-the-platform"


def test_one_broken_directory_does_not_stop_the_others_being_collected(daemon):
    root = Path(daemon.config["workspace_root"])
    names = ("first", "never-created", "last")
    agent, platform = connect(daemon, assigned=[str(root / name) for name in names])
    for name in ("first", "last"):
        folder = root / name / ".coreman-memory"
        folder.mkdir(parents=True)
        (folder / "note.md").write_text(f"memory of {name}")
    (root / "first" / ".coreman-memory" / "plan.md").write_text("another memory of first")
    with pytest.raises(OperationError, match="已回收 3 个文件，1 个目录失败"):
        agent.dispatch({"type": "collect-memory"})
    reported = [body["memories"] for body in platform.bodies("memories/collect")]
    assert [sorted(row["content"] for row in rows) for rows in reported] == [
        ["another memory of first", "memory of first"],
        ["memory of last"],
    ]


def test_memory_the_platform_did_not_take_is_not_counted_as_collected(daemon):
    root = Path(daemon.config["workspace_root"])
    agent, platform = connect(daemon)
    folder = root / "demo-bot" / ".coreman-memory"
    folder.mkdir(parents=True)
    (folder / "note.md").write_text("memory")
    platform.body = {"code": 50000}
    with pytest.raises(OperationError, match="已回收 0 个文件，1 个目录失败"):
        agent.dispatch({"type": "collect-memory", "working_dir": str(root / "demo-bot")})
    platform.body = {"code": 0, "data": {}}
    result = agent.dispatch({"type": "collect-memory", "working_dir": str(root / "demo-bot")})
    assert result["success"] is True and result["count"] == 1
