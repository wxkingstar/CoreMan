"""定时任务、技能卸载、运行时实例：拿着旧版本的那次保存不生效，先保存的那次不被盖掉。"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import BotSkill, CronJob, RelayServer, User, UserIdentity, UserReached
from coreman.core.db.session import make_session_factory
from coreman.core.errors import VERSION_CONFLICT
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as, login_existing
from tests.api.test_bot_skills import prepare
from tests.integration.lockstep import TIMEOUT, at_once, waiting_on_locks
from tests.integration.worker_helpers import seed_bot


async def behind(
    db_engine: AsyncEngine, row: Any, key: Any, call: Any, **values: Any
) -> httpx.Response:
    """另一处已改了这一行、还没提交时发请求：它读到的还是旧版本，停在写回，再让另一处提交。"""
    running = asyncio.create_task(call)
    try:
        async with asyncio.timeout(TIMEOUT), make_session_factory(db_engine)() as other:
            found = await other.get(row, key)
            for name, value in values.items():
                setattr(found, name, value)
            await other.flush()
            await waiting_on_locks(db_engine, [running])
            await other.commit()
            return await running  # type: ignore[no-any-return]
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


def refused(response: httpx.Response) -> bool:
    return (response.status_code, response.json()["code"]) == (409, VERSION_CONFLICT)


async def test_two_tabs_saving_the_same_schedule_keep_the_first(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot, _, _ = await seed_bot(db_session)
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    db_session.add(UserIdentity(user_id=creator.id, platform="wecom", platform_user_id="creator"))
    db_session.add(UserReached(bot_id=bot.id, user_id=creator.id, platform_chat_id="private"))
    await db_session.commit()
    await login_existing(client, db_session, creator)
    body = {
        "bot_id": str(bot.id),
        "name": "日报",
        "cron_expression": "0 9 * * *",
        "prompt": "原来的",
    }
    created = await client.post("/api/admin/cron-jobs", json=body)
    assert created.status_code == 201, created.text
    job = created.json()["data"]

    def save(prompt: str) -> Any:
        return client.put(
            f"/api/admin/cron-jobs/{job['id']}",
            json={**body, "prompt": prompt},
            headers={"If-Match": str(job["version"])},
        )

    kept, late = await at_once(db_engine, select(CronJob.id), save("先保存的"), save("后保存的"))
    assert kept.status_code == 200, kept.text
    assert refused(late)
    row = (await db_session.scalars(select(CronJob))).one()
    assert (row.prompt, row.version) == ("先保存的", job["version"] + 1)


async def installed_skill(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> tuple[tuple[Any, Any], str]:
    bot, skill, _ = await prepare(client, db_session)
    key = (bot.id, skill.id)
    db_session.add(
        BotSkill(bot_id=key[0], skill_id=key[1], status="installed", installed_at=utcnow())
    )
    await db_session.commit()
    return key, f"/api/admin/bots/{key[0]}/skills/{key[1]}"


async def current(db_session: AsyncSession, key: tuple[Any, Any]) -> BotSkill:
    row = await db_session.get(BotSkill, key, populate_existing=True)
    assert row is not None
    return row


async def test_uninstalling_from_an_outdated_page_is_refused(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    key, url = await installed_skill(client, db_session)
    row = await current(db_session, key)
    seen = row.revision
    row.mcp_authorized_at = utcnow()
    await db_session.commit()
    assert refused(await client.delete(url, headers={"If-Match": str(seen)}))
    row = await current(db_session, key)
    assert row.status == "installed"
    # 刷新之后看到的是新版本，可以卸。
    done = await client.delete(url, headers={"If-Match": str(row.revision)})
    assert done.status_code == 200, done.text


async def test_uninstalling_a_skill_being_authorized_asks_to_look_again(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """授权只占着技能这一行、不占员工那一行：同时点的卸载读到的是授权之前的样子。"""
    key, url = await installed_skill(client, db_session)
    seen = (await current(db_session, key)).revision
    await db_session.commit()
    late = await behind(
        db_engine,
        BotSkill,
        key,
        client.delete(url, headers={"If-Match": str(seen)}),
        mcp_authorized_at=utcnow(),
    )
    assert refused(late)
    row = await current(db_session, key)
    assert row.status == "installed" and row.mcp_authorized_at is not None


async def test_an_instance_changed_meanwhile_is_not_saved_from_the_old_copy(
    client: httpx.AsyncClient, db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    relay = RelayServer(name="demo", model_provider="claude", assistant_pool=True)
    db_session.add(relay)
    await db_session.commit()
    relay_id = relay.id
    await login_as(client, db_session, role="platform_admin")

    def leave_pool() -> Any:
        return client.put(
            f"/api/admin/relay-servers/{relay_id}/assistant-pool", json={"enabled": False}
        )

    late = await behind(
        db_engine, RelayServer, relay_id, leave_pool(), supported_models=["demo-model"]
    )
    assert refused(late)
    await db_session.refresh(relay)
    assert (relay.assistant_pool, relay.supported_models) == (True, ["demo-model"])
    # 再点一次用的是新版本，照常生效。
    again = await leave_pool()
    assert again.status_code == 200, again.text
    await db_session.refresh(relay)
    assert (relay.assistant_pool, relay.supported_models) == (False, ["demo-model"])
