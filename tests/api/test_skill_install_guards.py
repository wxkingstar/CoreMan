"""技能安装任务开跑时的复查：排队期间审批、来源、目标或令牌归属变了就不装，也不联系运行时节点。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest

from coreman.core.bots.secrets import encrypt_json
from coreman.core.db.models import (
    Bot,
    BotSkill,
    Skill,
    SkillApproval,
    SkillSource,
    Task,
    User,
)
from coreman.core.knowledge import installation as installs
from coreman.core.knowledge.git_auth import SOURCE_TOKEN_AAD
from coreman.core.timeutils import utcnow
from coreman.runtime.worker import skill_install
from tests.api.conftest import login_as
from tests.api.test_bot_skills import execute, prepare
from tests.fakes.runtime_node import add_node_relay
from tests.integration.assistant_helpers import seed_standard

REPOSITORY = "https://github.com/example/skills.git"
ANOTHER = "https://git.example.com/demo/tools.git"
SAME_HOST = "https://github.com/demo/tools.git"  # 同一个托管站，别人的仓库
APPROVAL_INVALID = "内部技能审批已失效，或与本次安装的数据库、安全提示不一致"
TARGET_CHANGED = "技能来源、机器人所属实例或工作目录在提交后发生了变化"
ACTOR_MISMATCH = "执行人与提交人不一致"
ENV_CONFLICT = "与该机器人已安装技能的环境变量同名但取值不同"
TOKEN_ELSEWHERE = "技能仓库与来源仓库不一致，不能使用来源的访问令牌"


@pytest.fixture
def node(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """运行时节点收到的安装请求。"""
    calls: list[dict[str, Any]] = []

    async def agent(relay, cipher, operation, payload):  # type: ignore[no-untyped-def]
        calls.append(payload)
        return {"success": True}

    monkeypatch.setattr(skill_install, "call_agent", agent)
    return calls


async def submit(client, bot_id: uuid.UUID, skill_id: uuid.UUID, api_key: str = "secret") -> int:  # type: ignore[no-untyped-def]
    result = await client.post(
        f"/api/admin/bots/{bot_id}/skills/{skill_id}/install",
        json={"user_env_vars": {"API_KEY": api_key}},
    )
    assert result.status_code == 200, result.text
    return int(result.json()["data"]["task_id"])


async def assert_refused(  # type: ignore[no-untyped-def]
    db_session, task: Task, skill_id: uuid.UUID, reason: str
) -> None:
    """没装上，而且说清楚是哪一条不满足、远端什么都没做。"""
    expected = f"安装未执行：{reason}，请处理后重新提交。"
    assert (task.status, task.error_message) == ("failed", expected)
    row = await db_session.get(BotSkill, (task.bot_id, skill_id), populate_existing=True)
    assert (row.status, row.error_message, row.installed_at) == ("failed", expected, None)


@dataclass
class Approved:
    """一次已批准、安装任务还在排队的内部技能申请。"""

    bot: Bot
    skill: Skill
    approval: SkillApproval
    reviewer: User
    task: Task
    cipher: Any


async def approved(client, db_session) -> Approved:  # type: ignore[no-untyped-def]
    bot, skill, cipher = await prepare(client, db_session, internal=True)
    result = await client.post(
        f"/api/admin/bots/{bot.id}/skills/{skill.id}/install",
        json={"selected_env_groups": ["erp"], "user_env_vars": {"API_KEY": "secret"}},
    )
    assert result.status_code == 200, result.text
    approval_id = uuid.UUID(result.json()["data"]["approval"]["id"])
    reviewer = await login_as(client, db_session, role="ai_committee")
    result = await client.post(
        f"/api/admin/skill-approvals/{approval_id}/review",
        json={"decision": "approve", "approved_databases": ["erp"]},
        headers={"If-Match": "1"},
    )
    assert result.status_code == 200, result.text
    approval = await db_session.get(SkillApproval, approval_id, populate_existing=True)
    task = await db_session.get(Task, result.json()["data"]["task_id"])
    return Approved(bot, skill, approval, reviewer, task, cipher)


@pytest.mark.parametrize(
    "change",
    [
        "withdrawn",
        "smaller_scope",
        "other_policy",
        "reviewer_left_the_committee",
        "reviewed_by_someone_else",
        "another_revision",
        "for_another_employee",
        "for_another_skill",
    ],
)
async def test_an_approval_that_no_longer_covers_the_install_stops_it(
    client, db_session, db_engine, node, change: str
) -> None:  # type: ignore[no-untyped-def]
    """批准到开装之间：审批撤销、范围或安全约束不一致、审批人已不在委员会，都不装。"""
    queued = await approved(client, db_session)
    approval = queued.approval
    if change == "withdrawn":
        approval.status = "withdrawn"
    elif change == "smaller_scope":
        approval.approved_databases = []
    elif change == "other_policy":
        approval.approved_security_prompt = "Only orders table"
    elif change == "reviewer_left_the_committee":
        queued.reviewer.role = "member"
    elif change == "reviewed_by_someone_else":
        approval.reviewed_by = queued.bot.created_by
    elif change == "another_revision":
        approval.skill_revision += 1
    elif change == "for_another_employee":
        approval.bot_id = (await seed_standard(db_session)).id
    else:
        another = Skill(name="another", source_id=queued.skill.source_id, enabled=True)
        db_session.add(another)
        await db_session.flush()
        approval.skill_id = another.id
    await db_session.commit()
    task = await execute(db_session, db_engine, queued.task.id)
    await assert_refused(db_session, task, queued.skill.id, APPROVAL_INVALID)
    assert node == []


@pytest.mark.parametrize("change", ["approver", "approved_at"])
async def test_a_reinstall_after_moving_needs_the_approval_still_in_force(
    client, db_session, db_engine, node, change: str
) -> None:  # type: ignore[no-untyped-def]
    """换机重装沿用当时生效的批准：排队期间已换成另一次批准的，这次重装不算数。"""
    queued = await approved(client, db_session)
    task = await execute(db_session, db_engine, queued.task.id)
    assert task.status == "succeeded", task.error_message
    owner = await db_session.get(User, queued.bot.created_by)
    row = await db_session.get(BotSkill, (queued.bot.id, queued.skill.id), populate_existing=True)
    await installs.reinstall_after_switch(
        db_session, queued.cipher, bot=queued.bot, rows=[row], actor=owner
    )
    assert row.status == "installing"
    if change == "approver":
        row.approved_by = owner.id
    else:
        row.approved_at += timedelta(minutes=5)
    await db_session.commit()
    task = await execute(db_session, db_engine, row.install_task_id)
    assert task.status == "failed" and APPROVAL_INVALID in task.error_message
    assert len(node) == 1  # 只有第一次安装


async def test_an_install_run_as_someone_else_is_refused(
    client, db_session, db_engine, node
) -> None:  # type: ignore[no-untyped-def]
    bot, skill, _ = await prepare(client, db_session)
    task = await db_session.get(Task, await submit(client, bot.id, skill.id))
    task.user_id = (await login_as(client, db_session, role="ai_committee")).id
    await db_session.commit()
    task = await execute(db_session, db_engine, task.id)
    await assert_refused(db_session, task, skill.id, ACTOR_MISMATCH)
    assert node == []


@pytest.mark.parametrize("change", ["source", "runtime", "working_dir"])
async def test_an_install_whose_target_changed_while_queued_is_refused(
    client, db_session, db_engine, node, change: str
) -> None:  # type: ignore[no-untyped-def]
    """提交时看到的来源仓库、运行时、工作目录，和开装时的不是同一个：不装，请人重新提交。"""
    bot, skill, _ = await prepare(client, db_session)
    task_id = await submit(client, bot.id, skill.id)
    bot = await db_session.get(Bot, bot.id, populate_existing=True)
    if change == "source":
        source = await db_session.get(SkillSource, skill.source_id)
        source.git_url = ANOTHER
    elif change == "runtime":
        bot.relay_server_id = (await add_node_relay(db_session, name="target")).id
    else:
        bot.working_dir = "/data/skills/moved"
    await db_session.commit()
    task = await execute(db_session, db_engine, task_id)
    await assert_refused(db_session, task, skill.id, TARGET_CHANGED)
    assert node == []


async def test_same_variable_with_another_value_is_not_installed_next_to_it(
    client, db_session, db_engine, node
) -> None:  # type: ignore[no-untyped-def]
    """两个技能都要 API_KEY、值不同：后一个不装，已装的照常可用。

    值相同、或前一个已经卸载，就能装；同一个技能换新值重装也不算和自己冲突；
    别的员工装的同名变量是另一份环境，不相干。
    """
    bot, first, cipher = await prepare(client, db_session)
    second = Skill(
        name="report",
        source_id=first.source_id,
        enabled=True,
        user_env_vars={"API_KEY": {"required": True}},
    )
    unrelated = Skill(name="charts", source_id=first.source_id, enabled=True)
    colleague = await seed_standard(db_session)
    db_session.add_all([second, unrelated])
    await db_session.flush()

    def already_installed(owner: Bot, skill: Skill, env: dict[str, str]) -> BotSkill:
        return BotSkill(
            bot_id=owner.id,
            skill_id=skill.id,
            status="installed",
            installed_at=utcnow(),
            effective_env_enc=encrypt_json(cipher, env, installs.EFFECTIVE_AAD),
        )

    # 冲突的那个不是唯一装着的技能；同事也装了 `query`，用的是他自己的值。
    db_session.add(already_installed(bot, unrelated, {"CHART_THEME": "dark"}))
    db_session.add(already_installed(colleague, first, {"API_KEY": "theirs"}))
    await db_session.commit()
    bot_id, first_id, second_id = bot.id, first.id, second.id

    async def install(skill_id: uuid.UUID, api_key: str) -> Task:
        task_id = await submit(client, bot_id, skill_id, api_key)
        return await execute(db_session, db_engine, task_id)

    async def in_effect() -> str:
        current = await db_session.get(Bot, bot_id, populate_existing=True)
        return (await installs.effective_env(db_session, cipher, current))["API_KEY"]

    assert (await install(first_id, "one")).status == "succeeded"
    assert (await install(first_id, "two")).status == "succeeded"
    installed = len(node)
    await assert_refused(db_session, await install(second_id, "three"), second_id, ENV_CONFLICT)
    assert len(node) == installed and await in_effect() == "two"

    assert (await install(second_id, "two")).status == "succeeded"
    path = f"/api/admin/bots/{bot_id}/skills/{first_id}"
    row = await db_session.get(BotSkill, (bot_id, first_id), populate_existing=True)
    removed = await client.delete(path, headers={"If-Match": str(row.revision)})
    assert removed.status_code == 200, removed.text
    db_session.expire_all()
    task = await install(second_id, "three")
    assert task.status == "succeeded", task.error_message
    assert await in_effect() == "three"


async def with_token(db_session, cipher, skill: Skill, *, git_url: str | None) -> None:  # type: ignore[no-untyped-def]
    source = await db_session.get(SkillSource, skill.source_id)
    source.git_url = git_url
    source.access_token_enc = cipher.encrypt("synthetic-source-token", SOURCE_TOKEN_AAD)


@pytest.mark.parametrize(
    ("source_url", "url"), [(REPOSITORY, ANOTHER), (REPOSITORY, SAME_HOST), (None, ANOTHER)]
)
async def test_a_source_token_is_not_sent_to_another_repository(
    client, db_session, db_engine, node, source_url: str | None, url: str
) -> None:  # type: ignore[no-untyped-def]
    """来源的访问令牌只用于来源自己的仓库：技能另指了一个仓库地址时，不带着它去装。"""
    bot, skill, cipher = await prepare(client, db_session)
    await with_token(db_session, cipher, skill, git_url=source_url)
    skill.external_repo_url = url
    await db_session.commit()
    task = await execute(db_session, db_engine, await submit(client, bot.id, skill.id))
    await assert_refused(db_session, task, skill.id, TOKEN_ELSEWHERE)
    assert node == []


async def test_the_same_repository_written_as_ssh_still_gets_the_token(
    client, db_session, db_engine, node
) -> None:  # type: ignore[no-untyped-def]
    bot, skill, cipher = await prepare(client, db_session)
    await with_token(db_session, cipher, skill, git_url=REPOSITORY)
    skill.external_repo_url = "git@github.com:example/skills.git"
    await db_session.commit()
    task = await execute(db_session, db_engine, await submit(client, bot.id, skill.id))
    assert task.status == "succeeded", task.error_message
    [sent] = node
    assert sent["git_url"] == REPOSITORY
    assert sent["git_access_token"] == "synthetic-source-token"


async def test_another_repository_is_installed_when_the_source_has_no_token(
    client, db_session, db_engine, node
) -> None:  # type: ignore[no-untyped-def]
    bot, skill, _ = await prepare(client, db_session)
    skill.external_repo_url = ANOTHER
    await db_session.commit()
    task = await execute(db_session, db_engine, await submit(client, bot.id, skill.id))
    assert task.status == "succeeded", task.error_message
    [sent] = node
    assert sent["git_url"] == ANOTHER and "git_access_token" not in sent
