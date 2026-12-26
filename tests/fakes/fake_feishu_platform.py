"""假的飞书开放平台：本地真起一个服务，HTTP 接口与长连接都在上面。

飞书子进程是另一个进程，连的是官方 SDK 的长连接，所以换不了对象，只能换地址：
`RedirectedChild` 在子进程里把地址指到这里，其余照原样跑子进程入口。
长连接按 SDK 的二进制帧收发；收到的接口调用和每个事件的应答码都记下来供断言。
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import os
import socket
import uuid
from dataclasses import dataclass
from typing import Any

BOT_OPEN_ID = "ou_bot"


@dataclass(frozen=True)
class RedirectedChild:
    """子进程入口：设好环境、把飞书地址换成本地，再跑真正的入口（会被 pickle 到子进程）。

    fork 服务进程可能早就由别的用例启动过，环境变量是那时的，所以在这里重新设。
    """

    base_url: str
    env: dict[str, str]

    def __call__(self, bot_id: uuid.UUID, instance_id: str, generation: int) -> None:
        from lark_oapi.channel import FeishuChannel

        from coreman.core.config import reset_settings_cache
        from coreman.core.platforms import feishu
        from coreman.runtime.gateway_feishu import service, transport

        for name in [n for n in os.environ if n.lower().endswith("_proxy")]:
            del os.environ[name]
        # SDK 用 requests：不写明直连的话，macOS 上会在 fork 出来的进程里去查系统代理。
        os.environ.update({**self.env, "NO_PROXY": "127.0.0.1"})
        reset_settings_cache()
        feishu.BASE_URL = self.base_url
        transport.CALL_SPACING_SECONDS = 0  # 只为保护真实接口的频控
        FeishuChannel.__init__ = functools.partialmethod(
            FeishuChannel.__init__, domain=self.base_url
        )
        service.run_child_process(bot_id, instance_id, generation)


class FakeFeishuPlatform:
    """一个应用的飞书服务端：发令牌、收长连接、收接口调用。

    Attributes:
        calls: 收到的接口调用（方法、路径、请求体），不含取令牌和取机器人信息
        connections: 当前连着的长连接数
        secrets: 换取令牌、建长连接时出示的应用密钥
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.connections = 0
        self.secrets: set[str] = set()
        self._outgoing: asyncio.Queue[bytes] = asyncio.Queue()
        self._acks: dict[str, asyncio.Future[int]] = {}
        self._ids = 0

    async def start(self) -> str:
        import uvicorn

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        self._server = uvicorn.Server(
            uvicorn.Config(
                self._app,
                interface="asgi3",
                lifespan="off",
                log_level="error",
                ws="websockets-sansio",
                timeout_graceful_shutdown=1,
            )
        )
        # uvicorn 默认接管进程的 SIGINT / SIGTERM；被测的服务也在这个进程里，不让它碰。
        self._server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
        self._serving = asyncio.create_task(self._server.serve(sockets=[sock]))
        async with asyncio.timeout(10):
            while not self._server.started:  # noqa: ASYNC110 uvicorn 只给一个布尔标志
                await asyncio.sleep(0.01)
        return self.url

    async def stop(self) -> None:
        self._server.should_exit = True
        await self._serving

    # ---- 长连接 ----

    async def push(self, event: dict[str, Any], *, limit: float = 10.0) -> int:
        """推一个事件，返回应答码：200 是收下了，500 是没收下、平台要重推。"""
        from lark_oapi.ws.pb.pbbp2_pb2 import Frame

        frame_id = uuid.uuid4().hex
        frame = Frame()
        frame.SeqID = frame.LogID = 0
        frame.service, frame.method = 1, 1  # 1：数据帧
        for key, value in (
            ("type", "event"),
            ("message_id", frame_id),
            ("trace_id", frame_id),
            ("sum", "1"),
            ("seq", "0"),
        ):
            header = frame.headers.add()
            header.key, header.value = key, value
        frame.payload = json.dumps({"schema": "2.0", **event}).encode()
        ack = self._acks[frame_id] = asyncio.get_running_loop().create_future()
        await self._outgoing.put(frame.SerializeToString())
        async with asyncio.timeout(limit):
            return await ack

    async def deliver(self, event: dict[str, Any], *, attempts: int = 5) -> None:
        """像飞书那样推到收下为止：机器很忙时落库可能超过应答时限，被要求重推。"""
        codes = []
        for _ in range(attempts):
            codes.append(await self.push(event))
            if codes[-1] == 200:
                return
        raise AssertionError(f"事件一直没被收下：{codes}")

    def _on_frame(self, data: bytes) -> None:
        from lark_oapi.ws.pb.pbbp2_pb2 import Frame

        frame = Frame()
        frame.ParseFromString(data)
        headers = {h.key: h.value for h in frame.headers}
        ack = self._acks.pop(headers.get("message_id", ""), None)
        if ack is not None and not ack.done():
            ack.set_result(int(json.loads(frame.payload)["code"]))

    async def _long_connection(self, receive: Any, send: Any) -> None:
        await receive()
        await send({"type": "websocket.accept"})
        self.connections += 1

        async def forward() -> None:
            while True:
                await send({"type": "websocket.send", "bytes": await self._outgoing.get()})

        sending = asyncio.create_task(forward())
        try:
            while (message := await receive())["type"] == "websocket.receive":
                self._on_frame(message["bytes"])
        finally:
            self.connections -= 1
            sending.cancel()

    async def idle(self) -> bool:
        """没有连着的长连接了。"""
        return self.connections == 0

    # ---- 接口 ----

    async def _app(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            await self._long_connection(receive, send)
            return
        raw, more = b"", True
        while more:
            message = await receive()
            raw, more = raw + message.get("body", b""), message.get("more_body", False)
        body = json.dumps(self._answer(scope["method"], scope["path"], json.loads(raw or b"{}")))
        headers = [(b"content-type", b"application/json")]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": body.encode()})

    def _answer(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        if path == "/callback/ws/endpoint":
            self.secrets.add(body["AppSecret"])
            url = self.url.replace("http", "ws", 1) + "/ws?device_id=device1&service_id=1"
            config = {"ReconnectCount": -1, "ReconnectInterval": 120, "ReconnectNonce": 30}
            return _ok({"URL": url, "ClientConfig": {**config, "PingInterval": 120}})
        if path.endswith("_access_token/internal"):
            self.secrets.add(body["app_secret"])
            return {"code": 0, "tenant_access_token": "t-synthetic", "expire": 7200}
        if path == "/open-apis/bot/v3/info":
            return {"code": 0, "msg": "ok", "bot": {"open_id": BOT_OPEN_ID, "app_name": "demo-bot"}}
        self.calls.append((method, path, body))
        self._ids += 1
        if path == "/open-apis/cardkit/v1/cards":
            return _ok({"card_id": f"card{self._ids}"})
        if method == "GET" and path.startswith("/open-apis/im/v1/chats/"):
            return _ok({"name": "订单群", "user_count": "2", "external": False})
        return _ok({"message_id": f"om_sent{self._ids}", "reaction_id": f"react{self._ids}"})

    def replies_to(self, message_id: str) -> list[dict[str, Any]]:
        """引用这条消息发出去的内容。"""
        path = f"/open-apis/im/v1/messages/{message_id}/reply"
        return [json.loads(b["content"]) for _, p, b in self.calls if p == path]

    def finished_card(self, card_id: str) -> str | None:
        """这张卡片收尾时整张换上的正文；还在流式更新时没有。"""
        path = f"/open-apis/cardkit/v1/cards/{card_id}"
        shown = [b["card"]["data"] for m, p, b in self.calls if m == "PUT" and p == path]
        card = json.loads(shown[-1]) if shown else {"config": {"streaming_mode": True}}
        if card["config"].get("streaming_mode"):
            return None
        return "\n".join(e["content"] for e in card["body"]["elements"] if e["tag"] == "markdown")


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"code": 0, "msg": "ok", "data": data}
