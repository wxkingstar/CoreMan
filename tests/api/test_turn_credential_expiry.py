"""一轮里交给 AI 员工的工具凭据过期就作废：任务还在跑、会话没换也不能接着用。"""

import time
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
import respx

from coreman.core.feishu_docs import policy as docs_policy
from coreman.core.wecom_personal import gateway
from coreman.core.wecom_personal import policy as wecom_policy
from tests.api import test_feishu_group_docs as docs
from tests.api import test_wecom_personal as wecom

# 一轮最长 12 小时，凭据不会比它更久。
LONG_AGO = timedelta(hours=13)


def issued(monkeypatch, module, ago):
    """让凭据像是 ago 之前签发的；只拨签发模块自己的钟。"""
    past = time.time() - ago.total_seconds()
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: past))


async def test_an_expired_group_docs_credential_is_refused(client, app, db_session, monkeypatch):
    _, _, task = await docs.group(db_session, app)

    async def credential(ago):
        with monkeypatch.context() as patch:
            issued(patch, docs_policy, ago)
            return await docs.headers(app, task)

    recent, expired = await credential(timedelta(minutes=1)), await credential(LONG_AGO)
    request = docs.rpc("feishu_doc_read", {"url": docs.DOC})
    with respx.mock as mock:
        docs.tenant(mock)
        docs.permissions(mock, members=[{"member_type": "openchat", "member_id": "oc_group"}])
        read = docs.raw_doc(mock)
        refused = await client.post(docs.URL, headers=expired, json=request)
        assert refused.status_code == 401 and not read.called
        # 同一任务、同一会话，没过期的那份照常能用。
        assert docs.value(await client.post(docs.URL, headers=recent, json=request))["content"]


@pytest.mark.parametrize("method", ["tools/list", "tools/call"])
async def test_an_expired_wecom_credential_is_refused(client, app, db_session, monkeypatch, method):
    _, user, task = await wecom.setup(db_session, app)
    await wecom.bind(db_session, app, user)

    async def credential(ago):
        with monkeypatch.context() as patch:
            issued(patch, wecom_policy, ago)
            return await wecom.headers(app, task, user)

    recent, expired = await credential(timedelta(minutes=1)), await credential(LONG_AGO)
    request = (
        wecom.call("todo.list")
        if method == "tools/call"
        else {"jsonrpc": "2.0", "id": 1, "method": method, "params": {}}
    )
    with respx.mock as mock:
        listed = mock.post(gateway.BASE_URL + "/todo/list").mock(
            side_effect=lambda _: wecom.envelope({"items": []})
        )
        refused = await client.post(wecom.URL, headers=expired, json=request)
        assert refused.status_code == 401 and not listed.called
        served = await client.post(wecom.URL, headers=recent, json=request)
    assert served.status_code == httpx.codes.OK
    assert "error" not in served.json() and listed.called is (method == "tools/call")
