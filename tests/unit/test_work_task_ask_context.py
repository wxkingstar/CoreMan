"""问题卡的背景：卡片上是压成一行并截断的，任务页要拿到保留分行的全文。"""

from __future__ import annotations

import uuid

from coreman.core.db.models import WorkTask
from coreman.core.work_tasks import view
from coreman.core.work_tasks.service import make_ask

FULL = "这次变了什么：只合入了最新代码。\n只需复看：1）已取消；2）拒收保留作废记录。\n评审报告：https://files.example.com/r"


def _row(brief: str, context: str) -> WorkTask:
    ask = make_ask(kind="question", to_user_id=uuid.uuid4(), question="确认仍通过？", options=[])
    return WorkTask(
        code="T-1-Q1", title="问：确认仍通过？", brief=brief, ask={**ask, "context": context}
    )


def test_ask_out_carries_full_context_with_line_breaks() -> None:
    out = view.ask_out(
        _row(f"[问题]\n{FULL}", "这次变了什么：只合入了最新代码。 只需复看…"), {}, None
    )
    assert out is not None
    assert out["context"].endswith("…")
    assert out["context_full"] == FULL


def test_ask_out_has_no_full_context_without_question_brief() -> None:
    out = view.ask_out(_row("普通任务说明", "一句背景"), {}, None)
    assert out is not None and out["context_full"] == ""
