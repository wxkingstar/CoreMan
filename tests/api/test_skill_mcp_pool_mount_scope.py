"""账号池代理认令牌的边界：令牌只给运行时里的员工用，
而且只管签给它的那一位员工、那一个技能。"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from coreman.core.db.models import Bot, BotSkill, Skill, SkillMcpAccount, SkillMcpPool
from coreman.core.knowledge import mcp_pool
from coreman.core.timeutils import utcnow
from tests.api.test_skill_mcp_pool import Upstream, pooled_setup, rpc

TOOL = {"name": "get_design_context"}


@pytest.fixture
def service(monkeypatch):
    fake = Upstream()
    monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(fake))
    mcp_pool.reset_cache()
    yield fake
    mcp_pool.reset_cache()


async def test_a_mount_token_is_refused_from_a_web_page(
    client, db_session, db_engine, monkeypatch, service
):
    bot, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    cipher = client._transport.app.state.cipher
    token = mcp_pool.issue_capability(cipher, bot_id=bot.id, skill_id=skill.id)
    path = f"{mcp_pool.API_PATH}{skill.id}"
    before = len(service.calls)

    # 平台自己的页面也不行：这个接口只给运行时用，没有「同源就放行」。
    own_site = client._transport.app.state.settings.public_base_url
    for origin in ("https://example.com", own_site, "null"):
        refused = await client.post(
            path,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": TOOL},
            headers={"Authorization": f"Bearer {token}", "Origin": origin},
        )
        assert refused.status_code == 403, f"{origin}: {refused.text}"
    assert len(service.calls) == before

    # 同一个令牌从运行时里调用照常可用：上面被拒只因为带着网页来源。
    allowed = await rpc(client, path, token, "tools/call", TOOL)
    assert allowed.status_code == 200 and "design via A" in allowed.text


async def test_a_mount_token_only_opens_the_skill_it_was_issued_for(
    client, db_session, db_engine, monkeypatch, service
):
    """另一个技能同样装着、开着账号池，也要用它自己的令牌。"""
    bot, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    cipher = client._transport.app.state.cipher
    account = await db_session.scalar(select(SkillMcpAccount))
    other = Skill(
        name="another-design",
        source_id=skill.source_id,
        install_type="mcp",
        mcp_config_enc=skill.mcp_config_enc,
        mcp_oauth=skill.mcp_oauth,
        enabled=True,
    )
    db_session.add(other)
    await db_session.flush()
    credentials = mcp_pool.unseal(cipher, account) | {"access_token": "B"}
    db_session.add_all(
        [
            BotSkill(bot_id=bot.id, skill_id=other.id, status="installed"),
            SkillMcpPool(skill_id=other.id, set_by=account.authorized_by),
            SkillMcpAccount(
                skill_id=other.id,
                label="另一个",
                credentials_enc=mcp_pool.seal(cipher, credentials),
                authorized_by=account.authorized_by,
                authorized_at=account.authorized_at,
                # 刚用过：不按技能挑账号的话，会先轮到第一个技能的那个。
                last_used_at=utcnow(),
            ),
        ]
    )
    await db_session.commit()
    path = f"{mcp_pool.API_PATH}{other.id}"
    before = len(service.calls)

    first = mcp_pool.issue_capability(cipher, bot_id=bot.id, skill_id=skill.id)
    refused = await rpc(client, path, first, "tools/call", TOOL)
    assert refused.status_code == 401, refused.text
    assert len(service.calls) == before

    own = mcp_pool.issue_capability(cipher, bot_id=bot.id, skill_id=other.id)
    allowed = await rpc(client, path, own, "tools/call", TOOL)
    assert allowed.status_code == 200 and "design via B" in allowed.text


async def test_a_mount_token_stops_with_its_own_employee(
    client, db_session, db_engine, monkeypatch, service
):
    """同一个技能别的员工还装着，也不能让已经卸载的那位接着用。"""
    bot, skill, _ = await pooled_setup(client, db_session, db_engine, monkeypatch, tokens=("A",))
    cipher = client._transport.app.state.cipher
    colleague = Bot(
        bot_key="second_bot",
        platform=bot.platform,
        name="second_bot",
        created_by=bot.created_by,
        relay_server_id=bot.relay_server_id,
        model=bot.model,
        working_dir="/data/skills/second_bot",
        credentials_enc=bot.credentials_enc,
    )
    db_session.add(colleague)
    await db_session.flush()
    db_session.add(BotSkill(bot_id=colleague.id, skill_id=skill.id, status="installed"))
    row = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
    row.status = "uninstalled"
    await db_session.commit()
    path = f"{mcp_pool.API_PATH}{skill.id}"
    before = len(service.calls)

    removed = mcp_pool.issue_capability(cipher, bot_id=bot.id, skill_id=skill.id)
    refused = await rpc(client, path, removed, "tools/call", TOOL)
    assert refused.status_code == 401, refused.text
    assert len(service.calls) == before

    installed = mcp_pool.issue_capability(cipher, bot_id=colleague.id, skill_id=skill.id)
    allowed = await rpc(client, path, installed, "tools/call", TOOL)
    assert allowed.status_code == 200 and "design via A" in allowed.text
