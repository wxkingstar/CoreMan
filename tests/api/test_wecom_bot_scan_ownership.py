"""扫码创建企业微信机器人：每个人只能接着用自己扫的。"""

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Team
from tests.api.conftest import login_as, login_existing
from tests.api.test_wecom_bot_provisions import BASE, _bound, _due, _fake, _member, _row, _start


async def test_starting_a_scan_leaves_other_peoples_scans_alone(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake(monkeypatch)
    alice = await _member(client, db_session, "alice")
    finished = await _start(client)
    fake.results.append(_bound("aib-alice"))
    await _due(db_session, str(finished["id"]))
    polled = await client.get(f"{BASE}/{finished['id']}")
    assert polled.json()["data"]["status"] == "succeeded"
    waiting = await _start(client, reuse=False)

    # 别人扫好的机器人不能给他用，别人没扫完的二维码也不能被他作废；平台管理员也一样。
    for role in ("member", "platform_admin"):
        team = Team(slug=f"team-{role}", name_zh="团队")
        db_session.add(team)
        await db_session.flush()
        await login_as(client, db_session, role=role, team_id=team.id)
        started = await _start(client)
        assert started["reused"] is False and started["status"] == "pending"
        assert started["id"] not in (finished["id"], waiting["id"])
        assert (await _row(db_session, str(waiting["id"]))).status == "pending"

    await db_session.refresh(alice)
    await login_existing(client, db_session, alice)
    again = await _start(client)
    assert again["reused"] is True and again["wecom_bot_id"] == "aib-alice"
