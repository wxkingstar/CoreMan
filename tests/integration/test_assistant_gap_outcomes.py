"""缺口的几种收场：已经能用的不再「不开」、登记不了的说明原因、该找谁写清楚、申请前系统变了不建单。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import followups, gap_tools, gaps, keys
from coreman.core.db.models import (
    AssistantFollowup,
    AssistantGap,
    Bot,
    BusinessSystem,
    OutboxItem,
    SystemAccessRequest,
)
from coreman.core.feishu_personal.policy import Scope
from tests.integration.approval_helpers import assistant_turn
from tests.integration.assistant_helpers import identified
from tests.integration.lifecycle_helpers import active_assistant, install
from tests.integration.shift_helpers import last_sent, say
from tests.integration.test_assistant_gap_tools import _click, _requestable, _stage, _value
from tests.integration.worker_helpers import turn_block

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")
OLD = datetime(2026, 11, 2, tzinfo=UTC)


async def report(session: AsyncSession, scope: Scope, **arguments: Any) -> dict[str, Any]:
    """助理调 `gap_report`（MCP 入口在工具返回后提交）。"""
    given = {"kind": "feishu_scope", "key": "im:message", "need": "读群消息", **arguments}
    out = await gap_tools.dispatch(session, None, scope, "gap_report", given)  # type: ignore[arg-type]
    await session.commit()
    return out


async def total(session: AsyncSession, bot: Bot) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(AssistantGap).where(AssistantGap.bot_id == bot.id)
        )
        or 0
    )


# 已经能用的缺口 ----------------------------------------------------------------------------------


async def resolved_gap(session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Bot:
    """报过一个缺口、后来授权补上了：平台已把它记为已解决。"""
    install(monkeypatch)
    bot, _, _ = await active_assistant(session)
    await identified(session, bot)
    await gaps.report(
        session, bot.id, kind="feishu_scope", key="im:message", need="读群消息", followup_seqs=[]
    )
    assert await gaps.resolve(session, bot.id, "feishu_scope", {"im:message": 1})
    await session.commit()
    return bot


async def test_declining_a_gap_that_already_works_changes_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """所有者翻到旧卡片点「不开」：能力已经能用了，不能反过来记成走不通。"""
    bot = await resolved_gap(db_session, monkeypatch)
    done, relay = await say(db_engine, db_session, bot, "不开 G001")
    assert done.result == {"assistant": "gap_resolved"} and relay.requests == []
    sent = await last_sent(db_session, bot)
    assert sent is not None and "G001 已经可以用了" in sent.payload["markdown"]
    row = await db_session.scalar(
        select(AssistantGap)
        .where(AssistantGap.bot_id == bot.id)
        .execution_options(populate_existing=True)
    )
    assert row is not None and (row.status, row.declined_at) == ("resolved", None)
    # 授权之后又被收回，助理再报时照常重新打开，而不是得到「所有者不开」。
    _, outcome = await gaps.report(
        db_session, bot.id, kind="feishu_scope", key="im:message", need="读群消息", followup_seqs=[]
    )
    assert outcome == "updated" and row.status == "open"


async def test_opening_a_gap_that_already_works_tells_the_owner_so(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = await resolved_gap(db_session, monkeypatch)
    done, relay = await say(db_engine, db_session, bot, "开通 G001")
    assert done.status == "succeeded" and len(relay.requests) == 1
    block = turn_block(relay.requests[0])
    assert "要开通缺口 G001，它已经可以用了" in block
    # 不再让他走一遍授权。
    assert "feishu_authorize（need" not in block and "你当初记下的需要" not in block
    assert (await gaps.get(db_session, bot.id, 1)).status == "resolved"


# 登记不了 ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("arguments", "code"),
    [
        pytest.param({"followups": ["F001", "F002"]}, "followup_closed", id="closed-followup"),
        pytest.param(
            {"kind": "node_tool", "key": "gh", "resolved": True, "followups": ["F001"]},
            "gap_not_found",
            id="resolving-an-unknown-gap",
        ),
    ],
)
async def test_a_refused_report_says_why_and_touches_nothing(
    db_session: AsyncSession, arguments: dict[str, Any], code: str
) -> None:
    bot, _, scope = await assistant_turn(db_session)
    await followups.add(db_session, bot.id, category="promised", title="查退货原因")
    closed = await followups.add(db_session, bot.id, category="waiting", title="等报价")
    await followups.close(db_session, bot.id, closed.seq)
    await db_session.execute(
        update(AssistantFollowup).where(AssistantFollowup.bot_id == bot.id).values(progress_at=OLD)
    )
    await db_session.commit()
    out = await report(db_session, scope, **arguments)
    assert out["error"] == code and out["hint"] == gap_tools.HINTS[code]
    assert await total(db_session, bot) == 0
    # 一起报的另一条还开着的待跟进也没有被改动。
    rows = await db_session.execute(
        select(AssistantFollowup.gap_id, AssistantFollowup.progress_at).where(
            AssistantFollowup.bot_id == bot.id
        )
    )
    assert [tuple(row) for row in rows] == [(None, OLD), (None, OLD)]


async def test_a_report_without_the_data_key_stores_nothing(db_session: AsyncSession) -> None:
    """所有者的数据密钥已销毁：写进去的需要只会是空的，不如不登记。"""
    bot, owner, scope = await assistant_turn(db_session)
    await keys.destroy_key(db_session, owner.id)
    await db_session.commit()
    out = await report(db_session, scope)
    assert out["error"] == "content_locked" and "不要重试" in out["hint"]
    assert await total(db_session, bot) == 0


async def test_only_so_many_open_gaps_at_once(db_session: AsyncSession) -> None:
    bot, _, scope = await assistant_turn(db_session)
    db_session.add_all(
        AssistantGap(
            bot_id=bot.id,
            seq=index,
            kind="other",
            key=f"slug-{index}",
            need_enc="x",
            # 已申请、在等管理员的也算没解决；不开的不占名额。
            status="requested" if index % 2 else "open",
        )
        for index in range(1, gaps.MAX_LIVE)
    )
    db_session.add(
        AssistantGap(
            bot_id=bot.id, seq=500, kind="other", key="no", need_enc="x", status="declined"
        )
    )
    await db_session.commit()
    last = await report(db_session, scope, key="im:last")
    assert last["outcome"] == "created" and last["gap"]["id"] == "G501"
    full = await report(db_session, scope, key="im:one_more")
    assert full["error"] == "too_many_gaps" and str(gaps.MAX_LIVE) in full["hint"]
    assert await total(db_session, bot) == gaps.MAX_LIVE + 1
    # 满了也能补充已经登记过的；解决一个之后又能报新的。
    again = await report(db_session, scope, key="im:last", need="读全部群消息")
    assert again["outcome"] == "updated"
    assert await gaps.resolve(db_session, bot.id, "feishu_scope", {"im:last": 1})
    assert (await report(db_session, scope, key="im:one_more"))["outcome"] == "created"


@pytest.mark.parametrize("need", ["  \n ", "长" * (gaps.MAX_NEED + 1)], ids=["blank", "too-long"])
async def test_a_need_must_be_one_short_sentence(db_session: AsyncSession, need: str) -> None:
    """不经工具的登记（工具入参另有同样的校验）：没写或太长的需要不入库。"""
    bot, _, _ = await assistant_turn(db_session)
    with pytest.raises(gaps.GapError) as caught:
        await gaps.report(db_session, bot.id, kind="other", key="slug", need=need, followup_seqs=[])
    assert caught.value.code == "invalid_need"
    assert await total(db_session, bot) == 0


# 该找谁 ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "key", "fix", "hint", "advice"),
    [
        pytest.param(
            "node_tool",
            "gh",
            "node_admin",
            "需要节点管理员在运行节点上装好 gh",
            "要节点管理员在运行节点上装好 gh",
            id="node-tool",
        ),
        pytest.param(
            "cloud_product",
            "alidns",
            "admin",
            "需要平台管理员为这位助理开放云签名代理产品 alidns",
            "只能由平台管理员开：告诉他找管理员开什么（alidns）",
            id="cloud-product",
        ),
        pytest.param(
            "other",
            "door-card",
            "none",
            "助理会在备注里写明要怎么办",
            "当面和他商量怎么办",
            id="other",
        ),
    ],
)
async def test_the_owner_is_told_whom_to_ask_and_gets_no_useless_button(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    key: str,
    fix: str,
    hint: str,
    advice: str,
) -> None:
    install(monkeypatch)
    bot, _, _ = await active_assistant(db_session)
    await identified(db_session, bot)
    row, _ = await gaps.report(
        db_session, bot.id, kind=kind, key=key, need="办事要用", followup_seqs=[]
    )
    # 对照：飞书权限在私聊里当面就能开，卡片上给「开通」。
    await gaps.report(
        db_session, bot.id, kind="feishu_scope", key="im:message", need="读群", followup_seqs=[]
    )
    await db_session.commit()
    shown = await gaps.view_of(db_session, bot.id, row)
    assert (shown["fix"], shown["hint"]) == (fix, hint)
    await say(db_engine, db_session, bot, "看板")
    sent = await last_sent(db_session, bot)
    assert sent is not None
    card = json.dumps(sent.payload["card"], ensure_ascii=False)
    assert "不开 G001" in card and "开通 G002" in card and "开通 G001" not in card
    # 他自己打字说「开通」时，助理得到的是该找谁，而不是一个点不通的步骤。
    _, relay = await say(db_engine, db_session, bot, "开通 G001")
    assert advice in turn_block(relay.requests[0])


# 发卡之后、点「提交申请」之前系统变了 ------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "result", "shown"),
    [
        ("disabled", "gap_request_system_not_requestable", "这个系统已停用或不再登记，没有提交"),
        ("removed", "gap_request_system_not_requestable", "这个系统已停用或不再登记，没有提交"),
        ("opened", "gap_request_owner_can_grant", "这个系统现在对你的助理开放了，不用申请"),
    ],
    ids=["disabled", "removed", "opened"],
)
async def test_submitting_after_the_system_changed_explains_and_requests_nothing(
    db_session: AsyncSession, change: str, result: str, shown: str
) -> None:
    bot, _, scope = await _requestable(db_session)
    sent = await _stage(db_session, scope)
    system = await db_session.get(BusinessSystem, "orders")
    assert system is not None
    if change == "disabled":
        system.enabled = False
    elif change == "removed":
        await db_session.delete(system)
    else:
        system.allowed_bot_ids = [bot.id]
    await db_session.commit()
    assert await _click(db_session, bot, _value(sent, "提交申请")) == result
    # 卡片换成说明，所有者不会以为已经提交了。
    update_ = await db_session.scalar(select(OutboxItem).where(OutboxItem.kind == "card_update"))
    assert update_ is not None and update_.target["message_id"] == "om_card"
    text = update_.payload["card"]["body"]["elements"][0]["text"]["content"]
    assert shown in text and "已提交" not in text
    assert await db_session.scalar(select(SystemAccessRequest.id)) is None
    assert (await gaps.get(db_session, bot.id, 1)).status == "open"
