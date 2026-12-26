"""暂存飞书写的边界：超限的文件当场拒、中转区读不出时不提交、同一句话不提交两次、连点只执行一次。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from botocore.exceptions import EndpointConnectionError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.assistants import approvals
from coreman.core.assistants.approvals import batch, tower
from coreman.core.db.models import AssistantApproval, InteractionState, Task
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_personal.toolsets import files as file_tools
from coreman.core.feishu_personal.toolsets import mail as mail_tools
from coreman.core.timeutils import utcnow
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.integration.approval_helpers import (
    CFG,
    FakeRelay,
    assistant_turn,
    install,
    install_files,
    reply,
)
from tests.integration.test_assistant_write_batches import (
    SECOND,
    away,
    away_again,
    press,
    release,
    second_reply,
    stage,
    staged_and_sent,
)
from tests.integration.worker_helpers import build_ctx

pytestmark = pytest.mark.usefixtures("assistant_master", "runtime_settings")


@pytest.fixture(autouse=True)
def tower_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """部署配好了审批系统：本轮结束时合并提交读的是部署配置。"""
    monkeypatch.setattr(tower, "config", lambda settings, target=tower.TARGET: CFG)


async def count(session: AsyncSession) -> int:
    return int(await session.scalar(select(func.count()).select_from(AssistantApproval)) or 0)


# 带文件的写 --------------------------------------------------------------------------------------


def with_files(relay: FakeRelay, tool: str, sizes: list[int], **extra: Any) -> dict[str, Any]:
    """这个工具带上这几个大小的文件时的入参。只改登记的大小，不真造出几十兆的内容。"""
    ids = []
    for index, size in enumerate(sizes, 1):
        upload_id = relay.add(f"附件{index}.png", b"x", mime="image/png")
        relay.blobs[upload_id].size = size
        ids.append(upload_id)
    if tool == "feishu_send_file":
        return {
            "receive_id": "oc_li",
            "receive_id_type": "chat_id",
            "upload_id": ids[0],
            "uuid": "f1",
            "approval": {"chat_id": "oc_li", "anchor_message_id": "om_2"},
            **extra,
        }
    return {
        "to": ["lisi@example.com"],
        "subject": "报价",
        "body": "见附件",
        "attachment_ids": ids,
        "uuid": "m1",
        **extra,
    }


MAIL_HALF = mail_tools.MAIL_ATTACHMENT_LIMIT // 2


@pytest.mark.parametrize(
    ("tool", "extra", "allowed", "too_big"),
    [
        pytest.param(
            "feishu_send_file",
            {"as_image": True},
            [file_tools.IMAGE_LIMIT],
            [file_tools.IMAGE_LIMIT + 1],
            id="image",
        ),
        pytest.param(
            "feishu_send_file",
            {},
            [file_tools.IM_FILE_LIMIT],
            [file_tools.IM_FILE_LIMIT + 1],
            id="file",
        ),
        # 邮件算的是加起来的大小：每一个单看都没超。
        pytest.param(
            "feishu_mail_send", {}, [MAIL_HALF, MAIL_HALF], [MAIL_HALF, MAIL_HALF + 1], id="mail"
        ),
    ],
)
async def test_files_over_the_limit_are_refused_before_the_owner_is_asked(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    tool: str,
    extra: dict[str, Any],
    allowed: list[int],
    too_big: list[int],
) -> None:
    feishu, fake = install(monkeypatch)
    relay, bucket = install_files(monkeypatch)
    _, _, scope = await assistant_turn(db_session)

    async def submit(sizes: list[int]) -> dict[str, Any]:
        arguments = with_files(relay, tool, sizes, **extra)
        out: dict[str, Any] = await approvals.submit(
            db_session,
            None,  # type: ignore[arg-type]
            scope,
            tool,
            arguments,
            cfg=CFG,
            files=relay,  # type: ignore[arg-type]
        )
        await db_session.commit()
        return out

    refused = await submit(too_big)
    assert refused["error"] == "file_too_large" and "超过" in refused["hint"]
    # 没有复制文件、没有审批单：所有者不会批准一张注定发不出去的单。
    assert bucket.objects == {} and fake.submitted == [] and await count(db_session) == 0
    # 正好到上限的照常提交。
    assert (await submit(allowed))["status"] == "pending_approval"
    assert len(bucket.objects) == len(allowed) and len(fake.submitted) == 1
    assert feishu.uploads == []


async def test_an_unreadable_upload_is_not_submitted_and_leaves_no_copies(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """对象存储短暂读不出：助理得到「没有提交，稍后再试」，已经复制进临时桶的那一个也删掉。"""
    _, fake = install(monkeypatch)
    relay, bucket = install_files(monkeypatch)
    _, _, scope = await assistant_turn(db_session)
    arguments = with_files(relay, "feishu_mail_send", [1, 1])
    unreadable = relay.blobs[arguments["attachment_ids"][1]]
    unreadable.content = b"second"
    read, down = relay.read, True
    copied: list[int] = []

    async def flaky(row: Any) -> bytes:
        if down and row is unreadable:
            copied.append(len(bucket.objects))
            raise EndpointConnectionError(endpoint_url="https://s3.example.com")
        return await read(row)

    monkeypatch.setattr(relay, "read", flaky)

    async def submit() -> dict[str, Any]:
        out: dict[str, Any] = await approvals.submit(
            db_session,
            None,  # type: ignore[arg-type]
            scope,
            "feishu_mail_send",
            arguments,
            cfg=CFG,
            files=relay,  # type: ignore[arg-type]
        )
        await db_session.commit()
        return out

    out = await submit()
    assert out["error"] == "attachment_store_unavailable" and "没有提交" in out["hint"]
    # 读第二个时第一个已经复制过去了：没提交成就一起清掉。
    assert copied == [1] and bucket.objects == {}
    assert fake.submitted == [] and await count(db_session) == 0
    # 恢复之后原样再调一次就能提交。
    down = False
    assert (await submit())["status"] == "pending_approval"
    assert sorted(bucket.objects.values()) == [b"second", b"x"] and len(fake.submitted) == 1


# 同一句话不提交两次 ------------------------------------------------------------------------------


@pytest.mark.parametrize("earlier", ["pending", "executed"])
async def test_a_sentence_already_submitted_elsewhere_is_left_out_of_this_turns_approval(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    earlier: str,
) -> None:
    """几轮先后起草了同一句：先结束的那一轮提交（甚至已经执行）之后，后面的只提交剩下的。"""
    _, fake = install(monkeypatch)
    _, _, scope = await away(db_session)
    await stage(db_session, scope, reply(), second_reply())
    _, _, other = await away_again(db_session, scope)
    await stage(db_session, other, reply())
    _, _, third = await away_again(db_session, scope)
    await stage(db_session, third, reply(), second_reply())
    assert await release(db_engine, other) == batch.TOWER
    first = await db_session.scalar(select(AssistantApproval))
    assert first is not None and len(fake.submitted) == 1
    if earlier == "executed":
        first.status, first.executed_at = "executed", utcnow()
        await db_session.commit()
    assert await release(db_engine, scope) == batch.TOWER
    # 只剩一项：按单独一张单提交，里面没有已经提交过的那一句。
    rows = list(
        await db_session.scalars(select(AssistantApproval).where(AssistantApproval.id != first.id))
    )
    assert [(row.status, row.batch_id, row.approval_id is None) for row in rows] == [
        ("pending", None, False)
    ]
    assert len(fake.submitted) == 2
    sent = json.loads(fake.submitted[1]["body"])
    assert [call["text"] for call in sent["calls"]] == [SECOND]
    # 两句都已经交出去了：最后这一轮一张单都不提交，也不留失败的行。
    assert await release(db_engine, third) == batch.TOWER
    assert len(fake.submitted) == 2 and await count(db_session) == 2
    await db_session.refresh(first)
    assert first.status == earlier


# 连点确认卡 --------------------------------------------------------------------------------------


async def waiting(engine: AsyncEngine, clicks: list[asyncio.Task[None]]) -> None:
    """等到这几次点击都停在数据库的锁上；有提前跑完的说明没撞上，直接失败。"""
    async with make_session_factory(engine)() as probe:
        while await probe.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        ) < len(clicks):
            await probe.rollback()
            assert not [task for task in clicks if task.done()], "点击没有停在锁上"
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("verbs", "outcome", "written"),
    [
        (("confirm", "confirm"), "assistant_write_done", ["u1", "u2"]),
        (("confirm", "cancel"), "assistant_write_done", ["u1", "u2"]),
        (("cancel", "confirm"), "assistant_write_cancelled", []),
    ],
    ids=["confirm-twice", "confirm-then-cancel", "cancel-then-confirm"],
)
async def test_two_clicks_at_the_same_moment_count_once(
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    verbs: tuple[str, str],
    outcome: str,
    written: list[str],
) -> None:
    """两个 worker 同时处理同一张卡上的两次点击：先占住批次那一行，两次点击依次排在它后面再放开。"""
    bot, scope, state, feishu, _ = await staged_and_sent(db_session, db_engine, monkeypatch)
    pressed = [await press(db_session, bot, scope.task, state.id, verb) for verb in verbs]
    clicks: list[asyncio.Task[None]] = []
    try:
        async with asyncio.timeout(15), make_session_factory(db_engine)() as gate:
            held = await gate.scalar(
                select(InteractionState).where(InteractionState.id == state.id).with_for_update()
            )
            assert held is not None and held.status == "open"
            for one in pressed:
                clicks.append(
                    asyncio.create_task(CardActionHandler().run(build_ctx(db_engine, one)))
                )
                # 前一次已经在等了才放下一次：数据库按先后放行，谁先谁后是确定的。
                await waiting(db_engine, clicks)
            await gate.commit()
            await asyncio.gather(*clicks)
    finally:
        for task in clicks:
            task.cancel()
        await asyncio.gather(*clicks, return_exceptions=True)
    results = []
    for one in pressed:
        done = await db_session.get(Task, one.id, populate_existing=True)
        assert done is not None and done.result is not None
        results.append(done.result["card"])
    # 只有先到的那一次算数，另一次看到的是已经处理过的卡。
    assert results == [outcome, "expired"]
    assert [body["uuid"] for _, _, body in feishu.writes] == written
