"""命令行补齐的管理接口：调度员知识库、任务交付后要人处理的事、凭证表单沿用已有凭证。"""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

import pytest
from sqlalchemy import select

from coreman.admin_cli import schedules
from coreman.cli import main
from coreman.core.db.models import KnowledgeChat, KnowledgeItem, WorkTask, WorkTaskEvent
from tests.api.test_admin_cli import add_user
from tests.api.test_knowledge_admin import seed


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    """同 test_admin_cli：在另一个线程里跑 `python -m coreman.cli …`，返回退出码与输出。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def test_knowledge_commands(cli, db_session, db_engine):
    ops = await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob")
    await seed(db_session, ops.id)

    code, _, err = await cli("knowledge", "status", "--as", "bob")
    assert code == 1 and err.strip()
    code, out, err = await cli("knowledge", "status", "--as", "ops")
    assert code == 0 and "可承接的调度员" in out and "lead" in out and "daily" in out, err

    code, _, err = await cli("knowledge", "set", "--as", "ops")
    assert code == 1 and "没有要修改的项" in err
    code, out, err = await cli(
        "knowledge",
        "set",
        "--bot",
        "lead",
        "--enable",
        "--hour",
        "5",
        "--timezone",
        "Asia/Shanghai",
        "--quota-7d",
        "60",
        "--keywords",
        "人事, 薪酬",
        "--json",
        "--as",
        "ops",
    )
    assert code == 0, err
    data = json.loads(out)
    assert data["enabled"] is True and data["bot_key"] == "lead"
    assert data["schedule"] == {"hour": 5, "timezone": "Asia/Shanghai"}
    assert data["sensitive_keywords"] == ["人事", "薪酬"]
    code, out, _ = await cli("knowledge", "set", "--keywords", "", "--json", "--as", "ops")
    assert code == 0 and json.loads(out)["sensitive_keywords"] == []

    code, out, _ = await cli("knowledge", "runs", "--as", "ops")
    assert code == 0 and "claude" in out
    code, out, _ = await cli("knowledge", "chats", "--state", "skipped", "--as", "ops")
    assert code == 0 and "oc_ext" in out and "oc_a_b" not in out

    code, _, err = await cli("knowledge", "exclude", "oc_a_b", "--as", "ops")
    assert code == 1 and "--yes" in err
    code, out, err = await cli("knowledge", "exclude", "oc_a_b", "--yes", "--as", "ops")
    assert code == 0 and "清除条目 1 条" in out, err
    chat = await db_session.scalar(select(KnowledgeChat).where(KnowledgeChat.chat_id == "oc_a_b"))
    await db_session.refresh(chat)
    assert chat.manual
    code, out, err = await cli("knowledge", "include", "oc_a_b", "--as", "ops")
    assert code == 0 and "移出黑名单" in out, err
    code, _, err = await cli("knowledge", "include", "oc_a_b", "--as", "ops")
    assert code == 1 and "不在黑名单里" in err

    code, out, _ = await cli("knowledge", "items", "--search", "退款", "--as", "ops")
    assert code == 0 and "退款由订单助手处理" in out and "别的群" not in out
    refund = await db_session.scalar(select(KnowledgeItem).where(KnowledgeItem.topic == "退款"))
    code, _, err = await cli("knowledge", "purge", "K-x", "--yes", "--as", "ops")
    assert code == 1 and "K-123" in err
    code, _, err = await cli("knowledge", "purge", f"K-{refund.id}", "--as", "ops")
    assert code == 1 and "--yes" in err
    code, out, err = await cli("knowledge", "purge", f"K-{refund.id}", "--yes", "--as", "ops")
    assert code == 0 and "已清除 1 条" in out, err
    await db_session.refresh(refund)
    assert refund.status == "purged"


async def test_knowledge_run_stays_a_server_command(cli, db_session):
    """立即运行不经管理接口、直连数据库：不要求 --as 或登录，没指定承接员工时报的是知识库的原因。"""
    ops = await add_user(db_session, "ops", "platform_admin")
    await seed(db_session, ops.id)
    code, _, err = await cli("knowledge", "run")
    assert code == 1 and err.strip()
    assert "登录" not in err and "--as" not in err


async def test_tasks_followup(cli, db_session):
    alice = await add_user(db_session, "alice", display_name="爱丽丝")
    code, out, err = await cli("tasks", "create", "对接仓储系统", "--json", "--as", "alice")
    assert code == 0, err
    task = json.loads(out)["code"]
    row = await db_session.scalar(select(WorkTask).where(WorkTask.code == task))
    row.status = "done"
    db_session.add(
        WorkTaskEvent(
            work_task_id=row.id,
            kind="submitted",
            actor_type="human",
            actor_id=str(alice.id),
            human_text="交付",
            agent_detail={"followups": ["合并 PR #12", "发到正式环境"]},
        )
    )
    await db_session.commit()

    code, out, _ = await cli("tasks", "show", task, "--as", "alice")
    assert "还要人处理的事" in out and "1. [没办] 合并 PR #12" in out
    code, out, err = await cli("tasks", "followup", task, "1", "--as", "alice")
    assert code == 0 and "1. [爱丽丝办了] 合并 PR #12" in out, err
    code, out, err = await cli("tasks", "followup", task, "1", "--undo", "--as", "alice")
    assert code == 0 and "1. [没办]" in out, err
    code, out, err = await cli("tasks", "followup", task, "2", "--as-task", "--as", "alice")
    assert code == 0 and "2. [已建成 T-" in out, err
    code, _, err = await cli("tasks", "followup", task, "0", "--as", "alice")
    assert code == 1 and "从 1 开始" in err
    code, _, err = await cli("tasks", "followup", task, "9", "--as", "alice")
    assert code == 1 and err.strip()


class Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []

    async def request(self, method: str, path: str, *, body: Any = None, **_: Any) -> Any:
        self.calls.append((method, path, body))
        return {"keys": ["TOKEN", "REGION"]}


async def test_credential_submit_can_reuse_saved_ones(tmp_path):
    values = tmp_path / "values.json"
    values.write_text('{"REGION": "us-east"}', encoding="utf-8")
    args = argparse.Namespace(
        id="req-1",
        values_file=str(values),
        use=["TOKEN=7f3c0c5e-0000-4000-8000-000000000001"],
        json=False,
    )
    recorder = Recorder()
    assert await schedules.credential_submit(recorder, args) == 0  # type: ignore[arg-type]
    assert recorder.calls == [
        (
            "POST",
            "/api/me/credential-requests/req-1/submit",
            {
                "values": {"REGION": "us-east"},
                "use": {"TOKEN": "7f3c0c5e-0000-4000-8000-000000000001"},
            },
        )
    ]
