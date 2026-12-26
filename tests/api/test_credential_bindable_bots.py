"""「我的凭证」里能绑过去的 AI 员工：停用的不行；个人助理只有所有者看得到、绑得上。"""

import httpx
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import new_assistant_bot
from coreman.core.db.models import CredentialBinding, PlatformApp, User
from coreman.core.personal_credentials import store
from tests.api.conftest import login_existing
from tests.integration.credential_helpers import owner
from tests.integration.test_group_dispatch import another_bot


async def test_only_the_owner_can_bind_credentials_to_a_personal_assistant(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    bot, user, _, _ = await owner(db_session)
    colleague = User(login_name="colleague", display_name="同事", source="sync")
    platform_app = PlatformApp(
        platform="feishu",
        name="个人助理",
        capabilities=["assistant"],
        app_id="cli_assistant",
        secret_enc=app.state.cipher.encrypt("synthetic", "platform_apps.secret_enc"),
    )
    db_session.add_all([colleague, platform_app])
    await db_session.flush()
    # 助理没有白名单，按普通 AI 员工的口径就是人人可用。
    assistant = new_assistant_bot(
        colleague,
        platform_app,
        relay_server_id=None,
        model="m",
        working_dir="/w",
        credentials_enc="",
    )
    assistant.enabled = True
    assistant.assistant_state = "active"
    db_session.add(assistant)
    await db_session.commit()
    items = {}
    for person in (user, colleague):
        items[person.id] = await store.create(
            db_session,
            app.state.cipher,
            user_id=person.id,
            env_key="DEMO_TOKEN",
            label="Token",
            secret=True,
            value="value-111111",
        )
    await db_session.commit()

    async def bind(person: User) -> tuple[list[str], int]:
        await login_existing(client, db_session, person)
        bots = (await client.get("/api/me/credential-bots")).json()["data"]
        url = f"/api/me/credential-items/{items[person.id].id}/bots"
        saved = await client.put(url, json={"bot_ids": [str(assistant.id)]})
        return [b["id"] for b in bots], saved.status_code

    assert await bind(user) == ([str(bot.id)], 403)
    bindings = select(func.count()).select_from(CredentialBinding)
    assert await db_session.scalar(bindings) == 0
    listed, status = await bind(colleague)
    assert set(listed) == {str(bot.id), str(assistant.id)} and status == 200


async def test_disabled_employees_cannot_be_given_credentials(
    client: httpx.AsyncClient, app: FastAPI, db_session: AsyncSession
) -> None:
    bot, user, _, _ = await owner(db_session)
    stopped = await another_bot(db_session, bot, "ops_bot", "运营")
    stopped.enabled = False
    item = await store.create(
        db_session,
        app.state.cipher,
        user_id=user.id,
        env_key="DEMO_TOKEN",
        label="Token",
        secret=True,
        value="value-111111",
    )
    await db_session.commit()
    await login_existing(client, db_session, user)
    bots = (await client.get("/api/me/credential-bots")).json()["data"]
    assert [b["id"] for b in bots] == [str(bot.id)]
    url = f"/api/me/credential-items/{item.id}/bots"
    assert (await client.put(url, json={"bot_ids": [str(stopped.id)]})).status_code == 403
    # 没停用的那位照样绑得上：上面被拒只因为停用。
    assert (await client.put(url, json={"bot_ids": [str(bot.id)]})).status_code == 200
