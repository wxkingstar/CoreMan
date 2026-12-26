"""API 任务和个人令牌的归属：别的调用方、别的令牌、别的成员查不到也动不了；取消真的停下任务。"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from coreman.core.api_tasks import service
from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    ApiTask,
    AuditLog,
    PersonalAccessToken,
    Task,
    User,
    UserIdentity,
    UserReached,
)
from tests.api.conftest import login_as, login_existing
from tests.api.test_escalations import Signed
from tests.integration.worker_helpers import seed_bot

RUN = "/api/infra/tasks/run"
TASKS = "/api/infra/tasks"
TOKENS = "/api/me/api-tokens"


async def _drivable_bot(db_session):  # type: ignore[no-untyped-def]
    bot, _, cipher = await seed_bot(db_session)
    bot.platform, bot.api_access = "feishu", True
    return bot, cipher


async def _reachable(db_session, bot, user):  # type: ignore[no-untyped-def]
    """绑了飞书、私聊过这位 AI 员工的成员：才能在自己的私聊里承接 API 任务。"""
    pid = f"ou_{user.login_name}"
    db_session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=pid))
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id=f"p2p-{pid}"))
    await db_session.commit()


async def _cancel_requests(db_session):  # type: ignore[no-untyped-def]
    return list(
        await db_session.scalars(select(Task.id).where(Task.cancel_requested_at.is_not(None)))
    )


# ---- 业务系统：只看得到自己发起的任务 ----------------------------------------------------------


async def _two_clients(client, db_session, *, group):  # type: ignore[no-untyped-def]
    """两个都有任务权限、都能驱动同一位 AI 员工的业务系统；第一个发起一条任务。"""
    bot, cipher = await _drivable_bot(db_session)
    alice = User(login_name="u-alice", display_name="爱丽丝", email="alice@example.test")
    svc = User(login_name="svc-ops", display_name="运维服务账号", source="service")
    db_session.add_all([alice, svc])
    for key in ("monitor", "other"):
        db_session.add(
            ApiClient(
                app_key=key,
                name=key,
                scopes=["tasks"],
                bot_ids=[bot.id],
                secret_enc=cipher.encrypt(f"{key}-secret", "api_clients.secret_enc"),
            )
        )
    await db_session.flush()
    if group:
        db_session.add(
            ApiClientGroupRoute(
                client_key="monitor", bot_id=bot.id, chat_id="oc_alerts", service_user_id=svc.id
            )
        )
    await _reachable(db_session, bot, alice)
    client.auth = Signed("monitor", "monitor-secret")
    body = {"bot_key": bot.bot_key, "prompt": "查一下告警"}
    created = await client.post(RUN, json=body if group else {**body, "user": "alice"})
    assert created.status_code == 202, created.text
    return created.json()["data"]["id"]


async def _other_client_is_refused(client, db_session, task_id, member):  # type: ignore[no-untyped-def]
    params = {"user": member} if member else {}
    client.auth = Signed("other", "other-secret")
    for refused in (
        await client.get(f"{RUN}/{task_id}", params=params),
        await client.post(f"{RUN}/{task_id}/cancel", json=params),
    ):
        assert refused.status_code == 404, refused.text
        assert "data" not in refused.json()
    assert await _cancel_requests(db_session) == []
    # 发起方自己照常能查到，任务还排着。
    client.auth = Signed("monitor", "monitor-secret")
    mine = await client.get(f"{RUN}/{task_id}", params=params)
    assert mine.status_code == 200 and mine.json()["data"]["status"] == "queued"


async def test_another_client_cannot_open_or_stop_a_group_task(client, db_session):
    task_id = await _two_clients(client, db_session, group=True)
    await _other_client_is_refused(client, db_session, task_id, None)


async def test_another_client_cannot_open_or_stop_a_members_task(client, db_session):
    # 说对了是为哪位员工发起的也不行。
    task_id = await _two_clients(client, db_session, group=False)
    await _other_client_is_refused(client, db_session, task_id, "alice")


# ---- 个人令牌：一枚令牌只看得到自己发起的任务 --------------------------------------------------


async def _new_token(client, bot, name):  # type: ignore[no-untyped-def]
    created = await client.post(TOKENS, json={"name": name, "bot_ids": [str(bot.id)], "days": 30})
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    return data["id"], {"Authorization": f"Bearer {data['token']}"}


async def _start(client, auth, prompt="整理告警"):  # type: ignore[no-untyped-def]
    return await client.post(TASKS, json={"bot_key": "sales_bot", "prompt": prompt}, headers=auth)


async def test_a_token_only_reaches_the_tasks_it_started(client, db_session):
    bot, _ = await _drivable_bot(db_session)
    owner = await login_as(client, db_session, login_name="zs", display_name="张三")
    await _reachable(db_session, bot, owner)
    _, script = await _new_token(client, bot, "脚本")
    _, second = await _new_token(client, bot, "另一个脚本")
    await login_as(client, db_session, login_name="ls", display_name="李四")
    _, colleague = await _new_token(client, bot, "同事的脚本")
    created = await _start(client, script)
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["id"]

    # 同一个人的另一枚令牌、同事的令牌，都当这条任务不存在。
    for auth in (second, colleague):
        for refused in (
            await client.get(f"{TASKS}/{task_id}", headers=auth),
            await client.post(f"{TASKS}/{task_id}/cancel", headers=auth),
        ):
            assert refused.status_code == 404, refused.text
            assert "data" not in refused.json()
    assert await _cancel_requests(db_session) == []
    mine = await client.get(f"{TASKS}/{task_id}", headers=script)
    assert mine.status_code == 200 and mine.json()["data"]["status"] == "queued"


async def test_cancelling_with_a_token_stops_the_task_and_frees_its_slot(
    client, db_session, monkeypatch
):
    monkeypatch.setattr(service, "MAX_OPEN_PER_TOKEN", 1)
    bot, _ = await _drivable_bot(db_session)
    owner = await login_as(client, db_session, login_name="zs", display_name="张三")
    await _reachable(db_session, bot, owner)
    _, script = await _new_token(client, bot, "脚本")
    created = await _start(client, script)
    assert created.status_code == 202, created.text
    task_id = created.json()["data"]["id"]
    assert (await _start(client, script, "再来一条")).status_code == 429

    cancelled = await client.post(f"{TASKS}/{task_id}/cancel", headers=script)
    assert cancelled.status_code == 200 and cancelled.json()["data"]["status"] == "cancelled"
    # 换一次请求再查：取消已经落库，不只是这次返回里写着。
    again = await client.get(f"{TASKS}/{task_id}", headers=script)
    assert again.json()["data"]["status"] == "cancelled"
    stopped = await db_session.scalar(select(ApiTask.task_id).where(ApiTask.id == task_id))
    assert await _cancel_requests(db_session) == [stopped]
    # 取消的任务不再占名额。
    assert (await _start(client, script, "再来一条")).status_code == 202


# ---- 个人令牌：列表和吊销只限本人 --------------------------------------------------------------


async def test_members_neither_see_nor_revoke_each_others_tokens(client, db_session):
    bot, _ = await _drivable_bot(db_session)
    await db_session.commit()
    owner = await login_as(client, db_session, login_name="zs", display_name="张三")
    token_id, script = await _new_token(client, bot, "张三的脚本")

    # 平台管理员也只管自己的令牌。
    for role in ("member", "platform_admin"):
        await login_as(client, db_session, role=role)
        own_id, _ = await _new_token(client, bot, "自己的脚本")
        listed = (await client.get(TOKENS)).json()["data"]
        assert [row["id"] for row in listed] == [own_id], role
        refused = await client.delete(f"{TOKENS}/{token_id}")
        assert refused.status_code == 404, refused.text
        assert "张三的脚本" not in refused.text
    revoked_at = select(PersonalAccessToken.revoked_at).where(PersonalAccessToken.id == token_id)
    assert (await db_session.execute(revoked_at)).scalar_one() is None
    revokes = select(AuditLog).where(AuditLog.action == "api_token.revoke")
    assert await db_session.scalar(revokes) is None
    # 令牌照常能用（查一条不存在的任务：过了认证才会是 404）；本人能吊销，吊销后才失效。
    probe = f"{TASKS}/{uuid.uuid4()}"
    assert (await client.get(probe, headers=script)).status_code == 404
    await login_existing(client, db_session, owner)
    assert (await client.delete(f"{TOKENS}/{token_id}")).status_code == 200
    assert (await client.get(probe, headers=script)).status_code == 401
