"""目录工具在中途有变化时：员工或成员被停用立即不能再用；某个系统的目录坏了不拖累别的系统。"""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
import yaml
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, BusinessSystem, SystemCatalog, User
from coreman.core.systems_catalog import fetch
from coreman.core.timeutils import utcnow
from tests.api import test_cloud_proxy as cloud
from tests.api.test_systems_catalog import URL, bearer, call, turn
from tests.api.test_systems_proxy import proxied_turn
from tests.api.test_systems_proxy_spill import REPORT
from tests.api.test_systems_proxy_upload import upload
from tests.fakes.business_system import SPEC_URL, FakeBusinessSystem, extended_spec, install

aliyun_mock = cloud.aliyun_mock
READ = {"system": "stock", "operation_id": "listDocuments", "query": {"status": "confirmed"}}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeBusinessSystem:
    system = FakeBusinessSystem()
    install(monkeypatch, system)
    return system


# ---- 中途停用 ----------------------------------------------------------------------------


async def _disable(db_session: AsyncSession, bot: Bot, member: User, who: str) -> None:
    if who == "bot":
        bot.enabled = False
    else:
        member.status = "disabled"
    await db_session.commit()


async def _restore(db_session: AsyncSession, bot: Bot, member: User) -> None:
    bot.enabled, member.status = True, "active"
    await db_session.commit()


@pytest.mark.parametrize("who", ["bot", "member"])
async def test_disabling_the_employee_or_the_member_cuts_off_the_running_turn(
    client, app, db_session, fake, tmp_path, who: str
) -> None:
    """停用时那一轮还在跑，手里的令牌也没到期：下一次调用就要被拒，不等它跑完。"""
    app.state.settings = app.state.settings.model_copy(
        update={"object_storage_root": str(tmp_path)}
    )
    bot, member, task = await proxied_turn(db_session)
    auth = bearer(app, task, member)
    assert (await call(client, auth, "systems_call", READ))["ok"] is True
    big = await call(client, auth, "systems_call", REPORT)
    saved = big["download"]["url"].removeprefix("http://testserver")
    assert (await client.get(saved, headers=auth)).status_code == 200
    seen = len(fake.requests)
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "systems_call", "arguments": READ},
    }

    await _disable(db_session, bot, member, who)
    assert (await client.post(URL, json=body, headers=auth)).status_code == 403
    assert (await upload(client, auth, b"sku\n")).status_code == 403
    assert (await client.get(saved, headers=auth)).status_code == 403
    assert len(fake.requests) == seen
    # 任务本身没被动过：恢复以后同一个令牌照样能用，说明拦下它的就是停用。
    await db_session.refresh(task)
    assert task.status == "running" and task.cancel_requested_at is None
    await _restore(db_session, bot, member)
    assert (await client.post(URL, json=body, headers=auth)).status_code == 200
    assert (await upload(client, auth, b"sku\n")).status_code == 200


@pytest.mark.parametrize("who", ["bot", "member"])
async def test_disabling_them_also_stops_the_turns_cloud_calls(
    client, app, db_session, aliyun_mock, who: str
) -> None:
    cloud.configure(app)
    upstream = aliyun_mock.post(url__regex=r"https://.*").respond(200, json={"RequestId": "r-1"})
    bot, member, task = await cloud.turn(db_session)
    headers = cloud.bearer(app, bot, member, task)
    read = cloud.form({"Action": cloud.READ, "AclId": cloud.ACL})
    assert (await client.post(cloud.SLB, content=read, headers=headers)).status_code == 200
    assert upstream.call_count == 1

    await _disable(db_session, bot, member, who)
    refused = await client.post(cloud.SLB, content=read, headers=headers)
    assert refused.status_code == 403 and upstream.call_count == 1


# ---- 有一个系统坏了 ----------------------------------------------------------------------


def _elsewhere(key: str) -> FakeBusinessSystem:
    """和库存系统同一份描述、放在另一个域名下的系统。"""
    text = yaml.safe_dump(extended_spec(), allow_unicode=True, sort_keys=False)
    return FakeBusinessSystem(yaml.safe_load(text.replace("/api/stock", f"/api/{key}")))


def _serve(monkeypatch: pytest.MonkeyPatch, **systems: FakeBusinessSystem) -> None:
    def factory(url: httpx.URL) -> httpx.AsyncBaseTransport:
        return systems[url.host.split(".")[0]].transport()

    monkeypatch.setattr(fetch, "transport_factory", factory)


async def _add(db_session: AsyncSession, key: str, name: str) -> None:
    db_session.add(
        BusinessSystem(
            key=key,
            name=name,
            base_url=f"https://{key}.example.com",
            openapi_url=SPEC_URL.replace("stock", key),
            default_for_all_bots=True,
            allowed_bot_ids=None,
        )
    )
    await db_session.commit()


async def test_a_broken_catalog_does_not_stop_a_search_across_systems(
    client, app, db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken, healthy = FakeBusinessSystem("not a spec: ["), FakeBusinessSystem()
    silent = _elsewhere("survey")
    # 查权限的接口出错：不过滤，但要说明没核对过。
    silent.routes[("GET", "/api/survey/me")] = lambda request: httpx.Response(500)
    _serve(monkeypatch, archive=broken, stock=healthy, survey=silent)
    _, member, task = await turn(db_session)
    # 排在最前面的就是坏的那个：后面的不能跟着没了。
    await _add(db_session, "archive", "归档")
    await _add(db_session, "survey", "盘点")
    auth = bearer(app, task, member)

    found = await call(client, auth, "systems_search", {"query": "作废 单据"})
    assert "error" not in found
    first = {item["system"]: item["operation"].split()[0] for item in reversed(found["items"])}
    assert first == {"stock": "cancelDocument", "survey": "cancelDocument"}
    assert found["catalog_unavailable"] == ["archive"]
    assert found["permissions_unknown"] == ["survey"]
    # 点名要查坏的那个：明说目录不可用，不是「没有匹配的操作」。
    named = await call(client, auth, "systems_search", {"query": "单据", "system": "archive"})
    assert named["error"] == "catalog_unavailable" and named["system"] == "archive"
    # 都正常时不带这两项。
    only = await call(client, auth, "systems_search", {"query": "单据", "system": "stock"})
    assert "catalog_unavailable" not in only and "permissions_unknown" not in only


async def test_the_search_recovers_once_the_description_is_fixed(
    client, app, db_session, monkeypatch: pytest.MonkeyPatch
) -> None:
    stock = FakeBusinessSystem("not a spec: [")
    _serve(monkeypatch, stock=stock)
    _, member, task = await turn(db_session)
    auth = bearer(app, task, member)
    nothing = await call(client, auth, "systems_search", {"query": "单据"})
    assert nothing["items"] == [] and nothing["catalog_unavailable"] == ["stock"]
    stock.spec = extended_spec()
    row = await db_session.get(SystemCatalog, "stock", populate_existing=True)
    assert row is not None
    row.checked_at = utcnow() - timedelta(minutes=11)
    await db_session.commit()
    again = await call(client, auth, "systems_search", {"query": "单据"})
    assert again["items"] and "catalog_unavailable" not in again
