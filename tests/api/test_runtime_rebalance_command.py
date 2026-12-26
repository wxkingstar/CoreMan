"""命令行重新分配运行时（`runtimes rebalance`）：默认只看方案，换谁由 --apply 等选项定。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot
from coreman.core.relay.models import default_model, load_catalog
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.integration.auto_switch_helpers import account_quota, other_relay
from tests.integration.evacuate_helpers import crew, switch_tasks
from tests.integration.test_rebalance import _log


@pytest.fixture
async def scene(db_session: AsyncSession) -> SimpleNamespace:
    """四位员工：演示00 的运行时登录失效、演示01 的账号撑不到重置，这两位必须换；演示02 在 Codex
    上够用，只是更优先的 Claude 有余量；演示03 没用过，不动。node-4、node-5 的 Claude 空着。"""
    bots, home, _ = await crew(db_session, 4)
    broken = await other_relay(db_session, "node-2", health_status="auth_fail")
    codex = await other_relay(db_session, "node-3", "codex", used=(5, 40))
    for name in ("node-4", "node-5"):
        await other_relay(db_session, name, used=(5, 5))
    await account_quota(db_session, "claude", "a@example.com", used=(10, 75))
    bots[0].relay_server_id, bots[2].relay_server_id = broken.id, codex.id
    codex_model = default_model("codex", await load_catalog(db_session))
    assert codex_model is not None
    bots[2].model = codex_model
    db_session.add_all(
        [_log(bots[0], broken, 50), _log(bots[1], home, 600), _log(bots[2], codex, 100)]
    )
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob")
    return SimpleNamespace(bots=bots)


async def moved(session: AsyncSession) -> dict[str, tuple[str, str]]:
    """排上了切换作业的员工：换到哪个实例、用什么模型。"""
    found = {}
    for task in await switch_tasks(session):
        bot = await session.get(Bot, task.bot_id)
        assert bot is not None and task.payload["origin"] == "admin"
        found[bot.name] = (task.payload["target_relay_server_id"], task.payload["model"])
    return found


async def plan(run) -> dict[str, tuple[str, str]]:  # type: ignore[no-untyped-def]
    """方案里每位员工该在哪个实例、用什么模型。"""
    code, out, err = await run("runtimes", "rebalance", "--json", "--as", "ops")
    assert code == 0, err
    return {i["name"]: (i["to"]["relay_id"], i["to"]["model"]) for i in json.loads(out)["items"]}


async def test_preview_lists_the_plan_and_changes_nothing(cli, db_session, scene):  # noqa: F811
    code, _, err = await cli("runtimes", "rebalance", "--as", "bob")
    assert code == 1 and err.strip()

    code, out, err = await cli("runtimes", "rebalance", "--as", "ops")
    assert code == 0, err
    lines = out.splitlines()
    (first,) = [line for line in lines if line.startswith("演示00")]
    assert "node-2 / claude" in first and "现在的运行时不可用" in first
    (second,) = [line for line in lines if line.startswith("演示01")]
    assert "node-1 / claude" in second and "现在的账号撑不到重置" in second
    # 换 AI 的那位单独说明默认不动；不用换的不列。
    (third,) = [line for line in lines if line.startswith("演示02")]
    assert "node-3 / codex" in third and "更优先的 AI 有余量" in third
    assert "其中 1 位" in out and "--with-priority" in out
    assert "这是预览" in out and "演示03" not in out
    # 账号表：额度与方案前后的员工数。
    (pool,) = [line for line in lines if "a@example.com" in line]
    assert "75%" in pool and pool.endswith("2→1")

    assert await moved(db_session) == {}


async def test_all_and_json_show_everyone(cli, db_session, scene):  # noqa: F811
    code, out, err = await cli("runtimes", "rebalance", "--all", "--as", "ops")
    assert code == 0, err
    (idle,) = [line for line in out.splitlines() if line.startswith("演示03")]
    assert "（不动）" in idle and "7 天没用过" in idle

    code, out, err = await cli("runtimes", "rebalance", "--json", "--as", "ops")
    assert code == 0, err
    assert {i["name"]: i["changed"] for i in json.loads(out)["items"]} == {
        "演示00": True,
        "演示01": True,
        "演示02": True,
        "演示03": False,
    }


async def test_apply_needs_a_second_confirmation(cli, db_session, scene):  # noqa: F811
    code, _, err = await cli("runtimes", "rebalance", "--apply", "--as", "ops")
    assert code == 1 and "给 2 位员工" in err and "--yes" in err
    assert await moved(db_session) == {}


async def test_apply_moves_only_those_who_must_move(cli, db_session, scene):  # noqa: F811
    planned = await plan(cli)

    code, out, err = await cli("runtimes", "rebalance", "--apply", "--yes", "--as", "ops")
    assert code == 0, err
    # 换过去的就是方案里写的实例和模型；为了更优先的 AI 才换的那位默认不动。
    assert await moved(db_session) == {name: planned[name] for name in ("演示00", "演示01")}
    result = out[out.rindex("结果") :]
    assert "演示00" in result and "演示01" in result and "演示02" not in result
    for task in await switch_tasks(db_session):
        assert str(task.id) in result


async def test_with_priority_also_moves_those_with_a_better_ai(cli, db_session, scene):  # noqa: F811
    planned = await plan(cli)
    code, out, err = await cli(
        "runtimes", "rebalance", "--apply", "--with-priority", "--yes", "--as", "ops"
    )
    assert code == 0, err
    # 换了 AI 的那位按方案里写的新模型换，不是带着原来的模型过去。
    must_and_better = ("演示00", "演示01", "演示02")
    assert await moved(db_session) == {name: planned[name] for name in must_and_better}
    # 已经要一起换了，不再提醒加这个选项。
    assert "--with-priority" not in out and out.count("已排队") == 3


@pytest.mark.parametrize("by", ["bot_key", "name"])
async def test_skipped_employees_are_left_alone(cli, db_session, scene, by):  # noqa: F811
    skipped = scene.bots[0]
    skipped.name = "Demo00"
    await db_session.commit()
    # 标识和名字都认，不分大小写。
    given = getattr(skipped, by).upper()
    code, _, err = await cli(
        "runtimes", "rebalance", "--apply", "--yes", "--skip", given, "--as", "ops"
    )
    assert code == 0, err
    assert set(await moved(db_session)) == {"演示01"}


async def test_nothing_left_to_move_ends_without_a_confirmation(cli, db_session, scene):  # noqa: F811
    code, out, err = await cli(
        "runtimes", "rebalance", "--apply", "--skip", "演示00", "演示01", "--as", "ops"
    )
    assert code == 0 and "没有要换的员工" in out, err
    assert await moved(db_session) == {}
