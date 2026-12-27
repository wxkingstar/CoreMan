"""技能的目录、安装行、账号池同时被两处改动：后到的按先到的结果办，不重复、不覆盖。"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, func, select, update

from coreman.core.bus import tasks
from coreman.core.db.models import (
    Bot,
    BotSkill,
    GlobalSkill,
    OutboxItem,
    PlatformApp,
    Skill,
    SkillApproval,
    SkillMcpAccount,
    SkillSource,
    Task,
    User,
    UserIdentity,
)
from coreman.core.errors import ApiError
from coreman.core.knowledge import global_skills, mcp_pool
from coreman.core.knowledge import installation as installs
from coreman.core.knowledge.catalog_sync import sync_catalog
from coreman.core.timeutils import utcnow
from tests.api.test_catalog_sync import CIPHER
from tests.api.test_global_skills import prepare
from tests.api.test_skill_mcp_pool import Upstream
from tests.integration.first_writer import meanwhile, uncommitted

REPO = "https://github.com/example/tools.git"


# ---- 目录同步 ----


def catalog(version: str) -> list[dict[str, Any]]:
    return [{"name": "query", "description": "data only", "version": version}]


async def sync(session, version):
    return await sync_catalog(
        session, source_key="tools", url=REPO, entries=catalog(version), cipher=CIPHER
    )


async def test_two_syncs_of_a_new_plugin_register_it_once(db_engine, db_session) -> None:
    db_session.add(SkillSource(key="tools", label="Tools", git_url=REPO))
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        assert (await sync(first, "1.0"))["created"] == 1
        late, waited = await meanwhile(db_engine, first, lambda s: sync(s, "2.0"))
    assert waited
    assert (late["created"], late["updated"]) == (0, 1)
    assert list(await db_session.scalars(select(Skill.version))) == ["2.0"]


async def test_sync_leaves_a_skill_that_is_being_deleted(db_engine, db_session) -> None:
    db_session.add(SkillSource(key="tools", label="Tools", git_url=REPO))
    await db_session.commit()
    await sync(db_session, "1.0")
    await db_session.commit()
    async with uncommitted(db_engine) as first:
        skill = await first.scalar(select(Skill))
        skill.deleted_at = utcnow()
        await first.flush()
        late, waited = await meanwhile(db_engine, first, lambda s: sync(s, "2.0"))
    assert waited
    assert (late["updated"], late["skipped"]) == (0, 1)
    assert await db_session.scalar(select(Skill.version)) == "1.0"


# ---- 全局技能 ----


async def make_global(session, monkeypatch):
    bot, _, skill, cipher, _ = await prepare(None, session, monkeypatch)
    manager = User(login_name="manager", display_name="管理员", role="ai_committee")
    session.add(manager)
    await session.flush()
    session.add(GlobalSkill(skill_id=skill.id, set_by=manager.id))
    await session.commit()
    return bot, skill, cipher, manager


async def install_by_hand(session, cipher, bot_id, skill_id) -> Task:
    """员工管理员手动安装：先锁员工，再排任务，与安装接口同一顺序。"""
    bot = await session.scalar(select(Bot).where(Bot.id == bot_id).with_for_update())
    skill = await session.get(Skill, skill_id)
    owner = await session.get(User, bot.created_by)
    inputs = await installs.input_snapshot(
        session, cipher, bot, skill, selected=[], source=None, values=None, requester=owner
    )
    inputs.update(reinstall_code=True, approved_databases=[], security_prompt=None)
    return await installs.queue(session, cipher, bot=bot, skill=skill, actor=owner, inputs=inputs)


@pytest.mark.parametrize("by_scheduler", [True, False], ids=["scheduler", "manager"])
async def test_global_install_yields_to_a_manual_one(
    db_engine, db_session, monkeypatch, by_scheduler
) -> None:
    """有人正给这个员工手动安装：定时补装跳过不等，管理员勾选全局等它提交；都不再排第二份。"""
    bot, skill, cipher, manager = await make_global(db_session, monkeypatch)

    async def spread(session) -> int:
        if by_scheduler:
            return await global_skills.sweep(session, cipher)
        queued, skipped = await global_skills.apply(
            session,
            cipher,
            await session.get(Skill, skill.id),
            await session.get(User, manager.id),
            retry_failed=True,
        )
        assert skipped == []
        return len(queued)

    async with uncommitted(db_engine) as first:
        manual = await install_by_hand(first, cipher, bot.id, skill.id)
        queued, waited = await meanwhile(db_engine, first, spread)
    assert (queued, waited) == (0, not by_scheduler)
    assert list(await db_session.scalars(select(Task.id))) == [manual.id]
    row = await db_session.get(BotSkill, (bot.id, skill.id))
    assert (row.install_task_id, row.installed_globally) == (manual.id, False)


async def test_ungloballing_keeps_a_prompt_being_saved(db_engine, db_session, monkeypatch) -> None:
    """取消全局要去掉技能带来的约束；同一刻有人在改员工的提示词，两边的改动都要留下。"""
    bot, skill, _, manager = await make_global(db_session, monkeypatch)
    # 原先经审批装上、带安全约束，后来改为公开并设为全局，重装还没成功。
    row = BotSkill(
        bot_id=bot.id,
        skill_id=skill.id,
        status="failed",
        installed_globally=True,
        installed_at=utcnow(),
        security_prompt="只读",
    )
    db_session.add(row)
    await db_session.flush()
    await installs.rebuild_prompt(db_session, bot)
    await db_session.commit()
    assert "只读" in bot.merged_system_prompt

    async with uncommitted(db_engine) as first:
        editing = await first.scalar(select(Bot).where(Bot.id == bot.id).with_for_update())
        editing.system_prompt = "你是新的销售"
        await installs.rebuild_prompt(first, editing)
        await first.flush()
        removed, waited = await meanwhile(
            db_engine,
            first,
            lambda s: global_skills.release(s, skill.id, manager, keep_installed=False),
        )
    assert waited and removed == [bot.id]
    await db_session.refresh(bot)
    await db_session.refresh(row)
    assert bot.merged_system_prompt == bot.system_prompt == "你是新的销售"
    assert (row.status, row.installed_globally) == ("uninstalled", False)


@pytest.mark.parametrize("keep", [False, True], ids=["uninstall", "keep"])
@pytest.mark.parametrize("written", [False, True], ids=["about-to-write", "written"])
async def test_ungloballing_while_an_install_finishes(
    db_engine, db_session, monkeypatch, written, keep
) -> None:
    """取消全局时有员工刚装完、正在收尾：等它收完再处理，不互相等到死锁，也不整批失败。"""
    bot, skill, cipher, manager = await make_global(db_session, monkeypatch)
    await install_by_hand(db_session, cipher, bot.id, skill.id)
    row = await db_session.get(BotSkill, (bot.id, skill.id))
    row.installed_globally = True
    await db_session.commit()

    async def finish(session) -> None:
        done = await session.get(BotSkill, (bot.id, skill.id))
        done.status, done.install_task_id = "installed", None
        await session.flush()

    async with uncommitted(db_engine) as first:
        # 与安装收尾同一顺序：先锁员工，再写安装行。
        await first.scalar(select(Bot).where(Bot.id == bot.id).with_for_update())
        if written:
            await finish(first)
        removed, waited = await meanwhile(
            db_engine,
            first,
            lambda s: global_skills.release(s, skill.id, manager, keep_installed=keep),
            None if written else finish,
        )
    assert waited and removed == ([] if keep else [bot.id])
    await db_session.refresh(row)
    assert (row.status, row.installed_globally) == ("installed" if keep else "uninstalled", False)


# ---- 安装任务与审批通知 ----


async def approval(session, bot, skill) -> SkillApproval:
    row = SkillApproval(
        bot_id=bot.id,
        skill_id=skill.id,
        requested_databases=[],
        requested_security_prompt="",
        skill_revision=skill.revision,
        request_inputs_enc="unused",
        requested_by=bot.created_by,
    )
    session.add(row)
    await session.flush()
    return row


async def test_one_approval_installs_once(db_session, monkeypatch) -> None:
    bot, other, skill, cipher, _ = await prepare(None, db_session, monkeypatch)
    other.relay_server_id = bot.relay_server_id
    owner = await db_session.get(User, bot.created_by)

    async def install(target, granted) -> Task:
        return await installs.queue(
            db_session, cipher, bot=target, skill=skill, actor=owner, inputs={}, approval=granted
        )

    granted = await approval(db_session, bot, skill)
    first = await install(bot, granted)
    # 上一次已经收尾，行上看不出它装过：同一张审批仍只算一次。
    await tasks.finish(db_session, first.id, status="failed", bot_id=bot.id)
    await db_session.commit()
    with pytest.raises(ApiError, match="此审批已提交安装"):
        await install(bot, granted)
    # 换一个员工、或同一员工重新批过一次，都照常装。
    second = await install(other, await approval(db_session, other, skill))
    granted.status = "approved"
    third = await install(bot, await approval(db_session, bot, skill))
    await db_session.commit()
    assert set(await db_session.scalars(select(Task.id))) == {first.id, second.id, third.id}


async def test_each_reviewer_is_told_once_per_request(db_session, monkeypatch) -> None:
    bot, other, skill, cipher, _ = await prepare(None, db_session, monkeypatch)
    reviewers = [
        User(login_name=name, display_name=name, role="ai_committee") for name in ("alice", "bob")
    ]
    db_session.add_all(reviewers)
    await db_session.flush()
    db_session.add_all(
        [
            *(
                UserIdentity(user_id=u.id, platform="wecom", platform_user_id=f"wx-{u.login_name}")
                for u in reviewers
            ),
            PlatformApp(
                platform="wecom",
                name="Notify",
                capabilities=["notify"],
                corp_id="ww1",
                app_id="1000001",
                secret_enc=cipher.encrypt("synthetic-secret", "platform_apps.secret_enc"),
            ),
        ]
    )
    mine, others = [await approval(db_session, b, skill) for b in (bot, other)]
    await installs.notify_approvers(db_session, bot, skill, mine)
    await installs.notify_approvers(db_session, bot, skill, mine)
    await installs.notify_approvers(db_session, other, skill, others)
    # 被驳回后重新申请是另一件事，要再通知一遍。
    mine.status = "rejected"
    again = await approval(db_session, bot, skill)
    await installs.notify_approvers(db_session, bot, skill, again)
    told = Counter(
        (item.target["skill_approval_id"], item.target["platform_user_id"])
        for item in await db_session.scalars(select(OutboxItem))
    )
    assert told == {
        (str(request.id), who): 1
        for request in (mine, others, again)
        for who in ("wx-alice", "wx-bob")
    }


async def test_uninstalling_withdraws_the_pending_request(db_session, monkeypatch) -> None:
    """等审批时卸载：申请一并撤回，不会之后被批准又装回来；别的员工的申请不受影响。"""
    bot, other, skill, _, _ = await prepare(None, db_session, monkeypatch)
    mine, others = [await approval(db_session, b, skill) for b in (bot, other)]
    row = BotSkill(bot_id=bot.id, skill_id=skill.id, status="pending_approval")
    db_session.add(row)
    await db_session.flush()
    await installs.uninstall(db_session, bot, row, await db_session.get(User, bot.created_by))
    await db_session.commit()
    for changed in (mine, others, row):
        await db_session.refresh(changed)
    assert (mine.status, mine.reviewed_by) == ("withdrawn", bot.created_by)
    assert (others.status, row.status) == ("pending", "uninstalled")


async def test_recovery_skips_a_bot_being_reinstalled(db_engine, db_session, monkeypatch) -> None:
    """上次安装中断还没收尾，管理员正重新安装：恢复巡检不等，也不把新的这次标成失败。"""
    bot, _, skill, cipher, _ = await prepare(None, db_session, monkeypatch)
    lost = await install_by_hand(db_session, cipher, bot.id, skill.id)
    await tasks.finish(db_session, lost.id, status="failed", bot_id=bot.id)
    await db_session.commit()

    async with uncommitted(db_engine) as first:
        again = await install_by_hand(first, cipher, bot.id, skill.id)
        recovered, waited = await meanwhile(
            db_engine, first, lambda s: installs.recover_installations(s, utcnow())
        )
    assert (recovered, waited) == (0, False)
    row = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
    assert (row.status, row.install_task_id, row.install_failures) == ("installing", again.id, 0)


async def test_recovery_touches_only_the_interrupted_install(db_session, monkeypatch) -> None:
    """同一员工一个技能装到一半断了，另一个正在装、还有一个早已装好：只收尾断掉的那个。"""
    bot, _, lost, cipher, _ = await prepare(None, db_session, monkeypatch)
    running, done = [
        Skill(name=name, source_id=lost.source_id, enabled=True) for name in ("running", "done")
    ]
    db_session.add_all([running, done])
    await db_session.commit()
    rows = {}
    for skill in (lost, running, done):
        task = await install_by_hand(db_session, cipher, bot.id, skill.id)
        rows[skill.name] = await db_session.get(BotSkill, (bot.id, skill.id))
        if skill is not running:
            await tasks.finish(db_session, task.id, status="failed", bot_id=bot.id)
    rows["done"].status = "installed"
    await db_session.commit()
    assert await installs.recover_installations(db_session, utcnow()) == 1
    await db_session.commit()
    assert {name: (row.status, row.install_failures) for name, row in rows.items()} == {
        "file-share": ("failed", 1),
        "running": ("installing", 0),
        "done": ("installed", 0),
    }


# ---- 账号池记账 ----

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


async def pool_account(session, monkeypatch):
    _, _, skill, cipher, _ = await prepare(None, session, monkeypatch)
    skill.install_type = "mcp"
    skill.mcp_config_enc = cipher.encrypt(
        '{"type": "http", "url": "https://mcp.example.com/mcp"}', installs.MCP_AAD
    )
    credentials = {
        "client_id": "client-1",
        "client_secret": "secret-1",
        "access_token": "A",
        "refresh_token": "r-A",
        "token_endpoint": "https://auth.example.com/token",
        "expires_at": (NOW + timedelta(days=30)).timestamp(),
    }
    account = SkillMcpAccount(
        skill_id=skill.id,
        label="设计",
        credentials_enc=mcp_pool.seal(cipher, credentials),
        authorized_by=await session.scalar(select(User.id).limit(1)),
        authorized_at=NOW,
    )
    session.add(account)
    await session.commit()
    monkeypatch.setattr(mcp_pool, "utcnow", lambda: NOW)
    return skill, cipher, account


async def call_while(db_engine, monkeypatch, skill, cipher, change, answer=None):
    """调用已到上游、还没记账时，另一处把 `change` 写在同一个账号上未提交；返回调用结果。"""
    upstream = Upstream()
    pending = [change]
    async with uncommitted(db_engine) as first:

        async def handler(request: httpx.Request) -> httpx.Response:
            if b'"tools/call"' not in request.content or not pending:
                return upstream(request)
            await first.execute(pending.pop())
            return answer() if answer else upstream(request)

        monkeypatch.setattr(mcp_pool, "transport_factory", lambda: httpx.MockTransport(handler))
        mcp_pool.reset_cache()
        try:
            return await meanwhile(
                db_engine,
                first,
                lambda s: mcp_pool.call(s, cipher, skill, 1, "tools/call", {"name": "render"}),
            )
        finally:
            mcp_pool.reset_cache()


async def test_rejected_call_uses_the_token_just_renewed_elsewhere(
    db_engine, db_session, monkeypatch
) -> None:
    """令牌被拒时另一处刚换好新的：直接用新的，再续一次会把它作废。"""
    skill, cipher, account = await pool_account(db_session, monkeypatch)
    renewed = mcp_pool.unseal(cipher, account) | {"access_token": "B", "refresh_token": "r-B"}
    reply, waited = await call_while(
        db_engine,
        monkeypatch,
        skill,
        cipher,
        update(SkillMcpAccount).values(credentials_enc=mcp_pool.seal(cipher, renewed)),
        lambda: httpx.Response(401),
    )
    assert waited
    assert reply["result"]["content"][0]["text"] == "design via B"
    await db_session.refresh(account)
    assert mcp_pool.unseal(cipher, account)["access_token"] == "B"


@pytest.mark.parametrize("limited", [False, True], ids=["used", "limited"])
async def test_two_calls_on_one_account_are_both_counted(
    db_engine, db_session, monkeypatch, limited
) -> None:
    skill, cipher, account = await pool_account(db_session, monkeypatch)
    counted = (
        {"limited_count": 3, "last_limited_at": NOW}
        if limited
        else {"usage_count": 5, "usage_day": NOW.date()}
    )
    _, waited = await call_while(
        db_engine,
        monkeypatch,
        skill,
        cipher,
        update(SkillMcpAccount).values(**counted),
        (lambda: httpx.Response(429)) if limited else None,
    )
    assert waited
    await db_session.refresh(account)
    assert (account.usage_count, account.limited_count) == ((0, 4) if limited else (6, 0))


@pytest.mark.parametrize("status", [200, 429, 500], ids=["used", "limited", "broken"])
async def test_account_removed_mid_call_does_not_break_the_call(
    db_engine, db_session, monkeypatch, status
) -> None:
    """管理员删掉账号时有调用正在用它：调用照常拿到结果或一句说明，不因记不上账而报错。"""
    skill, cipher, _ = await pool_account(db_session, monkeypatch)
    reply, waited = await call_while(
        db_engine,
        monkeypatch,
        skill,
        cipher,
        delete(SkillMcpAccount),
        None if status == 200 else lambda: httpx.Response(status),
    )
    assert waited
    if status == 200:
        assert reply["result"]["content"][0]["text"] == "design via A"
    elif status == 429:
        assert reply["result"]["isError"] is True
    else:
        assert "HTTP 500" in reply["error"]["message"]
    assert await db_session.scalar(select(func.count()).select_from(SkillMcpAccount)) == 0
