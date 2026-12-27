"""飞书没说清有没有收下的发送：不能换一种方式另发一条。"""

import httpx
import pytest

from coreman.core.platforms.feishu import FeishuClient, FeishuError
from coreman.runtime.gateway_feishu.transport import _maybe_sent


@pytest.mark.parametrize(
    ("status", "maybe"),
    [(400, False), (500, True), (502, True)],
    ids=["refused", "server-error", "gateway-error"],
)
async def test_a_business_code_does_not_hide_a_server_error(status: int, maybe: bool) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(status, json={"code": 230001}))
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as http:
        with pytest.raises(FeishuError) as caught:
            await FeishuClient("cli_a", "secret", http=http)._request("POST", "/send")
    assert caught.value.code == 230001
    assert _maybe_sent(caught.value) is maybe
