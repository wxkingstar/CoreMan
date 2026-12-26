"""平台签给某一轮任务的各种凭证：每种只能进自己的入口，也不能拿到网页里用。"""

import json
import re
import time
import uuid

import pytest
from pydantic import SecretStr

from coreman.core import personal_schedules
from coreman.core.chat import bot_collaboration
from coreman.core.cloud_proxy import policy as cloud
from coreman.core.config import CLOUD_PROXY_PRODUCTS
from coreman.core.db.models import Bot, BotSkill, Skill, SkillMcpPool, SkillSource, User
from coreman.core.feishu_docs import policy as feishu_docs
from coreman.core.feishu_personal import policy as feishu_personal
from coreman.core.knowledge import mcp_pool
from coreman.core.personal_credentials import policy as credentials
from coreman.core.systems_catalog import policy as systems
from coreman.core.wecom_personal import policy as wecom_personal
from coreman.core.work_tasks import feishu_access
from coreman.core.work_tasks import tools as work_tasks
from tests.api.route_access_helpers import registry

# 每种凭证的用途标记，和认它的入口（地址开头）。
KINDS = {
    "collaboration": (
        bot_collaboration.AAD,
        ("/api/runtime/bot-help", "/api/runtime/collaboration/"),
    ),
    "systems": (systems.AAD, ("/api/runtime/systems/",)),
    "cloud": (cloud.CAPABILITY_AAD, ("/api/runtime/cloud/",)),
    "work_tasks": (work_tasks.AAD, ("/api/runtime/work-tasks/",)),
    "skill_mcp": (mcp_pool.CAPABILITY_AAD, ("/api/runtime/skill-mcp/",)),
    "schedules": (personal_schedules.AAD, ("/api/runtime/personal-schedules",)),
    "credentials": (credentials.CAPABILITY_AAD, ("/api/runtime/credentials/",)),
    "feishu_personal": (feishu_personal.AAD, ("/api/runtime/feishu-personal/",)),
    "feishu_docs": (feishu_docs.AAD, ("/api/runtime/feishu-docs/",)),
    "work_feishu": (feishu_access.AAD, ("/api/runtime/work-feishu/",)),
    "wecom_personal": (wecom_personal.AAD, ("/api/runtime/wecom-personal/",)),
}
# 从接口权限登记表里取：新增的入口自动算进来，没写它认哪种凭证会直接报错。
ENTRANCES = {entry.route: entry for entry in registry() if entry.needs == ("task",)}
SOMEONE = "00000000-0000-4000-8000-000000000001"
# 各种凭证要写的内容合在一起：换着用时，被拒只能是因为用途不对，不是缺内容。
CLAIMS = {
    **dict.fromkeys(("actor", "user", "bot", "epoch", "session", "grant", "skill"), SOMEONE),
    "task": 1,
    "kind": "chat",
    "chat": "oc_group",
    "chat_type": "group",
    "origin": "chat",
}


@pytest.fixture(autouse=True)
async def entrances_in_use(app, db_session):
    """要先配好才认凭证的两处：云签名代理，和装了账号池技能的员工。"""
    secret = SecretStr("synthetic")
    app.state.settings = app.state.settings.model_copy(
        update={
            "tower_url": "https://tower.example.com",
            "tower_sender_key": secret,
            "tower_callback_secret": secret,
            "tower_target_keys": dict.fromkeys(CLOUD_PROXY_PRODUCTS, secret),
            "aliyun_proxy_access_key_id": secret,
            "aliyun_proxy_access_key_secret": secret,
        }
    )
    one = uuid.UUID(SOMEONE)
    db_session.add_all(
        [
            User(id=one, login_name="u-demo", display_name="示例成员"),
            SkillSource(id=one, key="tools", label="Tools", git_url="https://example.com/a.git"),
        ]
    )
    await db_session.flush()
    db_session.add_all(
        [
            Bot(
                id=one,
                bot_key="demo-bot",
                platform="feishu",
                name="示例员工",
                created_by=one,
                model="vllm/claude-sonnet-4-6",
                working_dir="/data/skills/demo",
                credentials_enc="",
            ),
            Skill(id=one, name="demo", source_id=one, install_type="mcp", enabled=True),
        ]
    )
    await db_session.flush()
    db_session.add_all(
        [
            BotSkill(bot_id=one, skill_id=one, status="installed"),
            SkillMcpPool(skill_id=one, set_by=one),
        ]
    )
    await db_session.commit()


def kind_of(route):
    path = route.split(" ")[1]
    [kind] = [name for name, (_, starts) in KINDS.items() if path.startswith(starts)]
    return kind


async def call(client, app, route, kind, **headers):
    method, path = route.split(" ")
    claims = json.dumps(CLAIMS | {"exp": time.time() + 600})
    return await client.request(
        method,
        re.sub(r"\{\w+\}", SOMEONE, path),
        json=ENTRANCES[route].request.get("json", {}),
        headers={
            "Authorization": f"Bearer {app.state.cipher.encrypt(claims, KINDS[kind][0])}",
            **headers,
        },
    )


@pytest.mark.parametrize("route", ENTRANCES)
async def test_a_credential_opens_only_its_own_entrance(client, app, route):
    own = kind_of(route)
    # 认得出是签给这里的：走到后面的核对才停（这一轮不在了，或请求内容不对）。
    known = await call(client, app, route, own)
    assert known.status_code in (200, 403, 404, 409), known.text
    for other in KINDS.keys() - {own}:
        response = await call(client, app, route, other)
        assert response.status_code == 401, f"{other}：{response.status_code} {response.text}"


# 求助入口（给节点脚本用的旧接口）没有这道检查。
@pytest.mark.parametrize("route", [r for r in ENTRANCES if not r.endswith("/bot-help")])
async def test_web_pages_cannot_use_a_turn_credential(client, app, route):
    # 管理台自己的页面、本地打开的网页（来源写作 null）也一样不收。
    for origin in ("https://page.example.com", app.state.settings.public_base_url, "null"):
        page = await call(client, app, route, kind_of(route), Origin=origin)
        assert page.status_code == 403, f"{origin}：{page.text}"
        said = re.search("Browser origins are not supported|origin_not_allowed", page.text)
        assert said, f"{origin}：{page.text}"
