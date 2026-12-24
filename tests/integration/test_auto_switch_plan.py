"""plan_switch：给一位员工排出额度用完时可以换去的地方。"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.auto_switch import card_target, mode, plan_switch
from coreman.core.db.models import (
    Bot,
    ModelProvider,
    RelayProviderBinding,
    RelayServer,
    RuntimeNode,
    Team,
    User,
)
from coreman.core.relay import node_links
from tests.fakes.runtime_node import add_node
from tests.integration.auto_switch_helpers import (
    account_quota,
    backend,
    bring_online,
    other_relay,
    seat,
)
from tests.integration.worker_helpers import seed_bot

S1, S2, S3 = "aaaaaaaaaaaa", "bbbbbbbbbbbb", "cccccccccccc"


async def home(session: AsyncSession, bot: Bot, **providers: dict) -> RuntimeNode:
    """员工所在的节点上线，并按给定的能力上报。"""
    relay = await session.get(RelayServer, bot.relay_server_id)
    assert relay is not None
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    return await bring_online(session, node, providers or None)


def brief(plan) -> list[tuple]:  # type: ignore[no-untyped-def]
    return [(c.tier, c.kind, c.node_name, c.provider, c.seat_id) for c in plan]


async def test_candidates_come_out_in_the_five_tiers(db_session: AsyncSession) -> None:
    bot, relay, _ = await seed_bot(db_session)
    node = await home(
        db_session,
        bot,
        claude=backend(seat("default", "a@example.com", active=True), seat(S1, "b@example.com")),
        codex=backend(),
    )
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    # 本机的另一种 AI：同一份目录、另一种底座。
    await other_relay(db_session, "node-1", "codex", node=node)
    far = await other_relay(
        db_session, "node-2", "claude", capabilities={"claude": backend(), "codex": backend()}
    )
    far_node = await db_session.get(RuntimeNode, far.runtime_node_id)
    await other_relay(db_session, "node-2", "codex", node=far_node)
    near = await other_relay(db_session, "node-3", "claude")
    # 换运行时探测过：node-3 与本机是共享盘上的同一份目录。
    await node_links.record(db_session, node.id, near.runtime_node_id, True, datetime.now(UTC))
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert brief(plan) == [
        (1, "seat", "node-1", "claude", S1),
        (2, "relay", "node-3", "claude", None),
        (3, "relay", "node-2", "claude", None),
        (4, "relay", "node-1", "codex", None),
        (5, "relay", "node-2", "codex", None),
    ]
    first, shared, _, same_node, _ = plan
    assert first.relay_id == relay.id and first.account == "b@example.com"
    assert (first.capacity, first.used, first.lossy, first.needs_probe) == (
        "ok",
        30.0,
        False,
        False,
    )
    assert shared.relay_id == near.id and not shared.lossy
    # 只有换了底座的才算有损。
    assert [c.lossy for c in plan] == [False, False, False, True, True]
    assert same_node.as_json()["relay_id"] == str(same_node.relay_id)


async def test_seats_that_cannot_take_work_are_left_out(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    soon = datetime.now(UTC) + timedelta(hours=1)
    await home(
        db_session,
        bot,
        claude=backend(
            seat("default", "a@example.com", active=True),
            # 没登录。
            seat(S1, "", login="required"),
            # 账号已知用完。
            seat(S2, "c@example.com"),
            # 和当前席位是同一个账号：窗口满了，本身就算用完。
            seat(S3, "a@example.com"),
        ),
    )
    await account_quota(db_session, "claude", "c@example.com", exhausted_until=soon)
    await account_quota(db_session, "claude", "a@example.com", used=(100, 40))
    await db_session.commit()
    assert await plan_switch(db_session, bot, datetime.now(UTC)) == []


async def test_seat_without_any_reading_needs_a_probe_first(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    await home(
        db_session,
        bot,
        claude=backend(
            seat("default", "a@example.com", active=True),
            seat(S1, "b@example.com"),
            seat(S2, "c@example.com"),
            seat(S3, "d@example.com"),
        ),
    )
    await account_quota(db_session, "claude", "c@example.com", used=(95, 10))
    await account_quota(db_session, "claude", "d@example.com", used=(10, 10))
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    # 可用的在前，不知道的其次（动手前先读一次），紧张的最后。
    assert [(c.seat_id, c.capacity, c.needs_probe) for c in plan] == [
        (S3, "ok", False),
        (S1, "unknown", True),
        (S2, "tight", False),
    ]


async def test_old_node_without_seat_switching_has_no_seat_candidates(
    db_session: AsyncSession,
) -> None:
    bot, _, _ = await seed_bot(db_session)
    cap = backend(seat("default", "a@example.com", active=True), seat(S1, "b@example.com"))
    cap.pop("seat_switch_v1")
    await home(db_session, bot, claude=cap)
    await db_session.commit()
    assert await plan_switch(db_session, bot, datetime.now(UTC)) == []


async def test_unusable_runtimes_are_left_out(db_session: AsyncSession) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await home(db_session, bot)
    good = await other_relay(db_session, "good")
    await other_relay(db_session, "disabled", is_active=False)
    offline = await other_relay(db_session, "offline")
    draining = await other_relay(db_session, "draining")
    await other_relay(
        db_session, "signed-out", capabilities={"claude": {"installed": True, "login": "required"}}
    )
    await other_relay(db_session, "down", health_status="auth_fail")
    await other_relay(db_session, "full", used=(100, 20))
    await other_relay(db_session, "admins-only", visibility="admins")
    team = Team(slug="other", name_zh="别的团队")
    db_session.add(team)
    await db_session.flush()
    await other_relay(db_session, "other-team", team_id=team.id)
    await other_relay(db_session, "pool", assistant_pool=True)
    for row, change in ((offline, {"heartbeat_at": None}), (draining, {"draining": True})):
        node = await db_session.get(RuntimeNode, row.runtime_node_id)
        assert node is not None
        for key, value in change.items():
            setattr(node, key, value)
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [c.relay_id for c in plan] == [good.id]
    # 无人值守时创建人按普通成员算：创建人是管理者，仅管理员可见和别的团队的实例也不去。
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    creator.role = "platform_admin"
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert {c.node_name for c in plan} == {"good"}
    # 有人在场（限流切换卡片）时按这个人的身份算：管理者照旧去得了这两类。
    plan = await plan_switch(db_session, bot, datetime.now(UTC), setting="on", actor=creator)
    assert {c.node_name for c in plan} == {"good", "admins-only", "other-team"}


async def test_runtime_on_the_same_exhausted_account_is_left_out(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    await home(db_session, bot, claude=backend(seat("default", "a@example.com", active=True)))
    # 另一台节点登录的是同一个账号：实例列上的数还是旧的，账号已经记了用完。
    twin = await other_relay(
        db_session,
        "twin",
        capabilities={"claude": backend(seat("default", "A@Example.com", active=True))},
    )
    spare = await other_relay(
        db_session,
        "spare",
        capabilities={"claude": backend(seat("default", "b@example.com", active=True))},
    )
    await account_quota(
        db_session,
        "claude",
        "a@example.com",
        used=(40, 40),
        exhausted_until=datetime.now(UTC) + timedelta(hours=2),
    )
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [c.relay_id for c in plan] == [spare.id] and twin.id not in {c.relay_id for c in plan}
    assert plan[0].account == "b@example.com"


async def test_order_inside_a_tier(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    await home(db_session, bot)
    tight = await other_relay(db_session, "tight", used=(92, 10))
    unknown = await other_relay(db_session, "unknown", used=None)
    busy = await other_relay(db_session, "busy", used=(10, 30))
    idle = await other_relay(db_session, "idle", used=(10, 30))
    lowest = await other_relay(db_session, "lowest", used=(5, 20))
    twin = await other_relay(db_session, "a-twin", used=(10, 30))
    # busy 上已经绑了一位员工：用量并列时排在没人用的后面。
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    db_session.add(
        Bot(
            bot_key="other_bot",
            platform="wecom",
            name="另一位",
            created_by=creator.id,
            relay_server_id=busy.id,
            model=bot.model,
            working_dir="/data/skills/other_bot",
            credentials_enc=bot.credentials_enc,
        )
    )
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [c.relay_id for c in plan] == [
        lowest.id,
        twin.id,
        idle.id,
        busy.id,
        unknown.id,
        tight.id,
    ]
    assert [c.needs_probe for c in plan] == [False, False, False, False, True, False]
    assert plan[3].bound == 1


async def test_bot_setting_limits_the_plan(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    await home(
        db_session,
        bot,
        claude=backend(seat("default", "a@example.com", active=True), seat(S1, "b@example.com")),
    )
    await account_quota(db_session, "claude", "b@example.com")
    await other_relay(db_session, "node-2")
    await db_session.commit()
    now = datetime.now(UTC)
    assert len(await plan_switch(db_session, bot, now)) == 2
    bot.auto_switch = "seat_only"
    assert brief(await plan_switch(db_session, bot, now)) == [(1, "seat", "node-1", "claude", S1)]
    bot.auto_switch = "off"
    assert await plan_switch(db_session, bot, now) == []
    # 个人助理不论这一列是什么，都只跟着换席位。（只改内存里的对象：助理记录另有一组必填列。）
    with db_session.no_autoflush:
        bot.auto_switch, bot.kind, bot.assistant_state = "on", "assistant", "active"
        assert brief(await plan_switch(db_session, bot, now)) == [
            (1, "seat", "node-1", "claude", S1)
        ]
        bot.auto_switch = "off"
        assert brief(await plan_switch(db_session, bot, now)) == [
            (1, "seat", "node-1", "claude", S1)
        ]
    await db_session.rollback()


async def test_same_model_setting_keeps_the_bot_on_its_model(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    node = await home(
        db_session,
        bot,
        claude=backend(seat("default", "a@example.com", active=True), seat(S1, "b@example.com")),
        codex=backend(),
    )
    await account_quota(db_session, "claude", "b@example.com")
    # 另一种 AI；同一种 AI 但白名单里没有员工的模型（「都可以换」会退回它的默认模型）；
    # 同一种 AI、有员工的模型。
    await other_relay(db_session, "node-1", "codex", node=node)
    await other_relay(db_session, "narrow", supported_models_mode="restricted", supported_models=[])
    keep = await other_relay(db_session, "keep")
    from coreman.core.relay.models import default_model, load_catalog

    bot.model = default_model("claude", await load_catalog(db_session))
    await db_session.commit()
    now = datetime.now(UTC)
    assert len(await plan_switch(db_session, bot, now)) == 4
    bot.auto_switch = "same_model"
    plan = await plan_switch(db_session, bot, now)
    assert brief(plan) == [
        (1, "seat", "node-1", "claude", S1),
        (3, "relay", "keep", "claude", None),
    ]
    assert plan[1].relay_id == keep.id
    # 目录里没有这个模型时也只换席位，不退回实例的默认模型。
    bot.model = "retired-or-unknown-model"
    assert brief(await plan_switch(db_session, bot, now)) == [(1, "seat", "node-1", "claude", S1)]
    await db_session.rollback()


async def test_opencode_seats_count_as_usable_until_they_hit_the_limit(
    db_session: AsyncSession,
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    relay.model_provider = "opencode"
    bot.model = "opencode/demo"
    node = await home(
        db_session,
        bot,
        opencode=backend(
            seat("default", "opencode-go", active=True),
            seat(S1, "opencode-go"),
            seat(S2, "opencode-go"),
        ),
    )
    # OpenCode 的账号按席位区分：同一个服务商名的三个席位各是各的账号。
    await account_quota(
        db_session,
        "opencode",
        f"opencode-go#{node.id}:{S2}",
        used=None,
        exhausted_until=datetime.now(UTC) + timedelta(minutes=20),
    )
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [(c.seat_id, c.capacity, c.used, c.needs_probe, c.account) for c in plan] == [
        (S1, "ok", None, False, "opencode-go")
    ]


async def test_antigravity_is_its_own_backend_and_its_seats_are_never_chosen(
    db_session: AsyncSession,
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    node = await home(
        db_session,
        bot,
        claude=backend(seat("default", "a@example.com", active=True)),
        antigravity=backend(seat("default", "g@example.com", active=True)),
    )
    # 作为目标：另一种底座，按它自己上报的两个窗口判断余量。
    here = await other_relay(db_session, "node-1", "antigravity", node=node, used=(30, 40))
    await other_relay(
        db_session,
        "node-2",
        "antigravity",
        used=(100, 40),
        capabilities={"antigravity": backend(seat("default", "full@example.com", active=True))},
    )
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [(c.tier, c.kind, c.provider, c.relay_id, c.lossy, c.used) for c in plan] == [
        (4, "relay", "antigravity", here.id, True, 40.0)
    ]
    # 员工本来就在 Antigravity 上，本机只有默认席位：没有第 1 层；别的底座都是跨底座。
    bot.relay_server_id, bot.model = here.id, "antigravity/demo"
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [(c.tier, c.kind, c.provider, c.relay_id) for c in plan] == [
        (4, "relay", "claude", relay.id)
    ]
    # 本机的 Antigravity 有两个已登录的席位，另一台机器上还有一个有余量的 Antigravity：
    # 换席位要对调正在跑的对话也在用的令牌文件，所以自动切换从不选它的席位，只换去别的实例。
    node.capabilities = {
        **node.capabilities,
        "antigravity": backend(
            seat("default", "g@example.com", active=True), seat(S1, "h@example.com")
        ),
    }
    far = await other_relay(
        db_session,
        "node-3",
        "antigravity",
        capabilities={"antigravity": backend(seat("default", "k@example.com", active=True))},
    )
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [(c.tier, c.kind, c.provider, c.relay_id) for c in plan] == [
        (3, "relay", "antigravity", far.id),
        (4, "relay", "claude", relay.id),
    ]
    assert await plan_switch(db_session, bot, datetime.now(UTC), setting="seat_only") == []
    # 同样两个席位的 Codex 照常有第 1 层。
    node.capabilities = {
        **node.capabilities,
        "codex": backend(seat("default", "c@example.com", active=True), seat(S2, "d@example.com")),
    }
    codex = await other_relay(db_session, "node-1", "codex", node=node)
    bot.relay_server_id, bot.model = codex.id, "codex/demo"
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [(c.tier, c.kind, c.provider, c.seat_id) for c in plan if c.kind == "seat"] == [
        (1, "seat", "codex", S2)
    ]


async def test_target_without_a_usable_model_is_left_out(db_session: AsyncSession) -> None:
    from sqlalchemy import update

    from coreman.core.db.models import ModelCatalog

    bot, _, _ = await seed_bot(db_session)
    node = await home(db_session, bot, claude=backend(), codex=backend())
    await other_relay(db_session, "node-1", "codex", node=node)
    await db_session.execute(
        update(ModelCatalog).where(ModelCatalog.provider == "codex").values(retired=True)
    )
    await db_session.commit()
    assert await plan_switch(db_session, bot, datetime.now(UTC)) == []


async def test_unbound_bot_has_no_plan(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    bot.relay_server_id = None
    await db_session.commit()
    assert await plan_switch(db_session, bot, datetime.now(UTC)) == []


async def test_node_links_keep_the_latest_probe_result(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    node = await home(db_session, bot)
    other = await other_relay(db_session, "node-2")
    third = await other_relay(db_session, "node-3")
    now = datetime.now(UTC)
    assert other.runtime_node_id is not None and third.runtime_node_id is not None
    # 两个方向记的是同一行；同一台节点不记。
    await node_links.record(db_session, node.id, other.runtime_node_id, True, now)
    await node_links.record(db_session, third.runtime_node_id, node.id, False, now)
    await node_links.record(db_session, node.id, node.id, True, now)
    await db_session.commit()
    assert await node_links.shared_with(db_session, node.id) == {other.runtime_node_id}
    assert await node_links.shared_with(db_session, other.runtime_node_id) == {node.id}
    assert await node_links.shared_with(db_session, third.runtime_node_id) == set()
    # 以最近一次探测为准。
    await node_links.record(db_session, other.runtime_node_id, node.id, False, now)
    await db_session.commit()
    assert await node_links.shared_with(db_session, node.id) == set()


async def _node(
    session: AsyncSession,
    name: str,
    root: str,
    seen: datetime | None,
    born: datetime,
    **values: str,
) -> RuntimeNode:
    """一台节点：`born` 注册，`seen` 最后一次连上。"""
    node = await add_node(
        session, name=name, workspace_root=root, created_at=born, heartbeat_at=seen
    )
    for key, value in values.items():
        setattr(node, key, value)
    await session.flush()
    return node


async def test_where_a_directory_can_be_seen_from(db_session: AsyncSession) -> None:
    """挂着同一块盘的，隔着一台也算，盘挂在哪按各台的工作区换算；机器重新安装过的，前后两个节点都算。"""
    now = datetime.now(UTC)
    ago, month = now - timedelta(days=1), now - timedelta(days=30)
    old = await _node(db_session, "a", "/mnt/a", ago, month, machine_fingerprint="m1")
    beside = await _node(db_session, "b", "/mnt/b", now, month, machine_fingerprint="m2")
    far = await _node(db_session, "c", "/mnt/c", now, month, machine_fingerprint="m3")
    again = await _node(db_session, "a2", "/mnt/a", now, now, machine_fingerprint="m1")
    await _node(db_session, "d", "/mnt/a", now, now, machine_fingerprint="m4")
    await node_links.record(db_session, old.id, beside.id, True, now)
    await node_links.record(db_session, beside.id, far.id, True, now)

    async def seen(node: RuntimeNode, path: str) -> set[tuple[uuid.UUID, str]]:
        return await node_links.seen_at(db_session, node, path)

    everywhere = {
        (old.id, "/mnt/a/x"),
        (again.id, "/mnt/a/x"),
        (beside.id, "/mnt/b/x"),
        (far.id, "/mnt/c/x"),
    }
    # 从哪台看都一样：新装出来的节点还没探过，用的是原来那个节点探明的。
    assert await seen(old, "/mnt/a/x") == everywhere
    assert await seen(again, "/mnt/a/x") == everywhere
    assert await seen(far, "/mnt/c/x") == everywhere
    # 不在工作区里的，说不出它在共用盘的另一台上是哪里。
    assert await seen(old, "/srv/x") == {(old.id, "/srv/x"), (again.id, "/srv/x")}


@pytest.mark.parametrize(
    ("marks", "since", "changed", "loose", "sure"),
    [
        (("m1", "m1"), 1, "hostname", True, True),
        (("m1", "m2"), 1, None, False, False),
        # 有一边没报过指纹：看主机名和系统用户。
        ((None, None), 1, None, True, True),
        (("m1", None), 1, "hostname", True, False),
        ((None, "m1"), 1, "username", True, False),
        # 新的注册之后原来那个又连上过，或者从没连上过。
        (("m1", "m1"), -1, None, False, False),
        (("m1", "m1"), None, None, False, False),
    ],
)
async def test_which_nodes_count_as_one_machine_installed_twice(
    db_session: AsyncSession,
    marks: tuple[str | None, str | None],
    since: int | None,
    changed: str | None,
    loose: bool,
    sure: bool,
) -> None:
    now = datetime.now(UTC)
    last = None if since is None else now - timedelta(minutes=since)
    old = await _node(db_session, "a", "/mnt/a", last, now - timedelta(days=30))
    again = await _node(db_session, "a2", "/mnt/a", now, now)
    old.machine_fingerprint, again.machine_fingerprint = marks
    if changed is not None:
        setattr(again, changed, "another")
    await db_session.flush()
    for one, other in ((old, again), (again, old)):
        for strict, found in ((False, loose), (True, sure)):
            seen = await node_links.seen_at(db_session, one, "/mnt/a/x", sure=strict)
            assert ((other.id, "/mnt/a/x") in seen) is found, (one.name, strict)


async def test_a_wrong_guess_does_not_hide_the_right_place(db_session: AsyncSession) -> None:
    """b 早就断了、没报过指纹，后来注册的 c2 看着也像它重新安装的；c2 其实是 c 重新安装的，目录在
    c 的路径上。猜的那个不能占了位置。"""
    now = datetime.now(UTC)
    month = now - timedelta(days=30)
    here = await _node(db_session, "a", "/mnt/a", now, month)
    gone = await _node(db_session, "b", "/mnt/b", now - timedelta(days=3), month)
    old = await _node(db_session, "c", "/mnt/c", now - timedelta(days=1), month)
    again = await _node(db_session, "c2", "/mnt/c", now, now)
    await node_links.record(db_session, here.id, gone.id, True, now)
    await node_links.record(db_session, gone.id, old.id, True, now)
    seen = await node_links.seen_at(db_session, here, "/mnt/a/x")
    assert (again.id, "/mnt/c/x") in seen


async def test_nested_workspaces_do_not_go_round_forever(db_session: AsyncSession) -> None:
    """重新安装时工作区换成了外面一层，前后两个节点又都连着同一块共享盘：换算不会没完没了。"""
    now = datetime.now(UTC)
    old = await _node(db_session, "a", "/mnt/in", now - timedelta(days=1), now - timedelta(days=30))
    again = await _node(db_session, "a2", "/mnt", now, now)
    disk = await _node(db_session, "b", "/disk", now, now - timedelta(days=30), hostname="b")
    await node_links.record(db_session, old.id, disk.id, True, now)
    await node_links.record(db_session, again.id, disk.id, True, now)
    async with asyncio.timeout(10):
        seen = await node_links.seen_at(db_session, old, "/mnt/in/x", sure=True)
    assert seen == {
        (old.id, "/mnt/in/x"),
        (again.id, "/mnt/in/x"),
        (again.id, "/mnt/x"),
        (disk.id, "/disk/x"),
        (disk.id, "/disk/in/x"),
    }


async def test_mode_setting_defaults_to_observe_and_ignores_garbage(  # type: ignore[no-untyped-def]
    db_engine, db_session
) -> None:
    from coreman.core.db.models import Setting
    from coreman.core.db.session import make_session_factory
    from coreman.core.settings_store import SettingsStore

    store = SettingsStore(make_session_factory(db_engine))
    assert await mode(store) == "observe"
    db_session.add(Setting(key="auto_switch_mode", value="on"))
    await db_session.commit()
    store.invalidate()
    assert await mode(store) == "on"
    row = await db_session.get(Setting, "auto_switch_mode")
    assert row is not None
    row.value = "sometimes"
    await db_session.commit()
    store.invalidate()
    assert await mode(store) == "observe"


async def test_node_links_store_one_row_per_pair_in_either_order(db_session: AsyncSession) -> None:
    from sqlalchemy import func, select

    from coreman.core.db.models import RuntimeNodeLink

    bot, _, _ = await seed_bot(db_session)
    node = await home(db_session, bot)
    other = await other_relay(db_session, "node-2")
    assert other.runtime_node_id is not None
    now = datetime.now(UTC)
    await node_links.record(db_session, node.id, other.runtime_node_id, True, now)
    await node_links.record(db_session, other.runtime_node_id, node.id, True, now)
    await db_session.commit()
    rows = list(await db_session.scalars(select(RuntimeNodeLink)))
    assert len(rows) == 1
    assert str(rows[0].node_a) < str(rows[0].node_b)
    assert await db_session.scalar(select(func.count()).select_from(RuntimeNodeLink)) == 1


async def _with_best_relay(db_session: AsyncSession, **home_caps: dict):  # type: ignore[no-untyped-def]
    """员工所在节点上线，另有一台用量很低的候选；返回 (bot, 候选)。"""
    bot, _, _ = await seed_bot(db_session)
    await home(db_session, bot, **home_caps)
    best = await other_relay(db_session, "best", used=(1, 1))
    await db_session.commit()
    return bot, best


async def test_disabled_or_missing_creator_limits_the_plan_to_seats(
    db_session: AsyncSession,
) -> None:
    bot, _, _ = await seed_bot(db_session)
    await home(
        db_session,
        bot,
        claude=backend(seat("default", "a@example.com", active=True), seat(S1, "b@example.com")),
    )
    await account_quota(db_session, "claude", "b@example.com")
    # 公共池里的另一台：创建人账号在用时去得了。
    await other_relay(db_session, "spare", used=(1, 1))
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    await db_session.commit()
    now = datetime.now(UTC)
    assert [c.tier for c in await plan_switch(db_session, bot, now)] == [1, 3]
    creator.status = "disabled"
    await db_session.commit()
    assert brief(await plan_switch(db_session, bot, now)) == [(1, "seat", "node-1", "claude", S1)]
    # 创建人记录不存在时同样处理。
    with db_session.no_autoflush:
        bot.created_by = uuid.uuid4()
        assert brief(await plan_switch(db_session, bot, now)) == [
            (1, "seat", "node-1", "claude", S1)
        ]
    await db_session.rollback()


async def test_never_back_to_the_current_account(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    await home(
        db_session,
        bot,
        claude=backend(
            seat("default", "a@example.com", active=True),
            # 同一个账号的备用席位。
            seat(S1, "A@example.com"),
        ),
    )
    # 另一台节点登录的是同一个账号，账号行没有记用完，用量还很低。
    twin = await other_relay(
        db_session,
        "twin",
        used=(1, 1),
        capabilities={"claude": backend(seat("default", "a@example.com", active=True))},
    )
    ok = await other_relay(
        db_session,
        "ok",
        used=(50, 50),
        capabilities={"claude": backend(seat("default", "z@example.com", active=True))},
    )
    await account_quota(db_session, "claude", "a@example.com", used=(1, 1))
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [c.relay_id for c in plan] == [ok.id] and twin.id not in {c.relay_id for c in plan}


async def test_bot_that_cannot_be_switched_has_no_plan(db_session: AsyncSession) -> None:
    bot, _ = await _with_best_relay(db_session)
    now = datetime.now(UTC)
    assert len(await plan_switch(db_session, bot, now)) == 1
    bot.enabled = False
    await db_session.commit()
    assert await plan_switch(db_session, bot, now) == []
    bot.enabled = True
    await db_session.commit()
    for state in ("migrating", "initializing", "busy"):
        bot.workspace_state = state
        await db_session.commit()
        assert await plan_switch(db_session, bot, now) == [], state
    bot.workspace_state = "ready"
    await db_session.commit()
    assert len(await plan_switch(db_session, bot, now)) == 1
    with db_session.no_autoflush:
        bot.kind, bot.assistant_state = "assistant", "disabled"
        assert await plan_switch(db_session, bot, now) == []
    await db_session.rollback()
    bot.relay_server_id = None
    await db_session.commit()
    assert await plan_switch(db_session, bot, now) == []


async def test_private_runtime_is_only_for_its_owner(db_session: AsyncSession) -> None:
    bot, _ = await _with_best_relay(db_session)
    stranger = User(login_name="stranger", display_name="别人", email="s@example.test")
    db_session.add(stranger)
    await db_session.flush()
    private = await other_relay(
        db_session, "private", visibility="private", owner_id=stranger.id, used=(0, 0)
    )
    await db_session.commit()
    now = datetime.now(UTC)
    assert private.id not in {c.relay_id for c in await plan_switch(db_session, bot, now)}
    private.owner_id = bot.created_by
    await db_session.commit()
    plan = await plan_switch(db_session, bot, now)
    assert private.id in {c.relay_id for c in plan}


async def test_inactive_node_pending_root_and_unhealthy_instances_are_left_out(
    db_session: AsyncSession,
) -> None:
    bot, best = await _with_best_relay(db_session)
    inactive = await other_relay(db_session, "inactive-node", used=(0, 0))
    pending = await other_relay(db_session, "root-pending", used=(0, 0))
    down = await other_relay(db_session, "down", used=(0, 0), health_status="down")
    slow = await other_relay(db_session, "slow", used=(0, 0), health_status="timeout")
    for row, change in (
        (inactive, {"is_active": False}),
        (pending, {"root_change": {"status": "pending"}}),
    ):
        node = await db_session.get(RuntimeNode, row.runtime_node_id)
        assert node is not None
        for key, value in change.items():
            setattr(node, key, value)
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [c.relay_id for c in plan] == [best.id]
    assert {inactive.id, pending.id, down.id, slow.id}.isdisjoint({c.relay_id for c in plan})


async def test_target_without_a_usable_model_is_left_out_next_to_a_good_one(
    db_session: AsyncSession,
) -> None:
    from sqlalchemy import update

    from coreman.core.db.models import ModelCatalog

    bot, _, _ = await seed_bot(db_session)
    node = await home(db_session, bot, claude=backend(), codex=backend())
    await other_relay(db_session, "node-1", "codex", node=node, used=(0, 0))
    good = await other_relay(db_session, "good", used=(30, 30))
    await db_session.execute(
        update(ModelCatalog).where(ModelCatalog.provider == "codex").values(retired=True)
    )
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [(c.tier, c.relay_id, c.provider) for c in plan] == [(3, good.id, "claude")]


async def test_opencode_instance_as_a_relay_target(db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    node = await home(
        db_session,
        bot,
        claude=backend(),
        opencode=backend(seat("default", "opencode-go", active=True)),
    )
    target = await other_relay(db_session, "node-1", "opencode", node=node, used=None)
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [(c.tier, c.provider, c.relay_id, c.lossy) for c in plan] == [
        (4, "opencode", target.id, True)
    ]
    assert plan[0].as_json()["account"] == "opencode-go"
    assert plan[0].capacity == "ok" and plan[0].used is None


async def test_card_prefers_a_runtime_with_room_over_a_nearly_full_one(
    db_session: AsyncSession,
) -> None:
    bot, _, _ = await seed_bot(db_session)
    await home(db_session, bot)
    # 第 2 层（共享同一份目录）但 5 小时窗口已快满；第 3 层有余量。
    tight = await other_relay(db_session, "node-near", used=(95, 5))
    roomy = await other_relay(db_session, "node-far", used=(5, 5))
    await node_links.record(
        db_session,
        await bot_node_id(bot, db_session),
        tight.runtime_node_id,
        True,
        datetime.now(UTC),
    )
    await db_session.commit()
    user = await db_session.get(User, bot.created_by)
    assert user is not None
    now = datetime.now(UTC)
    plan = await plan_switch(db_session, bot, now, setting="on", actor=user)
    assert [(c.tier, c.capacity) for c in plan] == [(2, "tight"), (3, "ok")]
    target = await card_target(db_session, bot, user, now)
    assert target is not None and target.id == roomy.id
    # 只剩紧张的那一个时照样推荐它。
    roomy.is_active = False
    await db_session.commit()
    target = await card_target(db_session, bot, user, now)
    assert target is not None and target.id == tight.id


async def bot_node_id(bot: Bot, session: AsyncSession) -> uuid.UUID:
    relay = await session.get(RelayServer, bot.relay_server_id)
    assert relay is not None and relay.runtime_node_id is not None
    return relay.runtime_node_id


async def test_exhausted_accounts_can_be_listed_with_their_recovery_time(
    db_session: AsyncSession,
) -> None:
    from coreman.core.bots.auto_switch import Candidate

    bot, _, _ = await seed_bot(db_session)
    soon = datetime.now(UTC) + timedelta(minutes=40)
    await home(
        db_session,
        bot,
        claude=backend(
            seat("default", "a@example.com", active=True),
            seat(S1, "b@example.com"),
            seat(S2, "c@example.com"),
        ),
    )
    await account_quota(db_session, "claude", "b@example.com", used=None, exhausted_until=soon)
    await account_quota(db_session, "claude", "c@example.com", used=(10, 10))
    full = await other_relay(db_session, "full", used=(100, 20))
    await db_session.commit()
    now = datetime.now(UTC)
    # 平时用完的不进候选。
    assert [c.seat_id for c in await plan_switch(db_session, bot, now)] == [S2]
    # 算「都没余量时等到什么时候」要看它们：排在各层最后，带预计恢复时间。
    plan = await plan_switch(db_session, bot, now, exhausted=True)
    assert [(c.tier, c.seat_id or c.node_name, c.capacity) for c in plan] == [
        (1, S2, "ok"),
        (1, S1, "exhausted"),
        (3, "full", "exhausted"),
    ]
    assert plan[0].until is None and plan[1].until == soon
    assert plan[2].relay_id == full.id and plan[2].until is not None and plan[2].until > now
    # 切换作业的载荷里带着选中的候选：转成 JSON 再读回来是同一个。
    for candidate in plan:
        assert Candidate.from_json(candidate.as_json()) == candidate
    # 旧版本写的载荷没有 `until`，新版本写的可能多出这里不认识的键：都读得出来。
    legacy = {k: v for k, v in plan[0].as_json().items() if k != "until"}
    assert Candidate.from_json(legacy) == plan[0]
    assert Candidate.from_json({**plan[1].as_json(), "added_later": 1}) == plan[1]


async def test_unattended_plan_treats_a_manager_creator_as_a_plain_member(
    db_session: AsyncSession,
) -> None:
    bot, _ = await _with_best_relay(db_session)
    own, other, creators = (
        Team(slug="own", name_zh="员工的团队"),
        Team(slug="other", name_zh="别的团队"),
        Team(slug="creators", name_zh="创建人的团队"),
    )
    db_session.add_all([own, other, creators])
    stranger = User(login_name="stranger", display_name="别人", email="s@example.test")
    db_session.add(stranger)
    await db_session.flush()
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    # 创建人是管理者：手动切换时哪儿都能去。
    creator.role, creator.team_id, bot.team_id = "platform_admin", creators.id, own.id
    await other_relay(db_session, "own-team", team_id=own.id)
    await other_relay(db_session, "creator-team", team_id=creators.id)
    await other_relay(db_session, "other-team", team_id=other.id)
    await other_relay(db_session, "admins-only", visibility="admins")
    await other_relay(db_session, "mine", visibility="private", owner_id=creator.id)
    await other_relay(db_session, "theirs", visibility="private", owner_id=stranger.id)
    await db_session.commit()
    now = datetime.now(UTC)
    # 无人值守：只去公共池、员工或创建人所在团队的、创建人本人私有的。
    plan = await plan_switch(db_session, bot, now)
    assert {c.node_name for c in plan} == {"best", "own-team", "creator-team", "mine"}
    # 把已用完的也列出来（算恢复时间用）时范围一样。
    listed = await plan_switch(db_session, bot, now, exhausted=True)
    assert {c.node_name for c in listed} == {"best", "own-team", "creator-team", "mine"}
    # 有人在场（卡片）时按这个人的身份：管理者多出仅管理员可见的和别的团队的。
    plan = await plan_switch(db_session, bot, now, setting="on", actor=creator)
    assert {c.node_name for c in plan} == {
        "best",
        "own-team",
        "creator-team",
        "mine",
        "other-team",
        "admins-only",
    }


async def test_only_same_ai_candidates_on_the_same_directory_are_marked_rebind_only(
    db_session: AsyncSession,
) -> None:
    from coreman.core.bots.auto_switch import Candidate
    from coreman.core.db.models import Setting

    mirror = {"state_mirror_v1": True}
    bot, _, _ = await seed_bot(db_session)
    node = await home(
        db_session,
        bot,
        claude=backend(
            seat("default", "a@example.com", active=True), seat(S1, "b@example.com"), **mirror
        ),
        codex=backend(**mirror),
    )
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    await other_relay(db_session, "node-1", "codex", node=node)
    both = {"claude": backend(**mirror), "codex": backend(**mirror)}
    far = await other_relay(db_session, "node-2", "claude", capabilities=both)
    far_node = await db_session.get(RuntimeNode, far.runtime_node_id)
    await other_relay(db_session, "node-2", "codex", node=far_node)
    near = await other_relay(db_session, "node-3", "claude", capabilities=both)
    near_node = await db_session.get(RuntimeNode, near.runtime_node_id)
    await other_relay(db_session, "node-3", "codex", node=near_node)
    old = await other_relay(db_session, "node-4", "claude")
    for shared in (near, old):
        await node_links.record(
            db_session, node.id, shared.runtime_node_id, True, datetime.now(UTC)
        )
    await db_session.commit()
    tiers = [
        (1, "seat", "node-1", "claude", S1),
        (2, "relay", "node-3", "claude", None),
        (2, "relay", "node-4", "claude", None),
        (3, "relay", "node-2", "claude", None),
        (4, "relay", "node-1", "codex", None),
        (4, "relay", "node-3", "codex", None),
        (5, "relay", "node-2", "codex", None),
    ]

    # 开关默认关：谁都不标，顺序照旧。
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert brief(plan) == tiers and [c.rebind for c in plan] == [False] * 7

    db_session.add(Setting(key="session_state_mirror", value="on"))
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    # 顺序不变。只有「另一台节点上的同一份目录 + 同一种 AI + 两头节点都能镜像」的那一个标上：
    # 换席位不用标；node-4 没升级；node-2 是另一份存储；换了 AI 的（第 4、5 层）带不走原生会话，
    # 哪怕是在同一份目录上。
    assert brief(plan) == tiers
    assert [c.rebind for c in plan] == [False, True, False, False, False, False, False]
    marked = plan[1]
    assert marked.relay_id == near.id and marked.as_json()["rebind"] is True
    assert Candidate.from_json(marked.as_json()) == marked
    # 切换作业的载荷可能是升级前排的，没有这个键：按不是算。
    legacy = {k: v for k, v in marked.as_json().items() if k != "rebind"}
    assert Candidate.from_json(legacy).rebind is False


async def test_opencode_candidates_are_never_marked_rebind_only(db_session: AsyncSession) -> None:
    from coreman.core.db.models import Setting

    mirror = {"state_mirror_v1": True}
    bot, relay, _ = await seed_bot(db_session, model="opencode/demo-model")
    relay.model_provider = "opencode"
    node = await home(db_session, bot, opencode=backend(**mirror))
    near = await other_relay(
        db_session, "node-2", "opencode", capabilities={"opencode": backend(**mirror)}
    )
    await node_links.record(db_session, node.id, near.runtime_node_id, True, datetime.now(UTC))
    db_session.add(Setting(key="session_state_mirror", value="on"))
    await db_session.commit()

    plan = await plan_switch(db_session, bot, datetime.now(UTC))

    # OpenCode 的镜像比不出是不是最新的：同一份目录上的同种 AI 也照原来的流程换。
    assert [(c.tier, c.kind, c.rebind) for c in plan] == [(2, "relay", False)]


async def test_rebind_mark_needs_another_node_a_shared_directory_and_a_plain_employee(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.bots import rebind
    from coreman.core.db.models import Setting
    from coreman.core.runtime_nodes import state_mirror

    mirror = {"state_mirror_v1": True}
    bot, _, _ = await seed_bot(db_session)
    node = await home(db_session, bot, claude=backend(**mirror))
    # 同一台节点上的另一个 Claude 实例：同一份原生会话，没有「带过去」可言。
    beside = await other_relay(db_session, "node-1", "claude", node=node)
    # 记着不是同一份目录的另一台（哪怕两头都能镜像）。
    apart = await other_relay(
        db_session, "node-2", "claude", capabilities={"claude": backend(**mirror)}
    )
    await node_links.record(db_session, node.id, apart.runtime_node_id, False, datetime.now(UTC))
    db_session.add(Setting(key="session_state_mirror", value="on"))
    await db_session.commit()
    reads: list[int] = []
    original = state_mirror.enabled

    async def counted(session: AsyncSession) -> bool:
        reads.append(1)
        return await original(session)

    monkeypatch.setattr(state_mirror, "enabled", counted)

    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert {c.relay_id for c in plan} == {beside.id, apart.id}
    assert all(not c.rebind for c in plan)
    # 没有一个候选够得上：开关一次都不读。
    assert reads == []

    # 两台都是同一份目录、都能镜像：都标上，开关只读一次。
    near = await other_relay(
        db_session, "node-3", "claude", capabilities={"claude": backend(**mirror)}
    )
    also = await other_relay(
        db_session, "node-4", "claude", capabilities={"claude": backend(**mirror)}
    )
    for shared in (near, also):
        await node_links.record(
            db_session, node.id, shared.runtime_node_id, True, datetime.now(UTC)
        )
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert {c.relay_id for c in plan if c.rebind} == {near.id, also.id}
    assert reads == [1]

    # 个人助理不走只改绑定。
    reads.clear()
    monkeypatch.setattr(rebind, "is_assistant", lambda _bot: True)
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert plan and all(not c.rebind for c in plan) and reads == []


async def _external_only_relay(session: AsyncSession, *, name: str = "ext-only") -> RelayServer:
    """只暴露外部付费模型的实例（关闭订阅模型，并绑定一个外部供应商）。"""
    relay = await other_relay(
        session,
        name,
        "claude",
        allow_subscription_models=False,
        used=(1, 1),
        capabilities={"claude": backend(custom_provider_v1=True)},
    )
    provider = ModelProvider(
        slug=f"gw-{uuid.uuid4().hex[:6]}",
        display_name="GW",
        endpoints={"anthropic": "https://gw.example.com"},
        api_key_enc="enc",
        models=[
            {
                "id": "ext-model",
                "display_name": "Ext",
                "supports_xhigh": False,
                "supports_max": False,
            }
        ],
        is_active=True,
    )
    session.add(provider)
    await session.flush()
    binding = RelayProviderBinding(
        relay_server_id=relay.id,
        provider_id=provider.id,
        protocol="anthropic",
        allowed_models=["ext-model"],
        is_active=True,
    )
    binding.provider = provider
    session.add(binding)
    await session.flush()
    return relay


async def test_subscription_auto_switch_never_targets_external_paid_relay(
    db_session: AsyncSession,
) -> None:
    bot, _, _ = await seed_bot(db_session)
    await home(
        db_session,
        bot,
        claude=backend(seat("default", "a@example.com", active=True), seat(S1, "b@example.com")),
        codex=backend(),
    )
    await account_quota(db_session, "claude", "b@example.com")
    normal = await other_relay(db_session, "normal", "claude")
    external = await _external_only_relay(db_session)
    from coreman.core.relay.models import default_model, load_catalog

    bot.model = default_model("claude", await load_catalog(db_session))
    await db_session.commit()
    now = datetime.now(UTC)

    # 订阅模型限流切换只去仍有订阅模型的实例，不切到外部付费实例。
    plan = await plan_switch(db_session, bot, now)
    relay_targets = {c.relay_id for c in plan if c.kind == "relay"}
    assert normal.id in relay_targets
    assert external.id not in relay_targets

    bot.auto_switch = "same_model"
    await db_session.commit()
    plan = await plan_switch(db_session, bot, now)
    assert external.id not in {c.relay_id for c in plan if c.kind == "relay"}

    # 自动化切换的校验同样不会把订阅模型改写成 ext/ 模型。
    from coreman.core.bots.switch_relay import SwitchError, validate_switch

    actor = await db_session.get(User, bot.created_by)
    with pytest.raises(SwitchError):
        await validate_switch(
            db_session,
            bot=bot,
            target=external,
            model=None,
            actor=actor,
            member_ids=set(),
            unattended=True,
        )
