"""平台给的附件和回调不合规矩时：归对类、及时停手，不把错误内容当成正常结果。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import httpx
import pytest

from coreman.core.platforms import feishu_media, wecom
from coreman.core.platforms.feishu import FeishuClient, FeishuError
from coreman.core.platforms.feishu_media import FeishuMediaFetcher
from coreman.core.platforms.wecom import WeComClient, WeComError
from coreman.core.wecom.callback_crypto import CallbackCrypto, CallbackError, parse_xml
from coreman.core.wecom.media import MediaError, MediaFetcher
from tests.fakes.fake_media import encrypt_media
from tests.unit.test_callback_crypto import AES_KEY

Reply = Callable[[httpx.Request], Any]
MIB = 1024 * 1024
MEDIA_KEY = "ab" * 32


@pytest.fixture(autouse=True)
def _clear_token_cache() -> Iterator[None]:
    wecom.clear_token_cache()
    yield
    wecom.clear_token_cache()


class Chunks(httpx.AsyncByteStream):
    """分块响应：不报长度，记下被读走了几块。"""

    def __init__(self, chunk: bytes, count: int) -> None:
        self.chunk, self.count, self.served = chunk, count, 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(self.count):
            self.served += 1
            yield self.chunk


def _feishu(reply: Reply, seen: list[httpx.Request] | None = None) -> FeishuClient:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "tenant", "expire": 7200}
            )
        if seen is not None:
            seen.append(request)
        result = reply(request)
        return await result if asyncio.iscoroutine(result) else result

    http = httpx.AsyncClient(
        base_url="https://open.feishu.cn", transport=httpx.MockTransport(handler)
    )
    return FeishuClient("cli_example", "synthetic", http=http)


# ---- 聊天附件：不报长度的大文件、超时、断线 --------------------------------------


async def _fetch(platform: str, reply: Reply, *, max_bytes: int = 256 * 1024) -> bytes:
    if platform == "feishu":
        fetcher: Any = FeishuMediaFetcher(_feishu(reply), message_id="om_1", max_bytes=max_bytes)
        ref = {"message_id": "om_1", "file_key": "file_x"}
    else:
        http = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        fetcher = MediaFetcher(http, max_bytes=max_bytes)
        ref = {"url": "https://media.example.com/x", "aeskey": MEDIA_KEY}
    media = await fetcher.fetch_file(ref, filename="a.bin")
    return bytes(media.data)


@pytest.mark.parametrize("platform", ["feishu", "wecom"])
async def test_oversized_download_without_a_length_stops_early(platform: str) -> None:
    body = Chunks(b"x" * 64 * 1024, 160)
    with pytest.raises(MediaError) as caught:
        await _fetch(platform, lambda request: httpx.Response(200, stream=body))
    assert caught.value.reason == "too_large"
    # 过了上限（4 块）就不再往下读，不是整个读进内存再判断。
    assert body.served <= 6


@pytest.mark.parametrize("platform", ["feishu", "wecom"])
async def test_download_of_exactly_the_limit_is_kept(platform: str) -> None:
    content = sent = b"x" * (256 * 1024)
    if platform == "wecom":  # 企微按加密后的字节数算上限；加密会补 1～32 字节
        content = content[:-1]
        sent = encrypt_media(content, MEDIA_KEY)
    assert len(sent) == 256 * 1024
    data = await _fetch(platform, lambda request: httpx.Response(200, stream=Chunks(sent, 1)))
    assert data == content


@pytest.mark.parametrize("platform", ["feishu", "wecom"])
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.ConnectTimeout("slow"), "timeout"),
        (httpx.ConnectError("refused"), "download_failed"),
        (httpx.RemoteProtocolError("peer closed connection"), "download_failed"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else value,
)
async def test_timeouts_and_dropped_connections_are_told_apart(
    platform: str, error: Exception, reason: str
) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(MediaError) as caught:
        await _fetch(platform, reply)
    assert caught.value.reason == reason


async def test_feishu_download_that_never_ends_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(feishu_media, "FILE_TIMEOUT", 0.05)

    async def hang(request: httpx.Request) -> httpx.Response:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    with pytest.raises(MediaError) as caught:
        await asyncio.wait_for(_fetch("feishu", hang), 5)
    assert caught.value.reason == "timeout"


async def test_feishu_token_failure_counts_as_a_failed_download() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 10014, "msg": "app secret invalid"})

    http = httpx.AsyncClient(
        base_url="https://open.feishu.cn", transport=httpx.MockTransport(refuse)
    )
    fetcher = FeishuMediaFetcher(FeishuClient("cli_example", "x", http=http), message_id="om_1")
    with pytest.raises(MediaError) as caught:
        await fetcher.fetch_image({"message_id": "om_1", "file_key": "img_x"})
    assert caught.value.reason == "download_failed"


# ---- 转人工附件：飞书 ---------------------------------------------------------


async def _collect(stream: AsyncIterator[bytes]) -> bytes:
    return b"".join([part async for part in stream])


@pytest.mark.parametrize("kind", ["image", "file"])
async def test_feishu_attachment_is_streamed_whole_from_its_message(kind: str) -> None:
    seen: list[httpx.Request] = []
    client = _feishu(
        lambda request: httpx.Response(200, stream=Chunks(b"0123456789abcdef" * 4096, 3)), seen
    )
    data = await _collect(client.media_stream("om_1", "key_x", kind=kind))
    assert data == b"0123456789abcdef" * 4096 * 3
    [request] = seen
    assert request.url.path == "/open-apis/im/v1/messages/om_1/resources/key_x"
    assert dict(request.url.params) == {"type": kind}
    assert request.headers["Authorization"] == "Bearer tenant"


async def test_feishu_attachment_error_response_is_not_taken_as_content() -> None:
    client = _feishu(lambda request: httpx.Response(400, json={"code": 234003, "msg": "expired"}))
    with pytest.raises(FeishuError) as caught:
        await _collect(client.media_stream("om_1", "file_x"))
    assert caught.value.code == 400


async def test_feishu_attachment_over_the_limit_is_cut_off() -> None:
    body = Chunks(b"x" * MIB, 130)
    client = _feishu(lambda request: httpx.Response(200, stream=body))
    received = 0
    with pytest.raises(FeishuError, match="too large"):
        async for part in client.media_stream("om_1", "file_x"):
            received += len(part)
    assert received == 100 * MIB and body.served <= 102


@pytest.mark.parametrize(
    ("message_id", "file_key", "kind"),
    [("../om_1", "file_x", "file"), ("om_1", "file/../x", "file"), ("om_1", "file_x", "video")],
)
async def test_feishu_attachment_identifiers_cannot_change_the_request(
    message_id: str, file_key: str, kind: str
) -> None:
    seen: list[httpx.Request] = []
    client = _feishu(lambda request: httpx.Response(200, content=b"x"), seen)
    with pytest.raises(FeishuError, match="invalid resource"):
        await _collect(client.media_stream(message_id, file_key, kind=kind))
    assert seen == []


# ---- 转人工附件：企微 ---------------------------------------------------------


def _wecom(*replies: httpx.Response) -> tuple[WeComClient, list[str]]:
    """按顺序返回附件接口的响应；另给出每次用的令牌。"""
    left, issued, used = list(replies), [], []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/cgi-bin/gettoken":
            issued.append(f"T{len(issued) + 1}")
            return httpx.Response(200, json={"access_token": issued[-1], "expires_in": 7200})
        used.append(request.url.params["access_token"])
        return left.pop(0)

    http = httpx.AsyncClient(
        base_url="https://qyapi.weixin.qq.com", transport=httpx.MockTransport(handler)
    )
    return WeComClient("ww-test", "synthetic", http=http), used


async def test_wecom_error_body_is_not_stored_as_the_attachment() -> None:
    client, used = _wecom(httpx.Response(200, json={"errcode": 40007, "errmsg": "invalid media"}))
    with pytest.raises(WeComError) as caught:
        await _collect(client.media_stream("media-1"))
    assert caught.value.errcode == 40007 and used == ["T1"]


async def test_wecom_token_rejected_twice_is_an_error_not_an_empty_attachment() -> None:
    expired = [httpx.Response(200, json={"errcode": 42001}) for _ in range(2)]
    client, used = _wecom(*expired)
    with pytest.raises(WeComError) as caught:
        await _collect(client.media_stream("media-1"))
    # 换一次新令牌还不行就报错，不会一直试。
    assert caught.value.errcode == 42001 and used == ["T1", "T2"]


async def test_wecom_attachment_is_delivered_whole_and_in_order() -> None:
    content = bytes(range(256)) * 1024  # 256 KB，要分好几块读
    client, _ = _wecom(httpx.Response(200, stream=Chunks(content, 2)))
    assert await _collect(client.media_stream("media-1")) == content * 2


async def test_wecom_empty_attachment_is_an_error() -> None:
    client, _ = _wecom(httpx.Response(200, content=b""))
    with pytest.raises(WeComError, match="媒体为空"):
        await _collect(client.media_stream("media-1"))


@pytest.mark.parametrize(
    "content",
    [b'{"name": "report", "errcode": 0}', b'[{"errcode": 40007}]', b"{broken json"],
    ids=["object", "list", "not-json"],
)
async def test_wecom_json_files_are_delivered_as_they_are(content: bytes) -> None:
    headers = {"content-type": "application/json"}
    client, _ = _wecom(httpx.Response(200, content=content, headers=headers))
    assert await _collect(client.media_stream("media-1")) == content


# ---- 企微应用回调：乱码、残缺、超大、配置填错 --------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        b"<xml><Encrypt>abc</Encrypt>",
        b"",
        b"<xml><Encrypt>\xff\xfe</Encrypt></xml>",
        "<xml><Encrypt>中</Encrypt></xml>".encode("gbk"),
        # 字符数没超、字节数超了。
        f"<xml><Encrypt>{'中' * (MIB // 2)}</Encrypt></xml>".encode(),
        f"<xml><Encrypt>{'a' * MIB}</Encrypt></xml>",
    ],
    ids=["truncated", "empty", "not-utf8", "gbk", "too-many-bytes", "too-many-characters"],
)
def test_malformed_callback_bodies_are_rejected_cleanly(raw: bytes | str) -> None:
    with pytest.raises(CallbackError):
        parse_xml(raw)


@pytest.mark.parametrize(
    ("token", "aes_key", "corp_id"),
    [
        ("", AES_KEY, "ww-test"),
        ("token", AES_KEY, ""),
        ("token", AES_KEY[:-1], "ww-test"),
        ("token", "!" + AES_KEY[1:], "ww-test"),
        # 长度对得上，但最后一位是补位符：解出来只有 31 字节。
        ("token", AES_KEY[:42] + "=", "ww-test"),
    ],
    ids=["no-token", "no-corp", "short-key", "illegal-character", "short-after-decoding"],
)
def test_callback_configuration_mistakes_are_reported_up_front(
    token: str, aes_key: str, corp_id: str
) -> None:
    CallbackCrypto("token", AES_KEY, "ww-test")  # 填对的能用
    with pytest.raises(CallbackError):
        CallbackCrypto(token, aes_key, corp_id)
