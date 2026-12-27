"""谁能给员工加协作者、改可用人名单；同一个飞书应用只归一位员工。"""

from __future__ import annotations

import asyncio
import base64
import uuid
from typing import Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.platform_account import reserve_feishu_app
from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json, encrypt_json
from coreman.core.crypto import Cipher
from coreman.core.db.models import AuditLog, Bot, BotAllowedUser, BotMember, User
from coreman.core.db.session import make_session_factory
from tests.api.conftest import MASTER_KEY, login_as, login_existing
from tests.api.test_bots import _bot_body, _team

# 本库里正被别的会话的锁挡住的会话数。
WAITING = text(
    "SELECT count(*) FROM pg_stat_activity"
    " WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0"
)
APP = {"app_id": "cli_example_1", "app_secret": "app-secret-value"}


async def _employee(
    client: httpx.AsyncClient, session: AsyncSession
) -> tuple[str, User, User, User]:
    """创建者的员工，带一位协作者；另有一位还没有任何关系的同事。登录的是创建者。"""
    team = await _team(session)
    creator = await login_as(client, session, team_id=team.id, login_name="creator")
    created = await client.post("/api/admin/bots", json=_bot_body())
    assert created.status_code == 201, created.text
    bot_id = created.json()["data"]["id"]
    helper = User(login_name="helper", display_name="协作者", role="member", team_id=team.id)
    colleague = User(login_name="colleague", display_name="同事", role="member")
    session.add_all([helper, colleague])
    await session.flush()
    session.add(BotMember(bot_id=uuid.UUID(bot_id), user_id=helper.id, added_by=creator.id))
    await session.commit()
    return bot_id, creator, helper, colleague


async def test_only_the_creator_or_a_platform_manager_adds_collaborators(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """协作者等于员工的管理员：不能自己把自己加进去，协作者也不能再拉人。"""
    bot_id, creator, helper, colleague = await _employee(client, db_session)
    url = f"/api/admin/bots/{bot_id}/members"

    async def members() -> set[uuid.UUID]:
        rows = select(BotMember.user_id).where(BotMember.bot_id == uuid.UUID(bot_id))
        return set((await db_session.scalars(rows)).all())

    async def refused(user: User, added: User) -> None:
        response = await client.post(url, json={"user_id": str(added.id)})
        assert response.status_code == 403, (user.role, response.text)
        assert await members() == {helper.id}

    await refused(await login_existing(client, db_session, colleague), colleague)
    teammate = await login_as(client, db_session, team_id=creator.team_id)
    await refused(teammate, teammate)
    lead = await login_as(client, db_session, role="team_lead", team_id=creator.team_id)
    await refused(lead, lead)
    await refused(await login_existing(client, db_session, helper), colleague)
    added = select(AuditLog.id).where(AuditLog.action == "bot.member_add")
    assert (await db_session.scalars(added)).all() == []

    await login_as(client, db_session, role="ai_committee")
    accepted = await client.post(url, json={"user_id": str(colleague.id)})
    assert accepted.status_code == 201, accepted.text
    assert await members() == {helper.id, colleague.id}


async def test_only_the_creator_and_collaborators_change_who_may_use_it(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot_id, creator, helper, colleague = await _employee(client, db_session)
    url = f"/api/admin/bots/{bot_id}/allowed-users"
    wanted = [str(creator.id)]
    assert (await client.put(url, json={"user_ids": wanted})).status_code == 200

    async def allowed() -> set[uuid.UUID]:
        rows = select(BotAllowedUser.user_id).where(BotAllowedUser.bot_id == uuid.UUID(bot_id))
        return set((await db_session.scalars(rows)).all())

    # 平台管理者也不行：要改别人的员工，先把自己加成协作者（docs/admin-cli.md）。
    outsiders = [
        await login_existing(client, db_session, colleague),
        *[
            await login_as(client, db_session, role=role, team_id=creator.team_id)
            for role in ("member", "team_lead", "platform_admin")
        ],
    ]
    for user in outsiders:
        await login_existing(client, db_session, user)
        # 把自己加进去、把名单清空（谁都能用）都不行。
        for body in ([*wanted, str(user.id)], []):
            refused = await client.put(url, json={"user_ids": body})
            assert refused.status_code == 403, (user.role, refused.text)
            assert await allowed() == {creator.id}

    await login_existing(client, db_session, helper)
    changed = await client.put(url, json={"user_ids": [*wanted, str(colleague.id)]})
    assert changed.status_code == 200, changed.text
    assert await allowed() == {creator.id, colleague.id}


def _feishu(key: str, **over: Any) -> dict[str, object]:
    return _bot_body(
        **{
            "bot_key": key,
            "platform": "feishu",
            "working_dir": f"/data/skills/{key}",
            "credentials": APP,
            **over,
        }
    )


async def _keys(session: AsyncSession) -> list[str]:
    return list((await session.scalars(select(Bot.bot_key).order_by(Bot.bot_key))).all())


async def test_the_same_feishu_app_is_not_given_to_a_second_employee(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """两位员工连同一个应用，只有一位收得到消息：第二位建不成，不管是谁建的。"""
    team = await _team(db_session)
    await login_as(client, db_session, team_id=team.id, login_name="creator")
    first = await client.post("/api/admin/bots", json=_feishu("first"))
    assert first.status_code == 201, first.text
    await login_as(client, db_session, team_id=team.id, login_name="another")
    # 密钥写得不一样也还是那个应用。
    for credentials in (APP, {**APP, "app_secret": "rotated-secret"}):
        second = await client.post(
            "/api/admin/bots", json=_feishu("second", credentials=credentials)
        )
        assert second.status_code == 409, second.text
        assert second.json()["message"] == "该飞书应用已分配给另一机器人"
        assert await _keys(db_session) == ["first"]
    other_app = {**APP, "app_id": "cli_example_2"}
    created = await client.post("/api/admin/bots", json=_feishu("second", credentials=other_app))
    assert created.status_code == 201, created.text
    assert await _keys(db_session) == ["first", "second"]


async def test_a_stopped_employee_still_keeps_its_feishu_app(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    """停用的员工随时会再启用，应用还是它的；别的员工凭证解不开，也不耽误查到它。"""
    team = await _team(db_session)
    creator = await login_as(client, db_session, team_id=team.id, login_name="creator")
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    for key, sealed in (
        ("broken", encrypt_json(Cipher(b"k" * 32), {"app_id": "cli_old"}, CREDENTIALS_AAD)),
        ("stopped", encrypt_json(cipher, APP, CREDENTIALS_AAD)),
    ):
        db_session.add(
            Bot(
                bot_key=key,
                platform="feishu",
                name=key,
                enabled=False,
                created_by=creator.id,
                model="claude-sonnet-5-6",
                working_dir=f"/data/skills/{key}",
                credentials_enc=sealed,
            )
        )
        await db_session.commit()
    refused = await client.post("/api/admin/bots", json=_feishu("second"))
    assert refused.status_code == 409, refused.text
    assert refused.json()["message"] == "该飞书应用已分配给另一机器人"
    assert await _keys(db_session) == ["broken", "stopped"]


async def test_two_people_submitting_the_same_app_at_once_get_one_employee(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """前一位还没提交时，后一位要等它：等到之后看得见它，而不是两位都建成。"""
    team = await _team(db_session)
    user = await login_as(client, db_session, team_id=team.id, login_name="creator")
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    factory = make_session_factory(db_engine)
    async with factory() as ahead, factory() as watcher:
        await reserve_feishu_app(ahead, cipher, APP)
        ahead.add(
            Bot(
                bot_key="first",
                platform="feishu",
                name="先提交的",
                created_by=user.id,
                model="claude-sonnet-5-6",
                working_dir="/data/skills/first",
                credentials_enc=encrypt_json(cipher, APP, CREDENTIALS_AAD),
            )
        )
        await ahead.flush()
        behind = asyncio.create_task(client.post("/api/admin/bots", json=_feishu("second")))
        try:
            for _ in range(500):
                assert not behind.done(), behind.result().text
                if await watcher.scalar(WAITING):
                    break
                await watcher.rollback()
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("后一位没有等前一位")
            await ahead.commit()
            refused = await asyncio.wait_for(behind, 10)
        finally:
            behind.cancel()
    assert refused.status_code == 409, refused.text
    (kept,) = (await db_session.scalars(select(Bot))).all()
    assert kept.bot_key == "first"
    assert decrypt_json(cipher, kept.credentials_enc, CREDENTIALS_AAD) == APP
