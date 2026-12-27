"""刷新登录状态会消耗一次模型用量：谁对哪台节点、哪种 AI 点的，审计里查得到。"""

from sqlalchemy import select

from coreman.core.db.models import AuditLog, User
from tests.api.test_runtime_seat_access_and_errors import fake_node, prepare


async def test_refreshing_login_is_on_record(client, db_session, monkeypatch):
    node, _, base = await prepare(client, db_session, role="ai_committee")
    fake_node(monkeypatch)
    actor = await db_session.scalar(select(User).where(User.role == "ai_committee"))
    done = await client.post(base + "/refresh-login")
    assert done.status_code == 200, done.text
    [row] = await db_session.scalars(
        select(AuditLog).where(AuditLog.action == "runtime.login_refresh")
    )
    assert (row.target_type, row.target_id) == ("runtime_node", str(node.id))
    assert (row.actor_id, row.actor_login) == (actor.id, actor.login_name)
    assert row.diff == {"provider": [None, "claude"]}
