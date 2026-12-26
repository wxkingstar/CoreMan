"""技能装给谁、凭什么装：通知审批人、卸载撤回申请、换机只沿用同意过的、变量冲突不装、全局的署名人。"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots.secrets import encrypt_json
from coreman.core.db.models import (
    Bot,
    BotSkill,
    EnvPreset,
    GlobalSkill,
    OutboxItem,
    PlatformApp,
    Skill,
    SkillApproval,
    SkillSource,
    Task,
    User,
    UserIdentity,
)
from coreman.core.knowledge import global_skills
from coreman.core.knowledge import installation as installs
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import skill_install
from tests.api.conftest import login_as, login_existing
from tests.api.test_bot_skills import execute, prepare
from tests.api.test_global_skills import prepare as prepare_global
from tests.api.test_global_skills import toggle
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import seed_bot

SSO = {"url": "https://mcp.example.test/mcp", "audience": "mcp"}


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """运行时节点收到的安装请求。"""
    calls: list[dict[str, Any]] = []

    async def agent(relay: Any, cipher: Any, operation: str, payload: dict[str, Any]) -> Any:
        calls.append(payload)
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    return calls


async def submit(
    client: httpx.AsyncClient, bot_id: uuid.UUID, skill_id: uuid.UUID, **body: Any
) -> dict[str, Any]:
    result = await client.post(f"/api/admin/bots/{bot_id}/skills/{skill_id}/install", json=body)
    assert result.status_code == 200, result.text
    data: dict[str, Any] = result.json()["data"]
    return data


async def installed(session: AsyncSession, bot_id: uuid.UUID, skill_id: uuid.UUID) -> BotSkill:
    row = await session.get(BotSkill, (bot_id, skill_id), populate_existing=True)
    assert row is not None
    return row


async def open_tasks(session: AsyncSession) -> set[str]:
    """排着队的安装是给哪些技能的。"""
    rows = await session.scalars(
        select(Task).where(Task.kind == "skill_install", Task.status == "queued")
    )
    return {row.payload["skill_id"] for row in rows}


# ---- 提交申请后通知审批人


@pytest.mark.parametrize("apps", ["one", "two"])
async def test_an_internal_request_reaches_the_serving_committee_once(
    client: httpx.AsyncClient, db_session: AsyncSession, apps: str
) -> None:
    bot, skill, _ = await prepare(client, db_session, internal=True)

    def app(name: str, platform: str, *capabilities: str, enabled: bool = True) -> PlatformApp:
        return PlatformApp(
            name=name,
            platform=platform,
            capabilities=list(capabilities),
            secret_enc="unused",
            enabled=enabled,
        )

    sender = app("通知", "wecom", "login", "notify")
    db_session.add_all(
        [
            sender,
            app("登录", "wecom", "login"),
            app("停用的通知", "wecom", "notify", enabled=False),
            app("别的平台", "feishu", "notify"),
        ]
    )
    if apps == "two":
        db_session.add(app("另一个通知", "wecom", "notify"))
    people = {}
    for name, role, status, platform in (
        ("serving", "ai_committee", "active", "wecom"),
        ("serving_too", "ai_committee", "active", "wecom"),
        ("left", "ai_committee", "disabled", "wecom"),
        ("elsewhere", "ai_committee", "active", "feishu"),
        ("colleague", "member", "active", "wecom"),
    ):
        user = User(login_name=name, display_name=name, role=role, status=status)
        db_session.add(user)
        await db_session.flush()
        db_session.add(
            UserIdentity(user_id=user.id, platform=platform, platform_user_id=f"wx_{name}")
        )
        people[name] = str(user.id)
    await db_session.commit()
    sender_id, bot_id, skill_id = str(sender.id), bot.id, skill.id

    async def notices() -> list[OutboxItem]:
        rows = await db_session.scalars(select(OutboxItem).where(OutboxItem.kind == "notify"))
        return list(rows)

    body = {"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "synthetic-user-secret"}}
    data = await submit(client, bot_id, skill_id, **body)
    if apps == "two":
        # 说不清该用哪个应用发：不发，申请照常进审批页。
        assert data["notifications_queued"] == 0 and await notices() == []
        assert data["status"] == "pending_approval"
        return
    serving = ("serving", "serving_too")

    def expected(approval_id: str) -> list[dict[str, str]]:
        return [
            {
                "platform_app_id": sender_id,
                "user_id": people[name],
                "platform_user_id": f"wx_{name}",
                "skill_approval_id": approval_id,
            }
            for name in serving
        ]

    def targets(rows: list[OutboxItem]) -> list[dict[str, Any]]:
        return sorted((row.target for row in rows), key=lambda item: item["platform_user_id"])

    assert data["notifications_queued"] == 2
    first = await notices()
    assert targets(first) == expected(data["approval"]["id"])
    for notice in first:
        text = notice.payload["content"]
        assert notice.platform == "wecom" and "机器人：销售" in text and "技能：query" in text
        assert "synthetic-user-secret" not in text
    # 还没审就再提交一次：被挡下，也不再打扰审批人。
    again = await client.post(f"/api/admin/bots/{bot_id}/skills/{skill_id}/install", json=body)
    assert again.status_code == 409 and len(await notices()) == 2
    # 撤回后重新申请是新的一次，要再通知。
    row = await installed(db_session, bot_id, skill_id)
    result = await client.delete(
        f"/api/admin/bots/{bot_id}/skills/{skill_id}", headers={"If-Match": str(row.revision)}
    )
    assert result.status_code == 200, result.text
    data = await submit(client, bot_id, skill_id, **body)
    known = {notice.id for notice in first}
    later = [notice for notice in await notices() if notice.id not in known]
    assert targets(later) == expected(data["approval"]["id"])


# ---- 卸载


async def test_uninstalling_withdraws_the_request_nobody_reviewed(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, skill, _ = await prepare(client, db_session, internal=True)
    bot_id, skill_id, owner_id = bot.id, skill.id, bot.created_by
    body = {"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "secret"}}
    approval_id = (await submit(client, bot_id, skill_id, **body))["approval"]["id"]
    asked = await db_session.get(SkillApproval, uuid.UUID(approval_id))
    assert asked is not None
    another_skill = Skill(name="report", source_id=skill.source_id, enabled=True)
    another_bot = Bot(
        bot_key="ops_bot",
        platform="wecom",
        name="运营",
        created_by=owner_id,
        model=bot.model,
        working_dir="/data/skills/ops_bot",
        credentials_enc=bot.credentials_enc,
    )
    db_session.add_all([another_skill, another_bot])
    await db_session.flush()
    # 同一位员工的别的技能、别的员工的同一个技能：各自的申请不受影响。
    others = [
        SkillApproval(
            bot_id=of_bot,
            skill_id=of_skill,
            requested_databases=[],
            requested_security_prompt="",
            skill_revision=1,
            request_inputs_enc=asked.request_inputs_enc,
            requested_by=owner_id,
        )
        for of_bot, of_skill in ((bot_id, another_skill.id), (another_bot.id, skill_id))
    ]
    # 以前被驳回过的一次：记录不改写。
    rejected = SkillApproval(
        bot_id=bot_id,
        skill_id=skill_id,
        requested_databases=[],
        requested_security_prompt="",
        skill_revision=1,
        request_inputs_enc=asked.request_inputs_enc,
        requested_by=owner_id,
        status="rejected",
    )
    db_session.add_all([*others, rejected])
    await db_session.commit()

    row = await installed(db_session, bot_id, skill_id)
    result = await client.delete(
        f"/api/admin/bots/{bot_id}/skills/{skill_id}", headers={"If-Match": str(row.revision)}
    )

    assert result.status_code == 200, result.text
    await db_session.refresh(asked)
    assert (asked.status, asked.reviewed_by) == ("withdrawn", owner_id)
    assert asked.reviewed_at is not None
    for other in others:
        await db_session.refresh(other)
        assert (other.status, other.reviewed_by) == ("pending", None)
    await db_session.refresh(rejected)
    assert (rejected.status, rejected.reviewed_by) == ("rejected", None)
    # 委员会事后再点同意：不算数，不会把卸掉的技能装回来。
    await login_as(client, db_session, role="ai_committee")
    late = await client.post(
        f"/api/admin/skill-approvals/{approval_id}/review",
        json={"decision": "approve", "approved_databases": ["erp"]},
        headers={"If-Match": str(asked.version)},
    )
    assert late.status_code == 409, late.text
    assert await open_tasks(db_session) == set()
    assert (await installed(db_session, bot_id, skill_id)).status == "uninstalled"
    # 想重新要，可以马上重新申请。
    owner = await db_session.get(User, owner_id)
    assert owner is not None
    await login_existing(client, db_session, owner)
    assert (await submit(client, bot_id, skill_id, **body))["status"] == "pending_approval"


# ---- 换机重装


async def moved(session: AsyncSession, bot_id: uuid.UUID) -> tuple[Bot, list[BotSkill], User]:
    """员工换到了另一个实例和目录，技能都标成待重装（与换机服务提交改绑时一样）。"""
    target = await add_node_relay(session, name="target")
    bot = await session.get(Bot, bot_id, populate_existing=True)
    assert bot is not None
    bot.relay_server_id, bot.working_dir = target.id, "/home/ai/moved"
    rows = list(
        await session.scalars(
            select(BotSkill)
            .where(BotSkill.bot_id == bot_id, BotSkill.status == "installed")
            .execution_options(populate_existing=True)
        )
    )
    for row in rows:
        row.status = "failed"
    await session.commit()
    owner = await session.get(User, bot.created_by)
    assert owner is not None
    return bot, rows, owner


@pytest.mark.parametrize(
    ("accepted", "current"),
    [
        (SSO, SSO | {"url": "https://changed.example.test/mcp"}),
        (SSO, SSO | {"audience": "other"}),
        (None, SSO),
    ],
    ids=["address", "audience", "never_accepted"],
)
async def test_moving_does_not_accept_a_changed_token_receiver(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    accepted: dict[str, str] | None,
    current: dict[str, str],
) -> None:
    bot, _, cipher = await seed_bot(db_session)
    source = SkillSource(key="tools", label="Tools", git_url="https://git.example.com/a/b.git")
    db_session.add(source)
    await db_session.flush()
    skill = Skill(
        name="lookup-mcp", source_id=source.id, enabled=True, install_type="mcp", mcp_sso=SSO
    )
    db_session.add(skill)
    await db_session.commit()
    bot_id, skill_id = bot.id, skill.id
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    await login_existing(client, db_session, creator)
    task = await execute(db_session, db_engine, (await submit(client, bot_id, skill_id))["task_id"])
    assert task.status == "succeeded", task.error_message
    row = await installed(db_session, bot_id, skill_id)
    assert row.mcp_sso == SSO

    row.mcp_sso, skill.mcp_sso = accepted, current
    await db_session.commit()
    bot, rows, owner = await moved(db_session, bot_id)
    await installs.reinstall_after_switch(db_session, cipher, bot=bot, rows=rows, actor=owner)
    await db_session.commit()

    # 不替员工接受新的接收方：没排安装，记着的仍是当初同意的，等管理员手动装。
    assert await open_tasks(db_session) == set()
    row = await installed(db_session, bot_id, skill_id)
    assert (row.status, row.mcp_sso) == ("failed", accepted)

    # 接收方没变的照常重装。
    row.mcp_sso = current
    await db_session.commit()
    await installs.reinstall_after_switch(db_session, cipher, bot=bot, rows=[row], actor=owner)
    await db_session.commit()
    assert row.install_task_id is not None
    task = await execute(db_session, db_engine, row.install_task_id)
    assert task.status == "succeeded", task.error_message
    row = await installed(db_session, bot_id, skill_id)
    assert (row.status, row.mcp_sso) == ("installed", current)


async def test_moving_reinstalls_only_what_still_holds(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    node: list[dict[str, Any]],
) -> None:
    """批准对不上的内部技能、已从目录删除的、已停用的都不排；夹在它们中间的照常重装。"""
    bot, skill, cipher = await prepare(client, db_session, internal=True)
    bot_id, skill_id, source_id = bot.id, skill.id, skill.source_id
    data = await submit(
        client,
        bot_id,
        skill_id,
        selected_env_groups=["erp"],
        user_env_vars={"API_KEY": "secret"},
    )
    await login_as(client, db_session, role="ai_committee")
    result = await client.post(
        f"/api/admin/skill-approvals/{data['approval']['id']}/review",
        json={"decision": "approve", "approved_databases": ["erp"]},
        headers={"If-Match": "1"},
    )
    assert result.status_code == 200, result.text
    task = await execute(db_session, db_engine, result.json()["data"]["task_id"])
    assert task.status == "succeeded", task.error_message
    extra = {
        name: Skill(name=name, source_id=source_id, enabled=name != "paused")
        for name in ("removed", "paused", "public")
    }
    db_session.add_all(extra.values())
    await db_session.flush()
    # 目录删除会一并停用；这里只留删除标记，看的是它自己拦不拦得住。
    extra["removed"].deleted_at = utcnow()
    for item in extra.values():
        db_session.add(
            BotSkill(bot_id=bot_id, skill_id=item.id, status="installed", installed_at=utcnow())
        )
    # 安装行记着的批准时间与申请单不是同一次。
    row = await installed(db_session, bot_id, skill_id)
    reviewed_at = row.approved_at
    row.approved_at = utcnow()
    await db_session.commit()
    ids = {name: item.id for name, item in extra.items()}

    bot, rows, owner = await moved(db_session, bot_id)
    order = {skill_id: 0, ids["removed"]: 1, ids["paused"]: 2, ids["public"]: 3}
    rows.sort(key=lambda item: order[item.skill_id])
    assert len(rows) == 4
    await installs.reinstall_after_switch(db_session, cipher, bot=bot, rows=rows, actor=owner)
    await db_session.commit()

    assert await open_tasks(db_session) == {str(ids["public"])}
    for blocked in (skill_id, ids["removed"], ids["paused"]):
        held = await installed(db_session, bot_id, blocked)
        assert (held.status, held.install_task_id) == ("failed", None)
    public = await installed(db_session, bot_id, ids["public"])
    task = await execute(db_session, db_engine, public.install_task_id)
    assert task.status == "succeeded", task.error_message
    assert node[-1]["skill_name"] == "public" and node[-1]["project_dir"] == "/home/ai/moved"

    # 批准对得上的，同样换机就会重装。
    row = await installed(db_session, bot_id, skill_id)
    row.approved_at = reviewed_at
    await db_session.commit()
    await installs.reinstall_after_switch(db_session, cipher, bot=bot, rows=[row], actor=owner)
    await db_session.commit()
    assert await open_tasks(db_session) == {str(skill_id)}


# ---- 同名变量


async def test_presets_that_disagree_on_a_variable_are_not_installed(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    node: list[dict[str, Any]],
) -> None:
    bot, skill, cipher = await prepare(client, db_session)
    bot_id, skill_id = bot.id, skill.id
    skill.selectable_env_groups = {"orders": "订单库", "stock": "库存库"}
    skill.user_env_vars = {}

    def preset(**values: str) -> str:
        return cipher.encrypt(json.dumps(values), installs.PRESET_AAD)

    stock = EnvPreset(
        group_key="stock",
        label="库存库",
        vars_enc=preset(DB_HOST="stock.example.com", DB_PORT="3306"),
    )
    orders = EnvPreset(
        group_key="orders",
        label="订单库",
        vars_enc=preset(DB_HOST="orders.example.com", DB_PORT="3306"),
    )
    db_session.add_all([stock, orders])
    await db_session.commit()

    async def install() -> Task:
        data = await submit(client, bot_id, skill_id, selected_env_groups=["orders", "stock"])
        return await execute(db_session, db_engine, data["task_id"])

    task = await install()
    # 两套库的地址不同，不能悄悄用后一套盖掉前一套。
    expected = "安装未执行：所选环境变量预设中有同名变量但取值不同，请处理后重新提交。"
    assert (task.status, task.error_message) == ("failed", expected)
    row = await installed(db_session, bot_id, skill_id)
    assert (row.status, row.error_message, row.installed_at) == ("failed", expected, None)
    assert node == []

    # 同名同值不算冲突。
    stock.vars_enc = preset(DB_HOST="orders.example.com", STOCK_KEY="k")
    await db_session.commit()
    task = await install()
    assert task.status == "succeeded", task.error_message
    assert (await installed(db_session, bot_id, skill_id)).status == "installed"
    bot = await db_session.get(Bot, bot_id, populate_existing=True)
    assert await installs.effective_env(db_session, cipher, bot) == {
        "DB_HOST": "orders.example.com",
        "DB_PORT": "3306",
        "STOCK_KEY": "k",
        "MANUAL_KEY": "manual",
    }


async def test_a_skill_that_disagrees_with_an_installed_one_is_not_installed(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    db_engine: AsyncEngine,
    node: list[dict[str, Any]],
) -> None:
    bot, first, cipher = await prepare(client, db_session)
    second = Skill(
        name="report",
        source_id=first.source_id,
        enabled=True,
        user_env_vars={"API_KEY": {"required": True}},
    )
    db_session.add(second)
    await db_session.commit()
    bot_id, first_id, second_id = bot.id, first.id, second.id

    async def install(skill_id: uuid.UUID, value: str) -> Task:
        data = await submit(client, bot_id, skill_id, user_env_vars={"API_KEY": value})
        return await execute(db_session, db_engine, data["task_id"])

    async def in_effect() -> dict[str, str]:
        current = await db_session.get(Bot, bot_id, populate_existing=True)
        assert current is not None
        return await installs.effective_env(db_session, cipher, current)

    assert (await install(first_id, "first-value")).status == "succeeded"
    task = await install(second_id, "second-value")
    expected = "安装未执行：与该机器人已安装技能的环境变量同名但取值不同，请处理后重新提交。"
    assert (task.status, task.error_message) == ("failed", expected)
    assert (await installed(db_session, bot_id, second_id)).installed_at is None
    # 先装的不受影响，节点也没收到后一个。
    assert (await installed(db_session, bot_id, first_id)).status == "installed"
    assert [call["skill_name"] for call in node] == ["query"]
    assert (await in_effect())["API_KEY"] == "first-value"

    assert (await install(second_id, "first-value")).status == "succeeded"
    assert (await in_effect())["API_KEY"] == "first-value"
    # 库里真出现了两个取值（如手工改库）：开轮时报错，不挑一个下发。
    row = await installed(db_session, bot_id, second_id)
    row.effective_env_enc = encrypt_json(
        cipher, {"API_KEY": "second-value"}, installs.EFFECTIVE_AAD
    )
    await db_session.commit()
    with pytest.raises(ValueError, match="skill_environment_conflict"):
        await in_effect()

    # 卸掉先装的那个就不再冲突，它的取值也不再下发；自己换个值重装也不算冲突。
    row = await installed(db_session, bot_id, first_id)
    result = await client.delete(
        f"/api/admin/bots/{bot_id}/skills/{first_id}", headers={"If-Match": str(row.revision)}
    )
    assert result.status_code == 200, result.text
    task = await install(second_id, "third-value")
    assert task.status == "succeeded", task.error_message
    assert (await in_effect())["API_KEY"] == "third-value"


# ---- 全局技能


@pytest.mark.parametrize("departure", ["disabled", "demoted"])
async def test_global_installs_stop_when_whoever_set_them_leaves(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    departure: str,
) -> None:
    bot, other, skill, cipher, _ = await prepare_global(client, db_session, monkeypatch)
    bot_id, other_id, skill_id = bot.id, other.id, skill.id
    setter = await login_as(client, db_session, role="ai_committee")
    assert (await toggle(client, skill_id, is_global=True)).status_code == 200
    if departure == "disabled":
        setter.status = "disabled"
    else:
        setter.role = "member"
    # 另一位员工这时才分到运行时，本该由定期补装替它装上。
    other.relay_server_id = bot.relay_server_id
    # 排在后面的另一个全局技能，设它的委员还在任：照常补装。
    serving = User(login_name="serving", display_name="serving", role="ai_committee")
    report = Skill(name="report", source_id=skill.source_id, enabled=True)
    db_session.add_all([serving, report])
    await db_session.flush()
    kept = GlobalSkill(skill_id=report.id, set_by=serving.id)
    db_session.add(kept)
    await db_session.commit()
    assert await global_skills.sweep(db_session, cipher) == 2
    await db_session.commit()
    assert await db_session.get(BotSkill, (other_id, skill_id)) is None
    for employee in (bot_id, other_id):
        assert (await installed(db_session, employee, report.id)).status == "installing"
    await db_session.delete(kept)
    await db_session.commit()

    # 换一位在任的委员重新勾选：马上补上，之后的补装也改用他的名义。
    successor = await login_as(client, db_session, role="ai_committee")
    data = (await toggle(client, skill_id, is_global=True)).json()["data"]
    assert [item["bot_id"] for item in data["queued"]] == [str(other_id)]
    entry = await db_session.get(GlobalSkill, skill_id, populate_existing=True)
    assert entry is not None and entry.set_by == successor.id
    db_session.add(
        Bot(
            bot_key="new_bot",
            platform="wecom",
            name="新来的",
            created_by=other.created_by,
            relay_server_id=other.relay_server_id,
            model=other.model,
            working_dir="/data/skills/new_bot",
            credentials_enc=other.credentials_enc,
        )
    )
    await db_session.commit()
    assert await global_skills.sweep(db_session, cipher) == 1
    await db_session.commit()
    newest = await db_session.scalar(
        select(Task).where(Task.bot_id.not_in([bot_id, other_id]), Task.kind == "skill_install")
    )
    assert newest is not None and newest.user_id == successor.id


async def test_employees_a_global_skill_cannot_reach_are_listed_with_the_reason(
    client: httpx.AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, other, skill, cipher, _ = await prepare_global(client, db_session, monkeypatch)
    other.relay_server_id = bot.relay_server_id
    # 平台按员工 id 依次排：让排在前面的那位排不上，看得出后面的有没有被连累。
    blocked, reachable = sorted((bot, other), key=lambda item: item.id)
    bot_id, other_id, skill_id = blocked.id, reachable.id, skill.id
    bot_name = blocked.name
    # 这位员工以前装过，当时填的变量现在已不允许配置：按原配置排不上。
    skill.user_env_vars = {"NODE_OPTIONS": {"label": "启动参数"}}
    db_session.add(
        BotSkill(
            bot_id=bot_id,
            skill_id=skill_id,
            status="uninstalled",
            user_env_vars_enc=encrypt_json(
                cipher, {"NODE_OPTIONS": "--inspect"}, installs.USER_ENV_AAD
            ),
        )
    )
    await db_session.commit()
    await login_as(client, db_session, role="ai_committee")

    result = await toggle(client, skill_id, is_global=True)

    assert result.status_code == 200, result.text
    data = result.json()["data"]
    (skipped,) = data["skipped"]
    assert (skipped["bot_id"], skipped["bot_name"]) == (str(bot_id), bot_name)
    assert "不允许配置：NODE_OPTIONS" in skipped["reason"] and "--inspect" not in result.text
    # 一位排不上不影响别人。
    assert [item["bot_id"] for item in data["queued"]] == [str(other_id)]
    assert (await installed(db_session, bot_id, skill_id)).status == "uninstalled"
    assert (await installed(db_session, other_id, skill_id)).status == "installing"
