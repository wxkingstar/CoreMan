"""开轮「场景 × 能力」期望表：哪种回合挂上什么、明确不挂什么。固定的是现状。

`OpenStage._open` 用十几个场景开关（告警、无人在场、冷启动、讨论汇总、写进后台阶段、没人点名、
调度、助理调度来的一轮、静默、群承接、个人助理、单人群、任务会话……）决定这一轮挂哪些工具，
条件散在几百行里。这里把结果收成一张表 `EXPECTED`：一行是一种回合，一列是一项能力。

每一行都在同一套数据上真的开一轮：员工配了环境变量和三种交付方式的业务系统，装了账号池授权的
MCP 技能，节点声明了全部能力位，发言者有邮箱、存了个人凭证，有可以求助的同事和别的员工。
样样都「挂得上」，挂不挂只剩场景开关说了算。回合照 worker 的顺序走到开轮（`_resolve` →
单人群判断 → `_open`），断言看的是交给运行时的环境变量和系统提示词，不看 `_open` 里的中间变量。

这张表固定的是现状，不表示每一格都合理；改了挂载条件，就改表里对应的格子。
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select

from coreman.core.api_tasks import service as api_service
from coreman.core.assistants import voice
from coreman.core.assistants.kinds import HANDOVER_KIND
from coreman.core.auth.system_access import MCP_MOUNTS_ENV, MCP_RUNTIME_CAPABILITY, token_env_var
from coreman.core.bots.secrets import ENV_AAD
from coreman.core.bus import tasks
from coreman.core.chat import background_runs, bot_collaboration, sessions
from coreman.core.chat import dispatch as group_dispatch
from coreman.core.cloud_proxy import policy as cloud_policy
from coreman.core.db.models import (
    ApiClient,
    ApiClientGroupRoute,
    AssistantSettings,
    BackgroundRun,
    Bot,
    BotAlertSource,
    BotCollaboration,
    BotCollaborationRoute,
    BotHumanPartner,
    BotSkill,
    BusinessSystem,
    InboundEvent,
    OutboxItem,
    RelayServer,
    RuntimeNode,
    Skill,
    SkillMcpPool,
    SkillSource,
    Task,
    User,
    UserIdentity,
    UserReached,
    WorkTask,
    WorkTaskFeishuGrant,
)
from coreman.core.feishu_docs import policy as docs_policy
from coreman.core.feishu_personal import policy as personal_policy
from coreman.core.knowledge import mcp_pool
from coreman.core.personal_credentials import policy as credential_policy
from coreman.core.personal_credentials import store
from coreman.core.personal_schedules import ENV_PREFIX as SCHEDULE_PREFIX
from coreman.core.prompting.rich_cards import REPLY_FILES_PROMPT
from coreman.core.systems_catalog import policy as catalog_policy
from coreman.core.wecom_personal import policy as wecom_policy
from coreman.core.work_tasks import agent_tools, execute, group_create, runtime_switch
from coreman.core.work_tasks import feishu_access as fa
from coreman.core.work_tasks import service as task_service
from coreman.core.work_tasks import tools as work_task_tools
from coreman.runtime.worker.assistant_bot_help import AssistantBotHelpHandler
from coreman.runtime.worker.assistant_cold_start import AssistantColdStartHandler
from coreman.runtime.worker.chat import feishu_docs, solo
from coreman.runtime.worker.chat_handler import ChatTaskHandler
from tests.api.test_feishu_personal import setup as feishu_setup
from tests.api.test_wecom_personal import bind as wecom_bind
from tests.api.test_wecom_personal import setup as wecom_setup
from tests.api.test_work_task_feishu_access import connected
from tests.fakes.fake_relay import FakeRelay
from tests.integration.credential_helpers import FIELDS, VALUES
from tests.integration.dispatch_helpers import asked, help_task, target_bot
from tests.integration.lifecycle_helpers import APP_ID, TENANT
from tests.integration.test_alert_sources import ALERT_BOT
from tests.integration.test_alert_sources import CHAT as ALERT_CHAT
from tests.integration.test_alert_sources import alert as alert_message
from tests.integration.test_api_tasks import _trigger_sent
from tests.integration.test_assistant_platform_turn_handler import Handover, assistant, queued
from tests.integration.test_bot_collaboration import receipt
from tests.integration.test_chat_handler import chat_task, run
from tests.integration.test_human_collaboration import handoff, inbound_task, register
from tests.integration.worker_helpers import build_ctx

pytestmark = pytest.mark.usefixtures("assistant_master")

# 行：一种回合（怎么造出来见下面同名的函数）。
#   private          本人在私聊里发来一条
#   group            群里有人 @ 它，身份已绑定
#   solo_group       群里只有发话人一个真人：按私聊
#   group_unknown    群里 @ 它的人没绑定身份
#   observe          旁听时自己判断要插话（没人点名）
#   observe_tokens   同上，员工开了「没人点名时也下发令牌」
#   dispatch         调度员的调度回合（没人点名，只安排不干活）
#   alert            登记的告警来源发了告警，以配置的服务账号身份排查
#   dispatcher_dm    调度员被人私聊
#   dispatcher_at    调度员在群里被 @
#   task_private     任务会话：代表人叫开工，回复发在他的私聊
#   task_group       任务会话：调度员在任务群里交来的一轮
#   task_silent      任务会话：不出声的一轮（子任务）
#   lead             任务会话：调度员牵头的一件事，在群里叫它接着做
#   discussion       任务群里的讨论汇总：不以任何人的身份做事
#   live_join        会话正在后台阶段，本人接着说话，写进那个进程
#   api_task         业务系统代员工发起，结果发在他的私聊
#   api_silent       同上，静默执行：什么都不往私聊发
#   api_group        业务系统经群承接发起，以配置的服务账号身份跑
#   collab_helper    别的 AI 员工来求助：替原始提问人作答的一轮
#   collab_resume    求助的反馈回来了：接着原来那一轮
#   human_resume     问同事的答复回来了：接着原来那一轮
#   asst_owner_dm    个人助理：所有者私聊（不是所有者发来的不开轮，见文件末尾）
#   asst_handover    个人助理：平台触发、所有者不在场的一轮（交回事项）
#   asst_cold_start  个人助理：冷启动归纳口吻的一轮
#   bot_help         个人助理调度来的一轮（跑在被调度的普通员工上）
#   wecom_private    企业微信私聊
#   wecom_group      企业微信群聊
# 列：一项能力，表头分两行错开写（含义与观察点见 `PROBES`）。Y 挂上，- 不挂。
# pool 跟着 env 走：账号池里的账号是技能的凭据，告警回合与讨论汇总不下发员工和技能的
# 环境变量，也不挂它（平台的代理只认员工和技能，不分读写，挂上就能写）。
# cloud 在调度回合不挂（调度员只安排不干活）；旁听插话挂着是为了查，没人点名的一轮里
# 写由云签名代理按任务来源拒绝（见 tests/api/test_cloud_proxy.py）。
EXPECTED = """
                env     mcp     pool     feishu  cron    taskdoc saved    task    work    switch
                    tok     catalog cloud    wecom   grpdoc  ask     help     new     grp      file
private         Y   Y   Y   Y   Y   Y    Y   -   Y   -   -   Y   Y   Y    Y   Y   -   -   -    Y
group           Y   Y   Y   Y   Y   Y    -   -   Y   Y   -   Y   Y   Y    Y   -   -   -   -    Y
solo_group      Y   Y   Y   Y   Y   Y    Y   -   Y   -   -   Y   Y   Y    Y   Y   -   -   -    Y
group_unknown   Y   -   -   -   Y   -    -   -   -   Y   -   -   -   -    Y   -   -   -   -    Y
observe         Y   -   -   Y   Y   Y    -   -   -   -   -   -   -   -    -   -   -   -   -    -
observe_tokens  Y   Y   Y   Y   Y   Y    -   -   -   -   -   -   -   -    -   -   -   -   -    -
dispatch        Y   -   -   -   -   -    -   -   -   -   -   -   -   -    -   -   -   -   -    -
alert           -   Y   Y   -   -   -    -   -   -   -   -   -   -   -    -   -   -   -   -    Y
dispatcher_dm   Y   Y   Y   Y   Y   Y    Y   -   Y   -   -   Y   Y   Y    Y   Y   -   Y   Y    Y
dispatcher_at   Y   Y   Y   Y   Y   Y    -   -   Y   Y   -   Y   Y   Y    Y   -   -   -   Y    Y
task_private    Y   Y   Y   Y   Y   Y    -   -   -   -   Y   Y   Y   Y    Y   -   Y   -   -    Y
task_group      Y   Y   Y   Y   Y   Y    -   -   -   Y   -   Y   Y   Y    Y   -   Y   -   -    Y
task_silent     Y   Y   Y   Y   Y   Y    -   -   -   -   Y   Y   Y   Y    Y   -   Y   -   -    -
lead            Y   Y   Y   Y   Y   Y    -   -   -   Y   -   Y   Y   Y    Y   -   Y   -   Y    Y
discussion      -   -   -   -   -   -    -   -   -   -   -   -   -   -    Y   -   Y   -   Y    Y
live_join       Y   -   -   -   Y   -    -   -   -   -   -   -   -   -    -   -   -   -   -    Y
api_task        Y   Y   Y   Y   Y   Y    -   -   -   -   -   Y   Y   Y    Y   Y   -   -   -    Y
api_silent      Y   Y   Y   Y   Y   -    -   -   -   -   -   -   Y   -    -   -   -   -   -    -
api_group       Y   Y   Y   Y   Y   Y    -   -   -   -   -   -   -   -    -   -   -   -   -    Y
collab_helper   Y   Y   Y   Y   Y   Y    -   -   -   -   -   -   -   -    Y   -   -   -   -    -
collab_resume   Y   Y   Y   Y   Y   Y    -   -   -   -   -   -   -   -    Y   -   -   -   -    Y
human_resume    Y   Y   Y   Y   Y   Y    -   -   -   -   -   -   -   -    Y   -   -   -   -    Y
asst_owner_dm   -   -   -   Y   -   Y    Y   -   -   -   -   Y   Y   -    Y   Y   -   -   -    -
asst_handover   -   -   -   Y   -   Y    Y   -   -   -   -   -   -   -    -   -   -   -   -    -
asst_cold_start -   -   -   -   -   -    Y   -   -   -   -   -   -   -    -   -   -   -   -    -
bot_help        Y   Y   Y   Y   Y   -    -   -   -   -   -   -   Y   -    -   -   -   -   -    -
wecom_private   Y   Y   Y   Y   Y   Y    -   Y   Y   -   -   Y   Y   -    -   -   -   -   -    -
wecom_group     Y   Y   Y   Y   Y   Y    -   -   Y   -   -   Y   Y   -    -   -   -   -   -    -
"""


@dataclass(frozen=True)
class Opened:
    """开轮的结果里交给运行时的那几样。"""

    cipher: Any
    env: dict[str, str]
    system: str
    # 写在用户消息开头的本轮块
    turn: str

    @property
    def mcps(self) -> dict[str, str]:
        """挂进运行时的 MCP：名字 → 地址。地址为空是显式禁用，不算挂上。"""
        return {m["key"]: m["url"] for m in json.loads(self.env.get(MCP_MOUNTS_ENV) or "[]")}

    @property
    def task_capability(self) -> Any:
        token = self.env.get(token_env_var(work_task_tools.MOUNT_KEY))
        return work_task_tools.read_capability(self.cipher, token) if token else None


# 列 → 怎么从开轮结果里看出这项能力挂上了。前六项是业务访问，中间八项以发言者本人为前提，
# 再五项是任务平台，最后一项是回复方式。
PROBES: dict[str, Callable[[Opened], bool]] = {
    # 员工自己配的环境变量
    "env": lambda turn: "DB_PASSWORD" in turn.env,
    # 业务系统令牌（令牌进运行环境的系统）
    "tok": lambda turn: token_env_var("stock") in turn.env,
    # 业务系统 MCP
    "mcp": lambda turn: bool(turn.mcps.get("lookup")),
    # 业务系统操作目录：平台代理的系统经它调用
    "catalog": lambda turn: catalog_policy.TOKEN_ENV in turn.env,
    # 账号池授权的 MCP 技能
    "pool": lambda turn: any(
        key.startswith(mcp_pool.MOUNT_PREFIX) and url for key, url in turn.mcps.items()
    ),
    # 云签名代理
    "cloud": lambda turn: cloud_policy.TOKEN_ENV in turn.env,
    # 本人飞书工具
    "feishu": lambda turn: personal_policy.PREFIX + "TOKEN" in turn.env,
    # 本人企业微信工具
    "wecom": lambda turn: wecom_policy.PREFIX + "TOKEN" in turn.env,
    # 本人定时任务
    "cron": lambda turn: SCHEDULE_PREFIX + "TOKEN" in turn.env,
    # 群文档工具
    "grpdoc": lambda turn: (
        docs_policy.PREFIX + "TOKEN" in turn.env and turn.env.get(fa.SCOPE_ENV) != "work"
    ),
    # 任务里以本人身份操作飞书文档（和群文档共用环境变量名，靠 SCOPE 区分）
    "taskdoc": lambda turn: turn.env.get(fa.SCOPE_ENV) == "work",
    # 向本人索取个人凭证
    "ask": lambda turn: credential_policy.ENV_PREFIX + "TOKEN" in turn.env,
    # 本人已保存的个人凭证
    "saved": lambda turn: set(VALUES) <= set(turn.env),
    # 向其他 AI 员工或同事求助
    "help": lambda turn: "COREMAN_COLLABORATION_TOKEN" in turn.env,
    # 任务工具
    "task": lambda turn: work_task_tools.MOUNT_KEY in turn.mcps,
    # 能提议建任务（任务工具凭证里的私聊标记）
    "new": lambda turn: bool(turn.task_capability and turn.task_capability.private),
    # 做任务的规则
    "work": lambda turn: agent_tools.TASK_POLICY in turn.system,
    # 调度员建任务群的规则
    "grp": lambda turn: group_create.POLICY in turn.system,
    # 调度员替人切换运行时的规则
    "switch": lambda turn: runtime_switch.POLICY in turn.system,
    # 回复里带文件的说明
    "file": lambda turn: REPLY_FILES_PROMPT in turn.system,
}

# 节点声明的能力位：全开，哪一项都不因为节点不支持而挂不上。
NODE_CAPABILITIES = {
    "installed": True,
    "login": "ready",
    MCP_RUNTIME_CAPABILITY: True,
    catalog_policy.RUNTIME_CAPABILITY: True,
    personal_policy.RUNTIME_CAPABILITY: True,
    docs_policy.RUNTIME_CAPABILITY: True,
    fa.RUNTIME_CAPABILITY: True,
    wecom_policy.RUNTIME_CAPABILITY: True,
    background_runs.CAPABILITY: True,
}


@dataclass
class World:
    session: Any
    app: Any
    engine: Any
    monkeypatch: pytest.MonkeyPatch
    # 飞书说这个群里只有发话人一个真人。
    sole_human: bool = False
    # `equip` 给飞书员工配的另一位员工和一位同事。
    peer: Bot | None = None
    colleague: User | None = None

    @property
    def cipher(self) -> Any:
        return self.app.state.cipher


@pytest.fixture
def world(db_session, app, db_engine, monkeypatch) -> World:
    w = World(db_session, app, db_engine, monkeypatch)

    async def sole_human(cipher, bot, chat_id, platform_user_id):
        return w.sole_human

    # 群里有几个真人本来要问飞书：改成场景说了算。
    monkeypatch.setattr("coreman.core.chat.solo_group.solo", sole_human)
    return w


async def acts(w: World, bot: Bot, user: User) -> None:
    """这个人有邮箱（业务系统令牌按它认人），并在这位员工名下存了个人凭证。"""
    user.email = user.email or f"{user.login_name}@example.test"
    await store.save(
        w.session, w.cipher, bot_id=bot.id, user_id=user.id, fields=FIELDS, values=VALUES
    )


async def equip(w: World, bot: Bot, *users: User) -> None:
    """让每一项能力都「挂得上」：之后挂不挂只看这一轮是什么场景。"""
    bot.env_vars_enc = w.cipher.encrypt(json.dumps({"DB_PASSWORD": "pw"}), ENV_AAD)
    relay = await w.session.get(RelayServer, bot.relay_server_id)
    node = await w.session.get(RuntimeNode, relay.runtime_node_id)
    held = dict(node.capabilities or {})
    held[relay.model_provider] = {**held.get(relay.model_provider, {}), **NODE_CAPABILITIES}
    node.capabilities = held
    # 三种交付方式各一个：令牌进环境变量、MCP、平台代理（经操作目录调用）。
    w.session.add_all(
        [
            BusinessSystem(
                key="stock",
                name="库存",
                base_url="https://stock.example.com",
                openapi_url="https://stock.example.com/openapi.yaml",
                default_for_all_bots=True,
            ),
            BusinessSystem(
                key="lookup",
                name="检索",
                token_delivery="mcp",
                mcp_url="https://mcp.example.com/mcp",
                default_for_all_bots=True,
            ),
            BusinessSystem(
                key="orders",
                name="订单",
                base_url="https://orders.example.com",
                openapi_url="https://orders.example.com/openapi.json",
                token_delivery="proxy",
                default_for_all_bots=True,
            ),
        ]
    )
    for user in users:
        await acts(w, bot, user)
    source = SkillSource(key="demo-source", label="demo")
    w.session.add(source)
    await w.session.flush()
    skill = Skill(name="demo-design", source_id=source.id, install_type="mcp", enabled=True)
    w.session.add(skill)
    await w.session.flush()
    w.session.add_all(
        [
            BotSkill(bot_id=bot.id, skill_id=skill.id, status="installed"),
            SkillMcpPool(skill_id=skill.id, set_by=users[0].id),
        ]
    )
    if bot.platform == "feishu":
        # 可以求助的对象：另一位接受求助的员工，和一位登记过的同事。
        w.peer = await target_bot(w.session, key="peer-bot", name="peer-bot")
        w.colleague = User(login_name="colleague", display_name="同事", source="sync")
        w.session.add(w.colleague)
        await w.session.flush()
        w.session.add_all(
            [
                UserIdentity(
                    user_id=w.colleague.id, platform="feishu", platform_user_id="colleague-id"
                ),
                BotHumanPartner(source_bot_id=bot.id, user_id=w.colleague.id),
            ]
        )
    await w.session.commit()


async def open_turn(w: World, handler: ChatTaskHandler, task: Task) -> Opened:
    """照 `_prepare` 的顺序走到开轮：认人 → 单人群判断 → `_open`。不向运行时发请求。"""
    ctx = build_ctx(w.engine, task)
    ctx.cloud_proxy_ready = True
    async with ctx.session_factory() as session:
        resolved = await handler._resolve(session, ctx)
        await session.commit()
    assert resolved is not None, "这一轮在开轮之前就了结了"
    intake, relay, _ = resolved
    if not ctx.solo_checked:
        is_solo = await solo.check(ctx, intake)
        async with ctx.session_factory() as session:
            intake = await solo.record(session, ctx, intake, is_solo)
            await session.commit()
    async with ctx.session_factory() as session:
        pre = await handler._open(session, ctx, intake, relay, ctx.clock())
        await session.commit()
    request = pre.request
    return Opened(ctx.cipher, request.env_vars, request.system_prompt, request.turn_context)


async def running(w: World, task_id: int) -> Task:
    """平台排好的那一轮，当作已经被 worker 认领。"""
    task = await w.session.get(Task, task_id, populate_existing=True)
    task.status = "running"
    await w.session.commit()
    return task


Scene = Callable[[World], Awaitable[tuple[ChatTaskHandler, Task]]]
SCENES: dict[str, Scene] = {}


def scene(build: Scene) -> Scene:
    """登记一种回合：函数名就是表里那一行的名字。返回处理这一轮的 handler 和认领到的任务。"""
    SCENES[build.__name__] = build
    return build


# ---- 普通员工：本人发来的一条 ----------------------------------------------------------------


async def employee(w: World, chat_type: str = "single") -> tuple[Bot, User, Task]:
    """飞书上的普通员工，和本人发来的一条消息（原始事件核验得过，已认领）。"""
    bot, user, task = await feishu_setup(w.session, w.app, chat_type=chat_type)
    await equip(w, bot, user)
    return bot, user, task


@scene
async def private(w: World) -> tuple[ChatTaskHandler, Task]:
    _, _, task = await employee(w)
    return ChatTaskHandler(), task


@scene
async def group(w: World) -> tuple[ChatTaskHandler, Task]:
    _, _, task = await employee(w, "group")
    return ChatTaskHandler(), task


@scene
async def solo_group(w: World) -> tuple[ChatTaskHandler, Task]:
    _, _, task = await employee(w, "group")
    w.sole_human = True
    return ChatTaskHandler(), task


@scene
async def group_unknown(w: World) -> tuple[ChatTaskHandler, Task]:
    _, user, task = await employee(w, "group")
    await w.session.execute(delete(UserIdentity).where(UserIdentity.user_id == user.id))
    await w.session.commit()
    return ChatTaskHandler(), task


# ---- 没人点名、没人在场的回合 ----------------------------------------------------------------


async def unprompted(w: World, origin: str, **flags: Any) -> tuple[Bot, Task]:
    """旁听的员工自己判断要处理群里这条消息：回合带着来源标记，没有人 @ 它。"""
    bot, _, task = await employee(w, "group")
    bot.group_observe = "on"
    for name, value in flags.items():
        setattr(bot, name, value)
    task.payload = {**task.payload, "origin": origin}
    await w.session.commit()
    return bot, task


@scene
async def observe(w: World) -> tuple[ChatTaskHandler, Task]:
    _, task = await unprompted(w, "observe")
    return ChatTaskHandler(), task


@scene
async def observe_tokens(w: World) -> tuple[ChatTaskHandler, Task]:
    _, task = await unprompted(w, "observe", unprompted_system_tokens=True)
    return ChatTaskHandler(), task


@scene
async def dispatch(w: World) -> tuple[ChatTaskHandler, Task]:
    _, task = await unprompted(w, group_dispatch.ORIGIN, group_role="dispatcher")
    task.session_key = group_dispatch.session_key(task.session_key)
    await w.session.commit()

    async def nobody(session, dispatcher, chat_id, requester_id, cipher):
        return [], []

    # 群里有哪些员工能接任务本来要问飞书。
    w.monkeypatch.setattr(group_dispatch, "employees", nobody)
    return ChatTaskHandler(), task


async def service_account(w: World, bot: Bot) -> User:
    """管理员配置的服务账号：告警回合与群承接以它的身份跑。"""
    user = User(login_name="svc-demo", display_name="服务账号", source="service")
    w.session.add(user)
    await w.session.flush()
    await acts(w, bot, user)
    return user


@scene
async def alert(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, _, _ = await employee(w, "group")
    bot.group_observe = "on"
    service = await service_account(w, bot)
    w.session.add(
        BotAlertSource(
            bot_id=bot.id,
            chat_id=ALERT_CHAT,
            sender_union_id=ALERT_BOT,
            service_user_id=service.id,
        )
    )
    await w.session.commit()
    task = await alert_message(w.session, bot, "om_alert", "告警名称: 网关异常")
    return ChatTaskHandler(), await running(w, task.id)


# ---- 调度员被人找 ---------------------------------------------------------------------------


async def dispatcher(w: World, chat_type: str) -> tuple[ChatTaskHandler, Task]:
    bot, _, task = await employee(w, chat_type)
    bot.group_role = "dispatcher"
    await w.session.commit()
    return ChatTaskHandler(), task


@scene
async def dispatcher_dm(w: World) -> tuple[ChatTaskHandler, Task]:
    return await dispatcher(w, "single")


@scene
async def dispatcher_at(w: World) -> tuple[ChatTaskHandler, Task]:
    return await dispatcher(w, "group")


# ---- 任务会话 -------------------------------------------------------------------------------


async def work_item(w: World, bot: Bot, user: User) -> WorkTask:
    """派给这位员工的一件事；本人连了飞书，并在这件事里同意过以他的身份操作文档。"""
    row = await task_service.create(
        w.session, user, title="出一张填写表", assignee=task_service.Assignee("bot", bot.id)
    )
    await connected(w.session, w.app, bot, user)
    w.session.add(
        WorkTaskFeishuGrant(
            root_id=row.id,
            work_task_id=row.id,
            bot_id=bot.id,
            user_id=user.id,
            chat_id="oc_private",
            status="active",
            open_id="ou_human",
            platform_user_id="human",
            tenant_key="tenant-test",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    await w.session.commit()
    return row


async def work_turn(w: World, row: WorkTask) -> tuple[ChatTaskHandler, Task]:
    """刚排进这件事的会话的那一轮。"""
    await w.session.commit()
    turn = await w.session.scalar(
        select(Task).where(Task.session_key == f"work:{row.code}").order_by(Task.id.desc())
    )
    row.status, row.waiting_on = "in_progress", None
    return ChatTaskHandler(), await running(w, turn.id)


@scene
async def task_private(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, user, _ = await employee(w)
    w.session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    row = await work_item(w, bot, user)
    await execute.start(w.session, row, bot=bot, trigger="chat", triggered_by={"name": "Reader"})
    return await work_turn(w, row)


@scene
async def task_group(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, user, said = await employee(w, "group")
    row = await work_item(w, bot, user)
    await group_dispatch.hand_off(
        w.session, row, event_id=said.inbound_event_id, requester_pid="human"
    )
    return await work_turn(w, row)


@scene
async def task_silent(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, user, _ = await employee(w)
    row = await work_item(w, bot, user)
    await execute.start(
        w.session, row, bot=bot, trigger="subtask", triggered_by={"name": "Reader"}, silent=True
    )
    return await work_turn(w, row)


async def led(w: World) -> tuple[WorkTask, User, Task]:
    """调度员牵头的一件事：执行人就是调度员自己。"""
    bot, user, said = await employee(w, "group")
    bot.group_role = "dispatcher"
    row = await work_item(w, bot, user)
    row.dispatcher_bot_id = bot.id
    await w.session.commit()
    return row, user, said


@scene
async def lead(w: World) -> tuple[ChatTaskHandler, Task]:
    row, _, said = await led(w)
    await group_dispatch.hand_off(
        w.session, row, event_id=said.inbound_event_id, requester_pid="human"
    )
    return await work_turn(w, row)


@scene
async def discussion(w: World) -> tuple[ChatTaskHandler, Task]:
    row, user, said = await led(w)
    await group_dispatch.hand_off(
        w.session,
        row,
        event_id=said.inbound_event_id,
        requester_pid="human",
        discussion=[str(user.id)],
    )
    return await work_turn(w, row)


# ---- 写进后台阶段 ---------------------------------------------------------------------------


async def still_running(w: World, task: Task, user: User) -> None:
    """这个会话上一轮留下的后台任务还在跑，开工的就是他本人。"""
    bot = await w.session.get(Bot, task.bot_id)
    relay = await w.session.get(RelayServer, bot.relay_server_id)
    info = await sessions.get_or_create(
        w.session,
        bot_id=bot.id,
        session_key=task.session_key,
        backend="claude",
        ttl_hours=72,
        speaker_user_id=user.id,
    )
    w.session.add(
        BackgroundRun(
            bot_id=bot.id,
            session_key=task.session_key,
            relay_session_id=info.relay_session_id,
            origin_task_id=task.id,
            owner_platform_user_id="human",
            node_id=relay.runtime_node_id,
            relay_server_id=relay.id,
            platform="feishu",
            chat_id=task.session_key,
            chat_type="single",
            deadline=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    await w.session.commit()


@scene
async def live_join(w: World) -> tuple[ChatTaskHandler, Task]:
    _, user, task = await employee(w)
    await still_running(w, task, user)
    return ChatTaskHandler(), task


# ---- 业务系统经 API 发起 ---------------------------------------------------------------------


async def api_client(w: World, bot: Bot, **fields: Any) -> ApiClient:
    """一个能驱动这位员工的业务系统。"""
    bot.api_access = True
    client = ApiClient(
        app_key="intake",
        name="资料录入",
        scopes=["tasks"],
        bot_ids=[bot.id],
        secret_enc=w.cipher.encrypt("client-secret", "api_clients.secret_enc"),
        **fields,
    )
    w.session.add(client)
    await w.session.commit()
    return client


async def api_turn(w: World, client: ApiClient, bot: Bot, **request: Any) -> Task:
    row, _ = await api_service.create_for_client(
        w.session,
        client=client,
        bot_key=bot.bot_key,
        prompt="识别截图里的账号信息",
        request_id=None,
        **request,
    )
    await w.session.commit()
    if not row.silent:
        # 那句「谁通过 API 发起」已经发出去了，worker 才开轮。
        await _trigger_sent(w.session, row)
    return await running(w, row.task_id)


@scene
async def api_task(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, user, _ = await employee(w)
    w.session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    client = await api_client(w, bot)
    return ChatTaskHandler(), await api_turn(w, client, bot, subject=user.login_name)


@scene
async def api_silent(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, user, _ = await employee(w)
    w.session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    client = await api_client(w, bot, silent_writes=["profile_admin.saveDraft"])
    turn = await api_turn(
        w,
        client,
        bot,
        subject=user.login_name,
        silent=True,
        allowed_writes=["profile_admin.saveDraft"],
    )
    return ChatTaskHandler(), turn


@scene
async def api_group(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, _, _ = await employee(w, "group")
    service = await service_account(w, bot)
    client = await api_client(w, bot)
    w.session.add(
        ApiClientGroupRoute(
            client_key=client.app_key, bot_id=bot.id, chat_id="oc_group", service_user_id=service.id
        )
    )
    await w.session.commit()
    return ChatTaskHandler(), await api_turn(w, client, bot, subject=None)


# ---- 求助：别的员工、同事 --------------------------------------------------------------------


async def asked_for_help(
    w: World, source: Bot, target: Bot, user: User
) -> tuple[BotCollaboration, BotCollaborationRoute]:
    """`source` 替 `user` 向 `target` 求助：求助消息已发到群里，平台给 `target` 排了作答的一轮。"""
    route = BotCollaborationRoute(
        source_bot_id=source.id,
        target_bot_id=target.id,
        chat_id="group",
        tenant_key="tenant",
        source_open_id="oa",
        target_open_id="ob",
        source_union_id="ua",
        target_union_id="ub",
        enabled=True,
        timeout_seconds=300,
    )
    w.session.add(route)
    await w.session.commit()
    said = await chat_task(
        w.session, source, "需要对方的数据", sender="human", chat_type="group", chat_id="group"
    )
    info = await sessions.get_or_create(
        w.session,
        bot_id=source.id,
        session_key="group",
        backend="claude",
        ttl_hours=72,
        speaker_user_id=user.id,
    )
    row = BotCollaboration(
        route_id=route.id,
        source_task_id=said.id,
        origin_user_id=user.id,
        origin_platform_user_id="human",
        source_session_key="group",
        source_relay_session_id=info.relay_session_id,
        source_relay_id=source.relay_server_id,
        question="库存多少?",
        status="requested",
        expires_at=datetime.now(UTC) + timedelta(seconds=300),
    )
    w.session.add(row)
    await w.session.commit()
    await bot_collaboration.send_message(w.session, row, route)
    await receipt(w.session, target, mid="request", union="ua")
    await delivered(w, row.request_outbox_id, "request")
    return row, route


async def delivered(w: World, outbox_id: Any, message_id: str) -> None:
    """协作消息发出去了，对方网关也收到了：平台据此排下一轮。"""
    item = await w.session.get(OutboxItem, outbox_id)
    item.payload = {**item.payload, "_feishu_message_id": message_id}
    item.status = "sent"
    await w.session.flush()
    assert await bot_collaboration.tick(w.session, datetime.now(UTC)) == 1
    await w.session.commit()


@scene
async def collab_helper(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, user, _ = await employee(w, "group")
    row, _ = await asked_for_help(w, w.peer, bot, user)
    return ChatTaskHandler(), await running(w, row.helper_task_id)


@scene
async def collab_resume(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, user, _ = await employee(w, "group")
    row, route = await asked_for_help(w, bot, w.peer, user)
    row.response = "库存 73，预留 11，可用 62"
    await bot_collaboration.send_message(w.session, row, route, response=True)
    await receipt(w.session, bot, mid="reply", union="ub", parent="request")
    await delivered(w, row.response_outbox_id, "reply")
    return ChatTaskHandler(), await running(w, row.resume_task_id)


@scene
async def human_resume(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, user, said = await employee(w, "group")
    row = await register(w.session, said, user, w.colleague)
    await handoff(w.session, w.engine, said, row)
    await tasks.finish(w.session, said.id, status="succeeded")
    await w.session.commit()
    # 同事引用那条求助回了话：平台记下答复，给原来的提问排续接的一轮。
    reply = await inbound_task(
        w.session,
        bot,
        "口径=在库-锁定",
        sender="colleague-id",
        chat_type="group",
        chat_id="oc_group",
        parent="om_ask",
    )
    await run(w.engine, reply, FakeRelay("normal"))
    await w.session.refresh(row)
    return ChatTaskHandler(), await running(w, row.resume_task_id)


# ---- 个人助理 -------------------------------------------------------------------------------


async def personal_assistant(w: World) -> tuple[Bot, User]:
    bot, owner = await assistant(w.session)
    await equip(w, bot, owner)
    return bot, owner


async def typed_privately(w: World, bot: Bot, sender: str, open_id: str) -> Task:
    """有人在助理的私聊里打字发来一条：原始事件核验得过，已认领。"""
    task = await chat_task(
        w.session, bot, "查一下", sender=sender, chat_type="single", chat_id="oc_private"
    )
    event = await w.session.get(InboundEvent, task.inbound_event_id)
    event.sender_open_id = open_id
    event.payload = {
        **event.payload,
        "sender": {**event.payload["sender"], "sender_type": "user"},
        "raw": {
            "header": {"tenant_key": TENANT, "app_id": APP_ID},
            "event": {
                "sender": {
                    "sender_type": "user",
                    "sender_id": {"user_id": sender, "open_id": open_id},
                },
                "message": {"chat_type": "p2p", "chat_id": event.chat_id},
            },
        },
    }
    await w.session.commit()
    return task


@pytest.mark.parametrize("injected", ["stored", "once", "none"])
async def test_managed_owner_uses_only_platform_tools(world, monkeypatch, injected):
    from coreman.core.assistants import extensions
    from coreman.core.db.models import AssistantTranscript
    from coreman.runtime.worker.chat import credentials

    bot, _ = await personal_assistant(world)
    short = store.Injected({"PIN": "1234"}, frozenset(), ("PIN",))
    empty = store.Injected({}, frozenset(), ())

    async def injected_values(*args, **kwargs):
        return short if injected == "stored" else empty

    async def handoff(*args, **kwargs):
        return object() if injected == "once" else None

    monkeypatch.setattr(store, "injected", injected_values)
    monkeypatch.setattr(credentials, "_handoff", handoff)
    monkeypatch.setattr(store, "handed_off", lambda *_args: short)
    original = extensions.prepare
    flags = []

    async def capture(*args, **kwargs):
        flags.append((kwargs["personal"], kwargs["withheld"]))
        return await original(*args, **kwargs)

    monkeypatch.setattr(extensions, "prepare", capture)
    task = await typed_privately(world, bot, "owner_pid", "ou_owner")
    turn = await open_turn(world, ChatTaskHandler(), task)
    assert all(not PROBES[k](turn) for k in ("env", "tok", "mcp", "pool"))
    assert PROBES["catalog"](turn) and PROBES["feishu"](turn)
    assert "/files" in turn.system
    assert flags == [(injected != "none", False)]
    from sqlalchemy import select

    data = await world.session.scalar(
        select(AssistantTranscript.pending_extensions).where(AssistantTranscript.bot_id == bot.id)
    )
    assert data["task"] == task.id and data["skills"] == [] and data["mcp"] == []


@scene
async def asst_owner_dm(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, _ = await personal_assistant(w)
    return ChatTaskHandler(), await typed_privately(w, bot, "owner_pid", "ou_owner")


async def asst_visitor(w: World) -> tuple[ChatTaskHandler, Task]:
    """个人助理：发言者是另一位认得出的员工，还在这位助理名下存了个人凭证。"""
    bot, _ = await personal_assistant(w)
    visitor = User(login_name="visitor", display_name="访客", source="sync")
    w.session.add(visitor)
    await w.session.flush()
    w.session.add(
        UserIdentity(
            user_id=visitor.id, platform="feishu", platform_user_id="visitor", open_id="ou_visitor"
        )
    )
    await acts(w, bot, visitor)
    await w.session.commit()
    return ChatTaskHandler(), await typed_privately(w, bot, "visitor", "ou_visitor")


async def asst_stranger(w: World) -> tuple[ChatTaskHandler, Task]:
    """个人助理：发言者认不出是谁。"""
    bot, _ = await personal_assistant(w)
    return ChatTaskHandler(), await typed_privately(w, bot, "stranger", "ou_stranger")


@scene
async def asst_handover(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, _ = await personal_assistant(w)
    return Handover(), await queued(w.session, bot, HANDOVER_KIND, {"note": "有人问报价"})


@scene
async def asst_cold_start(w: World) -> tuple[ChatTaskHandler, Task]:
    bot, _ = await personal_assistant(w)
    row = await w.session.get(AssistantSettings, bot.id)
    samples = ["好的，我看一下"] * voice.MIN_MESSAGES
    task = await voice.enqueue(w.session, bot, row, samples, 1)
    await w.session.commit()
    return AssistantColdStartHandler(), await running(w, task.id)


@scene
async def bot_help(w: World) -> tuple[ChatTaskHandler, Task]:
    helper, owner = await assistant(w.session)
    bot = await target_bot(w.session)
    await equip(w, bot, owner)
    row = await asked(w.session, helper, bot)
    return AssistantBotHelpHandler(), await help_task(w.session, row)


# ---- 企业微信 -------------------------------------------------------------------------------


async def wecom(w: World, chat_type: str) -> tuple[ChatTaskHandler, Task]:
    """企业微信员工，本人绑定了授权机器人。"""
    bot, user, task = await wecom_setup(w.session, w.app, chat_type=chat_type)
    await equip(w, bot, user)
    await wecom_bind(w.session, w.app, user, level="all_except_send")
    await w.session.commit()
    return ChatTaskHandler(), task


@scene
async def wecom_private(w: World) -> tuple[ChatTaskHandler, Task]:
    return await wecom(w, "single")


@scene
async def wecom_group(w: World) -> tuple[ChatTaskHandler, Task]:
    return await wecom(w, "group")


# ---- 逐行对表 -------------------------------------------------------------------------------


def read_table() -> tuple[list[str], dict[str, set[str]]]:
    """把 `EXPECTED` 读成（列名，回合 → 挂上的能力）。格子要对齐表头，免得看串列。"""
    first, second, *rows = [line for line in EXPECTED.splitlines() if line.strip()]
    header = sorted(
        (found.start(), found.group())
        for line in (first, second)
        for found in re.finditer(r"\S+", line)
    )
    table: dict[str, set[str]] = {}
    for line in rows:
        name, *cells = re.finditer(r"\S+", line)
        assert [cell.start() for cell in cells] == [at for at, _ in header], (
            f"{name.group()} 这一行没和表头对齐"
        )
        assert {cell.group() for cell in cells} <= {"Y", "-"}, f"{name.group()} 有不认识的格子"
        table[name.group()] = {
            column for (_, column), cell in zip(header, cells, strict=True) if cell.group() == "Y"
        }
    return [column for _, column in header], table


def test_table_scenes_and_probes_line_up():
    columns, table = read_table()
    assert columns == list(PROBES)
    assert list(table) == list(SCENES)


@pytest.mark.parametrize("name", list(SCENES))
async def test_open_mounts_what_the_table_says(world, name):
    _, table = read_table()
    handler, task = await SCENES[name](world)
    turn = await open_turn(world, handler, task)
    mounted = {column for column, probe in PROBES.items() if probe(turn)}
    assert mounted == table[name], (
        f"{name}：多挂了 {sorted(mounted - table[name])}，少挂了 {sorted(table[name] - mounted)}"
    )
    # 两段只有文字的规则。牵头一件事的规则只给调度员牵头的任务会话；对话里的说法（派不派得了任务、
    # 产出怎么写成飞书文档）和做任务的规则对不上，只给任务会话之外的回合（个人助理不接任务，另有
    # 自己的说法）。
    assert (group_dispatch.LEAD_POLICY in turn.system) is (name in {"lead", "discussion"})
    in_conversation = "task" in mounted and "work" not in mounted and name != "asst_owner_dm"
    assert (work_task_tools.CHAT_POLICY in turn.system) is in_conversation


async def runs_on(w: World, task: Task, backend: str) -> None:
    """把这位员工换到另一种运行时上，节点的能力位照旧全开。"""
    bot = await w.session.get(Bot, task.bot_id)
    relay = await w.session.get(RelayServer, bot.relay_server_id)
    node = await w.session.get(RuntimeNode, relay.runtime_node_id)
    node.capabilities = {**node.capabilities, backend: node.capabilities["claude"]}
    relay.model_provider = backend
    await w.session.commit()


@pytest.mark.parametrize(
    ("backend", "every_turn"),
    [("claude", False), ("opencode", False), ("codex", True), ("antigravity", True)],
)
async def test_lead_rules_reach_the_model_on_every_backend(world, backend, every_turn):
    """牵头的规则：每轮重发 system prompt 的后端只写在那里。Codex 只在新建、压缩会话时读，
    Antigravity 只在新建会话时送一次：每轮写进本轮块，不能只靠开头那一份。"""
    handler, task = await lead(world)
    await runs_on(world, task, backend)

    turn = await open_turn(world, handler, task)
    rules = group_dispatch.LEAD_POLICY.strip()
    assert work_task_tools.MOUNT_KEY in turn.mcps  # 工具挂上了，这一轮真的在做任务
    assert (rules in turn.system, rules in turn.turn) == (not every_turn, every_turn)
    assert "这件事由你牵头，照「牵头一件事」的规则推进" in turn.turn


async def test_lead_rules_go_along_when_a_turn_joins_a_running_process(world):
    """写进后台阶段的进程：它的 system prompt 是开工那一轮的，新的送不进去，规则随本轮块带上。"""
    handler, task = await lead(world)
    row = await world.session.scalar(select(WorkTask))
    await still_running(world, task, await world.session.get(User, row.principal_user_id))
    turn = await open_turn(world, handler, task)
    assert "live_join" in (await running(world, task.id)).payload
    assert group_dispatch.LEAD_POLICY.strip() in turn.turn


@pytest.mark.parametrize("backend", ["claude", "opencode", "codex", "antigravity"])
async def test_a_led_task_sends_one_system_prompt_on_every_kind_of_turn(world, backend):
    """牵头的会话里几种轮次交替着来：平台叫它接着排、群里有人说话、讨论汇总。system prompt 变一次，
    整段对话历史就要重新算一遍缓存，所以各种轮次逐字一样，只在某些轮次才有的规则写进本轮块。"""
    row, user, said = await led(world)
    bot = await world.session.get(Bot, row.assignee_bot_id)
    bot.verbosity_level = 1
    await runs_on(world, said, backend)

    async def heard(dedupe: str, **how: Any) -> None:
        await group_dispatch.hand_off(
            world.session,
            row,
            event_id=said.inbound_event_id,
            requester_pid="human",
            dedupe=dedupe,
            **how,
        )

    async def called(silent: bool) -> None:
        await execute.start(
            world.session,
            row,
            bot=bot,
            trigger="resume",
            triggered_by={"name": "平台"},
            silent=silent,
        )

    turns: dict[str, Opened] = {}
    for name, queue in {
        "平台叫它接着排": lambda: called(True),
        "群里有人 @ 它": lambda: heard("at"),
        "群里有人说话，没 @ 它": lambda: heard("heard", silent=True),
        "讨论汇总": lambda: heard("talk", discussion=[str(user.id)]),
        "讨论汇总，不出声": lambda: heard("quiet-talk", discussion=[str(user.id)], silent=True),
    }.items():
        await queue()
        handler, task = await work_turn(world, row)
        turns[name] = await open_turn(world, handler, task)
        await tasks.finish(world.session, task.id, status="succeeded")
        await world.session.commit()

    system = turns["群里有人 @ 它"].system
    for name, turn in turns.items():
        assert turn.system.splitlines() == system.splitlines(), name
    # 常有人在群里说话：群文档的规则常驻；代表人同意以他的身份操作文档少见，用得上的那一轮才带。
    assert feishu_docs.RULES.strip() in system
    granted = "# 以本人身份操作飞书（本任务）"
    assert granted not in system
    assert {name for name, turn in turns.items() if granted in turn.turn} == {"平台叫它接着排"}


@pytest.mark.parametrize(
    ("name", "heading", "in_turn"),
    [
        ("group", "# 群里的飞书文档", False),
        ("task_group", "# 群里的飞书文档", True),
        ("task_private", "# 以本人身份操作飞书（本任务）", True),
    ],
)
async def test_rules_only_some_task_turns_need_go_into_the_turn_block(
    world, name, heading, in_turn
):
    """任务会话里这些工具只在某些轮次才挂：规则随那一轮带。平常的群聊每轮都挂，写在稳定段。"""
    handler, task = await SCENES[name](world)
    turn = await open_turn(world, handler, task)
    assert (heading in turn.system, heading in turn.turn) == (not in_turn, in_turn)


@pytest.mark.parametrize("build", [asst_visitor, asst_stranger])
async def test_an_assistant_opens_no_turn_for_anyone_but_its_owner(world, build):
    """助理的一轮跑在所有者的沙箱里，带着他的知识页和授权：不是他发来的，开轮之前就了结，
    所以表里没有这一行。网关按发言人分发，这里是 worker 自己的兜底。"""
    handler, task = await build(world)
    ctx = build_ctx(world.engine, task)
    async with ctx.session_factory() as session:
        assert await handler._resolve(session, ctx) is None
        await session.commit()
    done = await world.session.get(Task, task.id, populate_existing=True)
    assert (done.status, done.result) == ("succeeded", {"assistant": "not_owner"})
    sent = select(OutboxItem).where(OutboxItem.bot_id == task.bot_id)
    assert (await world.session.execute(sent)).scalars().all() == []
