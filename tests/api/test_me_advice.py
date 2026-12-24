"""「给我的建议」接口：只对本人的管理台登录开放，一天一份，同时只排一份。"""

from datetime import UTC, datetime

from sqlalchemy import func, select

from coreman.core.db.models import UsageAdvice, User
from tests.api.conftest import login_existing
from tests.integration.test_usage_advice import REPORT, seed

PATH = "/api/me/advice"


async def test_request_once_and_cooldown(client, db_session) -> None:
    user = await seed(db_session)
    await login_existing(client, db_session, user)
    state = (await client.get(PATH)).json()["data"]
    assert (state["status"], state["enough"], state["notify"]) == (None, True, True)

    for _ in range(2):
        response = await client.post(PATH)
        assert response.status_code == 202 and response.json()["data"]["status"] == "pending"
    assert await db_session.scalar(select(func.count()).select_from(UsageAdvice)) == 1

    row = await db_session.scalar(select(UsageAdvice))
    row.status, row.report, row.stats = "done", REPORT, {"messages": 12}
    row.finished_at = datetime.now(UTC)
    await db_session.commit()
    state = (await client.get(PATH)).json()["data"]
    assert state["advice"]["report"] == REPORT and state["next_at"]
    assert (await client.post(PATH)).status_code == 409


async def test_others_cannot_see_it_and_few_messages_are_refused(client, db_session) -> None:
    user = await seed(db_session, count=3)
    db_session.add(UsageAdvice(user_id=user.id, status="done", report=REPORT, stats={}))
    admin = User(login_name="boss", display_name="管理员", source="manual", role="platform_admin")
    db_session.add(admin)
    await db_session.commit()
    await login_existing(client, db_session, admin)
    assert (await client.get(PATH)).json()["data"]["advice"] is None
    assert (await client.post(PATH)).status_code == 409


async def test_requires_login(client) -> None:
    assert (await client.get(PATH)).status_code == 401
