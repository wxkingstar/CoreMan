"""单点登录 MCP 技能的服务名会撞车或不合法时，换一个名字挂载，各用各的令牌。"""

import json
import re

from coreman.core.auth.system_access import MCP_MOUNTS_ENV
from coreman.core.auth.token_providers import HTTPTokenProvider, IssuedToken
from coreman.core.db.models import BotSkill, BotSystemGrant, BusinessSystem, Skill
from coreman.core.timeutils import utcnow
from tests.api.test_skill_mcp_sso import access, setup

# 节点上的驱动只挂载这种名字，别的直接丢掉。
MOUNTABLE = re.compile(r"[a-z][a-z0-9_]{0,49}")


async def test_clashing_or_unusable_skill_names_are_mounted_under_another_name(
    app, client, db_session, monkeypatch
):
    async def issue(self, request):
        return IssuedToken(f"token-for-{request.audience}", 60, 123456789, "bearer", None)

    monkeypatch.setattr(HTTPTokenProvider, "issue", issue)
    bot, cipher, admin, source = await setup(app, client, db_session)
    db_session.add(
        BusinessSystem(
            key="docs",
            name="Docs",
            token_delivery="mcp",
            token_provider="sso",
            mcp_url="https://system.example.test/mcp",
            token_audience="system",
        )
    )
    await db_session.flush()
    db_session.add(BotSystemGrant(bot_id=bot.id, system_key="docs"))
    # 与业务系统同名、两个技能写法不同却落到同一个名字、数字开头、过长、平台保留名，加两个正常的。
    names = ["docs", "wiki-a", "wiki_a", "1docs", "d" * 51, "coreman", "notes", "e" * 50]
    skills = {}
    for n, name in enumerate(names):
        sso = {"url": f"https://skill{n}.example.test/mcp", "audience": f"skill{n}"}
        skill = Skill(name=name, source_id=source.id, enabled=True, install_type="mcp", mcp_sso=sso)
        db_session.add(skill)
        await db_session.flush()
        db_session.add(
            BotSkill(
                bot_id=bot.id,
                skill_id=skill.id,
                status="installed",
                installed_at=utcnow(),
                mcp_sso=sso,
            )
        )
        skills[name] = skill
    await db_session.commit()

    result = await access(
        db_session, cipher, bot, admin, app.state.settings.business_token_providers
    )
    mounts = json.loads(result.env[MCP_MOUNTS_ENV])
    keys = {mount["url"]: mount["key"] for mount in mounts}
    services = {"https://system.example.test/mcp": "system"} | {
        skill.mcp_sso["url"]: skill.mcp_sso["audience"] for skill in skills.values()
    }
    assert len(mounts) == len(services) and set(keys) == set(services)
    assert len(set(keys.values())) == len(services)
    for url, audience in services.items():
        assert MOUNTABLE.fullmatch(keys[url]), keys[url]
        assert result.env[f"BOT_TOKEN_{keys[url].upper()}"] == f"token-for-{audience}"
        assert f"`system_{keys[url]}`" in result.prompt
    # 能用原名的保持原名：技能说明里写的就是这个服务名。
    assert keys["https://system.example.test/mcp"] == "docs"
    for name in ("notes", "e" * 50):
        assert keys[skills[name].mcp_sso["url"]] == name
    assert "wiki_a" in {keys[skills[name].mcp_sso["url"]] for name in ("wiki-a", "wiki_a")}
