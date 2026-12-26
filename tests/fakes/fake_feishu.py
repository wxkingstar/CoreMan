"""假的飞书：本地真起一个开放平台 HTTP 服务和一个长连接服务，供飞书网关端到端地跑。

网关的子进程是另一个系统进程，打不了桩，只能连过来；`run_child_against` 是它的入口，只把
飞书的域名换成本地地址，其余照线上的走。卡片按收到的接口调用一步步更新，`Message.answer`
就是用户此刻在卡片上看到的正文。
"""

from __future__ import annotations

import asyncio
import base64
import functools
import json
import logging
import os
import re
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from websockets.asyncio.server import Server, ServerConnection, serve

BOT_OPEN_ID = "ou_bot"
OK = {"code": 0, "msg": "success"}
_IM = "/open-apis/im/v1/messages"
_CARDS = "/open-apis/cardkit/v1/cards"
_WS_LIB_LOGGER = logging.getLogger("tests.fake_feishu")
_WS_LIB_LOGGER.setLevel(logging.INFO)


def run_child_against(
    url: str, env: Mapping[str, str], bot_id: uuid.UUID, instance_id: str, generation: int
) -> None:
    """网关子进程入口：换掉飞书域名后走真的入口。

    环境变量要显式带过来：子进程从 forkserver fork，那边的环境停在它第一次启动的时候。
    """
    from lark_oapi.channel import FeishuChannel

    from coreman.core import config
    from coreman.core.platforms import feishu
    from coreman.runtime.gateway_feishu.service import run_child_process

    for name in [name for name in os.environ if name.lower().endswith("_proxy")]:
        del os.environ[name]
    # 飞书 SDK 用 requests 取长连接地址，会读系统代理：本地地址一律直连。
    os.environ.update(env, NO_PROXY="127.0.0.1", no_proxy="127.0.0.1")
    config.Settings.model_config["env_file"] = None
    config.reset_settings_cache()
    feishu.BASE_URL = url
    FeishuChannel.__init__ = functools.partialmethod(FeishuChannel.__init__, domain=url)
    run_child_process(bot_id, instance_id, generation)


def walk(node: Any) -> Iterator[dict[str, Any]]:
    """卡片里的每一个节点，外层在前。"""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


# 长连接上的帧是 protobuf（SDK 的 pbbp2.Frame）。这里只收发几个字段，自己编解码：
# 导入 SDK 要几秒，网关的父进程和测试进程本来都不用加载它。
_SERVICE, _METHOD, _HEADERS, _PAYLOAD = 3, 4, 5, 8


def _varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    return bytes([*out, value])


def _bytes_field(number: int, value: bytes) -> bytes:
    return _varint(number << 3 | 2) + _varint(len(value)) + value


def encode_frame(headers: Mapping[str, str], payload: bytes) -> bytes:
    """一个数据帧：SeqID、LogID、service、method（1 是数据帧）都是必填。"""
    head = b"".join(_varint(number << 3) + _varint(1) for number in (1, 2, _SERVICE, _METHOD))
    pairs = (
        _bytes_field(1, key.encode()) + _bytes_field(2, value.encode())
        for key, value in headers.items()
    )
    return (
        head + b"".join(_bytes_field(_HEADERS, p) for p in pairs) + _bytes_field(_PAYLOAD, payload)
    )


def _fields(data: bytes) -> Iterator[tuple[int, Any]]:
    at = 0

    def varint() -> int:
        nonlocal at
        value = shift = 0
        while True:
            byte = data[at]
            at += 1
            value |= (byte & 0x7F) << shift
            if byte < 0x80:
                return value
            shift += 7

    while at < len(data):
        tag = varint()
        if tag & 7 == 0:
            yield tag >> 3, varint()
        else:
            assert tag & 7 == 2, "帧里只有整数和字节串"
            size = varint()
            yield tag >> 3, data[at : at + size]
            at += size


def decode_frame(data: bytes) -> tuple[dict[str, str], bytes]:
    headers: dict[str, str] = {}
    payload = b""
    for number, value in _fields(data):
        if number == _HEADERS:
            pair = dict(_fields(value))
            headers[pair[1].decode()] = pair[2].decode()
        elif number == _PAYLOAD:
            payload = value
    return headers, payload


def _siblings(card: dict[str, Any], element_id: str) -> tuple[list[Any], int]:
    for node in walk(card):
        elements = node.get("elements")
        for index, element in enumerate(elements if isinstance(elements, list) else []):
            if element.get("element_id") == element_id:
                return elements, index
    raise KeyError(element_id)


@dataclass
class Card:
    content: dict[str, Any]
    sequence: int = 0

    def update(self, method: str, path: str, body: dict[str, Any]) -> None:
        """一次更新；找不到组件抛 KeyError。"""
        if path == "":
            self.content = json.loads(body["card"]["data"])
        elif path == "/settings":
            settings = json.loads(body["settings"])
            self.content.setdefault("config", {}).update(settings.get("config") or {})
        elif path == "/batch_update":
            for action in json.loads(body["actions"]):
                self._act(action["action"], action["params"])
        elif matched := re.fullmatch(r"/elements/([^/]+)/content", path):
            elements, index = _siblings(self.content, matched[1])
            elements[index]["content"] = body["content"]
        elif matched := re.fullmatch(r"/elements/([^/]+)", path):
            partial = json.loads(body["partial_element" if method == "PATCH" else "element"])
            elements, index = _siblings(self.content, matched[1])
            elements[index] = {**elements[index], **partial} if method == "PATCH" else partial
        else:
            raise KeyError(path)

    def _act(self, action: str, params: dict[str, Any]) -> None:
        if action == "delete_elements":
            for element_id in params["element_ids"]:
                elements, index = _siblings(self.content, element_id)
                del elements[index]
        elif action == "add_elements" and params["type"] == "insert_after":
            elements, index = _siblings(self.content, params["target_element_id"])
            elements[index + 1 : index + 1] = params["elements"]
        else:
            raise KeyError(action)


class Message:
    """机器人发出的一条消息。"""

    def __init__(self, message_id: str, reply_to: str | None, content: Any, card: Card | None):
        self.message_id, self.reply_to = message_id, reply_to
        self._content, self._card = content, card

    @property
    def content(self) -> Any:
        return self._card.content if self._card else self._content

    @property
    def answer(self) -> str:
        """卡片正文（不含折叠的思考过程）；普通消息是它的全部内容。"""
        if self._card is None:
            return json.dumps(self._content, ensure_ascii=False)
        body = [e for e in self.content["body"]["elements"] if e["tag"] != "collapsible_panel"]
        return "\n".join(node["content"] for node in walk(body) if node.get("tag") == "markdown")

    @property
    def streaming(self) -> bool:
        return bool(self._card) and bool(self.content["config"].get("streaming_mode"))

    def button(self, label: str) -> dict[str, Any] | None:
        """卡片上某个按钮点下去带回来的 value；没有这个按钮是 None。"""
        for node in walk(self.content):
            if node.get("tag") == "button" and label in node["text"]["content"]:
                return next(b["value"] for b in node["behaviors"] if b["type"] == "callback")
        return None


class FakeFeishu:
    """一个应用的飞书服务端。

    Attributes:
        messages: 机器人发出的消息，按先后
        reactions: 用户消息上此刻挂着的表情，表情 id → 消息 id
        reacted: 打过表情的消息
        rejected: 被拒绝的卡片更新（顺序倒退、组件不存在）；正常应为空
    """

    def __init__(self, app_id: str, secret: str) -> None:
        self.app_id, self.secret = app_id, secret
        self.messages: list[Message] = []
        self.reactions: dict[str, str] = {}
        self.reacted: list[str] = []
        self.rejected: list[str] = []
        self.connected = asyncio.Event()
        self.url = ""
        self._cards: dict[str, Card] = {}
        self._connection: ServerConnection | None = None
        self._acks: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._http: asyncio.Server
        self._ws: Server

    async def start(self) -> None:
        self._ws = await serve(self._long_connection, "127.0.0.1", 0, logger=_WS_LIB_LOGGER)
        self._http = await asyncio.start_server(self._request, "127.0.0.1", 0)
        self.url = f"http://127.0.0.1:{self._http.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        self._http.close()
        self._ws.close()
        await self._ws.wait_closed()

    # ---- 用户的动作：返回值是网关对这条推送的应答 ----

    async def say(self, text: str, *, message_id: str, user: str = "u_zhang") -> dict[str, Any]:
        """用户私聊机器人一句话；`message_id` 相同就是飞书重推同一条。"""
        return await self._push(
            "im.message.receive_v1",
            {
                "sender": {
                    "sender_type": "user",
                    "sender_id": {"user_id": user, "open_id": f"ou_{user}"},
                },
                "message": {
                    "message_id": message_id,
                    "chat_id": "oc_private",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": json.dumps({"text": text}),
                },
            },
        )

    async def click(
        self, message: Message, value: dict[str, Any], *, user: str = "u_zhang"
    ) -> dict[str, Any]:
        """用户点了卡片上的按钮；返回飞书弹给他的提示等。"""
        ack = await self._push(
            "card.action.trigger",
            {
                "operator": {"user_id": user, "open_id": f"ou_{user}"},
                "context": {
                    "open_chat_id": "oc_private",
                    "open_message_id": message.message_id,
                },
                "action": {"tag": "button", "value": value},
            },
        )
        return json.loads(base64.b64decode(ack["data"])) if ack.get("data") else {}

    async def _push(self, event_type: str, event: dict[str, Any]) -> dict[str, Any]:
        assert self._connection is not None, "网关还没连上"
        frame_id = uuid.uuid4().hex
        header = {"event_id": frame_id, "event_type": event_type, "app_id": self.app_id}
        headers = {"type": "event", "message_id": frame_id, "trace_id": frame_id}
        payload = json.dumps({"schema": "2.0", "header": header, "event": event}).encode()
        ack = self._acks[frame_id] = asyncio.get_running_loop().create_future()
        await self._connection.send(encode_frame({**headers, "sum": "1", "seq": "0"}, payload))
        return await asyncio.wait_for(ack, 60)

    async def _long_connection(self, connection: ServerConnection) -> None:
        self._connection = connection
        self.connected.set()
        async for data in connection:
            assert isinstance(data, bytes)
            headers, payload = decode_frame(data)
            if ack := self._acks.pop(headers.get("message_id", ""), None):
                ack.set_result(json.loads(payload))

    # ---- 开放平台接口 ----

    async def _request(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            method, target, _ = (await reader.readline()).decode().split()
            headers: dict[str, str] = {}
            while line := (await reader.readline()).decode().strip():
                name, _, value = line.partition(":")
                headers[name.lower()] = value.strip()
            body = json.loads(
                await reader.readexactly(int(headers.get("content-length", 0))) or "{}"
            )
            reply = json.dumps(self._answer(method, urlsplit(target).path, headers, body)).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                + f"Content-Length: {len(reply)}\r\n\r\n".encode()
                + reply
            )
            await writer.drain()
        finally:
            writer.close()

    def _answer(
        self, method: str, path: str, headers: dict[str, str], body: dict[str, Any]
    ) -> dict[str, Any]:
        if path == "/callback/ws/endpoint":
            if (body["AppID"], body["AppSecret"]) != (self.app_id, self.secret):
                return {"code": 403, "msg": "app secret invalid"}
            port = self._ws.sockets[0].getsockname()[1]
            # 与飞书实际下发的一致；网关停下时不会再连回来。
            config = {"ReconnectCount": -1, "ReconnectInterval": 120, "ReconnectNonce": 30}
            return {
                **OK,
                "data": {
                    "URL": f"ws://127.0.0.1:{port}/?device_id=d1&service_id=1",
                    "ClientConfig": {**config, "PingInterval": 120},
                },
            }
        if path.endswith("/tenant_access_token/internal"):
            if (body["app_id"], body["app_secret"]) != (self.app_id, self.secret):
                return {"code": 10014, "msg": "app secret invalid"}
            return {**OK, "tenant_access_token": "t-demo", "expire": 7200}
        if headers.get("authorization") != "Bearer t-demo":
            return {"code": 99991663, "msg": "invalid access token"}
        if path == "/open-apis/bot/v3/info":
            return {**OK, "bot": {"open_id": BOT_OPEN_ID, "app_name": "demo-bot"}}
        if path.startswith(_CARDS):
            return self._card(method, path.removeprefix(_CARDS), body)
        if path == _IM and method == "POST":
            return self._sent(None, body)
        if matched := re.fullmatch(_IM + r"/([^/]+)/reply", path):
            return self._sent(matched[1], body)
        if matched := re.fullmatch(_IM + r"/([^/]+)/reactions(?:/([^/]+))?", path):
            return self._reaction(method, matched[1], matched[2])
        return {**OK, "data": {}}

    def _card(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        if path == "":
            card_id = f"card{len(self._cards) + 1}"
            self._cards[card_id] = Card(json.loads(body["data"]))
            return {**OK, "data": {"card_id": card_id}}
        card_id, slash, rest = path.removeprefix("/").partition("/")
        card = self._cards[card_id]
        if body["sequence"] <= card.sequence:
            self.rejected.append(f"{method} {path}: sequence")
            return {"code": 300317, "msg": "sequence number compare failed"}
        card.sequence = body["sequence"]
        try:
            card.update(method, slash + rest, body)
        except KeyError as exc:
            self.rejected.append(f"{method} {path}: {exc}")
            return {"code": 300314, "msg": "element not found"}
        return {**OK, "data": {}}

    def _sent(self, reply_to: str | None, body: dict[str, Any]) -> dict[str, Any]:
        content = json.loads(body["content"])
        card = None
        if body["msg_type"] == "interactive":
            shared = (content.get("data") or {}).get("card_id")
            card = self._cards[shared] if shared else Card(content)
        message = Message(f"om_bot{len(self.messages) + 1}", reply_to, content, card)
        self.messages.append(message)
        return {**OK, "data": {"message_id": message.message_id, "chat_id": "oc_private"}}

    def _reaction(self, method: str, message_id: str, reaction_id: str | None) -> dict[str, Any]:
        if method == "DELETE":
            self.reactions.pop(reaction_id or "", None)
            return {**OK, "data": {}}
        self.reacted.append(message_id)
        reaction_id = f"react{len(self.reacted)}"
        self.reactions[reaction_id] = message_id
        return {**OK, "data": {"reaction_id": reaction_id}}
