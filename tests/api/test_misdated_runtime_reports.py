"""节点上报里的时间不对：时钟快了的那一次不收，也不能让之后正常的上报都被当成旧的丢掉。"""

import base64
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import RelayServer
from tests.api.conftest import MASTER_KEY
from tests.fakes.runtime_node import add_node_relay

TOKEN = "synthetic-agent-token-long-enough"


@pytest.fixture
async def relay(db_session: AsyncSession) -> RelayServer:
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    row = await add_node_relay(
        db_session, agent_token_enc=cipher.encrypt(TOKEN, "relay_servers.agent_token_enc")
    )
    await db_session.commit()
    return row


async def report(
    client: httpx.AsyncClient, relay: RelayServer, kind: str, body: dict[str, Any]
) -> httpx.Response:
    return await client.post(
        f"/api/infra/relay/{kind}",
        json={"server_id": str(relay.id), **body},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )


def after(**delta: float) -> str:
    return (datetime.now(UTC) + timedelta(**delta)).isoformat()


async def test_a_quota_report_dated_ahead_is_ignored_and_the_next_one_counts(
    client: httpx.AsyncClient, db_session: AsyncSession, relay: RelayServer
) -> None:
    ahead = {"observed_at": after(minutes=2), "seven_day": {"used_percentage": 99}}
    assert (await report(client, relay, "rate-limits", {"rate_limits": ahead})).status_code == 200
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct is None and relay.quota_observation is None
    # 差几秒是正常的，照收。
    slightly = {"observed_at": after(seconds=5), "seven_day": {"used_percentage": 40}}
    assert (
        await report(client, relay, "rate-limits", {"rate_limits": slightly})
    ).status_code == 200
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == 40


async def test_only_the_window_dated_ahead_is_left_out(
    client: httpx.AsyncClient, db_session: AsyncSession, relay: RelayServer
) -> None:
    """两个窗口各有自己的读取时间：只有时间在未来的那个不收，另一个照记。"""

    async def send(five_hour: dict[str, Any], seven_day: float) -> None:
        limits = {
            "observed_at": after(seconds=0),
            "five_hour": five_hour,
            "seven_day": {"used_percentage": seven_day},
        }
        response = await report(client, relay, "rate-limits", {"rate_limits": limits})
        assert response.status_code == 200, response.text
        await db_session.refresh(relay)

    await send({"used_percentage": 99, "observed_at": after(minutes=2)}, 20)
    assert (relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct) == (None, 20)
    await send({"used_percentage": 30}, 21)
    assert (relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct) == (30, 21)


async def test_a_health_report_dated_ahead_is_refused_and_the_next_one_counts(
    client: httpx.AsyncClient, db_session: AsyncSession, relay: RelayServer
) -> None:
    def health(status: str, at: str) -> dict[str, Any]:
        return {"status": status, "check_kind": "model", "observed_at": at}

    refused = await report(client, relay, "health", health("down", after(minutes=2)))
    assert refused.status_code == 422
    await db_session.refresh(relay)
    assert (relay.model_health, relay.health_checked_at) == (None, None)
    accepted = await report(client, relay, "health", health("healthy", after(seconds=5)))
    assert accepted.status_code == 200, accepted.text
    await db_session.refresh(relay)
    assert (relay.health_status, relay.model_health["status"]) == ("healthy", "healthy")


@pytest.mark.parametrize("stored", [{"status": "down"}, {"status": "down", "observed_at": "昨天"}])
async def test_an_unreadable_stored_time_does_not_block_new_reports(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    relay: RelayServer,
    stored: dict[str, Any],
) -> None:
    """库里那条没有时间或写坏了：当作没有记录，新的上报照常写进去。"""
    relay.model_health = stored
    await db_session.commit()
    body = {"status": "healthy", "check_kind": "model", "observed_at": after(seconds=0)}
    assert (await report(client, relay, "health", body)).status_code == 200
    await db_session.refresh(relay)
    assert relay.model_health["status"] == "healthy"
