"""自动切换、限流卡片：隔离之后等手上这一轮结束时，同时先同步一遍文件。

节点是 `_delta_agents` 的真节点代码（目标上有本员工以前的副本），用例在某一步上停住它、结束
手上那一轮，看两边怎么配合。
"""

import asyncio

import pytest
from sqlalchemy import update

from coreman.core.bots import switch_relay, workspace_delta, workspace_transfer
from coreman.core.db.models import Task
from coreman.core.db.session import make_session_factory
from coreman.core.errors import ApiError
from coreman.core.knowledge import memory_transfer
from tests.api.test_workspace_migration import (
    _background_switch,
    _delta_agents,
    _workspace_steps,
)


class Scene:
    """手上有一轮在跑的员工；`on[(操作, 动作)]` 在那条命令发出之前跑一次。"""

    def __init__(self, parts, factory, tmp_path):
        self.bot, self.old, self.target, _, self.seen = parts
        self.factory = factory
        self.source = tmp_path / "source" / self.bot.bot_key
        self.moved = tmp_path / "destination" / self.bot.bot_key
        self.on = {}

    async def finish_turn(self):
        async with self.factory() as session:
            await session.execute(
                update(Task).where(Task.bot_id == self.bot.id).values(status="succeeded")
            )
            await session.commit()

    async def phase(self):
        async with self.factory() as session:
            row = await session.get(type(self.bot), self.bot.id)
            return row.workspace_state, row.workspace_phase or ""

    def passes(self):
        """每一遍增量比对是不是最后一遍。"""
        return [
            p["final"] for op, p in self.seen if op == "workspace-delta" and p["action"] == "plan"
        ]

    def packed(self):
        return [
            sorted(e["path"] for e in p["manifest"])
            for op, p in self.seen
            if op == "workspace-pack" and p["action"] == "create"
        ]


@pytest.fixture
async def scene(db_engine, db_session, monkeypatch, tmp_path):
    parts = await _delta_agents(db_session, tmp_path, monkeypatch)
    made = Scene(parts, make_session_factory(db_engine), tmp_path)
    db_session.add(Task(bot_id=made.bot.id, kind="chat", status="running", payload={}))
    await db_session.commit()
    real = workspace_transfer.call_agent

    async def call(relay, cipher, operation, payload=None):
        hook = made.on.pop((operation, (payload or {}).get("action")), None)
        if hook is not None:
            await hook()
        return await real(relay, cipher, operation, payload)

    monkeypatch.setattr(workspace_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "call_agent", call)
    monkeypatch.setattr(memory_transfer, "DRAIN_POLL_SECONDS", 0.05)
    return made


async def switch(db_session, scene, **kw):
    return await asyncio.wait_for(_background_switch(db_session, scene.bot, scene.target, **kw), 60)


async def until_phase(scene, prefix):
    for _ in range(400):
        if (await scene.phase())[1].startswith(prefix):
            return
        await asyncio.sleep(0.02)
    raise AssertionError(await scene.phase())


@pytest.mark.parametrize("automatic", [True, False])
async def test_files_are_copied_while_the_running_turn_finishes(db_session, scene, automatic):
    """文件在那一轮还没结束时就传了；结束之后只补这期间的变化，并删掉源上已经没有的。"""
    states = []

    async def placed():
        states.append(await scene.phase())
        # 第一遍已经传完、正要落位：那一轮又写了一个文件才结束。
        (scene.source / "late.txt").write_text("这一轮最后写的")
        asyncio.get_running_loop().call_later(
            0.5, lambda: ending.append(asyncio.ensure_future(scene.finish_turn()))
        )

    ending = []
    scene.on[("workspace-delta", "apply")] = placed
    result = await switch(db_session, scene, automatic=automatic)
    assert result.new_relay_id == scene.target.id
    ((state, phase),) = states
    assert state == "migrating" and phase.startswith("等待进行中的任务结束")
    assert scene.passes() == [False, True]
    assert scene.packed() == [["added.txt", "changed.txt"], ["late.txt"]]
    assert (scene.moved / "late.txt").read_text() == "这一轮最后写的"
    assert not (scene.moved / "stale.txt").exists()
    await db_session.refresh(scene.bot)
    assert scene.bot.relay_server_id == scene.target.id and scene.bot.workspace_state == "ready"


async def test_a_transfer_under_way_is_finished_rather_than_started_over(db_session, scene):
    """那一轮先结束、文件正在传：等它传完，不丢掉重来。"""

    async def packing():
        await scene.finish_turn()
        await until_phase(scene, "同步改动的文件（等任务结束时已经开始）")

    scene.on[("workspace-pack", "create")] = packing
    await switch(db_session, scene)
    assert scene.passes() == [False, True]
    # 该传的第一遍都传了：隔离之内那一遍没有东西要打包。
    assert scene.packed() == [["added.txt", "changed.txt"]]
    assert ("workspace-delta", "abort") not in _workspace_steps(scene.seen)


async def test_a_pass_still_listing_files_gives_way_when_the_turn_ends(db_session, scene):
    """那一轮结束时还在出清单：放弃这一遍，不让员工为它多等。"""
    never = asyncio.Event()

    async def listing():
        await scene.finish_turn()
        await never.wait()

    scene.on[("workspace-export", None)] = listing
    await switch(db_session, scene)
    assert scene.passes() == [True]
    assert scene.packed() == [["added.txt", "changed.txt"]]


async def test_a_failed_pass_leaves_the_work_to_the_fenced_one(db_session, scene):
    async def broken():
        await scene.finish_turn()
        raise workspace_transfer.AgentError("Agent 连接失败（ReadError）")

    scene.on[("workspace-pack", "create")] = broken
    await switch(db_session, scene)
    assert scene.passes() == [False, True]
    assert ("workspace-finish", None) not in _workspace_steps(scene.seen)
    assert (scene.moved / "changed.txt").read_text() == "新内容"


async def test_a_transfer_that_outlasts_the_whole_switch_keeps_the_binding(
    db_session, scene, monkeypatch
):
    """那一轮结束之后等满了整次切换的时限还没传完：切换作废，不再从头整包重传一遍。"""
    monkeypatch.setattr(workspace_transfer, "SWITCH_TIMEOUT", 0.3)
    never = asyncio.Event()

    async def packing():
        await scene.finish_turn()
        await never.wait()

    scene.on[("workspace-pack", "create")] = packing
    with pytest.raises(switch_relay.SwitchError, match="超过时限"):
        await switch(db_session, scene)
    assert scene.passes() == [False]
    steps = _workspace_steps(scene.seen)
    assert ("workspace-delta", "abort") in steps and ("workspace-import", None) not in steps
    await db_session.refresh(scene.bot)
    assert scene.bot.workspace_state == "ready" and scene.bot.relay_server_id == scene.old.id


@pytest.mark.parametrize("turn", ["running", "idle"])
async def test_a_slow_transfer_is_not_cut_off_at_the_delta_budget(
    db_session, scene, monkeypatch, turn
):
    """文件传得比增量的时限久：接着传完，不丢掉改成整包重传。"""
    monkeypatch.setattr(workspace_delta, "DELTA_BUDGET", 2.0)
    if turn == "idle":
        await scene.finish_turn()

    async def packing():
        if turn == "running":
            await scene.finish_turn()
        await asyncio.sleep(2.5)

    scene.on[("workspace-pack", "create")] = packing
    await switch(db_session, scene)
    assert scene.passes() == ([False, True] if turn == "running" else [True])
    assert scene.packed() == [["added.txt", "changed.txt"]]
    steps = _workspace_steps(scene.seen)
    assert ("workspace-import", None) not in steps and ("workspace-delta", "abort") not in steps
    await db_session.refresh(scene.bot)
    assert scene.bot.relay_server_id == scene.target.id


async def test_a_fenced_transfer_still_ends_with_the_switch(db_session, scene, monkeypatch):
    """隔离之内那一遍开始传之后重新拿到完整的时限；到了还没传完，切换作废，绑定不变。"""
    monkeypatch.setattr(workspace_transfer, "SWITCH_TIMEOUT", 5.0)
    await scene.finish_turn()
    never = asyncio.Event()
    began = []

    async def packing():
        began.append(asyncio.get_running_loop().time())
        await never.wait()

    scene.on[("workspace-pack", "create")] = packing
    with pytest.raises(switch_relay.SwitchError):
        await switch(db_session, scene)
    assert asyncio.get_running_loop().time() - began[0] >= 4.5
    assert scene.passes() == [True]
    assert ("workspace-import", None) not in _workspace_steps(scene.seen)
    await db_session.refresh(scene.bot)
    assert scene.bot.workspace_state == "ready" and scene.bot.relay_server_id == scene.old.id


@pytest.mark.parametrize("turn", ["running", "ended"])
async def test_cancelling_stops_the_copy_and_keeps_the_binding(db_session, scene, turn):
    cancelled, never = asyncio.Event(), asyncio.Event()

    async def packing():
        if turn == "ended":
            await scene.finish_turn()
            await until_phase(scene, "同步改动的文件（等任务结束时已经开始）")
        cancelled.set()
        await never.wait()

    scene.on[("workspace-pack", "create")] = packing
    with pytest.raises(ApiError, match="切换已取消"):
        await asyncio.wait_for(
            workspace_transfer.prepare_switch(
                db_session,
                scene.bot,
                scene.target,
                None,
                directory=str(scene.moved),
                drain=True,
                cancelled=cancelled,
            ),
            60,
        )
    await db_session.refresh(scene.bot)
    assert scene.bot.workspace_state == "ready" and scene.bot.relay_server_id == scene.old.id
    assert ("workspace-delta", "abort") in _workspace_steps(scene.seen)


async def test_an_idle_employee_is_copied_once(db_session, scene):
    await scene.finish_turn()
    await switch(db_session, scene)
    assert scene.passes() == [True]
