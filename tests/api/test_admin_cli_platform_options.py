"""管理命令：接口调用方只改给出的字段、收回权限真的收回；任务列表与审计的每个筛选条件都生效。"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    ApiClient,
    AuditLog,
    Bot,
    BusinessSystem,
    SystemCatalog,
    User,
    WorkTask,
)
from coreman.core.systems_catalog.compiler import compile_spec
from tests.api.conftest import MASTER_KEY
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.fakes.business_system import BASE_URL, SPEC_URL, extended_spec
from tests.integration.worker_helpers import seed_bot

SECRET = "synthetic-client-secret-0123456789abcdef"


async def _proxied_system(session: AsyncSession) -> None:
    """一个经平台代理的业务系统，目录按契约编译：读、写、资金类操作都有。"""
    session.add(
        BusinessSystem(
            key="stock",
            name="库存",
            base_url=BASE_URL,
            openapi_url=SPEC_URL,
            token_delivery="proxy",
        )
    )
    await session.flush()
    session.add(
        SystemCatalog(
            system_key="stock",
            spec_url=SPEC_URL,
            spec_sha256="cli-platform-options",
            status="ok",
            compiled=compile_spec(extended_spec(), spec_url=SPEC_URL, base_url=BASE_URL).compiled,
        )
    )
    await session.commit()


async def _second_bot(session: AsyncSession, first: Bot) -> Bot:
    bot = Bot(
        bot_key="support_bot",
        platform="wecom",
        name="客服",
        created_by=first.created_by,
        relay_server_id=first.relay_server_id,
        model=first.model,
        working_dir="/data/skills/support_bot",
        credentials_enc=first.credentials_enc,
    )
    session.add(bot)
    await session.commit()
    return bot


async def _state(session: AsyncSession) -> dict[str, Any]:
    row = await session.get(ApiClient, "demo-app", populate_existing=True)
    assert row is not None
    return {
        "name": row.name,
        "scopes": row.scopes,
        "bot_ids": row.bot_ids,
        "silent_writes": row.silent_writes,
        "task_creator_ids": row.task_creator_ids,
        "enabled": row.enabled,
    }


async def _client(cli, session: AsyncSession, tmp_path) -> tuple[Bot, User]:  # type: ignore[no-untyped-def]  # noqa: F811
    """用命令建一个各字段都有值、已停用的调用方。"""
    bot, _, _ = await seed_bot(session)
    alice = await add_user(session, "alice")
    await add_user(session, "ops", "platform_admin")
    await _proxied_system(session)
    secret = tmp_path / "secret.txt"
    secret.write_text(SECRET + "\n", encoding="utf-8")
    code, out, err = await cli(
        "clients", "create", "demo-app", "--name", "演示", "--scope", "tasks",
        "--scope", "work_tasks", "--bot", "sales_bot", "--silent-write", "stock.createDraft",
        "--task-creator", "alice", "--secret-file", str(secret), "--disabled", "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    assert SECRET in out
    return bot, alice


async def test_created_client_has_everything_given_on_the_command_line(
    cli,  # noqa: F811
    db_session,
    tmp_path,
):
    bot, alice = await _client(cli, db_session, tmp_path)
    assert await _state(db_session) == {
        "name": "演示",
        "scopes": ["tasks", "work_tasks"],
        "bot_ids": [bot.id],
        "silent_writes": ["stock.createDraft"],
        "task_creator_ids": [alice.id],
        "enabled": False,
    }
    row = await db_session.get(ApiClient, "demo-app")
    # 密钥取自文件（去掉末尾换行），库里只有密文。
    assert SECRET not in row.secret_enc
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    assert cipher.decrypt(row.secret_enc, "api_clients.secret_enc") == SECRET


async def test_renaming_a_stopped_client_does_not_reopen_it(cli, db_session, tmp_path):  # noqa: F811
    """接口把没收到的启用状态当启用、接口组当清空：命令要把没提到的字段原样带回去。"""
    await _client(cli, db_session, tmp_path)
    before = await _state(db_session)
    code, _, err = await cli("clients", "set", "demo-app", "--name", "新名", "--as", "ops")
    assert code == 0, err
    assert await _state(db_session) == {**before, "name": "新名"}


async def test_taking_back_client_permissions_really_clears_them(cli, db_session, tmp_path):  # noqa: F811
    bot, _ = await _client(cli, db_session, tmp_path)
    support = await _second_bot(db_session, bot)
    bob = await add_user(db_session, "bob")
    expected = await _state(db_session)
    # 给出名单是整体替换，--no-… 是清空；每一步都只动这一项。
    for options, change in (
        (("--bot", "support_bot"), {"bot_ids": [support.id]}),
        (("--silent-write", "stock.refundSupplier"), {"silent_writes": ["stock.refundSupplier"]}),
        (("--task-creator", "bob"), {"task_creator_ids": [bob.id]}),
        (("--no-silent-write",), {"silent_writes": []}),
        (("--no-bot",), {"bot_ids": []}),
        (("--no-scope",), {"scopes": []}),
        (("--no-task-creator",), {"task_creator_ids": []}),
    ):
        code, out, err = await cli("clients", "set", "demo-app", *options, "--as", "ops")
        assert code == 0, err
        expected |= change
        assert await _state(db_session) == expected, options
        assert next(iter(change)) in out
    audits = (
        await db_session.scalars(
            select(AuditLog.diff)
            .where(AuditLog.action == "api_client.update")
            .order_by(AuditLog.id)
        )
    ).all()
    assert {"silent_writes": {"before": ["stock.refundSupplier"], "after": []}} in audits


async def test_silent_write_options_list_only_operations_that_change_data(cli, db_session):  # noqa: F811
    await add_user(db_session, "ops", "platform_admin")
    await _proxied_system(db_session)
    code, out, err = await cli("clients", "silent-write-options", "--as", "ops")
    assert code == 0, err
    lines = [line for line in out.splitlines() if "stock.createDraft" in line]
    assert len(lines) == 1, out
    assert "库存" in lines[0] and "write" in lines[0]
    assert "POST /api/stock/documents" in lines[0]
    assert "stock.listDocuments" not in out


async def _codes(cli, *options: str) -> list[str]:  # type: ignore[no-untyped-def]  # noqa: F811
    code, out, err = await cli("tasks", "list", *options, "--json", "--as", "alice")
    assert code == 0, err
    return [item["code"] for item in json.loads(out)["items"]]


async def _tasks(session: AsyncSession) -> WorkTask:
    """五件任务（编号从旧到新），返回第二件。"""
    bot, _, _ = await seed_bot(session)
    await add_user(session, "alice")

    def task(code: str, status: str, chat_id: str, **values: Any) -> WorkTask:
        return WorkTask(
            code=code, title=code, status=status, platform="feishu", chat_id=chat_id, **values
        )

    first = task("T-101", "todo", "oc_a", summary="整理上周的周报")
    second = task("T-102", "done", "oc_b", summary="整理合同")
    session.add_all([first, second])
    await session.flush()
    session.add_all(
        [
            task("T-103", "done", "oc_a", assignee_bot_id=bot.id),
            # 自动记下的接口任务、拆出来的步骤：平时不列。
            task("T-104", "in_progress", "oc_a", source="api", origin_ref="api:1"),
            task("T-105", "todo", "oc_a", parent_id=first.id, root_id=first.id, depth=1),
        ]
    )
    await session.commit()
    return second


async def test_task_list_hides_steps_and_records_unless_asked(cli, db_session):  # noqa: F811
    await _tasks(db_session)
    assert await _codes(cli) == ["T-103", "T-102", "T-101"]
    assert await _codes(cli, "--records") == ["T-104", "T-103", "T-102", "T-101"]
    assert await _codes(cli, "--all") == ["T-105", "T-103", "T-102", "T-101"]


async def test_task_list_narrows_by_every_filter(cli, db_session):  # noqa: F811
    second = await _tasks(db_session)
    assert await _codes(cli, "--chat-id", "oc_a") == ["T-103", "T-101"]
    assert await _codes(cli, "--unfinished") == ["T-101"]
    assert await _codes(cli, "--keyword", "整理") == ["T-102", "T-101"]
    assert await _codes(cli, "--bot", "sales_bot") == ["T-103"]
    assert await _codes(cli, "--before-id", str(second.id)) == ["T-101"]
    # 条件可以叠加：某个群里没做完的。
    assert await _codes(cli, "--chat-id", "oc_a", "--unfinished", "--records") == ["T-104", "T-101"]


async def test_task_update_refuses_contradicting_options(cli, db_session):  # noqa: F811
    alice = await add_user(db_session, "alice")
    bob = await add_user(db_session, "bob")
    due = datetime(2099, 1, 1, tzinfo=UTC)
    row = WorkTask(
        code="T-201",
        title="整理名单",
        status="todo",
        source="web",
        requester_user_id=alice.id,
        principal_user_id=alice.id,
        reviewer_user_id=bob.id,
        due_at=due,
    )
    db_session.add(row)
    await db_session.commit()

    async def update(*options: str) -> tuple[int, str]:
        code, _, err = await cli("tasks", "update", "T-201", *options, "--as", "alice")
        await db_session.refresh(row)
        return code, err

    code, err = await update("--due", "2099-02-01T00:00:00+00:00", "--no-due")
    assert code == 1 and "--due 和 --no-due 只能给一个" in err
    code, err = await update("--reviewer", "alice", "--no-reviewer")
    assert code == 1 and "--reviewer 和 --no-reviewer 只能给一个" in err
    assert (row.due_at, row.reviewer_user_id) == (due, bob.id)

    code, err = await update("--no-reviewer")
    assert code == 0, err
    assert (row.due_at, row.reviewer_user_id) == (due, None)
    code, err = await update("--no-due")
    assert code == 0, err
    assert row.due_at is None
    code, err = await update("--reviewer", "bob")
    assert code == 0, err
    assert row.reviewer_user_id == bob.id


async def test_audit_filters_by_target_and_time(cli, db_session):  # noqa: F811
    await add_user(db_session, "ops", "platform_admin")

    def entry(action: str, target: tuple[str, str], day: int) -> AuditLog:
        return AuditLog(
            actor_login="ops",
            action=action,
            target_type=target[0],
            target_id=target[1],
            created_at=datetime(2026, 1, day, 12, tzinfo=UTC),
        )

    db_session.add_all(
        [
            entry("demo.one", ("bot", "b-1"), 10),
            entry("demo.two", ("bot", "b-2"), 20),
            entry("demo.three", ("skill_config", "b-1"), 30),
        ]
    )
    await db_session.commit()

    async def actions(*options: str) -> list[str]:
        code, out, err = await cli(
            "audit", "list", "--action", "demo.", *options, "--json", "--as", "ops"
        )
        assert code == 0, err
        return [row["action"] for row in json.loads(out)]

    assert await actions() == ["demo.three", "demo.two", "demo.one"]
    assert await actions("--target-type", "bot") == ["demo.two", "demo.one"]
    assert await actions("--target-id", "b-1") == ["demo.three", "demo.one"]
    assert await actions("--since", "2026-01-15T00:00:00Z") == ["demo.three", "demo.two"]
    # 带时区的时间按它自己的时区算：北京时间 20 日 20:30 是 UTC 12:30。
    assert await actions("--until", "2026-01-20T20:30:00+08:00") == ["demo.two", "demo.one"]
    assert await actions(
        "--target-type", "bot", "--since", "2026-01-15T00:00:00Z", "--until", "2026-01-25T00:00:00Z"
    ) == ["demo.two"]


async def test_whoami_shows_the_member_and_role(cli, db_session):  # noqa: F811
    await add_user(db_session, "carol", "ai_committee", display_name="卡罗尔")
    code, out, err = await cli("whoami", "--as", "carol")
    assert code == 0, err
    assert "carol" in out and "卡罗尔" in out and "ai_committee" in out
    code, out, _ = await cli("whoami", "--json", "--as", "carol")
    assert code == 0 and json.loads(out)["login_name"] == "carol"
