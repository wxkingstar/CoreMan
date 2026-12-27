"""平台按环境变量名把这一轮的工具交给节点，名字要和驱动读的一样。

样例是 runtime_daemon/drivers/pkg/openai/testdata/turn_mounts.json，每个驱动的 turn_mounts_test.go
拿它核对「照这些变量挂得上哪些工具」。名字对不上时哪边都不报错：驱动当作这一轮没有，提示词却照样
说可以用。所以平台这边改了变量名，样例要跟着改，四个驱动才会一起核对。
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from coreman.core.db.models import Bot, BotHumanPartner, User, UserIdentity
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler.cron import run_tick
from coreman.runtime.worker.cron_handler import CronRunHandler
from tests.api.test_open_scene_matrix import (
    SCENES,
    open_turn,
    world,  # noqa: F401
)
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_cron_handler import claim
from tests.integration.test_cron_scheduler import job
from tests.integration.worker_helpers import build_ctx

pytestmark = pytest.mark.usefixtures("assistant_master")

SAMPLES = json.loads(
    (
        Path(__file__).parents[2] / "runtime_daemon/drivers/pkg/openai/testdata/turn_mounts.json"
    ).read_text()
)


@pytest.mark.parametrize("name", list(SAMPLES))
async def test_turn_carries_the_names_the_drivers_look_up(world, name):  # noqa: F811
    """样例里的一轮叫什么，就照场景表里同名的回合真开一轮。"""
    sample = SAMPLES[name]["env"]
    turn = await open_turn(world, *await SCENES[name](world))

    sent = {key: turn.env[key] for key in sample if key in turn.env}
    # 凭证每轮重新签发，样例里只写它是哪个变量的值。
    sent |= {key: f"value of {key}" for key, value in sent.items() if "TOKEN" in key and value}
    # 样例只留一个业务系统，这一轮还挂了技能和任务工具。
    systems = json.loads(sent.get("COREMAN_SYSTEM_MCPS", "[]"))
    sent["COREMAN_SYSTEM_MCPS"] = json.dumps([m for m in systems if m["key"] == "lookup"])
    assert sent == sample
    # 平台新加一个 MCP 位置，也要写进样例，让驱动一起认。
    assert {key for key, value in turn.env.items() if value.endswith("/mcp")} == {
        key for key, value in sample.items() if value.endswith("/mcp")
    }


async def test_scheduled_run_asks_colleagues_through_the_same_names(db_session, db_engine):
    """定时执行不走对话的准备流程，「请同事帮忙」的地址和凭证是它自己填的。"""
    now = datetime.now(UTC)
    scheduled = await job(db_session, now, target_chats=["test-group"])
    bot = await db_session.get(Bot, scheduled.bot_id)
    bot.platform = "feishu"
    helper = User(login_name="expert", display_name="Stock Expert")
    db_session.add(helper)
    await db_session.flush()
    db_session.add_all(
        [
            UserIdentity(
                user_id=scheduled.created_by, platform="feishu", platform_user_id="creator-id"
            ),
            UserIdentity(user_id=helper.id, platform="feishu", platform_user_id="expert-id"),
            BotHumanPartner(source_bot_id=bot.id, user_id=helper.id, responsibility="stock"),
        ]
    )
    await db_session.commit()
    await run_tick(make_session_factory(db_engine), now)
    relay = FakeRelay("normal")
    task = await claim(db_session)
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: relay.client())
    await CronRunHandler().run(ctx)

    env = relay.requests[0]["env_vars"]
    names = {"COREMAN_COLLABORATION_URL", "COREMAN_COLLABORATION_TOKEN"}
    assert names <= SAMPLES["group"]["env"].keys()
    assert {key for key, value in env.items() if key in names and value} == names
