"""管理命令：任务详情看得全要批准的方案、转交与开工的选项都传到、逐条答复不串位、附件原样收发。"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.cli import main
from coreman.core.config import reset_settings_cache
from coreman.core.db.models import (
    Bot,
    Task,
    User,
    UserIdentity,
    WorkTask,
    WorkTaskAttachment,
    WorkTaskEvent,
    WorkTaskRun,
)
from coreman.core.timeutils import utcnow
from coreman.core.work_tasks import aftercare, approval, merge_review, service
from tests.api import test_systems_write_confirm as write_confirm
from tests.api.test_admin_cli import add_user
from tests.api.test_systems_approved_writes import CANCEL, NOTE_ARGS, PLAN, _ready, _request, listed
from tests.integration.test_work_task_approval import _ends
from tests.integration.test_work_task_progress import _setup as lead_setup
from tests.integration.test_work_task_progress import _tool
from tests.integration.worker_helpers import seed_bot

fake = write_confirm.fake


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    """同 test_admin_cli：在另一个线程里跑命令，返回退出码与输出。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def _feishu_bot(session: AsyncSession) -> Bot:
    bot, _, _ = await seed_bot(session)
    bot.platform = "feishu"
    await session.commit()
    return bot


async def _asker(session: AsyncSession, login: str = "alice") -> User:
    """有飞书身份的成员：AI 员工能以他的身份开工。"""
    user = await add_user(session, login)
    session.add(UserIdentity(user_id=user.id, platform="feishu", platform_user_id=f"ou_{login}"))
    await session.commit()
    return user


async def _saved(session: AsyncSession, *rows: WorkTask) -> None:
    session.add_all(rows)
    await session.flush()
    for row in rows:
        row.root_id = row.root_id or row.id
    await session.commit()


# ---- 详情 ----


async def test_approval_shows_the_whole_plan_and_every_listed_write(
    cli, client, app, db_session, fake
):
    """人在命令行里看着它决定批不批：做什么、影响、怎么回滚、要写哪几条，一项都不能少。"""
    bot, user, turn, row = await _ready(client, app, db_session)
    asked = await _request(db_session, bot, turn, row, [listed("SKU-1"), {**CANCEL, **NOTE_ARGS}])
    assert asked.get("ok"), asked
    await _ends(db_session, row, bot, turn, f"{row.code} 待确认：补草稿单")
    plan = row.ask["proposal"]
    writes = approval.write_lines(plan)
    assert len(plan["writes"]) == 2 and len(writes) > 2

    code, out, err = await cli("tasks", "show", row.code, "--as", user.login_name)
    assert code == 0, err
    shown = out.splitlines()
    for line in (
        f"做什么：{PLAN['action']}",
        f"谁执行：{bot.name}（以点同意的人的身份）",
        f"影响范围：{PLAN['impact']}",
        f"怎么核对：{PLAN['verify']}",
        f"怎么回滚：{PLAN['rollback']}",
    ):
        assert line in shown, line
    # 清单逐行照原样、照顺序列出来，参数也在里面。
    at = shown.index(writes[0])
    assert shown[at : at + len(writes)] == writes
    assert any("SKU-1" in line for line in writes) and any("D1" in line for line in writes)
    assert "approve=同意，交给 AI 做" in out and f"问题 id：{row.ask['id']}；能回答：是" in out


async def test_doing_it_yourself_keeps_the_plan_in_view(cli, db_session):
    bot = await _feishu_bot(db_session)
    alice = await add_user(db_session, "alice")
    row = WorkTask(title="配告警群", status="todo", source="web", requester_user_id=alice.id)
    row.assignee_user_id = row.principal_user_id = alice.id
    plan = await approval.with_bot(db_session, approval.fields(PLAN), bot, None)
    row.ask = service.ask_accept(row, alice.id, "调度员", proposal=plan)
    await _saved(db_session, row)

    code, out, err = await cli("tasks", "show", row.code, "--as", "alice")
    assert code == 0 and f"怎么回滚：{PLAN['rollback']}" in out, err
    assert (await cli("tasks", "answer", row.code, "accept", "--as", "alice"))[0] == 0
    code, out, err = await cli("tasks", "show", row.code, "--as", "alice")
    assert code == 0, err
    mine = next(line for line in out.splitlines() if line.startswith("照这个做："))
    assert all(PLAN[key] in mine for key in ("action", "impact", "verify"))
    assert "done=已完成" in out and "谁执行" not in out


async def test_a_stuck_task_says_what_to_do_and_where(cli, db_session):
    bot = await _feishu_bot(db_session)
    alice = await add_user(db_session, "alice")
    row = WorkTask(title="开通接口", status="waiting", assignee_bot_id=bot.id)
    row.principal_user_id = alice.id
    row.ask = service.ask_handle(
        alice.id,
        "缺接口权限",
        human_only="要本人账号登录",
        steps={"todo": "勾上读取订单", "where": "开放平台的权限页"},
    )
    row.waiting_on = {"kind": "human", "user_id": str(alice.id), "human_text": "卡住了：缺接口权限"}
    await _saved(db_session, row)
    code, out, err = await cli("tasks", "show", row.code, "--as", "alice")
    assert code == 0, err
    shown = out.splitlines()
    assert "待回答（handle，问 alice）：卡住了：缺接口权限" in shown
    assert "要做什么：勾上读取订单" in shown and "去哪做：开放平台的权限页" in shown
    assert "目前只能由人执行：要本人账号登录" in shown


async def test_a_question_shows_why_and_takes_an_answer_in_words(cli, db_session):
    _, (name, _), _ = await _led(db_session)
    name.ask = {**name.ask, "why": "页面今天要定稿"}
    await db_session.commit()
    code, out, err = await cli("tasks", "show", name.code, "--as", "alice")
    assert code == 0, err
    assert "原因：页面今天要定稿" in out.splitlines()
    # 能写自己的话，也写明哪些选项要附说明。
    options = next(line for line in out.splitlines() if line.startswith("选项："))
    assert "a=A" in options and "other=其他" in options
    assert "other" in options.partition("（")[2] and options.endswith(" 要写说明）")

    code, _, err = await cli("tasks", "answer", name.code, "other", "两个都不用", "--as", "alice")
    assert code == 0, err
    await db_session.refresh(name)
    assert name.status == "done"
    code, out, err = await cli("tasks", "show", name.code, "--as", "alice")
    assert code == 0 and "两个都不用" in out and "待回答" not in out, err


async def test_details_list_subtasks_outputs_and_runs(cli, db_session):
    bot = await _feishu_bot(db_session)
    alice = await add_user(db_session, "alice")
    root = WorkTask(title="出周报", status="in_progress", assignee_bot_id=bot.id)
    root.artifacts = [{"title": "周报初稿", "url": "https://docs.example.com/weekly"}]
    await _saved(db_session, root)
    child = WorkTask(title="查退货率", status="done", parent_id=root.id, root_id=root.id)
    child.assignee_user_id = alice.id
    started = utcnow() - timedelta(minutes=5)
    run = WorkTaskRun(
        work_task_id=root.id,
        bot_id=bot.id,
        chat_task_id=1,
        session_key=f"work:{root.code}",
        trigger="cron",
        status="failed",
        outcome="连接中断",
        started_at=started,
        ended_at=utcnow(),
    )
    db_session.add(run)
    await _saved(db_session, child)

    code, out, err = await cli("tasks", "show", root.code, "--as", "alice")
    assert code == 0, err
    parts = {part.splitlines()[0]: part for part in out.split("\n\n")}
    assert [child.code, "done", "查退货率", "alice"] in [
        line.split() for line in parts["子任务："].splitlines()
    ]
    assert "周报初稿" in parts["产出："] and "https://docs.example.com/weekly" in parts["产出："]
    recorded = parts["运行记录："].splitlines()[2].split()
    assert recorded[:5] == [str(run.id), "销售", "cron", "failed", "连接中断"]
    # 下面那件写明自己属于哪一件；没有的几段不出空标题。
    code, out, err = await cli("tasks", "show", child.code, "--as", "alice")
    assert code == 0 and f"{root.code} 出周报" in out, err
    assert not any(title in out for title in ("子任务：", "产出：", "运行记录："))


# ---- 指派、转交与开工 ----


async def _led(session: AsyncSession) -> tuple[WorkTask, list[WorkTask], Bot]:
    """AI 员工牵头的一件事，下面两个问题都在等 alice 答。"""
    bot = await _feishu_bot(session)
    alice = await add_user(session, "alice")
    await add_user(session, "bob")
    root = WorkTask(title="上线新页面", status="in_progress", assignee_bot_id=bot.id)
    root.requester_user_id = root.principal_user_id = alice.id
    await _saved(session, root)
    questions = [
        WorkTask(
            title=f"问：{name}用哪个？",
            brief=f"[问题]\n{name}",
            status="todo",
            parent_id=root.id,
            root_id=root.id,
            requester_bot_id=bot.id,
            assignee_user_id=alice.id,
            principal_user_id=alice.id,
            ask=service.make_ask(
                kind="question",
                to_user_id=alice.id,
                question=f"{name}用哪个？",
                options=[{"key": "a", "label": "A"}],
            ),
        )
        for name in ("名字", "颜色")
    ]
    await _saved(session, *questions)
    return root, questions, bot


async def test_handing_over_one_card_leaves_the_rest_alone(cli, db_session):
    root, (name, color), bot = await _led(db_session)
    bob = await db_session.scalar(select(User.id).where(User.login_name == "bob"))
    alice = str(color.assignee_user_id)
    code, _, err = await cli("tasks", "assign", root.code, "bob", "--as", "alice")
    assert code == 1 and "有 2 张卡在等人" in err

    code, _, err = await cli(
        "tasks", "assign", root.code, "bob", "--mode", "card", "--card", name.code,
        "--note", "他更清楚", "--as", "alice",
    )  # fmt: skip
    assert code == 0, err
    for row in (root, name, color):
        await db_session.refresh(row)
    assert name.ask["to_user_id"] == str(bob) and "他更清楚" in name.ask["said"]
    assert color.ask["to_user_id"] == alice and root.assignee_bot_id == bot.id


async def test_developing_locally_from_take_to_return(cli, db_session, monkeypatch):
    root, _, _ = await _led(db_session)
    root.goal_kind, root.brief = "development", "返回不该回到第一页"
    root.dispatcher_bot_id = root.assignee_bot_id
    await db_session.commit()
    code, _, err = await cli("tasks", "ready", root.code, "--as", "alice")
    assert code == 1 and "没有人在本地开发" in err
    code, out, err = await cli("tasks", "take", root.code, "--as", "alice")
    assert code == 0, err
    branch = root.code.replace("-", "").lower()
    assert "返回不该回到第一页" in out and f"{branch}-<简短说明>" in out
    code, out, _ = await cli("tasks", "show", root.code, "--as", "alice")
    assert "alice在本地开发" in out
    code, out, _ = await cli("tasks", "list", "--view", "local", "--as", "alice")
    assert code == 0 and root.code in out
    code, out, _ = await cli("tasks", "list", "--view", "local", "--as", "bob")
    assert code == 0 and root.code not in out
    code, _, err = await cli("tasks", "take", root.code, "--as", "bob")
    assert code == 1 and "只有能管这件事的人" in err

    async def unread(url: str) -> None:
        return None

    monkeypatch.setattr(merge_review, "read", unread)
    url = "https://github.com/acme/shop/pull/8"
    wrong = ("tasks", "ready", root.code, "--pr", "https://example.com/8", "--as", "alice")
    code, _, err = await cli(*wrong)
    assert code == 1 and "不是 GitHub PR 链接" in err
    code, _, err = await cli(
        "tasks", "ready", root.code, "-m", "返回改好了", "--pr", url, "--as", "alice"
    )
    assert code == 0, err
    await db_session.refresh(root)
    assert root.delivery["local_dev"]["state"] == "ready" and root.delivery["pr_url"] == url
    assert "返回改好了" in root.delivery["github_wake"][-1]["note"]
    code, _, err = await cli("tasks", "return", root.code, "-m", "剩列表页", "--as", "alice")
    assert code == 0, err
    await db_session.refresh(root)
    assert "local_dev" not in root.delivery


@pytest.mark.parametrize(("choice", "left"), [("stop", "cancelled"), ("keep", "todo")])
async def test_taking_over_the_whole_task_settles_what_is_below(cli, db_session, choice, left):
    root, questions, _ = await _led(db_session)
    bob = await db_session.scalar(select(User.id).where(User.login_name == "bob"))
    command = ("tasks", "assign", root.code, "bob", "--mode", "whole", "--as", "alice")
    # 下面还有没答的：不写停掉还是继续就不接。
    code, _, err = await cli(*command)
    assert code == 1 and "先选停掉还是继续" in err and questions[0].code in err
    code, _, err = await cli(*command, "--children", choice, "--review", "on")
    assert code == 0, err
    for row in (root, *questions):
        await db_session.refresh(row)
    assert (root.assignee_user_id, root.assignee_bot_id) == (bob, None)
    assert root.review_required is True
    assert [q.status for q in questions] == [left, left]
    # 接手的人再转给别人时说不用验收，也照办。
    code, _, err = await cli(
        "tasks", "assign", root.code, "alice", "--mode", "whole", "--children", choice,
        "--review", "off", "--as", "bob",
    )  # fmt: skip
    assert code == 0, err
    await db_session.refresh(root)
    assert root.review_required is False


async def test_assigning_to_an_agent_waits_unless_told_to_start(cli, db_session):
    await _feishu_bot(db_session)
    alice = await _asker(db_session)

    async def handed(*options: str) -> tuple[WorkTask, list[Task]]:
        code, _, err = await cli("tasks", "create", "查退货率", "--as", "alice")
        assert code == 0, err
        row = await db_session.scalar(select(WorkTask).order_by(WorkTask.id.desc()).limit(1))
        command = ("tasks", "assign", row.code, "sales_bot", *options, "--as", "alice")
        code, _, err = await cli(*command)
        assert code == 0 and err == "", err
        await db_session.refresh(row)
        turns = await db_session.scalars(select(Task).where(Task.session_key == f"work:{row.code}"))
        return row, list(turns)

    row, turns = await handed()
    assert row.status == "todo" and turns == []
    row, turns = await handed("--start")
    assert row.status == "waiting" and [t.user_id for t in turns] == [alice.id]


async def test_named_reviewer_checks_the_result(cli, db_session):
    await add_user(db_session, "alice")
    bob = await add_user(db_session, "bob")
    carol = await add_user(db_session, "carol")
    code, _, err = await cli(
        "tasks", "create", "订场地", "--assignee", "bob", "--reviewer", "carol",
        "--review", "on", "--as", "alice",
    )  # fmt: skip
    assert code == 0, err
    row = await db_session.scalar(select(WorkTask))
    assert (row.assignee_user_id, row.reviewer_user_id) == (bob.id, carol.id)
    assert row.review_required is True
    # 做完了轮到她验收，不是建任务的人。
    assert (await cli("tasks", "answer", row.code, "done", "--as", "bob"))[0] == 0
    code, out, err = await cli("tasks", "list", "--view", "needs_me", "--as", "carol")
    assert code == 0 and row.code in out, err


async def test_calling_an_agent_to_start_queues_one_turn(cli, db_session):
    bot = await _feishu_bot(db_session)
    alice = await _asker(db_session)
    code, _, err = await cli(
        "tasks", "create", "查退货率", "--assignee", "sales_bot", "--as", "alice"
    )
    assert code == 0, err
    row = await db_session.scalar(select(WorkTask))
    assert await db_session.scalar(select(Task.id)) is None
    code, out, err = await cli("tasks", "start", row.code, "--as", "alice")
    assert code == 0 and out.split() == [row.code, "waiting", f"排队等{bot.name}开始"], err
    (turn,) = await db_session.scalars(select(Task))
    assert (turn.session_key, turn.user_id) == (f"work:{row.code}", alice.id)


async def test_starting_follow_ups_leaves_the_delivered_task_alone(cli, db_session):
    bot = await _feishu_bot(db_session)
    alice = await _asker(db_session)
    row = WorkTask(title="对接仓储系统", status="done", summary="已上线", source="web")
    row.assignee_bot_id, row.requester_user_id = bot.id, alice.id
    row.principal_user_id = alice.id
    await _saved(db_session, row)
    items = [
        {"kind": "ai", "to_id": str(bot.id), "to_name": bot.name, "text": text}
        for text in ("补测试", "写文档")
    ]
    await aftercare.route(db_session, row, items, bot=bot, result="已上线", base_url="")
    await db_session.commit()
    assert len(await aftercare.offered(db_session, row)) == 2

    code, out, err = await cli("tasks", "start-follow-ups", row.code, "--as", "alice")
    assert code == 0 and out.startswith(f"{row.code}  done"), err
    turns = list(await db_session.scalars(select(Task).order_by(Task.id)))
    await db_session.refresh(row)
    assert len(turns) == len(row.related_codes) == 2
    assert sorted(t.session_key for t in turns) == sorted(f"work:{c}" for c in row.related_codes)
    assert {t.user_id for t in turns} == {alice.id}
    await db_session.refresh(row)
    assert row.status == "done"
    code, _, err = await cli("tasks", "start-follow-ups", row.code, "--as", "alice")
    assert code == 1 and "没有还没开工的安排" in err


# ---- 回答 ----


async def test_answers_and_notes_stay_with_their_own_question(cli, db_session):
    lead, _, _, root = await lead_setup(db_session)
    question = {"options": ["旧口径", "新口径"], "recommended": "旧口径", "must": "his_call"}
    made = await _tool(
        db_session,
        root,
        lead,
        "ask_human",
        {
            "question": "还剩几件事请定",
            "context": "背景",
            "items": [{"question": name, **question} for name in ("退货", "换货", "赠品")],
        },
    )
    assert not made.get("error"), made
    row = await db_session.scalar(select(WorkTask).where(WorkTask.parent_id == root.id))
    keys = [item["key"] for item in row.ask["items"]]
    new = row.ask["items"][0]["options"][1]["key"]
    command = ("tasks", "answer", row.code, "items", "--as", "alice")

    # 写错格式当场退回，问题还留着。
    for flag, wrong in (("--pick", keys[0]), ("--note", "=没写是哪条")):
        code, _, err = await cli(*command, flag, wrong)
        assert code == 1 and f"{flag} 要写成 条目=值" in err
    await db_session.refresh(row)
    assert row.status == "todo" and row.ask is not None

    code, _, err = await cli(
        *command, "--pick", f"{keys[0]}={new}", "--pick", f"{keys[2]}={new}",
        "--note", f"{keys[1]}=按 a=b 算", "--note", f"{keys[2]}=下月起",
    )  # fmt: skip
    assert code == 0, err
    await db_session.refresh(row)
    assert row.status == "done"
    detail = await db_session.scalar(
        select(WorkTaskEvent.agent_detail).where(
            WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind == "answer"
        )
    )
    assert [(i["question"], i["chosen"], i["note"]) for i in detail["items"]] == [
        ("退货", "新口径", ""),
        ("换货", "旧口径", "按 a=b 算"),
        ("赠品", "新口径", "下月起"),
    ]
    # 答完就没有问题了，再答说清楚，不报看不懂的错。
    code, _, err = await cli(*command)
    assert code == 1 and f"{row.code} 现在没有待回答的问题" in err


async def test_passing_the_question_to_someone_else(cli, db_session):
    await add_user(db_session, "alice")
    await add_user(db_session, "bob")
    carol = await add_user(db_session, "carol")
    code, _, err = await cli("tasks", "create", "订场地", "--assignee", "bob", "--as", "alice")
    assert code == 0, err
    row = await db_session.scalar(select(WorkTask))
    command = ("tasks", "answer", row.code, "transfer", "这块归她管", "--as", "bob")
    code, _, err = await cli(*command)
    assert code == 1 and "请选交给谁" in err
    code, out, err = await cli(*command, "--to", "carol")
    assert code == 0 and "等carol做" in out, err
    await db_session.refresh(row)
    assert row.assignee_user_id == carol.id and row.ask["to_user_id"] == str(carol.id)
    # 附的那句话她看得到。
    assert "这块归她管" in row.ask["said"]


# ---- 完成 ----


async def test_completing_warns_before_stopping_running_subtasks(cli, db_session):
    bot = await _feishu_bot(db_session)
    alice = await add_user(db_session, "alice")
    root = WorkTask(title="办展会", status="in_progress", source="web")
    root.requester_user_id = root.principal_user_id = root.assignee_user_id = alice.id
    await _saved(db_session, root)
    running = WorkTask(title="整理名单", status="in_progress", parent_id=root.id, root_id=root.id)
    running.assignee_bot_id, running.principal_user_id = bot.id, alice.id
    # 还没动手的不算正在执行，不点它的名。
    idle = WorkTask(title="订酒店", status="todo", parent_id=root.id, root_id=root.id)
    idle.assignee_user_id = idle.principal_user_id = alice.id
    await _saved(db_session, running, idle)

    async def statuses() -> tuple[str, str]:
        await db_session.refresh(root)
        await db_session.refresh(running)
        return root.status, running.status

    code, out, err = await cli("tasks", "complete", root.code, "办完了", "--as", "alice")
    assert code == 1 and out == ""
    assert f"{running.code} 整理名单" in err and "1 件子任务正在执行" in err and "--yes" in err
    assert "订酒店" not in err
    assert await statuses() == ("in_progress", "in_progress")

    code, _, err = await cli("tasks", "complete", root.code, "办完了", "--yes", "--as", "alice")
    assert code == 0, err
    assert await statuses() == ("done", "cancelled")
    assert root.summary == "办完了"


# ---- 附件 ----


@pytest.fixture
def storage(api_settings: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """附件存在本机目录里；命令自己读配置，所以改环境变量。"""
    monkeypatch.setenv("OBJECT_STORAGE_ROOT", str(tmp_path / "objects"))
    reset_settings_cache()
    return tmp_path


async def _task_of_alice(session: AsyncSession) -> WorkTask:
    alice = await add_user(session, "alice")
    row = WorkTask(title="核对报价", status="in_progress", source="web")
    row.requester_user_id = row.principal_user_id = row.assignee_user_id = alice.id
    await _saved(session, row)
    return row


async def test_attachments_come_back_byte_for_byte(cli, db_session, storage):
    row = await _task_of_alice(db_session)
    as_alice = ("--as", "alice")
    code, out, err = await cli("tasks", "attachments", row.code, *as_alice)
    assert code == 0 and out.strip() == "还没有附件", err

    binary = bytes(range(256)) * 3
    report, table = storage / "报价.pdf", storage / "价目表.csv"
    report.write_bytes(binary)
    table.write_bytes("名称,单价\r\n样品,1\r\n".encode())
    for path in (report, table):
        code, out, err = await cli("tasks", "attachments-upload", row.code, str(path), *as_alice)
        assert code == 0 and "已上传" in out and path.name in out, err
    first, second = await db_session.scalars(
        select(WorkTaskAttachment).order_by(WorkTaskAttachment.id)
    )
    assert (first.filename, first.content_type) == ("报价.pdf", "application/pdf")
    assert first.work_task_id == row.id and first.size == len(binary)

    code, out, err = await cli("tasks", "attachments", row.code, *as_alice)
    assert code == 0, err
    assert [line.split("\t") for line in out.splitlines()] == [
        [str(first.id), "报价.pdf", str(len(binary)), "alice"],
        [str(second.id), "价目表.csv", str(table.stat().st_size), "alice"],
    ]
    code, out, _ = await cli("tasks", "attachments", row.code, "--json", *as_alice)
    assert code == 0 and [r["id"] for r in json.loads(out)] == [first.id, second.id]

    saved = storage / "下载.pdf"
    download = ("tasks", "attachments-download", row.code)
    code, out, err = await cli(*download, str(first.id), "-o", str(saved), *as_alice)
    assert code == 0 and f"{len(binary)} 字节" in out, err
    assert saved.read_bytes() == binary
    # 不写保存到哪：标准输出就是文件内容，一个字符都不多，能接管道。
    code, out, err = await cli(*download, str(second.id), *as_alice)
    assert code == 0 and out.encode() == table.read_bytes(), err


async def test_attachment_errors_leave_no_file_behind(cli, db_session, storage):
    row = await _task_of_alice(db_session)
    as_alice = ("--as", "alice")
    target = storage / "价目表.pdf"
    code, out, err = await cli(
        "tasks", "attachments-download", row.code, "999", "-o", str(target), *as_alice
    )
    # 报错内容不能当成文件存下来。
    assert code == 1 and "附件不存在" in err and out == "" and not target.exists()
    code, out, err = await cli("tasks", "attachments-download", row.code, "999", *as_alice)
    assert code == 1 and "附件不存在" in err and out == ""

    missing = storage / "没有这个文件.pdf"
    code, out, err = await cli("tasks", "attachments-upload", row.code, str(missing), *as_alice)
    assert code == 1 and "读不了文件" in err and missing.name in err and out == ""
    target.write_bytes(b"%PDF-1.7")
    code, out, err = await cli("tasks", "attachments-upload", "T-0", str(target), *as_alice)
    assert code == 1 and "不存在" in err and out == ""
    assert await db_session.scalar(select(WorkTaskAttachment.id)) is None

    # 下载成功但写不进去，也要说清楚是哪个路径。
    code, _, err = await cli("tasks", "attachments-upload", row.code, str(target), *as_alice)
    assert code == 0, err
    saved_id = await db_session.scalar(select(WorkTaskAttachment.id))
    nowhere = storage / "没有这个目录" / "x.pdf"
    code, out, err = await cli(
        "tasks", "attachments-download", row.code, str(saved_id), "-o", str(nowhere), *as_alice
    )
    assert code == 1 and "写不了文件" in err and str(nowhere) in err and "已保存" not in out
