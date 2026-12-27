"""扫码会话的时间规则：轮询节奏、网络抖动、起不了二维码，以及凭证暂存到期作废。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, FeishuAppRegistration
from coreman.core.feishu_apps import registration
from coreman.core.feishu_apps import service as registrations
from tests.api import test_wecom_bot_provisions as wecom
from tests.api.test_feishu_app_registrations import (
    URL,
    FakeFeishu,
    _body,
    _due,
    _fake,
    _member,
)

BASE = "/api/admin/feishu-app-registrations"


async def _start(client: httpx.AsyncClient, **body: object) -> dict[str, object]:
    r = await client.post(BASE, json={"purpose": "create", **body})
    assert r.status_code == 201, r.text
    data: dict[str, object] = r.json()["data"]
    return data


async def _status(client: httpx.AsyncClient, url: str) -> dict[str, object]:
    r = await client.get(url)
    assert r.status_code == 200, r.text
    data: dict[str, object] = r.json()["data"]
    return data


async def _bots(db_session: AsyncSession) -> int:
    return await db_session.scalar(select(func.count()).select_from(Bot)) or 0


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


class Upstream(FakeFeishu):
    """按脚本逐次答复轮询，并数清楚一共问了几次。"""

    def __init__(self) -> None:
        super().__init__()
        self.script: list[registration.Poll | registration.RegistrationError] = []
        self.polled = 0

    async def poll(self, device_code: str) -> registration.Poll:
        self.polled += 1
        answer = self.script.pop(0)
        if isinstance(answer, registration.RegistrationError):
            raise answer
        return answer


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(registrations, "_now", clock)
    return clock


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Upstream:
    _fake(monkeypatch)
    fake = Upstream()
    monkeypatch.setattr(registration, "begin", fake.begin)
    monkeypatch.setattr(registration, "poll", fake.poll)
    return fake


async def test_polling_survives_a_network_blip_and_slows_down_when_told(
    client: httpx.AsyncClient, db_session: AsyncSession, clock: Clock, upstream: Upstream
) -> None:
    await _member(client, db_session)
    url = f"{BASE}/{(await _start(client))['id']}"
    upstream.script = [
        registration.RegistrationError("upstream_unavailable"),
        registration.Poll("slow_down"),
        registration.Poll("succeeded", "cli_new", "app-secret-value", "ou_owner"),
    ]

    # 用户可能正在手机上确认：查询失败一次不能作废会话，二维码照样有效。
    data = await _status(client, url)
    assert (data["status"], data["error"], data["url"]) == ("pending", None, URL)
    assert data["retry_after"] == 1 and upstream.polled == 1
    # 失败也算问过一次：下一次照样等到点，不会接着连问。
    data = await _status(client, url)
    assert (data["status"], upstream.polled) == ("pending", 1)

    clock.advance(1)
    data = await _status(client, url)
    assert (data["status"], data["retry_after"], upstream.polled) == ("pending", 6, 2)

    # 没到点：页面再来问只告诉它还要等几秒，不去问飞书。
    clock.advance(2)
    data = await _status(client, url)
    assert (data["status"], data["retry_after"], upstream.polled) == ("pending", 4, 2)

    clock.advance(4)
    data = await _status(client, url)
    assert (data["status"], data["app_id"], upstream.polled) == ("succeeded", "cli_new", 3)


async def test_slowing_down_stops_at_a_minute(
    client: httpx.AsyncClient, db_session: AsyncSession, clock: Clock, upstream: Upstream
) -> None:
    await _member(client, db_session)
    started = await _start(client)
    await db_session.execute(update(FeishuAppRegistration).values(poll_interval=58))
    await db_session.commit()
    upstream.script = [registration.Poll("slow_down")]
    assert (await _status(client, f"{BASE}/{started['id']}"))["retry_after"] == 60


async def test_a_qr_code_that_cannot_be_made_leaves_the_previous_one_usable(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    upstream: Upstream,
) -> None:
    await _member(client, db_session)
    started = await _start(client)

    async def down(**kwargs: object) -> registration.Begin:
        raise registration.RegistrationError("upstream_unavailable")

    monkeypatch.setattr(registration, "begin", down)
    r = await client.post(BASE, json={"purpose": "create"})
    assert r.status_code == 502
    assert r.json()["message"] == "飞书暂时无法创建应用（upstream_unavailable）"
    # 不留下空会话，手里那张二维码也没被作废。
    rows = await db_session.scalars(select(FeishuAppRegistration.id))
    assert [str(row) for row in rows] == [started["id"]]
    upstream.script = [registration.Poll("pending")]
    data = await _status(client, f"{BASE}/{started['id']}")
    assert (data["status"], data["url"]) == ("pending", URL)


async def test_repairing_an_observing_bot_always_asks_for_the_observe_scopes(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake(monkeypatch)
    await _member(client, db_session)
    r = await client.post(
        "/api/admin/bots", json=_body(credentials={"app_id": "cli_bound", "app_secret": "s"})
    )
    assert r.status_code == 201, r.text
    bot_id = r.json()["data"]["id"]
    for mode in ("shadow", "on"):
        await db_session.execute(
            update(Bot).where(Bot.id == uuid.UUID(bot_id)).values(group_observe=mode)
        )
        await db_session.commit()
        # 页面的「补齐权限」不知道旁听开没开，不会带 observe。
        await _start(client, purpose="update", bot_id=bot_id)
        assert fake.begins[-1]["app_id"] == "cli_bound" and fake.begins[-1]["observe"] is True


async def test_feishu_credentials_kept_for_later_are_void_after_the_deadline(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake(monkeypatch)
    await _member(client, db_session)
    started = await _start(client)
    fake.results.append(registration.Poll("succeeded", "cli_left", "left-secret", "ou"))
    await _due(db_session, str(started["id"]))
    data = await _status(client, f"{BASE}/{started['id']}")
    assert data["status"] == "succeeded"
    left = datetime.fromisoformat(str(data["expires_at"])) - datetime.now(UTC)
    assert timedelta(hours=23) < left <= timedelta(hours=24)

    await db_session.execute(
        update(FeishuAppRegistration).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
    )
    await db_session.commit()
    r = await client.post("/api/admin/bots", json=_body(feishu_registration_id=started["id"]))
    assert r.status_code == 422 and "凭证暂存已过期" in r.json()["message"]
    assert await _bots(db_session) == 0
    # 再新建员工时也不会把过期的应用当成可复用的推给本人。
    again = await _start(client)
    assert again["reused"] is False and again["id"] != started["id"]

    data = await _status(client, f"{BASE}/{started['id']}")
    assert (data["status"], data["error"]) == ("expired", "secret_expired")
    db_session.expire_all()
    row = await db_session.get(FeishuAppRegistration, uuid.UUID(str(started["id"])))
    assert row is not None and row.status == "expired" and row.secret_enc is None


async def test_wecom_credentials_kept_for_later_are_void_after_the_deadline(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = wecom._fake(monkeypatch)
    await _member(client, db_session)
    started = await wecom._start(client)
    url, provision_id = f"{wecom.BASE}/{started['id']}", str(started["id"])
    fake.results.append(wecom._bound())
    await wecom._due(db_session, provision_id)
    data = await _status(client, url)
    assert data["status"] == "succeeded"
    left = datetime.fromisoformat(str(data["expires_at"])) - datetime.now(UTC)
    assert timedelta(hours=23) < left <= timedelta(hours=24)

    row = await wecom._row(db_session, provision_id)
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    r = await client.post("/api/admin/bots", json=wecom._body(wecom_provision_id=started["id"]))
    assert r.status_code == 422 and "凭证暂存已过期" in r.json()["message"]
    assert await _bots(db_session) == 0
    again = await wecom._start(client)
    assert again["reused"] is False and again["id"] != started["id"]

    data = await _status(client, url)
    assert (data["status"], data["error"]) == ("expired", "secret_expired")
    row = await wecom._row(db_session, provision_id)
    assert row.status == "expired" and row.secret_enc is None
