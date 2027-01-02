"""编辑与删除员工：处理工作目录期间的拦截、改派团队、换凭证、换模型、调度员与通知地址的限制。"""

import base64
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.secrets import CREDENTIALS_AAD, decrypt_json
from coreman.core.chat import background_runs
from coreman.core.crypto import Cipher
from coreman.core.db.models import AuditLog, BackgroundRun, Bot, Task
from tests.api.conftest import MASTER_KEY, login_as, login_existing
from tests.api.test_bots import _bot_body, _team

CIPHER = Cipher(base64.b64decode(MASTER_KEY))


async def _create(client: httpx.AsyncClient, **over: object) -> str:
    r = await client.post("/api/admin/bots", json=_bot_body(**over))
    assert r.status_code == 201, r.text
    return r.json()["data"]["id"]


async def _create_feishu(client: httpx.AsyncClient, key: str, app_id: str) -> str:
    return await _create(
        client,
        bot_key=key,
        platform="feishu",
        working_dir=f"/data/skills/{key}",
        credentials={
            "app_id": app_id,
            "app_secret": f"{key}-app-secret",
            "encrypt_key": f"{key}-encrypt-key",
        },
    )


async def _patch(
    client: httpx.AsyncClient, session: AsyncSession, bot_id: str, body: dict[str, object]
) -> httpx.Response:
    """带上库里当前版本号提交编辑。"""
    version = await session.scalar(select(Bot.version).where(Bot.id == uuid.UUID(bot_id)))
    return await client.patch(
        f"/api/admin/bots/{bot_id}", json=body, headers={"If-Match": f'"{version}"'}
    )


async def _load(session: AsyncSession, bot_id: str) -> Bot:
    bot = await session.get(Bot, uuid.UUID(bot_id), populate_existing=True)
    assert bot is not None
    return bot


async def _credentials(session: AsyncSession, bot_id: str) -> dict[str, str]:
    return decrypt_json(CIPHER, (await _load(session, bot_id)).credentials_enc, CREDENTIALS_AAD)


async def _update_diffs(session: AsyncSession) -> list[dict[str, object]]:
    rows = await session.scalars(
        select(AuditLog.diff).where(AuditLog.action == "bot.update").order_by(AuditLog.id)
    )
    return list(rows)


@pytest.mark.parametrize("state", ["migrating", "initializing", "busy"])
async def test_bot_cannot_be_edited_or_deleted_while_its_workspace_is_in_use(
    client: httpx.AsyncClient, db_session: AsyncSession, state: str
) -> None:
    team = await _team(db_session)
    await login_as(client, db_session, team_id=team.id)
    bot_id = await _create(client)
    bot = await _load(db_session, bot_id)
    bot.workspace_state = state
    await db_session.commit()
    version = bot.version

    r = await _patch(client, db_session, bot_id, {"name": "新名"})
    assert r.status_code == 409, r.text
    assert r.json()["message"] == "工作目录操作正在进行，请完成后再编辑"
    r = await client.delete(f"/api/admin/bots/{bot_id}")
    assert r.status_code == 409, r.text
    assert r.json()["message"] == "工作目录正在处理中，请完成后再删除员工"
    bot = await _load(db_session, bot_id)
    assert (bot.name, bot.version, bot.workspace_state) == ("销售助手", version, state)

    # 处理完就能照常编辑、删除。
    bot.workspace_state = "ready"
    await db_session.commit()
    assert (await _patch(client, db_session, bot_id, {"name": "新名"})).status_code == 200
    assert (await client.delete(f"/api/admin/bots/{bot_id}")).status_code == 200


async def test_edit_saves_the_rich_card_dev_mode_and_pinned_model_switches(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    team = await _team(db_session)
    await login_as(client, db_session, team_id=team.id)
    bot_id = await _create(client)
    expected = {"rich_cards": True, "dev_mode": False, "model_pinned": False}
    # 一次只改一项，先改离默认值再改回来：别的开关不能跟着动，也不能显示成别人的值。
    for key in [*expected, *expected]:
        old = expected[key]
        expected[key] = not old
        r = await _patch(client, db_session, bot_id, {key: not old})
        assert r.status_code == 200, r.text
        detail = (await client.get(f"/api/admin/bots/{bot_id}")).json()["data"]
        assert {name: detail[name] for name in expected} == expected
        bot = await _load(db_session, bot_id)
        assert {name: getattr(bot, name) for name in expected} == expected
        assert (await _update_diffs(db_session))[-1] == {key: [old, not old]}


async def test_edit_refuses_a_plain_http_notify_address(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    team = await _team(db_session)
    await login_as(client, db_session, team_id=team.id)
    hook = "https://hooks.example.com/send?key=notify-key-1"
    bot_id = await _create(client, notify_webhook_url=hook)
    r = await _patch(
        client,
        db_session,
        bot_id,
        {"notify_webhook_url": "http://plain.example.com/send?key=notify-key-2"},
    )
    assert r.status_code == 422, r.text
    assert "plain.example.com" not in r.text and "notify-key-2" not in r.text
    assert (await _load(db_session, bot_id)).notify_webhook_url == hook


async def test_manager_moves_a_bot_to_another_team(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    old, new = await _team(db_session, "old"), await _team(db_session, "new")
    old_id, new_id = str(old.id), str(new.id)
    creator = await login_as(client, db_session, role="platform_admin", team_id=old.id)
    bot_id = await _create(client)

    r = await _patch(client, db_session, bot_id, {"team_id": str(uuid.uuid4())})
    assert r.status_code == 422, r.text
    assert r.json()["message"] == "团队不存在"
    assert str((await _load(db_session, bot_id)).team_id) == old_id

    lead = await login_as(client, db_session, role="team_lead", team_id=uuid.UUID(new_id))
    assert (await client.post(f"/api/admin/bots/{bot_id}/toggle")).status_code == 403
    await login_existing(client, db_session, creator)
    r = await _patch(client, db_session, bot_id, {"team_id": new_id})
    assert r.status_code == 200, r.text
    assert (r.json()["data"]["team_id"], r.json()["data"]["team_name"]) == (new_id, "new")
    assert str((await _load(db_session, bot_id)).team_id) == new_id
    assert await _update_diffs(db_session) == [{"team_id": [old_id, new_id]}]
    # 改派后由新团队的负责人管：能启停。
    await login_existing(client, db_session, lead)
    assert (await client.post(f"/api/admin/bots/{bot_id}/toggle")).status_code == 200
    assert (await _load(db_session, bot_id)).enabled is False


async def test_changing_the_model_closes_background_processes(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    team = await _team(db_session)
    await login_as(client, db_session, team_id=team.id)
    bot_id = await _create(client)
    model = (await _load(db_session, bot_id)).model
    other_id = await _create(
        client,
        bot_key="other",
        working_dir="/data/skills/other",
        credentials={"bot_id": "wecom-bot-id-2", "secret": "demo-secret"},
    )
    run, other_run = (
        BackgroundRun(
            bot_id=uuid.UUID(owner),
            session_key="u1",
            relay_session_id=uuid.uuid4(),
            origin_task_id=1,
            owner_platform_user_id="u1",
            platform="wecom",
            chat_id="u1",
            chat_type="single",
            deadline=datetime.now(UTC) + timedelta(hours=1),
        )
        for owner in (bot_id, other_id)
    )
    db_session.add_all([run, other_run])
    await db_session.commit()
    controls = select(Task.payload).where(Task.kind == background_runs.CONTROL_KIND)

    # 改名字、或带着原来的模型一起提交，都不打断还在后台跑的活。
    r = await _patch(client, db_session, bot_id, {"name": "新名", "model": model})
    assert r.status_code == 200, r.text
    await db_session.refresh(run)
    assert run.state == "running" and run.close_requested_at is None
    assert (await db_session.scalars(controls)).all() == []

    r = await _patch(client, db_session, bot_id, {"model": "claude-opus-5-6"})
    assert r.status_code == 200, r.text
    await db_session.refresh(run)
    assert (run.state, run.close_reason) == ("stopped", "reset")
    # 节点上的旧进程靠这条指令关掉。
    assert (await db_session.scalars(controls)).all() == [
        {"run_id": run.id, "action": "close", "reason": "reset", "during_switch": True}
    ]
    # 别的员工在后台跑的活不受影响。
    await db_session.refresh(other_run)
    assert other_run.state == "running"


async def test_only_feishu_bots_can_be_dispatchers(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    team = await _team(db_session)
    await login_as(client, db_session, team_id=team.id)
    wecom = await _create(client)
    r = await _patch(client, db_session, wecom, {"group_role": "dispatcher"})
    assert r.status_code == 422, r.text
    assert r.json()["message"] == "调度员只支持飞书机器人"
    assert (await _load(db_session, wecom)).group_role == "member"
    # 飞书员工不受这条限制；不开旁听也能先设好角色。
    feishu = await _create_feishu(client, "helper", "cli_helper")
    bot = await _load(db_session, feishu)
    bot.group_observe = "off"
    await db_session.commit()
    r = await _patch(client, db_session, feishu, {"group_role": "dispatcher"})
    assert r.status_code == 200, r.text
    assert (await _load(db_session, feishu)).group_role == "dispatcher"


async def test_rotated_secret_is_saved_and_audited_without_plaintext(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    team = await _team(db_session)
    await login_as(client, db_session, team_id=team.id)
    bot_id = await _create(client)
    masked = (await client.get(f"/api/admin/bots/{bot_id}")).json()["data"]["credentials"]
    # 页面只改了 secret，其余项原样带着打码值回来。
    r = await _patch(
        client,
        db_session,
        bot_id,
        {"credentials": {"bot_id": masked["bot_id"], "secret": "rotated-secret-value"}},
    )
    assert r.status_code == 200, r.text
    assert "rotated-secret-value" not in r.text
    assert await _credentials(db_session, bot_id) == {
        "bot_id": "wecom-bot-id-1",
        "secret": "rotated-secret-value",
    }
    assert await _update_diffs(db_session) == [{"credentials": ["***", "***"]}]


async def test_bot_cannot_switch_to_a_feishu_app_another_bot_uses(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    team = await _team(db_session)
    await login_as(client, db_session, team_id=team.id)
    await _create_feishu(client, "first", "cli_first")
    second = await _create_feishu(client, "second", "cli_second")
    original = await _credentials(db_session, second)
    r = await _patch(
        client,
        db_session,
        second,
        {"credentials": {"app_id": "cli_first", "app_secret": "first-app-secret"}},
    )
    assert r.status_code == 409, r.text
    assert r.json()["message"] == "该飞书应用已分配给另一机器人"
    assert await _credentials(db_session, second) == original

    # 应用没换、只轮换自己的密钥，不能误报成已被占用。
    masked = (await client.get(f"/api/admin/bots/{second}")).json()["data"]["credentials"]
    r = await _patch(
        client, db_session, second, {"credentials": {**masked, "app_secret": "rotated-app-secret"}}
    )
    assert r.status_code == 200, r.text
    assert await _credentials(db_session, second) == {
        **original,
        "app_secret": "rotated-app-secret",
    }
