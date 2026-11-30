# 运行时全自动切换 · 第 2a 期（决定并记录）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 平台能算出「这位员工的额度用完时该换到哪」，并在撞限时把这个决定记下来供管理员对照；除了限流切换卡片的推荐目标变得更准，任何人看到的东西都不变。

**Architecture:** 一个三档的全平台设置 `auto_switch_mode`（`off` / `observe` / `on`，默认 `observe`）和每位员工的 `bots.auto_switch`（`on` / `seat_only` / `off`）。余量判断是一个纯函数（`coreman/core/relay/capacity.py`），读第 1 期的账号额度行；`plan_switch`（`coreman/core/bots/auto_switch.py`）只读库，按规格的五层排出候选。撞限的一轮收尾后，档位不是 `off` 就往 `auto_switch_events` 记一条 `observed`（会换到哪），什么都不动。限流切换卡片的推荐目标改用 `plan_switch` 的结果。真正动手（换席位、换实例、续跑）在第 2b 期，本期两个档位 `observe` 与 `on` 的行为完全相同。

**Tech Stack:** Python 3.12 + SQLAlchemy（异步）+ Alembic + FastAPI + pytest；Vue 3 + TypeScript + vitest；PostgreSQL。

**Spec:** `docs/superpowers/specs/2026-11-28-runtime-auto-switch.md`（§5「切换决策」、§10「自动切换记录」，§12 第 2 期）。第 1 期（额度按账号记）见 `docs/superpowers/plans/2026-11-29-runtime-auto-switch-phase1.md`。

## Global Constraints

- 这是公开仓库。代码、注释、测试、文档、提交信息里不出现任何公司名、内部域名、内部机器名或机器人名、真实账号、IP 地址、本机绝对路径。示例一律用 `example.com`、`demo-bot`、`node-1`。
- 只做本计划列出的改动，不顺手改相邻代码、注释、格式。
- 注释和面向用户的文字用中文，写法跟周围代码一致；`CHANGELOG.md` 的 `[Unreleased]` 条目用英文，跟相邻条目一致。
- 分支由任务派发说明给出（从第 1 期完成后的分支新开）。不切分支、不 push、不 rebase、不碰 `git stash`、不开 PR。
- 每次跑测试前，先导出任务派发说明里的三个环境变量（`TEST_DATABASE_URL`、`PYTEST_XDIST_WORKER`、`COREMAN_CONFIG_DIR`），三个都要（不设 `COREMAN_CONFIG_DIR` 时命令行测试会连到真实服务器）。然后 `uv run pytest <测试文件> -q`。不要加 `-n`，不要跑整个测试集（约 25 分钟，CI 会跑），只跑每个任务列出的文件。
- 静态检查：`uv run ruff check <改过的 Python 文件>`、`uv run ruff format --check <改过的 Python 文件>`（不通过就先 `uv run ruff format <文件>`）、`uv run mypy coreman`。
- 前端（`web/`）：`cd web && npx vitest run <spec 文件> && npx vue-tsc --noEmit && npx eslint <改过的文件>`，再 `cd ..`。`web/node_modules` 不存在时先在 `web/` 下执行一次 `npm ci`。
- 迁移只增不减，开头保留 `op.execute("SET LOCAL lock_timeout = '5s'")`，上一个版本的代码不读新列新表也能跑。建迁移前先执行 `ls migrations/versions | tail -3` 和 `git ls-tree --name-only origin/main migrations/versions/ | tail -3`：本计划按最新是 `0141` 写（新迁移是 `0142`）；编号已被占用时顺延到下一个空号，并同步改文件名、`revision`、`down_revision`。
- 设置项（准确取值）：`auto_switch_mode`，取值 `off` / `observe` / `on`，默认 `observe`。库里是认不出的值时按 `observe`。
- 列与表（准确名称）：`bots.auto_switch`（`on` / `seat_only` / `off`，默认 `on`，约束名 `auto_switch`）；表 `runtime_node_links`（`node_a`、`node_b`、`shared`、`checked_at`，主键 `(node_a, node_b)`，`node_a` 是两个 id 里字符串较小的）；表 `auto_switch_events`（`id`、`created_at`、`bot_id`、`trigger`、`mode`、`from_relay_id`、`from_seat_id`、`from_account`、`tier`、`kind`、`target_relay_id`、`target_seat_id`、`target_account`、`outcome`、`lossy`、`duration_ms`、`detail`、`error`、`resume_at`）。`trigger` 取 `pre_turn` / `limit_hit` / `manual_evacuate`；`mode` 取 `observe` / `on`；`outcome` 取 `observed` / `switched` / `waiting` / `failed` / `skipped`；`kind` 取 `seat` / `relay` 或空。
- 余量判断沿用 `coreman/core/chat/rate_limit.py` 的 `WARN_5H_PCT = 90`、`WARN_7D_PCT = 95`。
- 账号的两种写法（第 1 期定的）：记额度用的键只用来查 `runtime_accounts`（`accounts.seat_ref(...).account`）；界面、接口、命令行、`auto_switch_events` 里出现的都是给人看的账号（`seat_ref(...).name`）。
- 本期没有节点侧改动，没有新的能力标志，没有新的服务端文案键。
- 提交：把提交说明写进一个新的临时文件（任务派发说明会给位置），共三行——第一行是任务给出的主题，第二行空，第三行是你自己这次会话的指示里给出的 `Co-Authored-By:` 那一行（不要照抄别的提交或别的文档里的）——再执行 `git commit -F <那个文件>`。`git add` 只按路径加自己改过的文件，不用 `git add -A` / `git add .`。
- 计划里用 diff 给出的改动：`-` 开头的行删掉，`+` 开头的行加上，其余是用来定位的上下文（不动）；单独一行的 `...` 表示中间隔着没改的代码。每行的第一个字符是标记（`+`、`-` 或空格），不属于代码：去掉它之后剩下的才是代码原文，缩进照抄。整段新加的代码（新函数、新用例）也是这样以 `+` 行给出。没有行号，一律按上下文的原文定位。
- 已有用例只因为断言了本任务有意改掉的行为而失败时，改那一处断言并在汇报里列出；其它失败要查原因，不改断言。

## Planner rulings

规格和阶段说明都没定、由本计划决定的地方：

1. **Antigravity** 按第四种底座对待：它自成一族（换到它、从它换出都算跨底座，第 4、5 层），余量按它自己上报的两个窗口判断；它只有默认席位，所以员工在 Antigravity 上时没有第 1 层；它不支持按席位读额度，没有任何观测时是「不知道」，第 2b 期会跳过。代价：打开自动切换后，同底座没余量的员工可能被换到 Antigravity 的模型上；不想要的员工设成「只换席位」。
   > 注：本计划写成之后 Antigravity 有了多席位；自动切换仍不选它的席位（第 1 层不给 Antigravity），见 `docs/features/runtime-auto-switch.md`。
2. **OpenCode** 没有额度数据：账号没撞过限就按「可用」算（不是「不知道」），撞过限、恢复时间没到就是「用完」；同一层里排在有用量数字的候选后面。否则 OpenCode 的席位永远成不了候选。
3. 余量的四种结论之外的边界：重置时间已过的窗口按 0% 算（那是上一个周期的读数）；用量到 100% 但没有重置时间的窗口算「紧张」而不是「用完」（不知道等到什么时候）；两处都说用完时恢复时间取最晚的。
4. 同一层里的先后是「可用 → 不知道 → 紧张」：不知道的在第 2b 期动手前会先读一次额度，读出来可用就比紧张的好，所以排在紧张前面。阶段说明只写了「可用在紧张前」。
5. 换到别的实例的候选要求节点对这种 AI 「已安装且已登录」（`backend_unavailable_reason(...) is None`），比阶段说明写的 `signed_in` 严：切换本身就按这一条校验，过不了的排进方案也换不成。另外去掉「员工现在的模型不在目标的可用模型里、目标又没有默认模型」的实例，同样是切换时会被拒的。
6. `plan_switch` 不取任何锁：`standard_bind_error` 加一个 `lock` 参数，排方案时传 `False`，真正切换时照旧带锁再查一次。否则并发排方案会按不同顺序拿多把节点锁。
7. 个人助理固定按 `seat_only`，并且 `auto_switch` 加进助理的锁定字段（接口上改会得到 422）：这一列对助理不起作用，不让改比「改了没用」清楚。
8. 自动切换记录的接口不列个人助理的记录（助理只对所有者可见，管理员也不例外）。
9. `auto_switch_events` 比阶段说明多一列 `resume_at`（预计恢复、自动继续的时间）：第 2b 期等额度时要用，本期恒为空；现在加进来免得再迁移一次。
10. 员工设为「不换」（`off`）时撞限不记录：它不参与自动切换，记了只是噪音。
11. 限流切换卡片的推荐目标不受员工 `auto_switch` 设置的限制（卡片是人来点的），并且在方案之外再按点卡片的人的身份过一遍可见性与团队策略（卡片上的切换按他的身份执行）；余量不知道的不推荐。`pick_idle_server` 保留不删（它的单元测试还在），只是对话流程不再调用。
12. 「同一份工作目录」的记录只在换运行时真的探测过时才写（`prepare_switch` 里那一次）；切换预览的探测不写。它记的是「这位员工的目录在两台节点上是不是同一份」，按节点对存：同一对节点上不同员工的目录结论不同时，以最近一次为准。

---

## File Structure

| 文件 | 任务 | 改什么 |
|---|---|---|
| `coreman/core/settings_schema.py` | 1 | 设置项 `auto_switch_mode` |
| `migrations/versions/0142_auto_switch.py`（新） | 1 | `bots.auto_switch`、两张新表 |
| `coreman/core/db/models/bots.py`、`relay.py`、`__init__.py` | 1 | 模型 |
| `tests/conftest.py` | 1 | 用例之间清空新表 |
| `coreman/api/routers/bots.py`、`coreman/core/assistants/records.py` | 2 | 员工设置的读写、助理锁定 |
| `coreman/admin_cli/bots.py` | 2、6 | `bots set --auto-switch`、`bots show`；`bots auto-switch-log` |
| `web/src/api/types.ts`、`web/src/views/SettingsView.vue`、`web/src/views/BotForm.vue`、`web/src/components/botForm/BotFormExperience.vue`、`web/src/i18n/{zh,en,ja}.ts` | 3 | 两处设置的界面 |
| `coreman/core/relay/capacity.py`（新） | 4 | 余量判断 |
| `coreman/core/relay/accounts.py` | 5 | `active_seat` |
| `coreman/core/relay/node_links.py`（新）、`coreman/core/bots/workspace_transfer.py` | 5 | 记下两台节点是不是同一份目录 |
| `coreman/core/assistants/runtime.py` | 5 | `standard_bind_error` 可以不取锁 |
| `coreman/core/bots/auto_switch.py`（新） | 5、6、8 | 档位、`plan_switch`；记录与只记录；卡片目标 |
| `coreman/api/routers/auto_switch.py`（新）、`coreman/api/main.py` | 6 | 记录的查询接口 |
| `coreman/runtime/worker/chat/finalize.py` | 7、8 | 撞限时记录；卡片目标 |
| `CHANGELOG.md`、`docs/features/runtime-auto-switch.md`、`docs/admin-cli.md` | 9 | 文档 |

测试文件：`tests/unit/test_settings_schema.py`、`tests/api/test_settings.py`、`tests/api/test_admin_cli_platform.py`、`tests/integration/test_auto_switch_schema.py`（新）、`tests/api/test_bots_extra.py`、`tests/api/test_admin_cli.py`、`tests/unit/test_assistant_records.py`、`web/tests/SettingsView.spec.ts`、`web/tests/BotForm.spec.ts`、`tests/unit/test_runtime_capacity.py`（新）、`tests/unit/test_runtime_accounts.py`、`tests/integration/auto_switch_helpers.py`（新）、`tests/integration/test_auto_switch_plan.py`（新）、`tests/api/test_workspace_migration.py`、`tests/integration/test_auto_switch_events.py`（新）、`tests/api/test_auto_switch_events.py`（新）、`tests/integration/test_auto_switch_observe.py`（新）、`tests/integration/test_rate_limit_switch.py`、`tests/integration/test_e2e_m3a.py`。

---

### Task 1: 设置项 `auto_switch_mode` 与数据结构

自动切换要一个全平台的三档开关、每位员工一个开关，以及两张表：一张记换运行时探测到的「两台节点是不是同一份目录」，一张记每次自动切换的决定。这一步只加设置项、列和表，不改任何行为。命令行的 `coreman settings set` 按接口的字段定义解析，加了设置项就自动支持，不用改命令行代码。

**Files:**
- Modify: `coreman/core/settings_schema.py`
- Create: `migrations/versions/0142_auto_switch.py`
- Modify: `coreman/core/db/models/bots.py`、`coreman/core/db/models/relay.py`、`coreman/core/db/models/__init__.py`
- Modify: `tests/conftest.py`（`BUSINESS_TABLES`）
- Test: `tests/unit/test_settings_schema.py`、`tests/api/test_settings.py`、`tests/api/test_admin_cli_platform.py`、`tests/integration/test_auto_switch_schema.py`（新）

**Interfaces:**
- Produces: 设置项 `auto_switch_mode`（`SETTING_DEFAULTS["auto_switch_mode"] == "observe"`，`SettingsPatch.auto_switch_mode: Literal["off", "observe", "on"] | None`）。
- Produces: `Bot.auto_switch: str`（默认 `"on"`）。
- Produces: 模型 `coreman.core.db.models.RuntimeNodeLink`（表 `runtime_node_links`）、`AutoSwitchEvent`（表 `auto_switch_events`），常量 `AUTO_SWITCH_TRIGGERS`、`AUTO_SWITCH_OUTCOMES`。列名见 Global Constraints。

- [ ] **Step 1: 写失败的测试（设置项）**

`tests/unit/test_settings_schema.py`：

```diff
         "assistant_daily_turn_budget",
         "assistant_eligibility",
         "assistant_backends",
         "work_task_notifier_bot_id",
+        "auto_switch_mode",
         "prompt_org_context",
         "prompt_security_policy",
         "prompt_codex_contract",
         "prompt_runtime_mode",
...
     assert platform_default_model([codex]) == "codex/a"
     assert platform_default_model([codex, row("claude", "c/a", default=True)]) == "c/a"
     assert platform_default_model([codex, row("claude", "c/a", retired=True)]) == "codex/a"
     assert platform_default_model([row("minimax", "m/a", default=True)]) is None
+
+
+def test_auto_switch_mode_defaults_to_observe_and_accepts_three_values() -> None:
+    assert SETTING_DEFAULTS["auto_switch_mode"] == "observe"
+    for value in ("off", "observe", "on"):
+        assert SettingsPatch(auto_switch_mode=value).changes() == {"auto_switch_mode": value}
+    with pytest.raises(ValidationError):
+        SettingsPatch(auto_switch_mode="auto")
```

`tests/api/test_settings.py`，加在 `test_null_only_allowed_for_effort_level` 之前：

```python
async def test_auto_switch_mode_defaults_to_observe_and_is_audited(
    admin_client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    url = "/api/admin/settings"
    assert (await admin_client.get(url)).json()["data"]["auto_switch_mode"] == "observe"
    for bad in (None, "auto", True):
        assert (await admin_client.put(url, json={"auto_switch_mode": bad})).status_code == 422
    r = await admin_client.put(url, json={"auto_switch_mode": "on"})
    assert r.status_code == 200 and r.json()["data"]["auto_switch_mode"] == "on"
    assert (await admin_client.put(url, json={"auto_switch_mode": "off"})).status_code == 200
    diffs = [
        a.diff
        for a in await db_session.scalars(
            select(AuditLog).where(AuditLog.action == "settings.update").order_by(AuditLog.id)
        )
    ]
    assert diffs == [
        {"auto_switch_mode": ["observe", "on"]},
        {"auto_switch_mode": ["on", "off"]},
    ]
```

`tests/api/test_admin_cli_platform.py` 的 `test_settings_alerts_and_notifications` 里：

```diff
     assert json.loads(out) == 24
     code, _, _ = await cli("settings", "set", "default_effort_level=null", "--as", "ops")
     code, out, _ = await cli("settings", "get", "default_effort_level", "--as", "ops")
     assert code == 0 and out.strip() == "null"
+    # 自动换运行时的档位：按文本项原样保存，取值由接口校验。
+    code, _, err = await cli("settings", "set", "auto_switch_mode=on", "--as", "ops")
+    assert code == 0, err
+    code, out, _ = await cli("settings", "get", "auto_switch_mode", "--as", "ops")
+    assert code == 0 and out.strip() == "on"
+    code, _, err = await cli("settings", "set", "auto_switch_mode=auto", "--as", "ops")
+    assert code == 1 and err.strip()
     code, _, err = await cli("settings", "set", "no_such_key=1", "--as", "ops")
     assert code == 1 and "没有可修改的设置项" in err
     code, _, err = await cli("settings", "set", "session_ttl_hours=abc", "--as", "ops")
     assert code == 1 and "JSON" in err
```

- [ ] **Step 2: 写失败的测试（列与表）**

新建 `tests/integration/test_auto_switch_schema.py`：

```python
"""自动切换的数据结构：员工上的开关、节点共享记录、决定记录。"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AutoSwitchEvent, Bot, RuntimeNodeLink
from tests.fakes.runtime_node import add_node
from tests.integration.worker_helpers import seed_bot


async def test_bots_default_to_auto_switch_on_and_reject_unknown_values(
    db_session: AsyncSession,
) -> None:
    bot, _, _ = await seed_bot(db_session)
    await db_session.refresh(bot)
    assert bot.auto_switch == "on"
    for value in ("seat_only", "off", "on"):
        bot.auto_switch = value
        await db_session.commit()
    bot.auto_switch = "sometimes"
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()


async def test_event_and_node_link_rows_round_trip(db_session: AsyncSession) -> None:
    bot, relay, _ = await seed_bot(db_session)
    bot_id = bot.id
    other = await add_node(db_session, name="node-2")
    assert relay.runtime_node_id is not None
    first, second = sorted((relay.runtime_node_id, other.id), key=str)
    db_session.add(RuntimeNodeLink(node_a=first, node_b=second, shared=True))
    db_session.add(
        AutoSwitchEvent(bot_id=bot_id, trigger="limit_hit", mode="observe", outcome="observed")
    )
    await db_session.commit()
    link = await db_session.scalar(select(RuntimeNodeLink))
    assert link is not None and link.shared is True and link.checked_at is not None
    event = await db_session.scalar(select(AutoSwitchEvent))
    assert event is not None and event.id is not None
    # 没给的列各有缺省：选中的候选为空、不算有损、明细是空对象。
    assert (event.tier, event.kind, event.target_relay_id, event.resume_at) == (
        None,
        None,
        None,
        None,
    )
    assert event.lossy is False and event.detail == {}
    assert event.created_at <= datetime.now(UTC)
    # 档位、原因、结果都只接受约定的取值。
    db_session.add(
        AutoSwitchEvent(bot_id=bot_id, trigger="limit_hit", mode="off", outcome="observed")
    )
    with pytest.raises(IntegrityError):
        await db_session.commit()
    await db_session.rollback()
    # 员工删除时记录跟着删。
    await db_session.delete(await db_session.get(Bot, bot_id))
    await db_session.commit()
    assert (await db_session.scalars(select(AutoSwitchEvent))).all() == []
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_settings_schema.py tests/api/test_settings.py::test_auto_switch_mode_defaults_to_observe_and_is_audited tests/integration/test_auto_switch_schema.py -q`
Expected: FAIL——设置项的用例报 `KeyError: 'auto_switch_mode'` 或集合不相等；`test_auto_switch_schema.py` 在收集时报 `ImportError: cannot import name 'AutoSwitchEvent'`。

- [ ] **Step 4: 加设置项**

`coreman/core/settings_schema.py`：

```diff
     # 确认卡（卡片的有效期从改发时算起）。
     "member_write_tower_wait_minutes": 360,
     # 任务平台发卡片用的飞书员工（编号）：任务和哪位 AI 员工都无关时（网页上人派给人）用它发。
     "work_task_notifier_bot_id": "",
+    # 运行时账号额度用完时自动换运行时：off 不做，沿用切换卡；observe 只算出会换到哪并记下来，
+    # 不动手；on 自动切换。上线先用 observe 对照记录，再打开。
+    "auto_switch_mode": "observe",
     # 提示词段落：默认值由 CoreMan 提供，管理台可逐段覆盖。
     **PROMPT_DEFAULTS_BY_KEY,
 }
 # 派生键：读取时由其它表算出，不落 settings 表、不可写入。库里遗留的同名行一律忽略。
...
         default=None, min_length=1, max_length=2
     )
     # 空串 = 不指定（只用和任务有关的 AI 员工发卡片）。
     work_task_notifier_bot_id: _UUID | Literal[""] | None = None
+    auto_switch_mode: Literal["off", "observe", "on"] | None = None
     # 提示词段落：min_length=1 挡住「存成空串」——空串不会被 _check_not_null 当成置空，
     # 却会让安全策略/运行模式整段消失。20000 字符够放最长的 codex 输出契约还有余量。
     # 组织背景出厂就是空的，存成空串即「不加这一段」，所以不设 min_length。
     prompt_org_context: str | None = Field(default=None, max_length=20000)
```

- [ ] **Step 5: 加迁移**

先按 Global Constraints 确认编号。新建 `migrations/versions/0142_auto_switch.py`：

```python
"""Automatic runtime switching, part one: the per-bot switch `bots.auto_switch`, what a switch
learned about two nodes sharing a working directory (`runtime_node_links`), and the decision log
(`auto_switch_events`).

Additive only: the previous version never reads the new column or tables, and existing bots get
the default `on` (the platform-wide setting `auto_switch_mode` decides whether anything happens).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0142"
down_revision = "0141"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "bots",
        sa.Column("auto_switch", sa.Text(), nullable=False, server_default=sa.text("'on'")),
    )
    op.create_check_constraint("auto_switch", "bots", "auto_switch IN ('on','seat_only','off')")
    op.create_table(
        "runtime_node_links",
        sa.Column("node_a", sa.Uuid(), nullable=False),
        sa.Column("node_b", sa.Uuid(), nullable=False),
        sa.Column("shared", sa.Boolean(), nullable=False),
        sa.Column(
            "checked_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["node_a"], ["runtime_nodes.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["node_b"], ["runtime_nodes.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("node_a", "node_b"),
    )
    op.create_table(
        "auto_switch_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("bot_id", sa.Uuid(), nullable=False),
        sa.Column("trigger", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column("from_relay_id", sa.Uuid(), nullable=True),
        sa.Column("from_seat_id", sa.Text(), nullable=True),
        sa.Column("from_account", sa.Text(), nullable=True),
        sa.Column("tier", sa.SmallInteger(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=True),
        sa.Column("target_relay_id", sa.Uuid(), nullable=True),
        sa.Column("target_seat_id", sa.Text(), nullable=True),
        sa.Column("target_account", sa.Text(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("lossy", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column(
            "detail",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("resume_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("trigger IN ('pre_turn','limit_hit','manual_evacuate')", name="trigger"),
        sa.CheckConstraint("mode IN ('observe','on')", name="mode"),
        sa.CheckConstraint(
            "outcome IN ('observed','switched','waiting','failed','skipped')", name="outcome"
        ),
        sa.CheckConstraint("kind IS NULL OR kind IN ('seat','relay')", name="kind"),
        sa.ForeignKeyConstraint(["bot_id"], ["bots.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("auto_switch_events_bot_idx", "auto_switch_events", ["bot_id", "id"])
    op.create_index("auto_switch_events_created_idx", "auto_switch_events", ["created_at"])


def downgrade() -> None:
    op.drop_index("auto_switch_events_created_idx", table_name="auto_switch_events")
    op.drop_index("auto_switch_events_bot_idx", table_name="auto_switch_events")
    op.drop_table("auto_switch_events")
    op.drop_table("runtime_node_links")
    op.drop_constraint("auto_switch", "bots", type_="check")
    op.drop_column("bots", "auto_switch")
```

- [ ] **Step 6: 加模型**

`coreman/core/db/models/bots.py`：

```diff
         ),
         CheckConstraint("sse_timeout_seconds BETWEEN 1800 AND 43200", name="sse_timeout_seconds"),
         CheckConstraint("group_observe IN ('off','shadow','on')", name="group_observe"),
         CheckConstraint("group_role IN ('member','dispatcher')", name="group_role"),
+        CheckConstraint("auto_switch IN ('on','seat_only','off')", name="auto_switch"),
         # 唯一约束在这里给全名（不再在列上写 unique=True），保证 alembic check 只看到一个同名约束。
         UniqueConstraint("bot_key", name="uq_bots_bot_key"),
         Index("bots_relay_idx", "relay_server_id"),
         # 早先漏建：这两列都是外键，级联删除与「我创建的机器人」列表都要走它们（迁移 0004 补）。
...
     api_access: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
     # 没人点名的轮次（旁听插话、调度、告警）也下发 env / mcp 系统的令牌。默认关闭：这些轮次的
     # 输入没人确认过，却以消息作者的身份签发。
     unprompted_system_tokens: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
+    # 运行时额度用完时自动换运行时：on 可以换席位、换节点、换另一种 AI；seat_only 只跟着本机换
+    # 席位；off 不自动换。个人助理不论这一列是什么都按 seat_only 处理。
+    auto_switch: Mapped[str] = mapped_column(Text, server_default=text("'on'"))
     # 已不再读写，下个版本删除：不通过 API 配置或展示，列暂留只为兼容现有数据库。
     custom_command_modules: Mapped[list[str]] = mapped_column(
         ARRAY(Text()), server_default=text("'{}'::text[]")
     )
```

`coreman/core/db/models/relay.py`（import 区补四个名字，两个新模型加在文件末尾）：

```diff
 from decimal import Decimal
 from typing import Any
 
 from sqlalchemy import (
+    BigInteger,
     Boolean,
     CheckConstraint,
     DateTime,
     ForeignKey,
+    Identity,
+    Index,
     Integer,
     Numeric,
     PrimaryKeyConstraint,
+    SmallInteger,
     Text,
     UniqueConstraint,
     Uuid,
     text,
...
     last_limit_hit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
     updated_at: Mapped[datetime] = mapped_column(
         DateTime(timezone=True), server_default=text("now()")
     )
+
+
+class RuntimeNodeLink(Base):
+    """两台节点上同一位员工的工作目录是不是同一份（共享盘）。换运行时探测过一次就记一行，
+    自动切换据此判断换过去要不要搬文件；没有记录的一对按不共享算。`node_a` 是两个 id 里
+    字符串较小的那个，一对节点只有一行。"""
+
+    __tablename__ = "runtime_node_links"
+    __table_args__ = (PrimaryKeyConstraint("node_a", "node_b"),)
+    node_a: Mapped[uuid.UUID] = mapped_column(
+        Uuid, ForeignKey("runtime_nodes.id", ondelete="CASCADE")
+    )
+    node_b: Mapped[uuid.UUID] = mapped_column(
+        Uuid, ForeignKey("runtime_nodes.id", ondelete="CASCADE")
+    )
+    shared: Mapped[bool] = mapped_column(Boolean)
+    checked_at: Mapped[datetime] = mapped_column(
+        DateTime(timezone=True), server_default=text("now()")
+    )
+
+
+AUTO_SWITCH_TRIGGERS = ("pre_turn", "limit_hit", "manual_evacuate")
+AUTO_SWITCH_OUTCOMES = ("observed", "switched", "waiting", "failed", "skipped")
+
+
+class AutoSwitchEvent(Base):
+    """自动切换的一次决定：什么时候、哪位员工、因为什么、从哪换到哪、结果如何。
+
+    `mode` 是当时全平台的档位（observe 只记不动手）。`from_account` / `target_account` 是给人看
+    的账号（OpenCode 是服务商名），不是 runtime_accounts 的键。`detail.plan` 是当时排好的候选
+    （截断）。`resume_at` 只在 outcome=waiting 时有：预计额度恢复、自动继续的时间。
+    """
+
+    __tablename__ = "auto_switch_events"
+    __table_args__ = (
+        CheckConstraint("trigger IN ('pre_turn','limit_hit','manual_evacuate')", name="trigger"),
+        CheckConstraint("mode IN ('observe','on')", name="mode"),
+        CheckConstraint(
+            "outcome IN ('observed','switched','waiting','failed','skipped')", name="outcome"
+        ),
+        CheckConstraint("kind IS NULL OR kind IN ('seat','relay')", name="kind"),
+        Index("auto_switch_events_bot_idx", "bot_id", "id"),
+        Index("auto_switch_events_created_idx", "created_at"),
+    )
+    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
+    created_at: Mapped[datetime] = mapped_column(
+        DateTime(timezone=True), server_default=text("now()")
+    )
+    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
+    trigger: Mapped[str] = mapped_column(Text)
+    mode: Mapped[str] = mapped_column(Text)
+    from_relay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
+    from_seat_id: Mapped[str | None] = mapped_column(Text)
+    from_account: Mapped[str | None] = mapped_column(Text)
+    # 选中的候选；没有可选的为空。
+    tier: Mapped[int | None] = mapped_column(SmallInteger)
+    kind: Mapped[str | None] = mapped_column(Text)
+    target_relay_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
+    target_seat_id: Mapped[str | None] = mapped_column(Text)
+    target_account: Mapped[str | None] = mapped_column(Text)
+    outcome: Mapped[str] = mapped_column(Text)
+    lossy: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
+    duration_ms: Mapped[int | None] = mapped_column(Integer)
+    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
+    error: Mapped[str | None] = mapped_column(Text)
+    resume_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
```

`coreman/core/db/models/__init__.py`（import 与 `__all__` 各补四个名字）：

```diff
 from coreman.core.db.models.logs import CHAT_LOG_RUNNING, CHAT_LOG_STATUSES, CHAT_TYPES, ChatLog
 from coreman.core.db.models.oauth import OAuthAccessToken, OAuthClient, OAuthGrant
 from coreman.core.db.models.platform import CAPABILITIES, ContactSyncRun, PlatformApp
 from coreman.core.db.models.relay import (
+    AUTO_SWITCH_OUTCOMES,
+    AUTO_SWITCH_TRIGGERS,
     HEALTH_STATUSES,
     RUNTIME_ENVS,
+    AutoSwitchEvent,
     ModelCatalog,
     RelayServer,
     RuntimeAccount,
+    RuntimeNodeLink,
 )
 from coreman.core.db.models.runtime_nodes import (
     RuntimeCall,
     RuntimeChunk,
...
     "PlatformApp",
     "ProcessInstance",
     "RelayServer",
     "RuntimeAccount",
+    "RuntimeNodeLink",
+    "AutoSwitchEvent",
+    "AUTO_SWITCH_OUTCOMES",
+    "AUTO_SWITCH_TRIGGERS",
     "Setting",
     "Task",
     "TaskStream",
     "Team",
```

- [ ] **Step 7: 用例之间清空新表**

`tests/conftest.py` 的 `BUSINESS_TABLES`：

```diff
     "bot_members",
     "bots",
     "relay_servers",
     "runtime_accounts",
+    "runtime_node_links",
+    "auto_switch_events",
     "model_catalog",
     "contact_sync_runs",
     "platform_apps",
     "login_attempts",
```

- [ ] **Step 8: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_settings_schema.py tests/api/test_settings.py tests/api/test_admin_cli_platform.py tests/integration/test_auto_switch_schema.py tests/integration/test_migrations.py -q`
Expected: 全部 PASS（`test_models_match_migrations` 通过说明模型与迁移一致）。

Run: `uv run ruff check coreman/core/settings_schema.py coreman/core/db/models migrations/versions/0142_auto_switch.py tests/integration/test_auto_switch_schema.py && uv run ruff format --check coreman/core/settings_schema.py coreman/core/db/models migrations/versions/0142_auto_switch.py tests/integration/test_auto_switch_schema.py tests/unit/test_settings_schema.py tests/api/test_settings.py tests/api/test_admin_cli_platform.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 9: Commit**

```bash
git add coreman/core/settings_schema.py migrations/versions/0142_auto_switch.py coreman/core/db/models/bots.py coreman/core/db/models/relay.py coreman/core/db/models/__init__.py tests/conftest.py tests/unit/test_settings_schema.py tests/api/test_settings.py tests/api/test_admin_cli_platform.py tests/integration/test_auto_switch_schema.py
```

提交主题：`feat(runtime): 自动切换的档位设置与数据结构`

---

### Task 2: 员工的自动切换设置：接口与命令行

每位员工可以把自动切换限制为「只换席位」或关掉。这一步让 `bots.auto_switch` 能通过员工接口读写、记审计，命令行能看能改；个人助理固定只跟着换席位，这一列不让改。

**Files:**
- Modify: `coreman/api/routers/bots.py`
- Modify: `coreman/core/assistants/records.py`（`LOCKED_FIELDS`）
- Modify: `coreman/admin_cli/bots.py`
- Test: `tests/api/test_bots_extra.py`、`tests/api/test_admin_cli.py`、`tests/unit/test_assistant_records.py`

**Interfaces:**
- Consumes: `Bot.auto_switch`（任务 1）。
- Produces: `GET /api/admin/bots/{id}` 返回 `auto_switch`；`PATCH /api/admin/bots/{id}` 接受 `auto_switch`（`on` / `seat_only` / `off`，不能为 null），审计 `bot.update` 的 diff 里带这一项。
- Produces: 命令行 `coreman bots set <员工> --auto-switch on|seat_only|off`；`coreman bots show` 多一行「自动切换」。`coreman/admin_cli/bots.py` 里的常量 `AUTO_SWITCH`、`AUTO_SWITCH_TEXT`。

- [ ] **Step 1: 写失败的测试（接口）**

`tests/api/test_bots_extra.py`，加在 `test_routes_hide_someone_elses_assistant_from_managers` 之前：

```python
async def test_auto_switch_setting_defaults_to_on_and_is_audited(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, _, _ = await _setup(client, db_session)
    url = f"/api/admin/bots/{bot['id']}"
    assert bot["auto_switch"] == "on"

    async def patch(value: object) -> httpx.Response:
        current = (await client.get(url)).json()["data"]
        return await client.patch(
            url, json={"auto_switch": value}, headers={"If-Match": f'"{current["version"]}"'}
        )

    assert (await patch(None)).status_code == 422
    assert (await patch("sometimes")).status_code == 422
    r = await patch("seat_only")
    assert r.status_code == 200 and r.json()["data"]["auto_switch"] == "seat_only"
    row = await db_session.get(Bot, uuid.UUID(str(bot["id"])), populate_existing=True)
    assert row is not None and row.auto_switch == "seat_only"
    assert (await patch("off")).json()["data"]["auto_switch"] == "off"
    diffs = [
        a.diff
        for a in (await db_session.execute(select(AuditLog).order_by(AuditLog.id))).scalars()
        if a.action == "bot.update"
    ]
    assert diffs == [{"auto_switch": ["on", "seat_only"]}, {"auto_switch": ["seat_only", "off"]}]
```

- [ ] **Step 2: 写失败的测试（助理锁定、命令行）**

`tests/unit/test_assistant_records.py`：

```diff
     )
     changes = {"name": "新名字", "group_observe": "on", "credentials": {}, "team_id": None}
     assert locked_changes(assistant, changes) == ["credentials", "group_observe", "team_id"]
     assert locked_changes(assistant, {"name": "新名字", "model": "m2"}) == []
+    # 自动切换对助理固定为只跟着换席位，这一列不让改。
+    assert locked_changes(assistant, {"auto_switch": "off"}) == ["auto_switch"]
     assert locked_changes(_standard(owner), changes) == []
 
 
 def test_visible_only_to_owner() -> None:
```

`tests/api/test_admin_cli.py` 的 `test_bot_commands_keep_permissions_audit_and_masked_secrets`：

```diff
     code, _, err = await cli("bots", "env-set", "sales_bot", "NEW_KEY=a=b", "--as", "creator")
     assert code == 0, err
     await db_session.refresh(bot)
     assert (bot.name, bot.verbosity_level, bot.enabled) == ("销售助手", 2, False)
+    # 自动切换的范围：默认开，可以改成只换席位或关。
+    code, out, _ = await cli("bots", "show", "sales_bot", "--as", "creator")
+    assert code == 0 and "自动切换" in out and "只换席位" not in out
+    code, _, err = await cli(
+        "bots", "set", "sales_bot", "--auto-switch", "seat_only", "--as", "creator"
+    )
+    assert code == 0, err
+    await db_session.refresh(bot)
+    assert bot.auto_switch == "seat_only"
+    code, out, _ = await cli("bots", "show", "sales_bot", "--as", "creator")
+    assert "只换席位" in out
     # 未改动的变量靠脱敏值回传保留原值
     assert decrypt_json(cipher, bot.env_vars_enc, ENV_AAD) == {
         "API_TOKEN": "keep-me-secret",
         "NEW_KEY": "a=b",
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/api/test_bots_extra.py::test_auto_switch_setting_defaults_to_on_and_is_audited tests/unit/test_assistant_records.py tests/api/test_admin_cli.py::test_bot_commands_keep_permissions_audit_and_masked_secrets -q`
Expected: 三处都 FAIL（接口返回里没有 `auto_switch`：`KeyError`；`locked_changes` 返回空列表；`bots show` 的输出里没有「自动切换」）。

- [ ] **Step 4: 员工接口读写这一列**

`coreman/api/routers/bots.py`。四处：`NON_NULLABLE` 加一项、`BotPatch` 加一个字段、审计快照 `_public` 加一项、返回体（`build_out` 里那个大字典）加一项。改动的字段由 `update_bot` 里已有的 `for key, value in changes.items(): setattr(bot, key, value)` 写到员工上，不用另写赋值。

```diff
     "group_observe",
     "group_observe_scope",
     "group_role",
     "unprompted_system_tokens",
+    "auto_switch",
 )
 
 
 def normalize_working_dir(value: str) -> str:
...
     group_observe_scope: str | None = Field(default=None, max_length=2000)
     group_role: Literal["member", "dispatcher"] | None = None
     # 没人点名的轮次（旁听插话、调度、告警）也下发 env / mcp 系统的令牌；默认不下发。
     unprompted_system_tokens: bool | None = None
+    # 额度用完时自动换运行时的范围：on 席位、节点、另一种 AI 都可换；seat_only 只换席位；off 不换。
+    auto_switch: Literal["on", "seat_only", "off"] | None = None
 
     @field_validator("env_vars")
     @classmethod
     def _env_keys(cls, v: dict[str, str] | None) -> dict[str, str] | None:
...
         "group_observe": bot.group_observe,
         "group_observe_scope": bot.group_observe_scope,
         "group_role": bot.group_role,
         "unprompted_system_tokens": bot.unprompted_system_tokens,
+        "auto_switch": bot.auto_switch,
     }
 
 
 def _check_group_observe(bot: Bot, mode: str, scope: str, role: str) -> None:
...
         "group_observe": bot.group_observe,
         "group_observe_scope": bot.group_observe_scope,
         "group_role": bot.group_role,
         "unprompted_system_tokens": bot.unprompted_system_tokens,
+        "auto_switch": bot.auto_switch,
         # 部署配了判断服务才能开旁听；管理台据此提示。
         "group_observe_ready": get_settings().decision_ready,
         "member_count": len(member_ids),
         "allowed_user_count": allowed_count,
```

- [ ] **Step 5: 助理不让改**

`coreman/core/assistants/records.py` 的 `LOCKED_FIELDS`：

```diff
         "team_id",
         "working_dir",
         "credentials",
         "assistant_state",
+        # 助理换机不带目录内容：自动切换固定为只跟着换席位，这一列不起作用，也不让改。
+        "auto_switch",
     }
 )
```

- [ ] **Step 6: 命令行**

`coreman/admin_cli/bots.py`。四处：文件顶部常量、`set` 的参数、`show` 的字段、`set_bot` 的映射：

```diff
 from coreman.admin_cli.client import AdminClient, CliError
 
 BOTS = "/api/admin/bots"
 EFFORTS = ("low", "medium", "high", "xhigh", "max")
+AUTO_SWITCH = ("on", "seat_only", "off")
+AUTO_SWITCH_TEXT = {"on": "开", "seat_only": "只换席位", "off": "关"}
 
 
 def register(sub: Any) -> None:
     ops = group(sub, "bots", "AI 员工")
...
     p.add_argument("--prompt-file", metavar="文件", help="用文件内容替换系统提示词；- 为标准输入")
     p.add_argument("--welcome", help="欢迎语；空字符串为清除")
     p.add_argument("--rich-cards", type=on_off, metavar="on|off", help="飞书富卡片回复")
     p.add_argument("--timeout", type=int, metavar="秒", help="单次任务超时（1800–43200）")
+    p.add_argument(
+        "--auto-switch",
+        choices=AUTO_SWITCH,
+        help="额度用完时自动换：on 席位、节点、另一种 AI 都可换，seat_only 只换席位，off 不换",
+    )
     p = leaf(ops, "delete", "删除 AI 员工", delete)
     p.add_argument("bot")
     add_yes(p)
 
...
             ("详细度", "verbosity_level"),
             ("工作目录", "working_dir"),
             ("工作目录状态", "workspace_state"),
             ("富卡片回复", "rich_cards"),
+            ("自动切换", lambda b: AUTO_SWITCH_TEXT.get(b.get("auto_switch") or "", "-")),
             ("任务超时（秒）", "sse_timeout_seconds"),
             ("协作者", "member_count"),
             (
                 "使用白名单",
...
             "model": "model",
             "verbosity": "verbosity_level",
             "rich_cards": "rich_cards",
             "timeout": "sse_timeout_seconds",
+            "auto_switch": "auto_switch",
         },
     )
     if args.effort is not None:
         body["effort_level"] = None if args.effort == "default" else args.effort
```

- [ ] **Step 7: 跑测试确认通过**

Run: `uv run pytest tests/api/test_bots_extra.py tests/api/test_admin_cli.py tests/unit/test_assistant_records.py tests/api/test_bots.py tests/integration/test_assistant_record_states.py -q`
Expected: 全部 PASS。

Run: `uv run ruff check coreman/api/routers/bots.py coreman/core/assistants/records.py coreman/admin_cli/bots.py && uv run ruff format --check coreman/api/routers/bots.py coreman/core/assistants/records.py coreman/admin_cli/bots.py tests/api/test_bots_extra.py tests/api/test_admin_cli.py tests/unit/test_assistant_records.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 8: Commit**

```bash
git add coreman/api/routers/bots.py coreman/core/assistants/records.py coreman/admin_cli/bots.py tests/api/test_bots_extra.py tests/api/test_admin_cli.py tests/unit/test_assistant_records.py
```

提交主题：`feat(bots): 员工可设自动切换的范围（都可换、只换席位、不换）`

---

### Task 3: 管理台：全平台档位与员工设置

平台设置页加一个三档的下拉（关 / 只记录 / 开）和一段说明；员工编辑页（「更多」里的体验设置）加一个三档的下拉。新建员工时不显示（和群聊旁听一样只能在编辑时改）。

**Files:**
- Modify: `web/src/api/types.ts`
- Modify: `web/src/views/SettingsView.vue`
- Modify: `web/src/components/botForm/BotFormExperience.vue`、`web/src/views/BotForm.vue`
- Modify: `web/src/i18n/zh.ts`、`web/src/i18n/en.ts`、`web/src/i18n/ja.ts`
- Test: `web/tests/SettingsView.spec.ts`、`web/tests/BotForm.spec.ts`

**Interfaces:**
- Consumes: 设置接口的 `auto_switch_mode`（任务 1）；员工接口的 `auto_switch`（任务 2）。
- Produces: 类型 `AutoSwitchMode = 'off' | 'observe' | 'on'`、`BotAutoSwitch = 'on' | 'seat_only' | 'off'`；`SettingsOut.auto_switch_mode`、`BotOut.auto_switch`、`BotIn.auto_switch?`。文案键 `settings.autoSwitchMode`、`settings.autoSwitchModeHint`、`settings.autoSwitchModes.{off,observe,on}`、`bots.autoSwitch`、`bots.autoSwitchHint`、`bots.autoSwitchOptions.{on,seat_only,off}`。

- [ ] **Step 1: 写失败的测试（平台设置页）**

`web/tests/SettingsView.spec.ts`。文件顶部 `serverSettings` 里，在 `busy_confirm_minutes: 10,` 后面加上 `auto_switch_mode: 'observe',`（同一行，变成 `busy_confirm_minutes: 10, auto_switch_mode: 'observe', work_task_notifier_bot_id: '',`）。再在 `describe('SettingsView', …)` 里加一个用例，放在 `it('shows organization background outside the collapsed sections and lets it be cleared', …)` 之前：

```ts
  it('offers the three automatic switching modes and submits the chosen one', async () => {
    vi.mocked(settings.update).mockClear()
    const wrapper = mount(SettingsView, { global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const select = wrapper.get('[data-test="auto-switch-mode"]').findComponent({ name: 'ElSelect' })
    expect(select.props('modelValue')).toBe('observe')
    expect(wrapper.get('[data-test="auto-switch-mode"]').text()).toContain(i18n.global.t('settings.autoSwitchModeHint'))
    select.vm.$emit('update:modelValue', 'on')
    await flushPromises()
    await wrapper.get('[data-test="save"]').trigger('click')
    await flushPromises()
    expect(settings.update).toHaveBeenCalledWith({ auto_switch_mode: 'on' })
  })
```

- [ ] **Step 2: 写失败的测试（员工编辑页）**

`web/tests/BotForm.spec.ts`。`editBot` 里，在 `unprompted_system_tokens: false,` 后面加上 `auto_switch: 'on',`（同一行）。再加一个用例，放在 `it('patches the development mode switch when toggled', …)` 之前：

```ts
  it('lets an editor narrow automatic switching and patches only that field', async () => {
    const create = mount(BotForm, { props: { mode: 'create' }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    expect(create.find('[data-test="auto-switch"]').exists()).toBe(false)
    create.unmount()
    vi.mocked(bots.patch).mockClear()
    vi.mocked(bots.patch).mockResolvedValue({ ...editBot, auto_switch: 'seat_only', version: 2 })
    const wrapper = mount(BotForm, { props: { mode: 'edit', bot: editBot }, global: { plugins: [ElementPlus, i18n] } })
    await flushPromises()
    const select = wrapper.get('[data-test="auto-switch"]').findComponent({ name: 'ElSelect' })
    expect(select.props('modelValue')).toBe('on')
    select.vm.$emit('update:modelValue', 'seat_only')
    await flushPromises()
    await wrapper.get('[data-test="submit"]').trigger('click')
    await flushPromises()
    expect(bots.patch).toHaveBeenCalledWith('b1', { auto_switch: 'seat_only' }, 1)
    wrapper.unmount()
  })
```

- [ ] **Step 3: 跑测试确认失败**

Run: `cd web && npx vitest run tests/SettingsView.spec.ts tests/BotForm.spec.ts; cd ..`
Expected: 两个新用例 FAIL（找不到 `[data-test="auto-switch-mode"]` / `[data-test="auto-switch"]`）。

- [ ] **Step 4: 类型**

`web/src/api/types.ts`：

```diff
   can_switch_relay: boolean; can_toggle: boolean; can_delete: boolean
   can_manage_members: boolean; can_reassign_team: boolean
 }
 export type GroupObserveMode = 'off' | 'shadow' | 'on'
+/** 额度用完时自动换运行时的范围：都可换、只跟着换席位、不换。 */
+export type BotAutoSwitch = 'on' | 'seat_only' | 'off'
+/** 全平台自动切换的档位：不做、只记录会换到哪、自动切换。 */
+export type AutoSwitchMode = 'off' | 'observe' | 'on'
 /** 群聊角色：普通员工，或只负责把群里的事分派给员工的调度员。 */
 export type GroupRole = 'member' | 'dispatcher'
 export interface BotOut {
   id: string; bot_key: string; platform: Platform; name: string; description: string
...
   group_observe: GroupObserveMode
   group_observe_scope: string
   group_role: GroupRole
   unprompted_system_tokens: boolean
+  auto_switch: BotAutoSwitch
   /** 部署配了判断服务（OPENAI_API_KEY）才能开启群聊旁听。 */
   group_observe_ready: boolean
   member_count: number; allowed_user_count: number
   permissions: BotPermissions; version: number; created_at: string; updated_at: string
...
   group_observe_scope?: string
   group_role?: GroupRole
   /** 没人点名的轮次（插话、调度、告警）也下发 env / mcp 系统的令牌（只能在编辑时修改）；默认不下发。 */
   unprompted_system_tokens?: boolean
+  /** 额度用完时自动换运行时的范围（只能在编辑时修改）；默认 on。 */
+  auto_switch?: BotAutoSwitch
   enabled: boolean
   /** 扫码创建的飞书应用：凭证由服务端扫码会话交付，credentials 必须为空。 */
   feishu_registration_id?: string | null
   /** 扫码创建的企业微信机器人：凭证由服务端扫码会话交付，credentials 留空。 */
...
   group_observe_quiet_seconds: number
   group_observe_max_wait_seconds: number
   group_observe_bot_streak_limit: number
   busy_confirm_minutes: number
+  /** 运行时账号额度用完时自动换运行时：off 不做，observe 只记录会换到哪，on 自动切换。 */
+  auto_switch_mode: AutoSwitchMode
   /** 任务平台发卡片用的飞书员工（编号，空串 = 不指定）：任务和哪位 AI 员工都无关时用它发。 */
   work_task_notifier_bot_id: string
 }
 /** default_model 只读：PUT 带这个键后端会 422。 */
```

- [ ] **Step 5: 平台设置页**

`web/src/views/SettingsView.vue`：加选项常量；`KEYS` 与 `empty()` 各加一项；模板里在「公共机器人」那一项（`t('settings.workTaskNotifier')`）之前加一个表单项。

```diff
 
 const { t } = useI18n()
 
 const VERBOSITY_OPTIONS = [1, 2, 3, 4]
+const AUTO_SWITCH_MODES = ['off', 'observe', 'on'] as const
 // 组织背景单独放在折叠区外：它是部署方最常改的一段，而且允许留空；其余段落是出厂文案的覆盖。
 const ADVANCED_PROMPT_SEGMENTS = PROMPT_SEGMENTS.filter((seg) => seg !== 'org_context')
 // 可写设置项：coreman/core/settings_schema.py::SETTING_DEFAULTS 里除只读的 default_model 以外的键。
 // save() 只按这几个键做浅比较，default_model 永远不会进 PUT 请求体。
...
   'group_observe_quiet_seconds',
   'group_observe_max_wait_seconds',
   'group_observe_bot_streak_limit',
   'busy_confirm_minutes',
+  'auto_switch_mode',
   'work_task_notifier_bot_id',
   'prompt_org_context',
   'prompt_security_policy',
   'prompt_codex_contract',
...
     group_observe_quiet_seconds: 15,
     group_observe_max_wait_seconds: 60,
     group_observe_bot_streak_limit: 3,
     busy_confirm_minutes: 10,
+    auto_switch_mode: 'observe',
     work_task_notifier_bot_id: '',
     prompt_org_context: '',
     prompt_security_policy: '',
     prompt_codex_contract: '',
...
           @update:model-value="setNumber('busy_confirm_minutes', $event)"
         />
         <div class="hint">
           {{ t('settings.busyConfirmHint') }}
+        </div>
+      </el-form-item>
+      <el-form-item
+        :label="t('settings.autoSwitchMode')"
+        data-test="auto-switch-mode"
+      >
+        <el-select
+          v-model="form.auto_switch_mode"
+          style="width: 200px"
+        >
+          <el-option
+            v-for="mode in AUTO_SWITCH_MODES"
+            :key="mode"
+            :label="t(`settings.autoSwitchModes.${mode}`)"
+            :value="mode"
+          />
+        </el-select>
+        <div class="hint">
+          {{ t('settings.autoSwitchModeHint') }}
         </div>
       </el-form-item>
       <el-form-item :label="t('settings.workTaskNotifier')">
         <el-select
```

- [ ] **Step 6: 员工编辑页**

`web/src/components/botForm/BotFormExperience.vue`：加选项常量；模板里在「开发模式」那一项之前加一个只在编辑时显示的表单项。

```diff
 
 defineProps<{ part?: 'extra' }>()
 const { t } = useI18n()
 const { mode, botId, savedBot, form, fieldErrors, observeReady } = useBotFormContext()
+const AUTO_SWITCH_OPTIONS = ['on', 'seat_only', 'off'] as const
 
 // 没有「获取群组中所有消息」权限时飞书不推没 @ 它的群消息：开启前在这里查，缺了就地扫码补齐。
 const permission = ref<ObservePermission | null>(null)
 const permissionError = ref('')
...
     </el-form-item>
   </template>
 
   <el-form-item
+    v-if="mode === 'edit'"
+    :label="t('bots.autoSwitch')"
+    data-test="auto-switch"
+  >
+    <el-select
+      v-model="form.auto_switch"
+      style="width: 200px"
+    >
+      <el-option
+        v-for="option in AUTO_SWITCH_OPTIONS"
+        :key="option"
+        :label="t(`bots.autoSwitchOptions.${option}`)"
+        :value="option"
+      />
+    </el-select>
+    <div class="muted">
+      {{ t('bots.autoSwitchHint') }}
+    </div>
+  </el-form-item>
+
+  <el-form-item
     :label="t('bots.devMode')"
     data-test="dev-mode"
   >
     <el-switch v-model="form.dev_mode" />
```

`web/src/views/BotForm.vue`：载入时带上这一项，提交时只在改过才带。

```diff
     group_observe: b.group_observe,
     group_observe_scope: b.group_observe_scope,
     group_role: b.group_role,
     unprompted_system_tokens: b.unprompted_system_tokens,
+    auto_switch: b.auto_switch,
     // 后端只在 can_view_sensitive 时下发（且是脱敏值）；没下发就按空处理。
     enabled: b.enabled,
   } satisfies BotIn)
   // 编辑态不能换 relay（PATCH 带 relay_server_id 后端直接 409），只把模型选项load出来。
...
   if (p.group_role !== undefined && p.group_role !== b.group_role) out.group_role = p.group_role
   if (p.unprompted_system_tokens !== undefined && p.unprompted_system_tokens !== b.unprompted_system_tokens) {
     out.unprompted_system_tokens = p.unprompted_system_tokens
   }
+  if (p.auto_switch !== undefined && p.auto_switch !== b.auto_switch) out.auto_switch = p.auto_switch
   if (p.group_observe_scope !== undefined && p.group_observe_scope !== b.group_observe_scope) {
     out.group_observe_scope = p.group_observe_scope
   }
   // 后端没下发的敏感字段一律不比：表单里是空值，提交就等于清空线上配置。
```

- [ ] **Step 7: 文案（三种语言）**

三个语言文件里各有且只有一处 `busyConfirmMinutes:`（在 `settings` 里）和一处 `devMode:`（在 `bots` 里）。在这两处的**前面**分别插入下面的文字（紧贴着写在同一行里即可，注意每段末尾已经带了逗号和空格；不要改动那一行原有的任何内容）。

`web/src/i18n/zh.ts`，插在 `busyConfirmMinutes:` 前面：

```ts
autoSwitchMode: '自动换运行时', autoSwitchModeHint: '运行时账号的额度用完时，平台自己把 AI 员工换到还有额度的席位、节点或另一种 AI。「只记录」不动手，只记下会换到哪，用 coreman bots auto-switch-log 对照是否合理；确认之后再改成「开」。「关」和「只记录」时照旧给员工管理员发切换卡片。', autoSwitchModes: { off: '关', observe: '只记录', on: '开' },
```

`web/src/i18n/zh.ts`，插在 `devMode:` 前面：

```ts
autoSwitch: '额度用完时自动换运行时', autoSwitchHint: '全平台打开自动切换后才起作用。「都可以换」：本机换席位、换到别的节点、换另一种 AI；「只换席位」：只跟着本机换账号，不换节点、不换模型；「不换」：照旧发切换卡片。', autoSwitchOptions: { on: '都可以换', seat_only: '只换席位', off: '不换' },
```

`web/src/i18n/en.ts`，插在 `busyConfirmMinutes:` 前面：

```ts
autoSwitchMode: 'Automatic runtime switching', autoSwitchModeHint: 'When a runtime account runs out of quota, the platform moves AI employees to a seat, node or other AI that still has quota. "Record only" changes nothing and logs where it would have switched; review it with coreman bots auto-switch-log before turning this on. With "Off" and "Record only", employee admins still get the switch card.', autoSwitchModes: { off: 'Off', observe: 'Record only', on: 'On' },
```

`web/src/i18n/en.ts`，插在 `devMode:` 前面：

```ts
autoSwitch: 'Switch runtime when quota runs out', autoSwitchHint: 'Takes effect once automatic switching is turned on for the platform. "Anything": another seat on the same node, another node, or another AI. "Seats only": follow account changes on the same node, never change node or model. "Never": keep sending the switch card.', autoSwitchOptions: { on: 'Anything', seat_only: 'Seats only', off: 'Never' },
```

`web/src/i18n/ja.ts`，插在 `busyConfirmMinutes:` 前面：

```ts
autoSwitchMode: '実行環境の自動切り替え', autoSwitchModeHint: '実行環境のアカウントの利用枠が尽きたとき、プラットフォームが AI 社員を枠の残っているシート・ノード・別の AI へ切り替えます。「記録のみ」は何も変えず、切り替え先だけを記録します。coreman bots auto-switch-log で確認してから「オン」にしてください。「オフ」と「記録のみ」では、これまでどおり管理者に切り替えカードを送ります。', autoSwitchModes: { off: 'オフ', observe: '記録のみ', on: 'オン' },
```

`web/src/i18n/ja.ts`，插在 `devMode:` 前面：

```ts
autoSwitch: '利用枠が尽きたら実行環境を切り替える', autoSwitchHint: 'プラットフォーム全体で自動切り替えをオンにすると有効になります。「すべて可」：同じノードの別シート、別のノード、別の AI。「シートのみ」：同じノードでのアカウント切り替えだけに従い、ノードやモデルは変えません。「切り替えない」：これまでどおり切り替えカードを送ります。', autoSwitchOptions: { on: 'すべて可', seat_only: 'シートのみ', off: '切り替えない' },
```

- [ ] **Step 8: 跑测试确认通过**

Run: `cd web && npx vitest run tests/SettingsView.spec.ts tests/BotForm.spec.ts && npx vue-tsc --noEmit && npx eslint src/api/types.ts src/views/SettingsView.vue src/views/BotForm.vue src/components/botForm/BotFormExperience.vue src/i18n/zh.ts src/i18n/en.ts src/i18n/ja.ts tests/SettingsView.spec.ts tests/BotForm.spec.ts; cd ..`
Expected: 两个 spec 文件全部 PASS，`vue-tsc` 与 `eslint` 无报错。`vue-tsc` 报别的测试文件里手写的 `BotOut` / `SettingsOut` 少了新字段时，给那个对象补上 `auto_switch: 'on'` / `auto_switch_mode: 'observe'`，并在汇报里列出改了哪些文件。

- [ ] **Step 9: Commit**

```bash
git add web/src/api/types.ts web/src/views/SettingsView.vue web/src/views/BotForm.vue web/src/components/botForm/BotFormExperience.vue web/src/i18n/zh.ts web/src/i18n/en.ts web/src/i18n/ja.ts web/tests/SettingsView.spec.ts web/tests/BotForm.spec.ts
```

提交主题：`feat(web): 平台设置与员工编辑页的自动切换选项`

---

### Task 4: 余量判断

决定「换到哪」之前要先知道每个账号还剩多少。这是一个不连库的纯函数：给一份额度状态（两个窗口的用量与重置时间）和「已知用完到什么时候」，得出四种结论之一。

第 1 期定了 `runtime_accounts.exhausted_until` 只在撞限时写、窗口读到 100% 不会写它，所以这里要自己把「窗口到 100% 且重置时间在未来」认成用完。

**Files:**
- Create: `coreman/core/relay/capacity.py`
- Test: `tests/unit/test_runtime_capacity.py`（新）

**Interfaces:**
- Consumes: `coreman.core.relay.accounts.account_state(account)`、`relay_state(relay)`（第 1 期，返回键名同实例额度列的字典：`rate_limit_5h_used_pct`、`rate_limit_5h_resets_at`、`rate_limit_7d_used_pct`、`rate_limit_7d_resets_at`、`rate_limit_probed_at`、`quota_observation`）；`RuntimeAccount.observation`、`RuntimeAccount.exhausted_until`。
- Produces: `coreman.core.relay.capacity.Capacity(state: Literal["ok", "tight", "exhausted", "unknown"], until: datetime | None = None, used: float | None = None)`（冻结的 dataclass）。
- Produces: `capacity(state: Mapping[str, Any] | None, exhausted_until: datetime | None, now: datetime, *, metered: bool = True) -> Capacity`。
- Produces: `of_account(account: RuntimeAccount | None, provider: str, now: datetime, *, relay: RelayServer | None = None) -> Capacity`——账号行有观测就用账号行；没有观测而给了 `relay` 时用实例额度列；`provider` 是 `opencode` 时按没有额度数据的 AI 处理。

- [ ] **Step 1: 写失败的测试**

新建 `tests/unit/test_runtime_capacity.py`：

```python
"""账号余量判断：自动切换挑目标、判断当前账号要不要换，都看这一个结论。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from coreman.core.relay.capacity import Capacity, capacity, of_account

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
SOON = NOW + timedelta(hours=2)
LATER = NOW + timedelta(days=3)
PAST = NOW - timedelta(minutes=5)


def state(p5=None, r5=None, p7=None, r7=None) -> dict:  # type: ignore[no-untyped-def]
    return {
        "rate_limit_5h_used_pct": Decimal(str(p5)) if p5 is not None else None,
        "rate_limit_5h_resets_at": r5,
        "rate_limit_7d_used_pct": Decimal(str(p7)) if p7 is not None else None,
        "rate_limit_7d_resets_at": r7,
    }


@pytest.mark.parametrize(
    "values,exhausted_until,expected",
    [
        # 两个窗口都低于预警线：可用，used 取较高的那个。
        (state(40, SOON, 62.5, LATER), None, Capacity("ok", None, 62.5)),
        # 只有一个窗口有数也算有观测。
        (state(p7=10, r7=LATER), None, Capacity("ok", None, 10.0)),
        # 5 小时到 90% 或 7 天到 95%：紧张。
        (state(90, SOON, 10, LATER), None, Capacity("tight", None, 90.0)),
        (state(10, SOON, 95, LATER), None, Capacity("tight", None, 95.0)),
        (state(89.9, SOON, 94.9, LATER), None, Capacity("ok", None, 94.9)),
        # 窗口到 100% 且重置时间在未来：不用等撞限，本身就算用完。
        (state(100, SOON, 30, LATER), None, Capacity("exhausted", SOON, 100.0)),
        # 两个窗口都满：两个都恢复才可用，取最晚的。
        (state(100, SOON, 100, LATER), None, Capacity("exhausted", LATER, 100.0)),
        # 撞限记下的恢复时间还没到：用完；和窗口的重置时间一起取最晚的。
        (state(40, SOON, 30, LATER), SOON, Capacity("exhausted", SOON, 40.0)),
        (state(100, LATER, 30, LATER), SOON, Capacity("exhausted", LATER, 100.0)),
        # 撞限记下的恢复时间已过：不再算用完。
        (state(40, SOON, 30, LATER), PAST, Capacity("ok", None, 40.0)),
        # 重置时间已过的窗口是上一个周期的读数，按 0% 算。
        (state(100, PAST, 30, LATER), None, Capacity("ok", None, 30.0)),
        (state(96, PAST, 97, PAST), None, Capacity("ok", None, 0.0)),
        # 到了 100% 但不知道什么时候重置：算紧张，同一层没有别的可选时才用它。
        (state(100, None, 30, LATER), None, Capacity("tight", None, 100.0)),
        # 没有任何观测：不知道。
        (state(), None, Capacity("unknown")),
        (None, None, Capacity("unknown")),
        # 没有数但撞过限：用完。
        (None, SOON, Capacity("exhausted", SOON, None)),
    ],
)
def test_capacity_states(values, exhausted_until, expected) -> None:  # type: ignore[no-untyped-def]
    assert capacity(values, exhausted_until, NOW) == expected


def test_unmetered_provider_without_numbers_counts_as_ok() -> None:
    # OpenCode 没有额度数据：没撞过限就按可用算，撞过限照样算用完。
    assert capacity(None, None, NOW, metered=False) == Capacity("ok")
    assert capacity(None, SOON, NOW, metered=False) == Capacity("exhausted", SOON, None)


def account(**kw):  # type: ignore[no-untyped-def]
    base = {
        "five_hour_used_pct": None,
        "five_hour_resets_at": None,
        "seven_day_used_pct": None,
        "seven_day_resets_at": None,
        "probed_at": None,
        "observation": None,
        "exhausted_until": None,
    }
    return SimpleNamespace(**{**base, **kw})


def relay(**kw):  # type: ignore[no-untyped-def]
    base = {
        "rate_limit_5h_used_pct": None,
        "rate_limit_5h_resets_at": None,
        "rate_limit_7d_used_pct": None,
        "rate_limit_7d_resets_at": None,
        "rate_limit_probed_at": None,
        "quota_observation": None,
    }
    return SimpleNamespace(**{**base, **kw})


def test_of_account_reads_the_account_row_when_it_has_an_observation() -> None:
    row = account(
        five_hour_used_pct=Decimal("95"), five_hour_resets_at=SOON, observation={"windows": {}}
    )
    # 实例列上的旧数不看。
    stale = relay(rate_limit_5h_used_pct=Decimal("1"), rate_limit_5h_resets_at=SOON)
    assert of_account(row, "claude", NOW, relay=stale) == Capacity("tight", None, 95.0)


def test_of_account_falls_back_to_the_instance_columns() -> None:
    # 账号行没有观测（单席位节点、刚升级）：用实例额度列上的数。
    current = relay(rate_limit_7d_used_pct=Decimal("5"), rate_limit_7d_resets_at=LATER)
    assert of_account(None, "claude", NOW, relay=current) == Capacity("ok", None, 5.0)
    assert of_account(account(), "claude", NOW, relay=current) == Capacity("ok", None, 5.0)
    # 账号行上撞限记下的恢复时间照样生效。
    hit = account(exhausted_until=SOON)
    assert of_account(hit, "claude", NOW, relay=current) == Capacity("exhausted", SOON, 5.0)
    # 备用席位没有实例列可用：不知道。
    assert of_account(None, "claude", NOW) == Capacity("unknown")
    assert of_account(None, "opencode", NOW) == Capacity("ok")
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_runtime_capacity.py -q`
Expected: 收集时报 `ModuleNotFoundError: No module named 'coreman.core.relay.capacity'`。

- [ ] **Step 3: 实现**

新建 `coreman/core/relay/capacity.py`：

```python
"""账号还剩多少额度：自动切换据此判断「这个账号现在能不能接活」。

四种结论：`ok` 可用、`tight` 紧张（过了预警线但没用完）、`exhausted` 用完（带预计恢复时间）、
`unknown` 不知道（没有任何观测）。只读一份额度状态，不连库。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from coreman.core.chat.rate_limit import WARN_5H_PCT, WARN_7D_PCT
from coreman.core.db.models import RelayServer, RuntimeAccount
from coreman.core.relay import accounts

State = Literal["ok", "tight", "exhausted", "unknown"]
# 用量到这个百分比、重置时间又在未来：这个窗口用完了。
FULL_PCT = 100.0
# 没有额度数据的 AI：只能靠撞限知道用完了，没撞过限就按可用算。
UNMETERED = ("opencode",)


@dataclass(frozen=True)
class Capacity:
    """`until` 只在用完时有：预计恢复的时间。`used` 是两个窗口里较高的用量，没有数为 None。"""

    state: State
    until: datetime | None = None
    used: float | None = None


def capacity(
    state: Mapping[str, Any] | None,
    exhausted_until: datetime | None,
    now: datetime,
    *,
    metered: bool = True,
) -> Capacity:
    """一份额度状态（键名同实例上的额度列）加上「已知用完到什么时候」→ 结论。

    - 重置时间已过的窗口按 0% 算：那是上一个周期的读数。
    - 用完：`exhausted_until` 还没到，或某个窗口用量到 100% 且重置时间在未来。几处同时成立时
      恢复时间取最晚的那个。
    - 紧张：5 小时到 90% 或 7 天到 95%（与聊天里的额度提醒同一条线）。
    - 两个窗口都没有数：有额度数据的 AI 算不知道，没有额度数据的 AI（OpenCode）算可用。
    """
    blocked = [exhausted_until] if exhausted_until is not None and exhausted_until > now else []
    readings: list[tuple[float, float]] = []
    for name, warn in (("5h", WARN_5H_PCT), ("7d", WARN_7D_PCT)):
        raw = (state or {}).get(f"rate_limit_{name}_used_pct")
        if raw is None:
            continue
        reset = (state or {}).get(f"rate_limit_{name}_resets_at")
        used = 0.0 if reset is not None and reset <= now else float(raw)
        if used >= FULL_PCT and reset is not None:
            blocked.append(reset)
        readings.append((used, float(warn)))
    highest = max((used for used, _ in readings), default=None)
    if blocked:
        return Capacity("exhausted", max(blocked), highest)
    if not readings:
        return Capacity("unknown" if metered else "ok")
    if any(used >= warn for used, warn in readings):
        return Capacity("tight", None, highest)
    return Capacity("ok", None, highest)


def of_account(
    account: RuntimeAccount | None,
    provider: str,
    now: datetime,
    *,
    relay: RelayServer | None = None,
) -> Capacity:
    """一个账号的余量。账号行还没有观测（刚升级、节点没报账号）而它正是 `relay` 当前席位的
    账号时，用实例额度列上的数：单席位节点的额度一直只记在那里。"""
    state: Mapping[str, Any] | None = None
    if account is not None and account.observation is not None:
        state = accounts.account_state(account)
    elif relay is not None:
        state = accounts.relay_state(relay)
    until = account.exhausted_until if account is not None else None
    return capacity(state, until, now, metered=provider not in UNMETERED)
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_runtime_capacity.py tests/unit/test_runtime_accounts.py -q`
Expected: 全部 PASS。

Run: `uv run ruff check coreman/core/relay/capacity.py tests/unit/test_runtime_capacity.py && uv run ruff format --check coreman/core/relay/capacity.py tests/unit/test_runtime_capacity.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 5: Commit**

```bash
git add coreman/core/relay/capacity.py tests/unit/test_runtime_capacity.py
```

提交主题：`feat(runtime): 账号余量判断（可用、紧张、用完、不知道）`

---

### Task 5: `plan_switch`：排出可以换去的地方

给一位员工排出额度用完时可以换去的地方，按规格的五层从前到后：

| 层 | 目标 |
|---|---|
| 1 | 本机同一种 AI 的另一个席位 |
| 2 | 同底座、同一份工作目录（共享盘上的另一台） |
| 3 | 同底座、另一份存储 |
| 4 | 另一种底座、同一份工作目录（含本机的另一种 AI） |
| 5 | 另一种底座、另一份存储 |

「同底座」按 `coreman/core/chat/rate_limit.py` 的 `allowed_providers` 判断（Claude、Codex、OpenCode、Antigravity 各成一族）。「同一份工作目录」有两种：本机的另一种 AI；或换运行时探测过、确认共享的另一台节点——这一步顺带把那次探测的结论记进 `runtime_node_links`，没记录的一对按不共享算。

这一步只加函数和记录，没有任何调用方，不改变行为。

**Files:**
- Modify: `coreman/core/relay/accounts.py`（`seat_ref` 之后加 `active_seat`）
- Create: `coreman/core/relay/node_links.py`
- Modify: `coreman/core/bots/workspace_transfer.py`（`prepare_switch` 里探测共享之后）
- Modify: `coreman/core/assistants/runtime.py`（`standard_bind_error`）
- Create: `coreman/core/bots/auto_switch.py`
- Test: `tests/unit/test_runtime_accounts.py`、`tests/integration/auto_switch_helpers.py`（新）、`tests/integration/test_auto_switch_plan.py`（新）、`tests/api/test_workspace_migration.py`

**Interfaces:**
- Consumes: `Bot.auto_switch`、`RuntimeNodeLink`（任务 1）；`capacity.of_account`（任务 4）；第 1 期的 `accounts.seat_ref(node, provider, seat_id) -> SeatRef(account, active, name)`、`accounts.load_accounts(session) -> dict[tuple[str, str], RuntimeAccount]`。
- Produces: `accounts.active_seat(node: RuntimeNode | None, provider: str) -> str`（节点上这种 AI 的当前席位，没有席位清单时是 `"default"`）。
- Produces: `node_links.record(session, one: uuid.UUID, other: uuid.UUID, shared: bool, now: datetime) -> None`、`node_links.shared_with(session, node_id: uuid.UUID) -> set[uuid.UUID]`。
- Produces: `assistant_runtime.standard_bind_error(session, relay, *, lock: bool = True)`。
- Produces（都在 `coreman/core/bots/auto_switch.py`）：
  - `MODE_KEY = "auto_switch_mode"`、`MODES = ("off", "observe", "on")`；`async def mode(store: SettingsStore) -> str`。
  - `setting_of(bot: Bot) -> Literal["on", "seat_only", "off"]`（个人助理恒为 `"seat_only"`）。
  - `Candidate`（冻结的 dataclass）：`tier: int`、`kind: Literal["seat", "relay"]`、`node_id: uuid.UUID`、`node_name: str`、`provider: str`、`relay_id: uuid.UUID`、`seat_id: str | None`、`account: str`（给人看的）、`capacity: str`（`ok` / `tight` / `unknown`）、`used: float | None`、`lossy: bool`、`needs_probe: bool`、`bound: int = 0`；方法 `as_json() -> dict[str, Any]`。`kind == "seat"` 时 `relay_id` 是员工当前的实例、`seat_id` 是要换上的席位；`kind == "relay"` 时 `relay_id` 是目标实例、`seat_id` 为空。
  - `async def plan_switch(session: AsyncSession, bot: Bot, now: datetime, *, setting: Setting | None = None) -> list[Candidate]`。

- [ ] **Step 1: 写失败的测试（当前席位）**

`tests/unit/test_runtime_accounts.py` 末尾（`node`、`SEATS`、`SEAT` 是这个文件里已有的）：

```python
def test_active_seat_is_the_one_marked_active_or_default() -> None:
    from coreman.core.relay.accounts import active_seat

    assert active_seat(node(SEATS), "claude") == "default"
    switched = {
        "seats": [
            {"id": "default", "account": "a@example.com", "active": False},
            {"id": SEAT, "account": "b@example.com", "active": True},
        ]
    }
    assert active_seat(node(switched), "claude") == SEAT
    # 旧节点不报席位清单、别的 AI、没有节点：都只有默认席位。
    assert active_seat(node({"account": "solo@example.com"}), "claude") == "default"
    assert active_seat(node(SEATS), "codex") == "default"
    assert active_seat(None, "claude") == "default"
```

- [ ] **Step 2: 写测试公共件**

新建 `tests/integration/auto_switch_helpers.py`（后面几个任务的用例也用它）：

```python
"""自动切换用例的公共件：让节点在线、给节点配席位、加别的节点上的实例、写账号额度。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RelayServer, RuntimeAccount, RuntimeNode
from tests.fakes.runtime_node import add_node

NOW = datetime.now(UTC)
RESET_5H = NOW + timedelta(hours=3)
RESET_7D = NOW + timedelta(days=4)


def seat(seat_id: str, account: str, *, active: bool = False, login: str = "ready") -> dict:
    return {"id": seat_id, "label": seat_id, "account": account, "login": login, "active": active}


def backend(*seats: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """节点能力里一种 AI 的那一项：已安装、已登录、支持换席位；给了席位就带上席位清单。"""
    cap: dict[str, Any] = {"installed": True, "login": "ready", "seat_switch_v1": True, **extra}
    if seats:
        cap["seats"] = list(seats)
        cap["account"] = next((s["account"] for s in seats if s["active"]), "")
    return cap


async def bring_online(
    session: AsyncSession, node: RuntimeNode, capabilities: dict[str, Any] | None = None
) -> RuntimeNode:
    node.heartbeat_at = datetime.now(UTC)
    if capabilities is not None:
        node.capabilities = capabilities
    await session.flush()
    return node


async def other_relay(
    session: AsyncSession,
    name: str,
    provider: str = "claude",
    *,
    node: RuntimeNode | None = None,
    used: tuple[float, float] | None = (10, 5),
    capabilities: dict[str, Any] | None = None,
    **values: Any,
) -> RelayServer:
    """另一台在线节点（或给定节点）上的实例；`used` 是 5 小时、7 天两个窗口的用量，None 表示
    没有任何额度数据。"""
    if node is None:
        node = await add_node(session, name=name)
        await bring_online(session, node, capabilities or {provider: backend()})
    relay = RelayServer(
        runtime_node_id=node.id, name=f"{name}/{provider}", model_provider=provider, **values
    )
    if used is not None:
        relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = (
            Decimal(str(used[0])),
            Decimal(str(used[1])),
        )
        relay.rate_limit_5h_resets_at, relay.rate_limit_7d_resets_at = RESET_5H, RESET_7D
        relay.rate_limit_probed_at = datetime.now(UTC)
    session.add(relay)
    await session.flush()
    return relay


async def account_quota(
    session: AsyncSession,
    provider: str,
    account: str,
    *,
    used: tuple[float, float] | None = (10, 5),
    exhausted_until: datetime | None = None,
) -> RuntimeAccount:
    """账号额度行。`used` 为 None 时只有撞限记下的恢复时间，没有用量。"""
    row = RuntimeAccount(provider=provider, account=account, exhausted_until=exhausted_until)
    if used is not None:
        row.five_hour_used_pct, row.seven_day_used_pct = (
            Decimal(str(used[0])),
            Decimal(str(used[1])),
        )
        row.five_hour_resets_at, row.seven_day_resets_at = RESET_5H, RESET_7D
        row.observation = {"windows": {}}
        row.probed_at = datetime.now(UTC)
    session.add(row)
    await session.flush()
    return row
```

- [ ] **Step 3: 写失败的测试（方案与节点记录）**

新建 `tests/integration/test_auto_switch_plan.py`：

```python
"""plan_switch：给一位员工排出额度用完时可以换去的地方。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots.auto_switch import mode, plan_switch
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, Team, User
from coreman.core.relay import node_links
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
    # 策略按创建人的身份过：创建人是管理者时，仅管理员可见和别的团队的实例也能去。
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    creator.role = "platform_admin"
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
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
        bot.auto_switch, bot.kind = "on", "assistant"
        assert brief(await plan_switch(db_session, bot, now)) == [
            (1, "seat", "node-1", "claude", S1)
        ]
        bot.auto_switch = "off"
        assert brief(await plan_switch(db_session, bot, now)) == [
            (1, "seat", "node-1", "claude", S1)
        ]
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


async def test_antigravity_is_its_own_backend_with_a_single_seat(db_session: AsyncSession) -> None:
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
    assert [(c.tier, c.provider, c.relay_id, c.lossy, c.used) for c in plan] == [
        (4, "antigravity", here.id, True, 40.0)
    ]
    # 员工本来就在 Antigravity 上：它只有默认席位，没有第 1 层；别的底座都是跨底座。
    bot.relay_server_id, bot.model = here.id, "antigravity/demo"
    await db_session.commit()
    plan = await plan_switch(db_session, bot, datetime.now(UTC))
    assert [(c.tier, c.kind, c.provider, c.relay_id) for c in plan] == [
        (4, "relay", "claude", relay.id)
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
```

`tests/api/test_workspace_migration.py` 的 `test_switch_over_shared_storage_skips_copy_even_when_asked_to_copy` 末尾：

```diff
     )
     # 还是同一份目录，技能代码都在：不重装，状态不变。
     row = await db_session.get(BotSkill, (bot.id, skill.id), populate_existing=True)
     assert row.status == "installed" and reinstalled == []
+    # 探测的结论记了下来：自动切换据此知道这两台节点是同一份目录。
+    from coreman.core.relay import node_links
+
+    assert await node_links.shared_with(db_session, old.runtime_node_id) == {target.runtime_node_id}
 
 
 async def test_existing_mode_on_shared_storage_behaves_like_copy(
     client, db_session, monkeypatch, tmp_path
```

- [ ] **Step 4: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_runtime_accounts.py::test_active_seat_is_the_one_marked_active_or_default tests/integration/test_auto_switch_plan.py tests/api/test_workspace_migration.py::test_switch_over_shared_storage_skips_copy_even_when_asked_to_copy -q`
Expected: FAIL——`ImportError: cannot import name 'active_seat'`；`test_auto_switch_plan.py` 收集时报 `ModuleNotFoundError: No module named 'coreman.core.bots.auto_switch'`；换机那条报 `ImportError: cannot import name 'node_links'`。

- [ ] **Step 5: 当前席位**

`coreman/core/relay/accounts.py`，加在 `seat_ref` 之后、`lock` 之前：

```diff
         return SeatRef(key, active, key)
     if key and node is not None:
         key = f"{key}#{node.id}:{seat}".casefold()
     return SeatRef(key, active, str(reported or "").strip())
+
+
+def active_seat(node: RuntimeNode | None, provider: str) -> str:
+    """节点上这种 AI 的当前席位；没报席位清单的旧节点只有 default。"""
+    cap = ((node.capabilities or {}).get(provider) or {}) if node is not None else {}
+    seats = [s for s in (cap.get("seats") or []) if isinstance(s, dict)]
+    return next((str(s.get("id")) for s in seats if s.get("active")), "default")
 
 
 async def lock(
     session: AsyncSession, provider: str, accounts: list[str]
```

- [ ] **Step 6: 节点共享记录**

新建 `coreman/core/relay/node_links.py`：

```python
"""两台节点上同一位员工的工作目录是不是同一份（共享盘）。

换运行时在目标目录已有内容时会探测一次（`workspace_transfer.shared_directory`），结果记在
`runtime_node_links`；自动切换据此判断换到另一台要不要搬文件。没探测过的一对按不共享算。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RuntimeNodeLink


def _pair(one: uuid.UUID, other: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    return (one, other) if str(one) < str(other) else (other, one)


async def record(
    session: AsyncSession, one: uuid.UUID, other: uuid.UUID, shared: bool, now: datetime
) -> None:
    """记下一次探测的结论，以最近一次为准。同一台节点不记。提交由调用方做。"""
    if one == other:
        return
    node_a, node_b = _pair(one, other)
    stmt = insert(RuntimeNodeLink).values(
        node_a=node_a, node_b=node_b, shared=shared, checked_at=now
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[RuntimeNodeLink.node_a, RuntimeNodeLink.node_b],
            set_={"shared": shared, "checked_at": now},
        )
    )


async def shared_with(session: AsyncSession, node_id: uuid.UUID) -> set[uuid.UUID]:
    """已知与这台节点共享工作目录的节点。"""
    rows = await session.execute(
        select(RuntimeNodeLink.node_a, RuntimeNodeLink.node_b).where(
            RuntimeNodeLink.shared.is_(True),
            or_(RuntimeNodeLink.node_a == node_id, RuntimeNodeLink.node_b == node_id),
        )
    )
    return {b if a == node_id else a for a, b in rows}
```

`coreman/core/bots/workspace_transfer.py`：import 一行；`prepare_switch` 里探测完是否共享之后记下结论（它随 `prepare_switch` 的下一次提交一起落库）。

```diff
 from coreman.core.db.models import Bot, RelayServer, RuntimeNode
 from coreman.core.errors import ApiError
 from coreman.core.knowledge import memory_transfer
 from coreman.core.logging import get_logger
+from coreman.core.relay import node_links
 from coreman.core.relay.agent_client import AgentError, call_agent
 from coreman.core.timeutils import utcnow
 
 log = get_logger(__name__)
...
                         502,
                         "无法确认目标目录是否与当前目录共享，为避免误覆盖已停止换机；"
                         "请确认两端运行时在线后重试",
                     ) from exc
+                if old.runtime_node_id and target.runtime_node_id:
+                    # 记下这两台节点是不是同一份目录：自动切换据此判断换过去要不要搬文件。
+                    await node_links.record(
+                        session, old.runtime_node_id, target.runtime_node_id, shared, utcnow()
+                    )
             if is_assistant(bot):
                 return await prepare_assistant_directory(
                     session,
                     bot,
```

- [ ] **Step 7: 排方案时不取节点锁**

`coreman/core/assistants/runtime.py` 的 `standard_bind_error`：

```diff
     f"'$.*.{SANDBOX_CAPABILITY} ? (@ == true)'::jsonpath"
 )
 
 
-async def standard_bind_error(session: AsyncSession, relay: RelayServer) -> str | None:
+async def standard_bind_error(
+    session: AsyncSession, relay: RelayServer, *, lock: bool = True
+) -> str | None:
     """普通员工绑定或换到这个实例时的校验：助理池节点、绑着或正在迁来个人助理的节点、与它们同机同用户
     的节点，以及声明了沙箱能力的节点（助理专用实例，本就拒绝普通轮次）上都不能有普通员工。
 
     只在绑定与换运行时调用；目标有节点时先取节点锁，再用一条查询同时查这几样（节点没上报指纹或 uid
-    时，同机同用户那一半恒为假）。
+    时，同机同用户那一半恒为假）。`lock=False` 只给挑候选用（自动切换排方案）：不取节点锁，
+    真正换过去时还会带锁再查一次。
     """
     if relay.runtime_node_id is None:
         return None
     node_id = relay.runtime_node_id
-    await lock_node(session, node_id)
+    if lock:
+        await lock_node(session, node_id)
     me = select(RuntimeNode.machine_fingerprint).where(RuntimeNode.id == node_id).scalar_subquery()
     my_uid = select(RuntimeNode.uid).where(RuntimeNode.id == node_id).scalar_subquery()
     assistant_here = (
         select(Bot.id)
```

- [ ] **Step 8: 档位与 `plan_switch`**

新建 `coreman/core/bots/auto_switch.py`：

```python
"""运行时额度用完时自动换运行时：档位、候选方案与决定记录。

全平台档位（设置项 `auto_switch_mode`）：`off` 不做，`observe` 只算出会换到哪并记下来，`on` 才动手。
每位员工另有 `bots.auto_switch`：`on` / `seat_only` / `off`，个人助理固定按 `seat_only`。

`plan_switch` 只读库、不改任何东西：给一位员工排出现在可以换去的地方，按优先级从前到后。
限流切换卡片的推荐目标、只记录档位下的记录都用它。
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants import runtime as assistant_runtime
from coreman.core.assistants.records import is_assistant
from coreman.core.bots.permissions import relay_allowed_for_bot
from coreman.core.bots.relay_policy import backend_unavailable_reason, relay_visible
from coreman.core.chat.rate_limit import _UNHEALTHY, allowed_providers
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, User
from coreman.core.relay import accounts, node_links
from coreman.core.relay.capacity import of_account
from coreman.core.relay.labels import load_nodes
from coreman.core.relay.models import default_model, effective_models, load_catalog
from coreman.core.runtime_nodes.transport import online
from coreman.core.settings_store import SettingsStore

MODE_KEY = "auto_switch_mode"
MODES = ("off", "observe", "on")
Setting = Literal["on", "seat_only", "off"]
# 同一层里的先后：可用 → 不知道（动手前先读一次额度）→ 紧张。
_RANK = {"ok": 0, "unknown": 1, "tight": 2}


async def mode(store: SettingsStore) -> str:
    """全平台档位；库里是认不出的值时按 observe（只记不动手）。"""
    value = await store.get(MODE_KEY, default="observe")
    return value if value in MODES else "observe"


def setting_of(bot: Bot) -> Setting:
    """这位员工自动切换的范围。个人助理换机不带目录内容，只跟着整机换席位。"""
    if is_assistant(bot):
        return "seat_only"
    return bot.auto_switch if bot.auto_switch in ("on", "seat_only", "off") else "on"  # type: ignore[return-value]


@dataclass(frozen=True)
class Candidate:
    """一个可以换去的地方。

    层（`tier`）：1 本机同一种 AI 的另一个席位；2 同底座、同一份工作目录的另一台；3 同底座、
    另一份存储；4 另一种底座、同一份工作目录（含本机的另一种 AI）；5 另一种底座、另一份存储。
    `kind` 为 `seat` 时 `relay_id` 是员工当前的实例、`seat_id` 是要换上的席位；为 `relay` 时
    `relay_id` 是目标实例。`account` 是给人看的账号。`capacity` 只会是 ok / tight / unknown：
    用完的不进候选；unknown 的 `needs_probe` 为真，动手前要先读一次额度。
    """

    tier: int
    kind: Literal["seat", "relay"]
    node_id: uuid.UUID
    node_name: str
    provider: str
    relay_id: uuid.UUID
    seat_id: str | None
    account: str
    capacity: str
    used: float | None
    lossy: bool
    needs_probe: bool
    bound: int = 0

    def as_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["node_id"], data["relay_id"] = str(self.node_id), str(self.relay_id)
        return data


def _order(c: Candidate) -> tuple[Any, ...]:
    # 没有数的（OpenCode）排在同档有数的后面；并列时取绑定员工少的，再按名字，结果稳定。
    return (
        c.tier,
        _RANK[c.capacity],
        c.used is None,
        c.used or 0.0,
        c.bound,
        c.node_name,
        c.seat_id or "",
    )


def _usable(node: RuntimeNode | None) -> bool:
    return bool(node is not None and node.is_active and not node.draining and online(node))


async def plan_switch(
    session: AsyncSession, bot: Bot, now: datetime, *, setting: Setting | None = None
) -> list[Candidate]:
    """这位员工现在可以换去哪，按优先级排好。只读，不取任何锁。

    员工设为不自动换、没绑运行时时为空；`seat_only`（含个人助理）只有第 1 层。换到别的实例的
    候选按员工创建人的身份过可见性与团队策略，和手动切换时的校验一致。`setting` 给了就不看
    员工自己的设置（限流切换卡片是人来点的，不受自动切换的范围限制）。
    """
    setting = setting or setting_of(bot)
    current = await session.get(RelayServer, bot.relay_server_id) if bot.relay_server_id else None
    if setting == "off" or current is None or current.runtime_node_id is None:
        return []
    provider = current.model_provider
    here = await session.get(RuntimeNode, current.runtime_node_id, populate_existing=True)
    rows = await accounts.load_accounts(session)
    out: list[Candidate] = []
    cap = ((here.capabilities or {}).get(provider) or {}) if here is not None else {}
    if here is not None and _usable(here) and cap.get("seat_switch_v1") is True:
        for seat in cap.get("seats") or []:
            if not isinstance(seat, dict) or seat.get("active") or seat.get("login") != "ready":
                continue
            seat_id = str(seat.get("id") or "")
            ref = accounts.seat_ref(here, provider, seat_id)
            room = of_account(rows.get((provider, ref.account)), provider, now)
            if room.state == "exhausted":
                continue
            out.append(
                Candidate(
                    tier=1,
                    kind="seat",
                    node_id=here.id,
                    node_name=here.name,
                    provider=provider,
                    relay_id=current.id,
                    seat_id=seat_id,
                    account=ref.name,
                    capacity=room.state,
                    used=room.used,
                    lossy=False,
                    needs_probe=room.state == "unknown",
                )
            )
    creator = await session.get(User, bot.created_by)
    if setting != "on" or creator is None:
        return sorted(out, key=_order)
    relays = list(
        await session.scalars(
            select(RelayServer).where(
                RelayServer.is_active.is_(True),
                RelayServer.runtime_node_id.is_not(None),
                RelayServer.id != current.id,
            )
        )
    )
    nodes = await load_nodes(session, relays)
    shared = await node_links.shared_with(session, current.runtime_node_id)
    catalog = await load_catalog(session)
    bound: dict[uuid.UUID, int] = {
        relay_id: count
        for relay_id, count in await session.execute(
            select(Bot.relay_server_id, func.count())
            .where(Bot.relay_server_id.is_not(None))
            .group_by(Bot.relay_server_id)
        )
    }
    family = allowed_providers(provider)
    for relay in relays:
        node = nodes.get(relay.runtime_node_id)
        if (
            node is None
            or not _usable(node)
            or backend_unavailable_reason(relay, node) is not None
            or relay.health_status in _UNHEALTHY
            or not relay_visible(creator, relay)
            or not relay_allowed_for_bot(
                creator, relay, bot_team_id=bot.team_id, creator_team_id=creator.team_id
            )
        ):
            continue
        if (
            bot.model not in effective_models(relay, catalog)
            and default_model(relay.model_provider, catalog) is None
        ):
            continue
        ref = accounts.seat_ref(node, relay.model_provider, None)
        room = of_account(
            rows.get((relay.model_provider, ref.account)), relay.model_provider, now, relay=relay
        )
        if room.state == "exhausted":
            continue
        # 助理只能去助理池或所有者本人的私有运行时；普通员工不能进助理的节点。
        problem = (
            await assistant_runtime.switch_target_error(session, relay, node, bot.owner_id)
            if is_assistant(bot)
            else await assistant_runtime.standard_bind_error(session, relay, lock=False)
        )
        if problem is not None:
            continue
        same_backend = relay.model_provider in family
        same_directory = node.id == current.runtime_node_id or node.id in shared
        tier = (2 if same_directory else 3) if same_backend else (4 if same_directory else 5)
        out.append(
            Candidate(
                tier=tier,
                kind="relay",
                node_id=node.id,
                node_name=node.name,
                provider=relay.model_provider,
                relay_id=relay.id,
                seat_id=None,
                account=ref.name,
                capacity=room.state,
                used=room.used,
                lossy=not same_backend,
                needs_probe=room.state == "unknown",
                bound=bound.get(relay.id, 0),
            )
        )
    return sorted(out, key=_order)
```

- [ ] **Step 9: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_runtime_accounts.py tests/integration/test_auto_switch_plan.py tests/api/test_workspace_migration.py tests/api/test_runtime_seats.py -q`
Expected: 全部 PASS。

Run: `uv run ruff check coreman/core/relay/accounts.py coreman/core/relay/node_links.py coreman/core/bots/workspace_transfer.py coreman/core/assistants/runtime.py coreman/core/bots/auto_switch.py tests/integration/auto_switch_helpers.py tests/integration/test_auto_switch_plan.py && uv run ruff format --check coreman/core/relay/accounts.py coreman/core/relay/node_links.py coreman/core/bots/workspace_transfer.py coreman/core/assistants/runtime.py coreman/core/bots/auto_switch.py tests/integration/auto_switch_helpers.py tests/integration/test_auto_switch_plan.py tests/unit/test_runtime_accounts.py tests/api/test_workspace_migration.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 10: Commit**

```bash
git add coreman/core/relay/accounts.py coreman/core/relay/node_links.py coreman/core/bots/workspace_transfer.py coreman/core/assistants/runtime.py coreman/core/bots/auto_switch.py tests/unit/test_runtime_accounts.py tests/integration/auto_switch_helpers.py tests/integration/test_auto_switch_plan.py tests/api/test_workspace_migration.py
```

提交主题：`feat(runtime): plan_switch 按五层排出额度用完时可以换去的地方`

---

### Task 6: 自动切换记录：写入、查询接口与命令

每次决定记一条：什么时候、哪位员工、因为什么、从哪到哪、结果如何。本期只有一种结果 `observed`（只记录：此刻会换到哪）。管理员用接口或命令行查看，上线后先看一段时间记录，再决定要不要打开自动切换。

**Files:**
- Modify: `coreman/core/bots/auto_switch.py`
- Create: `coreman/api/routers/auto_switch.py`
- Modify: `coreman/api/main.py`
- Modify: `coreman/admin_cli/bots.py`
- Test: `tests/integration/test_auto_switch_events.py`（新）、`tests/api/test_auto_switch_events.py`（新）

**Interfaces:**
- Consumes: `AutoSwitchEvent`（任务 1）；`auto_switch.plan_switch`、`setting_of`、`Candidate`、`accounts.active_seat`（任务 5）；测试公共件 `tests/integration/auto_switch_helpers.py`（任务 5）。
- Produces（`coreman/core/bots/auto_switch.py`）：
  - `OBSERVE_EVERY = timedelta(minutes=10)`、`PLAN_KEPT = 20`。
  - `Origin(relay_id: uuid.UUID, seat_id: str, account: str)`（冻结的 dataclass，`account` 是给人看的）；`async def origin_of(session, relay: RelayServer, seat_id: str | None) -> Origin`（`seat_id` 为空按节点的当前席位算）。
  - `async def record(session, *, bot_id, trigger: str, mode: str, origin: Origin | None, outcome: str, now: datetime, chosen: Candidate | None = None, plan: Sequence[Candidate] = (), duration_ms: int | None = None, error: str | None = None, resume_at: datetime | None = None, detail: dict[str, Any] | None = None) -> AutoSwitchEvent`（不提交）。
  - `async def observe(session, bot: Bot, *, relay_id: uuid.UUID, seat_id: str | None, trigger: str, mode: str, now: datetime) -> AutoSwitchEvent | None`（不提交；员工设为不换、或同一个账号十分钟内记过时返回 None）。
- Produces: `GET /api/admin/auto-switch-events`（`ai_committee`、`platform_admin`），查询参数 `bot_id`、`since`、`outcome`、`page`、`per_page`；每项的字段见下面的 `event_out`。
- Produces: 命令行 `coreman bots auto-switch-log [--bot 员工] [--since 时间] [--outcome 结果] [--limit N]`。

- [ ] **Step 1: 写失败的测试（记录）**

新建 `tests/integration/test_auto_switch_events.py`：

```python
"""自动切换记录：只记录档位下，撞限时记下「此刻会换到哪」。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots import auto_switch
from coreman.core.db.models import AutoSwitchEvent, RelayServer, RuntimeNode
from tests.integration.auto_switch_helpers import (
    account_quota,
    backend,
    bring_online,
    other_relay,
    seat,
)
from tests.integration.worker_helpers import seed_bot

S1 = "aaaaaaaaaaaa"


async def seated(session: AsyncSession, relay: RelayServer) -> RuntimeNode:
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    return await bring_online(
        session,
        node,
        {
            "claude": backend(
                seat("default", "a@example.com", active=True), seat(S1, "b@example.com")
            )
        },
    )


async def test_observe_records_where_the_bot_would_go(db_session: AsyncSession) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await seated(db_session, relay)
    await account_quota(db_session, "claude", "b@example.com", used=(20, 30))
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    now = datetime.now(UTC)
    row = await auto_switch.observe(
        db_session,
        bot,
        relay_id=relay.id,
        seat_id=None,
        trigger="limit_hit",
        mode="observe",
        now=now,
    )
    await db_session.commit()
    assert row is not None
    assert (row.bot_id, row.trigger, row.mode, row.outcome) == (
        bot.id,
        "limit_hit",
        "observe",
        "observed",
    )
    # 从哪：员工所在的实例、当前席位和它的账号。
    assert (row.from_relay_id, row.from_seat_id, row.from_account) == (
        relay.id,
        "default",
        "a@example.com",
    )
    # 到哪：方案的第一项——本机的另一个席位。
    assert (row.tier, row.kind, row.target_relay_id, row.target_seat_id, row.target_account) == (
        1,
        "seat",
        relay.id,
        S1,
        "b@example.com",
    )
    assert row.lossy is False and row.error is None and row.resume_at is None
    assert row.detail["setting"] == "on" and row.detail["candidates"] == 2
    assert [c["relay_id"] for c in row.detail["plan"]] == [str(relay.id), str(spare.id)]


async def test_observe_keeps_one_record_per_account_for_ten_minutes(
    db_session: AsyncSession,
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await seated(db_session, relay)
    await db_session.commit()
    now = datetime.now(UTC)

    async def hit(at: datetime, seat_id: str | None = None, trigger: str = "limit_hit"):  # type: ignore[no-untyped-def]
        row = await auto_switch.observe(
            db_session, bot, relay_id=relay.id, seat_id=seat_id, trigger=trigger, mode="on", now=at
        )
        await db_session.commit()
        return row

    first = await hit(now)
    assert first is not None and first.mode == "on"
    # 备用席位的账号还没有任何观测：照样是候选，标着动手前要先读一次额度。
    assert first.tier == 1 and first.detail["plan"][0]["needs_probe"] is True
    assert await hit(now + timedelta(minutes=9)) is None
    # 换了一个席位（另一个账号）撞限、或另一种触发：各记各的。
    assert await hit(now + timedelta(minutes=9), S1) is not None
    assert await hit(now + timedelta(minutes=9), trigger="pre_turn") is not None
    assert await hit(now + timedelta(minutes=11)) is not None
    rows = (await db_session.execute(select(AutoSwitchEvent))).scalars().all()
    assert len(rows) == 4


async def test_observe_skips_bots_that_opted_out(db_session: AsyncSession) -> None:
    bot, relay, _ = await seed_bot(db_session)
    bot.auto_switch = "off"
    await db_session.commit()
    row = await auto_switch.observe(
        db_session,
        bot,
        relay_id=relay.id,
        seat_id=None,
        trigger="limit_hit",
        mode="observe",
        now=datetime.now(UTC),
    )
    assert row is None
    assert (await db_session.execute(select(AutoSwitchEvent))).scalars().all() == []


async def test_observe_records_even_when_there_is_nowhere_to_go(db_session: AsyncSession) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await db_session.commit()
    row = await auto_switch.observe(
        db_session,
        bot,
        relay_id=relay.id,
        seat_id=None,
        trigger="limit_hit",
        mode="observe",
        now=datetime.now(UTC),
    )
    assert row is not None and row.outcome == "observed"
    # 选中的那几列为空，方案是空的。
    assert (row.tier, row.kind, row.target_relay_id, row.target_seat_id) == (None, None, None, None)
    assert row.detail["plan"] == [] and row.detail["candidates"] == 0
    assert (row.from_seat_id, row.from_account) == ("default", "")
```

- [ ] **Step 2: 写失败的测试（接口与命令）**

新建 `tests/api/test_auto_switch_events.py`：

```python
"""自动切换记录的查询接口与命令。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bots import auto_switch
from coreman.core.bots.auto_switch import Candidate, Origin
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, User
from tests.api.conftest import login_as
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.integration.worker_helpers import seed_bot

URL = "/api/admin/auto-switch-events"


async def seed_events(session: AsyncSession) -> tuple[Bot, RelayServer]:
    bot, relay, _ = await seed_bot(session)
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    now = datetime.now(UTC)
    origin = Origin(relay.id, "default", "a@example.com")
    target = Candidate(
        tier=1,
        kind="seat",
        node_id=node.id,
        node_name=node.name,
        provider="claude",
        relay_id=relay.id,
        seat_id="aaaaaaaaaaaa",
        account="b@example.com",
        capacity="ok",
        used=20.0,
        lossy=False,
        needs_probe=False,
    )
    await auto_switch.record(
        session,
        bot_id=bot.id,
        trigger="limit_hit",
        mode="observe",
        origin=origin,
        outcome="observed",
        now=now - timedelta(hours=2),
        chosen=target,
        plan=[target],
    )
    await auto_switch.record(
        session,
        bot_id=bot.id,
        trigger="pre_turn",
        mode="on",
        origin=origin,
        outcome="failed",
        now=now,
        error="席位操作未完成",
        duration_ms=1200,
    )
    await session.commit()
    return bot, relay


async def test_admins_list_events_with_filters(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    bot, relay = await seed_events(db_session)
    await login_as(client, db_session, role="platform_admin", login_name="ops")
    data = (await client.get(URL)).json()["data"]
    assert data["total"] == 2
    newest, oldest = data["items"]
    assert (newest["outcome"], newest["trigger"], newest["mode"]) == ("failed", "pre_turn", "on")
    assert newest["error"] == "席位操作未完成" and newest["duration_ms"] == 1200
    assert newest["tier"] is None and newest["target_runtime"] is None
    assert (oldest["bot_id"], oldest["bot_key"], oldest["bot_name"]) == (
        str(bot.id),
        "sales_bot",
        "销售",
    )
    assert (oldest["from_runtime"], oldest["from_seat_id"], oldest["from_account"]) == (
        "node-1 / claude",
        "default",
        "a@example.com",
    )
    assert (oldest["tier"], oldest["kind"], oldest["target_runtime"]) == (
        1,
        "seat",
        "node-1 / claude",
    )
    assert (oldest["target_seat_id"], oldest["target_account"]) == (
        "aaaaaaaaaaaa",
        "b@example.com",
    )
    assert oldest["lossy"] is False and oldest["detail"]["plan"][0]["relay_id"] == str(relay.id)

    async def outcomes(**params: str) -> list[str]:
        r = await client.get(URL, params=params)
        assert r.status_code == 200, r.text
        return [item["outcome"] for item in r.json()["data"]["items"]]

    assert await outcomes(outcome="observed") == ["observed"]
    since = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    assert await outcomes(since=since) == ["failed"]
    assert await outcomes(bot_id=str(bot.id)) == ["failed", "observed"]
    assert await outcomes(bot_id="00000000-0000-0000-0000-000000000000") == []
    assert (await client.get(URL, params={"outcome": "nope"})).status_code == 422


async def test_members_cannot_list_events_and_assistants_are_not_listed(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    from tests.integration.assistant_helpers import into_assistant

    bot, _ = await seed_events(db_session)
    await login_as(client, db_session, role="member", login_name="bob")
    assert (await client.get(URL)).status_code == 403
    await login_as(client, db_session, role="ai_committee", login_name="amy")
    assert (await client.get(URL)).json()["data"]["total"] == 2
    # 个人助理只对所有者可见：它的记录不出现在管理员的列表里。
    owner = await db_session.get(User, bot.created_by)
    bot.platform = "feishu"
    await into_assistant(db_session, bot, owner)
    assert (await client.get(URL)).json()["data"]["total"] == 0


async def test_cli_lists_the_log(cli, db_session):  # type: ignore[no-untyped-def]  # noqa: F811
    await seed_events(db_session)
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob")
    code, _, err = await cli("bots", "auto-switch-log", "--as", "bob")
    assert code == 1 and err.strip()
    code, out, err = await cli("bots", "auto-switch-log", "--as", "ops")
    assert code == 0, err
    lines = out.strip().splitlines()
    assert len(lines) == 3
    assert "销售" in lines[1] and "开轮前" in lines[1] and "失败" in lines[1]
    assert "没有可换的" in lines[1] and "席位操作未完成" in lines[1]
    assert "轮中撞限" in lines[2] and "只记录" in lines[2]
    assert "node-1 / claude · 席位 default · a@example.com" in lines[2]
    assert "第 1 层 node-1 / claude · 席位 aaaaaaaaaaaa · b@example.com" in lines[2]
    code, out, _ = await cli(
        "bots", "auto-switch-log", "--bot", "sales_bot", "--outcome", "observed", "--as", "ops"
    )
    assert code == 0 and len(out.strip().splitlines()) == 2
    code, out, _ = await cli("bots", "auto-switch-log", "--limit", "1", "--as", "ops")
    assert code == 0 and "共 2 条" in out
    code, out, _ = await cli("bots", "auto-switch-log", "--outcome", "waiting", "--as", "ops")
    assert code == 0 and "没有符合条件的自动切换记录" in out
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_auto_switch_events.py tests/api/test_auto_switch_events.py -q`
Expected: 两个文件都 FAIL——第一个报 `AttributeError: module 'coreman.core.bots.auto_switch' has no attribute 'observe'`，第二个在收集时报 `ImportError: cannot import name 'Origin'`。

- [ ] **Step 4: 记录与只记录**

`coreman/core/bots/auto_switch.py`：import 区与常量按下面的 diff 改，三个定义加在文件末尾（`plan_switch` 之后）。

```diff
 
 from __future__ import annotations
 
 import uuid
+from collections.abc import Sequence
 from dataclasses import asdict, dataclass
-from datetime import datetime
+from datetime import datetime, timedelta
 from typing import Any, Literal
 
 from sqlalchemy import func, select
 from sqlalchemy.ext.asyncio import AsyncSession
...
 from coreman.core.assistants.records import is_assistant
 from coreman.core.bots.permissions import relay_allowed_for_bot
 from coreman.core.bots.relay_policy import backend_unavailable_reason, relay_visible
 from coreman.core.chat.rate_limit import _UNHEALTHY, allowed_providers
-from coreman.core.db.models import Bot, RelayServer, RuntimeNode, User
+from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, RuntimeNode, User
 from coreman.core.relay import accounts, node_links
 from coreman.core.relay.capacity import of_account
 from coreman.core.relay.labels import load_nodes
 from coreman.core.relay.models import default_model, effective_models, load_catalog
...
 MODES = ("off", "observe", "on")
 Setting = Literal["on", "seat_only", "off"]
 # 同一层里的先后：可用 → 不知道（动手前先读一次额度）→ 紧张。
 _RANK = {"ok": 0, "unknown": 1, "tight": 2}
+# 只记录时：同一位员工在同一个账号上撞限，这么久之内只记一条。
+OBSERVE_EVERY = timedelta(minutes=10)
+# 记录里保留方案的前几项。
+PLAN_KEPT = 20
 
 
 async def mode(store: SettingsStore) -> str:
     """全平台档位；库里是认不出的值时按 observe（只记不动手）。"""
...
                 bound=bound.get(relay.id, 0),
             )
         )
     return sorted(out, key=_order)
+
+
+@dataclass(frozen=True)
+class Origin:
+    """额度用完的那一头：员工所在的实例、跑那一轮的席位、席位登录的账号（给人看的）。"""
+
+    relay_id: uuid.UUID
+    seat_id: str
+    account: str
+
+
+async def origin_of(session: AsyncSession, relay: RelayServer, seat_id: str | None) -> Origin:
+    """`seat_id` 为空（旧驱动不报席位）按节点的当前席位算。"""
+    node = (
+        await session.get(RuntimeNode, relay.runtime_node_id, populate_existing=True)
+        if relay.runtime_node_id
+        else None
+    )
+    seat = seat_id or accounts.active_seat(node, relay.model_provider)
+    return Origin(relay.id, seat, accounts.seat_ref(node, relay.model_provider, seat).name)
+
+
+async def record(
+    session: AsyncSession,
+    *,
+    bot_id: uuid.UUID,
+    trigger: str,
+    mode: str,
+    origin: Origin | None,
+    outcome: str,
+    now: datetime,
+    chosen: Candidate | None = None,
+    plan: Sequence[Candidate] = (),
+    duration_ms: int | None = None,
+    error: str | None = None,
+    resume_at: datetime | None = None,
+    detail: dict[str, Any] | None = None,
+) -> AutoSwitchEvent:
+    """写一条自动切换记录。提交由调用方做。"""
+    row = AutoSwitchEvent(
+        created_at=now,
+        bot_id=bot_id,
+        trigger=trigger,
+        mode=mode,
+        from_relay_id=origin.relay_id if origin else None,
+        from_seat_id=origin.seat_id if origin else None,
+        from_account=origin.account if origin else None,
+        tier=chosen.tier if chosen else None,
+        kind=chosen.kind if chosen else None,
+        target_relay_id=chosen.relay_id if chosen else None,
+        target_seat_id=chosen.seat_id if chosen else None,
+        target_account=chosen.account if chosen else None,
+        outcome=outcome,
+        lossy=bool(chosen and chosen.lossy),
+        duration_ms=duration_ms,
+        detail={
+            **(detail or {}),
+            "plan": [c.as_json() for c in plan[:PLAN_KEPT]],
+            "candidates": len(plan),
+        },
+        error=error[:2000] if error else None,
+        resume_at=resume_at,
+    )
+    session.add(row)
+    await session.flush()
+    return row
+
+
+async def observe(
+    session: AsyncSession,
+    bot: Bot,
+    *,
+    relay_id: uuid.UUID,
+    seat_id: str | None,
+    trigger: str,
+    mode: str,
+    now: datetime,
+) -> AutoSwitchEvent | None:
+    """只记录：这位员工的一轮撞了限，记下此刻会把它换到哪（方案的第一项），什么都不动。
+
+    员工设为不自动换的不记。同一位员工在同一个账号上，`OBSERVE_EVERY` 之内只记一条：一个账号
+    用完后它的每一轮都会撞限。
+    """
+    if setting_of(bot) == "off":
+        return None
+    relay = await session.get(RelayServer, relay_id)
+    if relay is None:
+        return None
+    origin = await origin_of(session, relay, seat_id)
+    seen = await session.scalar(
+        select(AutoSwitchEvent.id)
+        .where(
+            AutoSwitchEvent.bot_id == bot.id,
+            AutoSwitchEvent.trigger == trigger,
+            AutoSwitchEvent.outcome == "observed",
+            AutoSwitchEvent.created_at > now - OBSERVE_EVERY,
+            AutoSwitchEvent.from_relay_id == origin.relay_id,
+            AutoSwitchEvent.from_seat_id == origin.seat_id,
+            AutoSwitchEvent.from_account == origin.account,
+        )
+        .limit(1)
+    )
+    if seen is not None:
+        return None
+    plan = await plan_switch(session, bot, now)
+    return await record(
+        session,
+        bot_id=bot.id,
+        trigger=trigger,
+        mode=mode,
+        origin=origin,
+        outcome="observed",
+        now=now,
+        chosen=plan[0] if plan else None,
+        plan=plan,
+        detail={"setting": setting_of(bot)},
+    )
```

- [ ] **Step 5: 查询接口**

新建 `coreman/api/routers/auto_switch.py`：

```python
"""自动切换记录（auto_switch_events）：只读列表，ai_committee / platform_admin 可见。

每条是一次决定：哪位员工、因为什么、从哪换到哪、结果如何。全平台档位为「只记录」时，记的是
「此刻会换到哪」，用来在打开自动切换之前对照决策是否合理。个人助理只对所有者可见，这里不列。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import get_session
from coreman.api.pagination import PageParams, paginate
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.db.models import AutoSwitchEvent, Bot, RelayServer, User
from coreman.core.relay.labels import load_nodes, relay_label
from coreman.core.timeutils import aware_utc

router = APIRouter(
    prefix="/api/admin/auto-switch-events",
    tags=["auto-switch"],
    dependencies=[Depends(verify_csrf)],
)
_READERS = require_roles("ai_committee", "platform_admin")
Outcome = Literal["observed", "switched", "waiting", "failed", "skipped"]


def event_out(
    row: AutoSwitchEvent, bot: Bot | None, labels: dict[uuid.UUID, str]
) -> dict[str, Any]:
    return {
        "id": row.id,
        "created_at": row.created_at.isoformat(),
        "bot_id": str(row.bot_id),
        "bot_key": bot.bot_key if bot else None,
        "bot_name": bot.name if bot else None,
        "trigger": row.trigger,
        "mode": row.mode,
        "from_relay_id": str(row.from_relay_id) if row.from_relay_id else None,
        "from_runtime": labels.get(row.from_relay_id) if row.from_relay_id else None,
        "from_seat_id": row.from_seat_id,
        "from_account": row.from_account,
        "tier": row.tier,
        "kind": row.kind,
        "target_relay_id": str(row.target_relay_id) if row.target_relay_id else None,
        "target_runtime": labels.get(row.target_relay_id) if row.target_relay_id else None,
        "target_seat_id": row.target_seat_id,
        "target_account": row.target_account,
        "outcome": row.outcome,
        "lossy": row.lossy,
        "duration_ms": row.duration_ms,
        "detail": row.detail,
        "error": row.error,
        "resume_at": row.resume_at.isoformat() if row.resume_at else None,
    }


@router.get("")
async def list_events(
    bot_id: uuid.UUID | None = None,
    since: datetime | None = None,
    outcome: Outcome | None = None,
    _: User = Depends(_READERS),
    params: PageParams = Depends(),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    stmt = (
        select(AutoSwitchEvent)
        .join(Bot, Bot.id == AutoSwitchEvent.bot_id)
        .where(Bot.kind == "standard")
        .order_by(AutoSwitchEvent.id.desc())
    )
    if bot_id is not None:
        stmt = stmt.where(AutoSwitchEvent.bot_id == bot_id)
    if since is not None:
        stmt = stmt.where(AutoSwitchEvent.created_at >= aware_utc(since))
    if outcome is not None:
        stmt = stmt.where(AutoSwitchEvent.outcome == outcome)
    page = await paginate(session, stmt, params)
    rows: list[AutoSwitchEvent] = page["items"]
    bots = {
        b.id: b
        for b in await session.scalars(select(Bot).where(Bot.id.in_({r.bot_id for r in rows})))
    }
    relay_ids = {i for r in rows for i in (r.from_relay_id, r.target_relay_id) if i}
    relays = list(await session.scalars(select(RelayServer).where(RelayServer.id.in_(relay_ids))))
    nodes = await load_nodes(session, relays)
    labels = {r.id: relay_label(r, nodes.get(r.runtime_node_id)) for r in relays}
    return {
        "code": 0,
        "data": {**page, "items": [event_out(r, bots.get(r.bot_id), labels) for r in rows]},
    }
```

`coreman/api/main.py`：import 列表里按字母序加上，路由注册加在审计日志之后。

```diff
     auth,
     auth_feishu,
     auth_oidc,
     auth_wecom,
+    auto_switch,
     bot_alert_sources,
     bot_group_observe,
     bot_memories,
     bot_skills,
...
     app.include_router(bot_skills.router)
     app.include_router(bots_extra.router)
     app.include_router(settings_router.router)
     app.include_router(audit_logs.router)
+    app.include_router(auto_switch.router)
     app.include_router(system_batches.router)
     app.include_router(chat_logs.router)
     app.include_router(cron_jobs.router)
     app.include_router(self_reminders.router)
```

- [ ] **Step 6: 命令**

`coreman/admin_cli/bots.py`：顶部常量、`register` 里登记命令、四个函数加在 `delete` 之前。

```diff
 BOTS = "/api/admin/bots"
 EFFORTS = ("low", "medium", "high", "xhigh", "max")
 AUTO_SWITCH = ("on", "seat_only", "off")
 AUTO_SWITCH_TEXT = {"on": "开", "seat_only": "只换席位", "off": "关"}
+AUTO_SWITCH_EVENTS = "/api/admin/auto-switch-events"
+AUTO_SWITCH_OUTCOMES = ("observed", "switched", "waiting", "failed", "skipped")
+AUTO_SWITCH_OUTCOME_TEXT = {
+    "observed": "只记录",
+    "switched": "已切换",
+    "waiting": "等额度恢复",
+    "failed": "失败",
+    "skipped": "跳过",
+}
+AUTO_SWITCH_TRIGGER_TEXT = {
+    "pre_turn": "开轮前",
+    "limit_hit": "轮中撞限",
+    "manual_evacuate": "手动迁出",
+}
 
 
 def register(sub: Any) -> None:
     ops = group(sub, "bots", "AI 员工")
...
     )
     p = leaf(ops, "delete", "删除 AI 员工", delete)
     p.add_argument("bot")
     add_yes(p)
+    p = leaf(
+        ops,
+        "auto-switch-log",
+        "查看自动切换记录，最新的在前（AI 委员会与平台管理员）",
+        auto_switch_log,
+    )
+    p.add_argument("--bot", help="只看这位 AI 员工（标识、名称或 id）")
+    p.add_argument("--since", metavar="时间", help="起始时间（ISO 8601，如 2026-01-01T00:00:00Z）")
+    p.add_argument("--outcome", choices=AUTO_SWITCH_OUTCOMES, help="只看这种结果")
+    p.add_argument("--limit", type=int, default=50, help="最多显示几条，默认 50")
 
     leaf(ops, "env", "列出环境变量（值已脱敏）", env).add_argument("bot")
     p = leaf(ops, "env-set", "新增或修改环境变量", env_set)
     p.add_argument("bot")
...
         raise CliError("没有要修改的字段，见 --help")
     return await patch(c, await c.bot(args.bot), body, args.json)
 
 
+def switch_side(runtime: str | None, seat: str | None, account: str | None) -> str:
+    """记录里的一头：运行时、席位、账号，有哪样写哪样。"""
+    parts = [runtime or "", f"席位 {seat}" if seat else "", account or ""]
+    return " · ".join(p for p in parts if p) or "-"
+
+
+def switch_source(row: dict[str, Any]) -> str:
+    return switch_side(row.get("from_runtime"), row.get("from_seat_id"), row.get("from_account"))
+
+
+def switch_target(row: dict[str, Any]) -> str:
+    if row.get("tier") is None:
+        return "没有可换的"
+    seat = row["target_seat_id"] if row.get("kind") == "seat" else None
+    side = switch_side(row.get("target_runtime"), seat, row.get("target_account"))
+    return f"第 {row['tier']} 层 {side}"
+
+
+async def auto_switch_log(c: AdminClient, args: argparse.Namespace) -> int:
+    from coreman.admin_cli.platform import footer, take
+
+    bot_id = (await c.bot(args.bot))["id"] if args.bot else None
+    rows, total = await take(
+        c,
+        AUTO_SWITCH_EVENTS,
+        args.limit,
+        bot_id=bot_id,
+        since=args.since,
+        outcome=args.outcome,
+    )
+    if args.json:
+        output.dump(rows)
+        return 0
+    output.table(
+        rows,
+        [
+            ("时间", "created_at"),
+            ("AI 员工", lambda r: r.get("bot_name") or r["bot_id"]),
+            ("原因", lambda r: AUTO_SWITCH_TRIGGER_TEXT.get(r["trigger"], r["trigger"])),
+            ("从", switch_source),
+            ("到", switch_target),
+            ("结果", lambda r: AUTO_SWITCH_OUTCOME_TEXT.get(r["outcome"], r["outcome"])),
+            ("有损", "lossy"),
+            ("耗时(ms)", "duration_ms"),
+            ("说明", "error"),
+        ],
+        empty="（没有符合条件的自动切换记录）",
+    )
+    footer(len(rows), total)
+    return 0
+
+
 async def delete(c: AdminClient, args: argparse.Namespace) -> int:
     bot = await c.bot(args.bot)
     require_yes(args, f"删除 AI 员工 {bot['name']}（{bot['bot_key']}）")
     await c.request("DELETE", f"{BOTS}/{bot['id']}")
```

- [ ] **Step 7: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_auto_switch_events.py tests/api/test_auto_switch_events.py tests/integration/test_auto_switch_plan.py tests/api/test_admin_cli.py -q`
Expected: 全部 PASS。

Run: `uv run ruff check coreman/core/bots/auto_switch.py coreman/api/routers/auto_switch.py coreman/api/main.py coreman/admin_cli/bots.py tests/integration/test_auto_switch_events.py tests/api/test_auto_switch_events.py && uv run ruff format --check coreman/core/bots/auto_switch.py coreman/api/routers/auto_switch.py coreman/api/main.py coreman/admin_cli/bots.py tests/integration/test_auto_switch_events.py tests/api/test_auto_switch_events.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 8: Commit**

```bash
git add coreman/core/bots/auto_switch.py coreman/api/routers/auto_switch.py coreman/api/main.py coreman/admin_cli/bots.py tests/integration/test_auto_switch_events.py tests/api/test_auto_switch_events.py
```

提交主题：`feat(runtime): 自动切换记录及其查询接口、命令 bots auto-switch-log`

---

### Task 7: 只记录：撞限时记下此刻会换到哪

一轮对话的结果是额度告示时（第 0 期统一归类成 `rate_limited`），全平台档位不是 `off` 就算一次方案、记一条 `observed`。这一轮的收尾和以前完全一样：额度表照附，管理员照旧收到切换卡。本期 `observe` 和 `on` 两个档位行为相同（都只记录）。

个人助理在沙箱里跑的轮次不记（第 1 期同样不拿这类轮次的告示当依据）。

**Files:**
- Modify: `coreman/runtime/worker/chat/finalize.py`
- Test: `tests/integration/test_auto_switch_observe.py`（新）

**Interfaces:**
- Consumes: `auto_switch.mode(store) -> str`、`auto_switch.observe(session, bot, *, relay_id, seat_id, trigger, mode, now)`（任务 5、6）；`tests/integration/auto_switch_helpers.py` 的 `other_relay`（任务 5）。
- Produces: `FinalizeStage._observe_auto_switch(ctx, pre, out) -> None`；撞限的一轮收尾后多一条 `auto_switch_events`（`trigger="limit_hit"`、`outcome="observed"`）。

- [ ] **Step 1: 写失败的测试**

新建 `tests/integration/test_auto_switch_observe.py`：

```python
"""只记录档位：撞限的一轮照旧收尾（额度表、切换卡），另外记下一条「此刻会换到哪」。"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bots import auto_switch
from coreman.core.db.models import AutoSwitchEvent, Setting, Task
from tests.fakes.fake_relay import FakeRelay
from tests.integration.auto_switch_helpers import other_relay
from tests.integration.test_chat_handler import chat_task, run, stream_of
from tests.integration.test_rate_limit_switch import _creator_identity
from tests.integration.worker_helpers import seed_bot


async def set_mode(session: AsyncSession, value: str) -> None:
    session.add(Setting(key="auto_switch_mode", value=value))
    await session.commit()


async def events(session: AsyncSession) -> list[AutoSwitchEvent]:
    rows = await session.execute(select(AutoSwitchEvent).order_by(AutoSwitchEvent.id))
    return list(rows.scalars())


async def limit_hit(db_engine: AsyncEngine, session: AsyncSession, bot, text: str = "跑一下"):  # type: ignore[no-untyped-def]
    task = await chat_task(session, bot, text)
    await run(db_engine, task, FakeRelay("rate_limit"))
    return await stream_of(session, task.id)


async def test_default_mode_records_the_plan_and_changes_nothing_else(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct = Decimal("100"), Decimal("80")
    relay.rate_limit_probed_at = datetime.now(UTC)
    spare = await other_relay(db_session, "node-2")
    await db_session.commit()
    await _creator_identity(db_session, bot)
    stream = await limit_hit(db_engine, db_session, bot)
    # 用户看到的和以前一样：额度表照附，管理员照旧收到切换卡。
    assert "**📊 服务器额度总览**" in stream.final_text
    assert stream.pending_card is not None
    (row,) = await events(db_session)
    assert (row.bot_id, row.trigger, row.mode, row.outcome) == (
        bot.id,
        "limit_hit",
        "observe",
        "observed",
    )
    assert (row.from_relay_id, row.from_seat_id) == (relay.id, "default")
    assert (row.tier, row.kind, row.target_relay_id) == (3, "relay", spare.id)
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id
    # 同一个账号接着撞限：十分钟内不再记。
    await limit_hit(db_engine, db_session, bot, "再跑一下")
    assert len(await events(db_session)) == 1


async def test_mode_off_records_nothing(db_engine: AsyncEngine, db_session: AsyncSession) -> None:
    bot, _, _ = await seed_bot(db_session)
    await other_relay(db_session, "node-2")
    await set_mode(db_session, "off")
    stream = await limit_hit(db_engine, db_session, bot)
    assert "**📊 服务器额度总览**" in stream.final_text
    assert await events(db_session) == []


async def test_mode_on_still_only_records_in_this_version(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await other_relay(db_session, "node-2")
    await set_mode(db_session, "on")
    await _creator_identity(db_session, bot)
    stream = await limit_hit(db_engine, db_session, bot)
    assert "**📊 服务器额度总览**" in stream.final_text and stream.pending_card is not None
    (row,) = await events(db_session)
    assert (row.mode, row.outcome) == ("on", "observed")
    await db_session.refresh(bot)
    assert bot.relay_server_id == relay.id


async def test_turn_that_did_not_hit_the_limit_records_nothing(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "你好")
    await run(db_engine, task, FakeRelay("normal"))
    assert await events(db_session) == []


async def test_failing_record_does_not_fail_the_turn(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(auto_switch, "observe", boom)
    bot, _, _ = await seed_bot(db_session)
    task = await chat_task(db_session, bot, "跑一下")
    await run(db_engine, task, FakeRelay("rate_limit"))
    row = await db_session.get(Task, task.id, populate_existing=True)
    assert row is not None and row.status == "failed" and row.error_code == "rate_limited"
    stream = await stream_of(db_session, task.id)
    assert "**📊 服务器额度总览**" in stream.final_text
    assert await events(db_session) == []
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_auto_switch_observe.py -q`
Expected: `test_default_mode_records_the_plan_and_changes_nothing_else` 与 `test_mode_on_still_only_records_in_this_version` FAIL（没有记录：`ValueError: not enough values to unpack`）；其余三条此时就是 PASS——它们钉的是「不该记的时候不记、记录出错不影响收尾」，实现之后也必须保持通过。

- [ ] **Step 3: 实现**

`coreman/runtime/worker/chat/finalize.py`：import 两处；`_finalize` 之前加一个方法；`_finalize` 里在「没抢到终态就返回」那一段之后调用它。

```diff
 from sqlalchemy import select
 from sqlalchemy.ext.asyncio import AsyncSession
 
 from coreman.core.api_tasks.service import SILENT_KEY
+from coreman.core.bots import auto_switch
 from coreman.core.bots.permissions import can_switch_relay
 from coreman.core.bus import outbox, streams, tasks
 from coreman.core.chat import chat_logs, interactions, liveness, sessions
 from coreman.core.chat.rate_limit import (
...
     quota_warning,
 )
 from coreman.core.db.models import (
     BackgroundRun,
+    Bot,
     BotMember,
     RelayServer,
     Task,
     User,
...
             icon_url=await self._icon_url(ctx),
             locale=ctx.locale,
         )
 
+    async def _observe_auto_switch(self, ctx: TaskContext, pre: Prepared, out: Outcome) -> None:
+        """这一轮撞了限：全平台自动切换不是「关」时，记下此刻会把这位员工换到哪。只记录，
+        什么都不动；出错只记日志，不影响这一轮收尾。"""
+        try:
+            mode = await auto_switch.mode(ctx.settings_store)
+            if mode == "off":
+                return
+            async with ctx.session_factory() as session:
+                bot = await session.get(Bot, pre.intake.bot.id)
+                if bot is None:
+                    return
+                await auto_switch.observe(
+                    session,
+                    bot,
+                    relay_id=pre.relay.id,
+                    seat_id=out.runtime_seat_id,
+                    trigger="limit_hit",
+                    mode=mode,
+                    now=datetime.now(UTC),
+                )
+                await session.commit()
+        except Exception:  # noqa: BLE001 只是记录，失败不能影响这一轮
+            ctx.log.warning("auto_switch_observe_failed", exc_info=True)
+
     async def _finalize(self, ctx: TaskContext, pre: Prepared, out: Outcome) -> None:
         intake = pre.intake
         verdict = self._classify(ctx, pre, out)
         pre.writer.thinking.add_end(msg("thinking_end", ctx.locale))
...
             await session.commit()
         if not owned:
             ctx.log.warning("task_already_finalized", status=verdict.task_status, elapsed_s=elapsed)
             return
+        if verdict.error_code == RATE_LIMITED_CODE and not sandboxed:
+            await self._observe_auto_switch(ctx, pre, out)
         if run is not None:
             from coreman.core.chat import background_runs
 
             pre.writer.set_background(background_runs.view(run))
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_auto_switch_observe.py tests/integration/test_rate_limit_switch.py tests/integration/test_chat_handler.py -q`
Expected: 全部 PASS。

Run: `uv run ruff check coreman/runtime/worker/chat/finalize.py tests/integration/test_auto_switch_observe.py && uv run ruff format --check coreman/runtime/worker/chat/finalize.py tests/integration/test_auto_switch_observe.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 5: Commit**

```bash
git add coreman/runtime/worker/chat/finalize.py tests/integration/test_auto_switch_observe.py
```

提交主题：`feat(worker): 撞限时记下此刻会把员工换到哪（只记录，不动手）`

---

### Task 8: 限流切换卡片的推荐目标改用 `plan_switch`

现在卡片推荐的是「7 天用量最低」的同族实例：不看 5 小时窗口，也不排除登录着同一个已用完账号的实例、离线或排空中的节点，点了切换马上又撞限。改成取 `plan_switch` 方案里第一个同底座、换到别的实例的候选。卡片的其它行为不变：没有合适的目标就不发卡片（和现在 `pick_idle_server` 返回 None 时一样）；员工把自动切换设成「不换」不影响卡片。

`pick_idle_server` 留在 `coreman/core/chat/rate_limit.py` 里不删，只是这里不再调用。

**Files:**
- Modify: `coreman/core/bots/auto_switch.py`（`plan_switch` 之后加 `card_target`）
- Modify: `coreman/runtime/worker/chat/finalize.py`（`_postprocess_rate_limit`）
- Test: `tests/integration/test_rate_limit_switch.py`、`tests/integration/test_e2e_m3a.py`

**Interfaces:**
- Consumes: `auto_switch.plan_switch(session, bot, now, *, setting=None)`、`Candidate`（任务 5）。
- Produces: `async def card_target(session: AsyncSession, bot: Bot, user: User, now: datetime) -> RelayServer | None`（`coreman/core/bots/auto_switch.py`）。

- [ ] **Step 1: 写失败的测试**

`tests/integration/test_rate_limit_switch.py`。先改公共件 `_second_relay`（推荐目标只挑在线的节点，原来的夹具节点没有心跳），再把三个用例和一个小助手加在文件末尾：

```diff
     r.rate_limit_7d_used_pct = pct7
     r.rate_limit_5h_used_pct = Decimal("10")
     r.rate_limit_probed_at = datetime.now(UTC)
     session.add(r)
-    await attach_node(session, r)
+    node = await attach_node(session, r)
+    # 推荐目标只挑在线的节点。
+    node.heartbeat_at = datetime.now(UTC)
     await session.commit()
     return r
 
 
...
     t = await chat_task(db_session, bot, "跑一下", sender="nobody")
     await run(db_engine, t, FakeRelay("rate_limit"))
     task = await db_session.get(Task, t.id, populate_existing=True)
     assert task is not None and task.status == "failed" and task.error_code == "rate_limited"
+
+
+async def _offered_target(session: AsyncSession, bot: Bot) -> str | None:
+    st = await interactions.get_open(
+        session, kind="relay_switch", scope_key=interactions.choice_scope(bot.id, "zs")
+    )
+    return st.state["target_relay_id"] if st is not None else None
+
+
+async def test_offer_skips_targets_that_are_full_offline_or_on_the_same_account(
+    db_engine: AsyncEngine, db_session: AsyncSession
+) -> None:
+    bot, relay, _ = await seed_bot(db_session)
+    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
+    assert node is not None
+    node.capabilities = {
+        "claude": {"installed": True, "login": "ready", "account": "a@example.com"}
+    }
+    soon = datetime.now(UTC) + timedelta(hours=2)
+    # 7 天用得最少，但 5 小时窗口已经满了：切过去马上再撞限。
+    full = await _second_relay(db_session, pct7=Decimal("1"))
+    full.name = "r-full"
+    full.rate_limit_5h_used_pct, full.rate_limit_5h_resets_at = Decimal("100"), soon
+    # 节点不在线。
+    offline = await _second_relay(db_session, pct7=Decimal("2"))
+    offline.name = "r-offline"
+    offline_node = await db_session.get(RuntimeNode, offline.runtime_node_id)
+    assert offline_node is not None
+    offline_node.heartbeat_at = None
+    # 登录的是同一个账号：这一轮撞限后账号已记为用完，实例列上的数还是旧的。
+    twin = await _second_relay(db_session, pct7=Decimal("3"))
+    twin.name = "r-twin"
+    twin_node = await db_session.get(RuntimeNode, twin.runtime_node_id)
+    assert twin_node is not None
+    twin_node.capabilities = {
+        "claude": {"installed": True, "login": "ready", "account": "A@Example.com"}
+    }
+    good = await _second_relay(db_session, pct7=Decimal("60"))
+    good.name = "r-good"
+    await db_session.commit()
+    await _creator_identity(db_session, bot)
+    t = await chat_task(db_session, bot, "跑一下")
+    await run(db_engine, t, FakeRelay("rate_limit"))
+    assert await _offered_target(db_session, bot) == str(good.id)
+    s = await stream_of(db_session, t.id)
+    assert s.pending_card is not None
+
+
+async def test_offer_is_not_limited_by_the_bots_auto_switch_setting(
+    db_engine: AsyncEngine, db_session: AsyncSession
+) -> None:
+    # 卡片是人来点的：员工把自动切换设成「关」或「只换席位」，卡片照旧推荐。
+    bot, _, _ = await seed_bot(db_session)
+    bot.auto_switch = "off"
+    idle = await _second_relay(db_session)
+    await _creator_identity(db_session, bot)
+    t = await chat_task(db_session, bot, "跑一下")
+    await run(db_engine, t, FakeRelay("rate_limit"))
+    assert await _offered_target(db_session, bot) == str(idle.id)
+
+
+async def test_offer_only_names_a_target_the_speaker_may_switch_to(
+    db_engine: AsyncEngine, db_session: AsyncSession
+) -> None:
+    # 方案按创建人的身份排，卡片上的切换却按点卡片的人执行：他换不过去的不推荐。
+    bot, _, _ = await seed_bot(db_session)
+    creator = await db_session.get(User, bot.created_by)
+    assert creator is not None
+    creator.role = "platform_admin"
+    hidden = await _second_relay(db_session, pct7=Decimal("1"))
+    hidden.name, hidden.visibility = "r-admins", "admins"
+    member = User(login_name="m", display_name="m")
+    db_session.add(member)
+    await db_session.flush()
+    db_session.add(BotMember(bot_id=bot.id, user_id=member.id))
+    db_session.add(UserIdentity(user_id=member.id, platform="wecom", platform_user_id="zs"))
+    await db_session.commit()
+    t = await chat_task(db_session, bot, "跑一下")
+    await run(db_engine, t, FakeRelay("rate_limit"))
+    assert await _offered_target(db_session, bot) is None
+    open_one = await _second_relay(db_session, pct7=Decimal("50"))
+    t = await chat_task(db_session, bot, "再跑一下")
+    await run(db_engine, t, FakeRelay("rate_limit"))
+    assert await _offered_target(db_session, bot) == str(open_one.id)
```

端到端用例 `tests/integration/test_e2e_m3a.py` 的 `test_rate_limit_offer_and_switch` 里，被推荐的那台节点同样要在线（这一处现在不会让用例失败，实现之后不改就会失败）：

```diff
     idle.rate_limit_5h_used_pct = Decimal("1")
     idle.rate_limit_7d_used_pct = Decimal("5")
     idle.rate_limit_probed_at = datetime.now(UTC)
     db_session.add(idle)
-    await attach_node(db_session, idle)
+    idle_node = await attach_node(db_session, idle)
+    # 切换卡片只推荐在线的节点。
+    idle_node.heartbeat_at = datetime.now(UTC)
     await db_session.commit()
 
     # Run the new management channel against real ephemeral daemon workspaces.
     from coreman.core.bots import workspace_transfer
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_rate_limit_switch.py -q`
Expected: `test_offer_skips_targets_that_are_full_offline_or_on_the_same_account` FAIL（现在推荐的是 7 天用量最低的 `r-full`）。另两个新用例此时就是 PASS——它们钉的是「卡片不受员工设置限制」「只推荐点卡片的人换得过去的目标」，改完之后也必须保持通过。

- [ ] **Step 3: 卡片目标**

`coreman/core/bots/auto_switch.py`，加在 `plan_switch` 之后（`Origin` 之前）：

```diff
                 bound=bound.get(relay.id, 0),
             )
         )
     return sorted(out, key=_order)
+
+
+async def card_target(
+    session: AsyncSession, bot: Bot, user: User, now: datetime
+) -> RelayServer | None:
+    """限流切换卡片推荐的目标：方案里第一个同底座、换到别的实例的候选。
+
+    卡片上的切换按点卡片的人的身份执行，所以他自己也要能换过去；余量不知道的不推荐（「不知道
+    空不空」不是「空」）。没有合适的返回 None，不发卡片。
+    """
+    creator = await session.get(User, bot.created_by)
+    for candidate in await plan_switch(session, bot, now, setting="on"):
+        if candidate.kind != "relay" or candidate.lossy or candidate.needs_probe:
+            continue
+        relay = await session.get(RelayServer, candidate.relay_id)
+        if (
+            relay is not None
+            and relay_visible(user, relay)
+            and relay_allowed_for_bot(
+                user,
+                relay,
+                bot_team_id=bot.team_id,
+                creator_team_id=creator.team_id if creator else None,
+            )
+        ):
+            return relay
+    return None
 
 
 @dataclass(frozen=True)
 class Origin:
```

- [ ] **Step 4: 卡片改用它**

`coreman/runtime/worker/chat/finalize.py`：import 里去掉 `pick_idle_server`；`_postprocess_rate_limit` 里换掉挑目标的那一段。

```diff
 from coreman.core.chat import chat_logs, interactions, liveness, sessions
 from coreman.core.chat.rate_limit import (
     RATE_LIMITED_CODE,
     is_rate_limited,
-    pick_idle_server,
     quota_table,
     quota_warning,
 )
 from coreman.core.db.models import (
...
             )
             # 切换是写操作：认不出人、或者这个人本来就没权限，就只给表不给卡。
             if user is None or not can_switch_relay(user, pre.intake.bot, member_ids):
                 return verdict, None
-            creator = await session.get(User, pre.intake.bot.created_by)
-            target = pick_idle_server(
-                relays,
-                current=current,
-                bot=pre.intake.bot,
-                user=user,
-                creator_team_id=creator.team_id if creator else None,
-            )
+            # 推荐目标取自动切换方案里第一个同底座的实例：两个窗口都看，同一个已用完账号的
+            # 实例、离线或排空中的节点都不会被推荐。
+            target = await auto_switch.card_target(session, pre.intake.bot, user, now)
             if target is None:
                 return verdict, None
             prefix = make_ratelimit_prefix(
                 pre.intake.bot.bot_key, pre.intake.speaker.platform_user_id, now=time.time()
```

- [ ] **Step 5: 跑测试确认通过**

Run: `uv run pytest tests/integration/test_rate_limit_switch.py tests/integration/test_e2e_m3a.py tests/integration/test_auto_switch_observe.py tests/integration/test_auto_switch_plan.py tests/unit/test_rate_limit.py tests/integration/test_chat_handler.py -q`
Expected: 全部 PASS。别的用例文件里若还有「撞限后收到切换卡片」的断言因为被推荐的节点没有心跳而失败（`grep -rln "ratelimit_switch\|relay_switch_offered\|pending_card" tests` 可以找到候选文件），同样给那台节点补上 `heartbeat_at`，并在汇报里列出。

Run: `uv run ruff check coreman/core/bots/auto_switch.py coreman/runtime/worker/chat/finalize.py tests/integration/test_rate_limit_switch.py tests/integration/test_e2e_m3a.py && uv run ruff format --check coreman/core/bots/auto_switch.py coreman/runtime/worker/chat/finalize.py tests/integration/test_rate_limit_switch.py tests/integration/test_e2e_m3a.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 6: Commit**

```bash
git add coreman/core/bots/auto_switch.py coreman/runtime/worker/chat/finalize.py tests/integration/test_rate_limit_switch.py tests/integration/test_e2e_m3a.py
```

提交主题：`fix(worker): 限流切换卡片不再推荐额度已满、离线或同一个已用完账号的运行时`

---

### Task 9: 更新日志、功能文档与检查

**Files:**
- Modify: `CHANGELOG.md`
- Modify: `docs/features/runtime-auto-switch.md`
- Modify: `docs/admin-cli.md`

**Interfaces:**
- Consumes: 前八个任务的全部结果。

- [ ] **Step 1: 更新日志**

`CHANGELOG.md` 的 `## [Unreleased]`。`### Added` 下最前面加三条：

```markdown
- Automatic runtime switching, part one: decide and record. A platform setting `auto_switch_mode` (`off` / `observe` / `on`, default `observe`; "Automatic runtime switching" on the settings page, or `coreman settings set auto_switch_mode=…`) and a per-employee setting `bots.auto_switch` (`on` by default, `seat_only`, `off`; on the employee edit page, `PATCH /api/admin/bots/{id}`, or `coreman bots set <bot> --auto-switch …`; personal assistants always count as `seat_only` and cannot change it). In this release `observe` and `on` behave the same: nothing is switched yet. Requires database migration `0142` (`bots.auto_switch`, `runtime_node_links`, `auto_switch_events`). See `docs/features/runtime-auto-switch.md`.
- `plan_switch` ranks where an AI employee could go when its runtime account runs out of quota, in five tiers: another seat on the same node; the same backend on a node that shares the working directory; the same backend elsewhere; another backend on the same working directory (including another AI on the same node); another backend elsewhere. Capacity per account is `ok`, `tight` (5-hour window at 90% or 7-day at 95%), `exhausted` (a limit hit not yet recovered, or a window at 100% whose reset is still ahead) or `unknown`; exhausted accounts are left out, and inside a tier the order is ok, unknown, tight, then lower usage, fewer bound employees, name. Targets must be enabled, online, not draining, installed and signed in, not failing health checks, allowed by visibility and team policy for the employee's creator, and outside the personal-assistant pool. OpenCode accounts have no usage numbers and count as available until they hit a limit; Antigravity is its own backend with a single seat. A runtime switch that probes whether two nodes share a working directory now records the answer in `runtime_node_links`; pairs never probed count as not shared.
- Automatic switching decision log. When a chat turn ends on a quota limit and `auto_switch_mode` is not `off`, the platform records where it would move the employee (`auto_switch_events`, outcome `observed`; at most one record per employee and account every 10 minutes; employees set to `off` and sandboxed personal-assistant turns are not recorded). Platform admins and the AI committee read it with `GET /api/admin/auto-switch-events` (filters `bot_id`, `since`, `outcome`) or `coreman bots auto-switch-log`; personal assistants' records are not listed.
```

`### Fixed` 下最前面加一条（没有 `### Fixed` 小节时，在 `### Added` 小节之后新建一个）：

```markdown
- The switch card offered after a quota limit no longer recommends a runtime that would hit the limit again. The target used to be the same-family runtime with the lowest 7-day usage; it is now the first same-backend runtime from `plan_switch`, which also looks at the 5-hour window, skips runtimes signed in to the account that just ran out, and skips nodes that are offline or draining. A runtime with no quota reading is still not recommended, and the person clicking must be allowed to switch to it. The card is unaffected by the employee's `auto_switch` setting.
```

- [ ] **Step 2: 功能文档**

`docs/features/runtime-auto-switch.md`。先把开头第一段里的这一句：

```markdown
本页按期记录已经上线的部分；自动切换本身（第 2 期起）还没有上线，现在额度用完后仍由管理员手动切换（见 [运行时席位](runtime-seats.md)）。
```

换成：

```markdown
本页按期记录已经上线的部分。现在平台已经会算「该换到哪」并记下来，但还不会自己动手：额度用完后仍由管理员点切换卡片或手动切换（见 [运行时席位](runtime-seats.md)）。
```

（这一句在文件里找不到原文时，不改开头，只做下面的追加，并在汇报里说明。）

再在文件末尾追加：

```markdown

## 决定并记录（第 2a 期）

这一期平台学会了回答「这位员工的额度用完时该换到哪」，并在每次撞限时把答案记下来。它还不会自己换：这一期的目的是让管理员先对照记录，看决定是否合理。

### 两个开关

- 全平台：「平台设置」里的「自动换运行时」，三档——关、只记录、开，默认「只记录」。命令行是 `coreman settings set auto_switch_mode=off|observe|on`。这一期「只记录」和「开」效果相同（都只记录）；真正的自动切换上线后，「开」才会动手。建议保持默认。
- 每位员工：员工编辑页「更多」里的「额度用完时自动换运行时」——都可以换（默认）、只换席位、不换。命令行是 `coreman bots set <员工> --auto-switch on|seat_only|off`。个人助理固定为只换席位（它换节点不带目录内容），这一项不能改。

### 怎么排候选

候选分五层，前面的层有可用的就不看后面的：

| 层 | 目标 | 换过去要动什么 |
|---|---|---|
| 1 | 本机同一种 AI 的另一个席位 | 什么都不搬，整台节点一起换账号 |
| 2 | 同一种 AI、同一份工作目录（共享盘上的另一台节点） | 只改绑定 |
| 3 | 同一种 AI、另一份存储 | 搬文件 |
| 4 | 另一种 AI、同一份工作目录（含本机的另一种 AI） | 只改绑定，模型变了 |
| 5 | 另一种 AI、另一份存储 | 搬文件，模型变了 |

- Claude、Codex、OpenCode、Antigravity 各算一种 AI。换了 AI（第 4、5 层）算「有损」：模型变了，原生会话带不过去。
- 「同一份工作目录」：本机的另一种 AI 天然是；别的节点要等某次换运行时探测过、确认是共享盘才算，没探测过的按不是算。
- 每个账号的余量有四种结论：可用；紧张（5 小时到 90% 或 7 天到 95%）；用完（撞过限还没到恢复时间，或某个窗口到了 100% 而重置时间还没到）；不知道（从没观测过）。用完的不进候选。同一层里先可用、再不知道、再紧张；然后用量低的在前、绑定员工少的在前。
- OpenCode 没有用量数字：没撞过限就算可用。Antigravity 只有一个席位，没有第 1 层。
- 目标还要满足：实例启用，节点在线且没在排空，这种 AI 已安装并已登录，最近的健康检查没有失败；按员工创建人的身份过可见性和团队策略（和手动切换时一样）；普通员工不进个人助理的节点。
- 员工设成「只换席位」时只有第 1 层，设成「不换」时没有候选。

### 记录在哪看

一轮对话撞了限、全平台不是「关」时记一条：哪位员工、从哪个运行时哪个席位哪个账号、会换到第几层的哪里、当时排出的候选（前 20 个）。同一位员工在同一个账号上十分钟内只记一条。员工设为「不换」的不记；个人助理在沙箱里的轮次不记。

- 命令行：`coreman bots auto-switch-log [--bot 员工] [--since 时间] [--outcome 结果] [--limit N]`。
- 接口：`GET /api/admin/auto-switch-events`，参数 `bot_id`、`since`、`outcome`、`page`、`per_page`。平台管理员与 AI 委员会可看；个人助理的记录不列出。
- 管理台暂时没有页面。

这一期记录的结果都是「只记录」（`observed`）。

### 切换卡片的变化

撞限后发给员工管理员的切换卡片，推荐目标改成上面方案里第一个同一种 AI 的别的实例：两个窗口都看，不再推荐 5 小时已满的、登录着刚用完的那个账号的、离线或排空中的。点卡片的人自己要能换过去才会推荐；没有合适的就不发卡片。卡片不受员工「自动切换」设置的影响。

### 升级说明

- 数据库迁移 `0142`：`bots.auto_switch`（默认 `on`）、`runtime_node_links`、`auto_switch_events`，只增不减，上一个版本可以和它并存。
- 不需要升级运行时节点。
- 这一期除了切换卡片的推荐目标，不改变任何人看到的对话内容。
```

- [ ] **Step 3: 命令行文档**

`docs/admin-cli.md`。「AI 员工」一节里，把这一句：

```markdown
`set` 支持 `--name`、`--description`、`--model`、`--effort`（`default` 为模型默认）、`--verbosity`、`--team`（`none` 为不属于任何团队）、`--prompt-file`（`-` 为标准输入）、`--welcome`（空字符串清除）、`--rich-cards`、`--timeout`。切换运行时见下文 `switch-relay`。
```

换成：

````markdown
`set` 支持 `--name`、`--description`、`--model`、`--effort`（`default` 为模型默认）、`--verbosity`、`--team`（`none` 为不属于任何团队）、`--prompt-file`（`-` 为标准输入）、`--welcome`（空字符串清除）、`--rich-cards`、`--timeout`、`--auto-switch`（额度用完时自动换运行时的范围：`on` 都可以换、`seat_only` 只换席位、`off` 不换）。切换运行时见下文 `switch-relay`。

自动切换记录（AI 委员会与平台管理员；全平台档位用 `coreman settings set auto_switch_mode=off|observe|on` 设置）：

```bash
coreman bots auto-switch-log                                  # 最新的在前，默认 50 条
coreman bots auto-switch-log --bot sales_bot --outcome observed --since 2026-01-01T00:00:00Z
```

每行是一次决定：时间、员工、原因、从哪个运行时与席位、会换到（或已换到）第几层的哪里、结果。见 `docs/features/runtime-auto-switch.md`。
````

（上面要换成的内容里含一个 `bash` 代码块，照原样写进文档。）

- [ ] **Step 4: 检查**

Run: `uv run ruff check coreman tests migrations && uv run ruff format --check coreman tests migrations && uv run mypy coreman`
Expected: 无报错。

Run: `uv run pytest tests/unit/test_settings_schema.py tests/unit/test_runtime_capacity.py tests/unit/test_runtime_accounts.py tests/unit/test_assistant_records.py tests/integration/test_auto_switch_schema.py tests/integration/test_auto_switch_plan.py tests/integration/test_auto_switch_events.py tests/integration/test_auto_switch_observe.py tests/integration/test_rate_limit_switch.py tests/integration/test_migrations.py tests/api/test_auto_switch_events.py tests/api/test_settings.py tests/api/test_bots_extra.py -q`
Expected: 全部 PASS。

Run: `git diff --stat HEAD -- docs CHANGELOG.md | tail -1`，再人工看一遍这三个文件新增的内容里没有公司名、内部域名、真实账号、IP、本机绝对路径。

- [ ] **Step 5: Commit**

```bash
git add CHANGELOG.md docs/features/runtime-auto-switch.md docs/admin-cli.md
```

提交主题：`docs: 自动切换的决定与记录（第 2a 期）的说明和更新日志`

---

## Self-Review

- 规格 §5 余量判断 → 任务 4；候选分层与过滤 → 任务 5；范围开关（每位员工、全平台）→ 任务 1～3。§10「自动切换记录」→ 任务 1（表）、6（接口与命令；页面在第 6 期）。阶段说明 2a 的六项：设置 → 任务 1～3；余量 → 4；`plan_switch` 与 `runtime_node_links` → 5；记录、接口、命令 → 6；只记录的钩子 → 7；卡片目标 → 8。
- 「默认档位下只有卡片目标变了」由任务 7 的 `test_default_mode_records_the_plan_and_changes_nothing_else`（额度表、切换卡、绑定都不变）和任务 8 的三个用例钉住；`off` 档位不记录由 `test_mode_off_records_nothing` 钉住。
- 名称一致：`auto_switch.mode` / `setting_of` / `plan_switch` / `Candidate` / `Origin` / `origin_of` / `record` / `observe` / `card_target`；`capacity.capacity` / `of_account` / `Capacity`；`accounts.active_seat`；`node_links.record` / `shared_with`；`standard_bind_error(..., lock=)`。任务 6、7、8 用到的签名与任务 5、6 的 Produces 一致。
- 第 2b 期会改掉的本期行为（写给 2b 的执行者，也在那份计划里重复）：档位 `on` 时不再只记录（`test_mode_on_still_only_records_in_this_version` 到时删除）；`Candidate` 多一个 `until` 字段，`plan_switch` 多一个 `exhausted` 参数。
