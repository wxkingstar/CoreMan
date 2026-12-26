"""管理员列表里的开通与停用进度：走到哪一步、卡在什么错误上、还有几个目录没从节点上删掉。"""

from __future__ import annotations

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AssistantLifecycle, AssistantRetiredDir, Bot, User
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as
from tests.api.test_assistant_admin import _assistant


def _flow(bot: Bot, owner: User, **values: object) -> AssistantLifecycle:
    return AssistantLifecycle(
        owner_id=owner.id, platform_app_id=bot.platform_app_id, bot_id=bot.id, **values
    )


async def test_the_list_shows_where_a_stuck_flow_is_and_which_directories_remain(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    owner = await login_as(client, db_session, role="member")
    stuck = await _assistant(db_session, owner, state="deprovisioning")
    other_owner = await login_as(client, db_session, role="member")
    other = await _assistant(db_session, other_owner)
    db_session.add_all(
        [
            _flow(
                stuck,
                owner,
                action="deprovision",
                step="revoke",
                trigger="member_left",
                error_code="node_offline",
                attempts=4,
            ),
            # 早就走完的开通：列表只看还在进行的流程。
            _flow(
                other,
                other_owner,
                action="provision",
                step="await_grant",
                outcome="done",
                error_code="expired_once",
                finished_at=utcnow(),
            ),
            *(
                AssistantRetiredDir(
                    bot_id=bot.id, relay_server_id=bot.relay_server_id, working_dir=path
                )
                for bot, path in (
                    (stuck, "/srv/old-1"),
                    (stuck, "/srv/old-2"),
                    (other, "/srv/old-3"),
                )
            ),
        ]
    )
    await db_session.commit()
    await login_as(client, db_session, role="platform_admin")
    response = await client.get("/api/admin/assistants")
    assert response.status_code == 200
    found = {item["bot_id"]: item for item in response.json()["data"]["items"]}
    assert found[str(stuck.id)]["lifecycle"] == {
        "action": "deprovision",
        "step": "revoke",
        "trigger": "member_left",
        "error_code": "node_offline",
    }
    assert found[str(stuck.id)]["directories_pending_removal"] == 2
    assert found[str(other.id)]["lifecycle"] is None
    assert found[str(other.id)]["directories_pending_removal"] == 1
    # 只给数目，不给目录的位置。
    assert "/srv/old" not in response.text
