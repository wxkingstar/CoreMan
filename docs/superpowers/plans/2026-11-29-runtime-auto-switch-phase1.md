# 运行时全自动切换 · 第 1 期（额度按账号记）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 额度按登录的账号记：每条额度上报写到它所属席位的账号上，实例上的额度列改为「当前席位账号」的投影；换席位后所有显示账号和额度的地方一起变；备用席位也能读到额度。

**Architecture:** 新表 `runtime_accounts`（主键：AI 类型 + 账号）存两个窗口的用量、已知用完的恢复时间。`save_quota` 把上报解析成「节点 + AI + 席位 → 账号」后写账号行，再把账号行投到所有当前席位是这个账号的实例上（代替原来按账号字符串找同伴的做法）；上报实例自己照旧直接合并，单席位节点的行为不变。换席位时在同一事务里把实例额度列换成新账号的投影，不再存取 `relay_servers.seat_quotas` 快照。节点新增按席位读额度（Codex 定时读所有已登录席位，Claude 按需发一次最小请求），用能力标志 `seat_quota_probe_v1` 声明。读实例额度列的地方（聊天里的额度表、换运行时弹框、`pick_idle_server`、业务系统任务等额度、告警）都不改。

**Tech Stack:** Python 3.12 + SQLAlchemy（异步）+ Alembic + FastAPI + pytest；运行时守护进程（`runtime_daemon/`，纯 Python）；Vue 3 + TypeScript + vitest；PostgreSQL。

**Spec:** `docs/superpowers/specs/2026-11-28-runtime-auto-switch.md`（§4「额度按账号记」，§2 问题 16～19，§12 第 1 期）。阶段决定见 `.superpowers/auto-switch/phase-1-brief.md`；两者不一致时以后者为准。

## Global Constraints

- 这是公开仓库。代码、注释、测试、文档、提交信息里不出现任何公司名、内部域名、内部机器名或机器人名、真实账号、IP 地址、本机绝对路径。示例一律用 `example.com`、`demo-bot`、`node-1`。
- 只做本计划列出的改动，不顺手改相邻代码、注释、格式。
- 注释和面向用户的文字用中文，写法跟周围代码一致；`CHANGELOG.md` 的 `[Unreleased]` 条目用英文，跟相邻条目一致。
- 分支 `feat/runtime-auto-switch-p1` 已检出。不切分支、不 push、不 rebase、不碰 `git stash`、不开 PR。
- 每次跑测试前，先按 `.superpowers/auto-switch/context.md` 的「Running checks」设置环境变量：`TEST_DATABASE_URL`、`PYTEST_XDIST_WORKER=asw`、`COREMAN_CONFIG_DIR`，三个都要（不设 `COREMAN_CONFIG_DIR` 时命令行测试会连到真实服务器）。然后 `uv run pytest <测试文件> -q`。不要加 `-n`，不要跑整个测试集（约 25 分钟，CI 会跑），只跑每个任务列出的文件。
- 静态检查：`uv run ruff check <改过的 Python 文件>`、`uv run ruff format --check <改过的 Python 文件>`、`uv run mypy coreman`。
- 前端（`web/`）：`cd web && npx vitest run <spec 文件> && npx eslint <改过的文件>`，再 `cd ..`。`web/node_modules` 不存在时先在 `web/` 下执行一次 `npm ci`。
- 迁移只增不减，开头保留 `op.execute("SET LOCAL lock_timeout = '5s'")`，上一个版本的代码不读新表也能跑。建迁移前先执行 `ls migrations/versions | tail -3` 和 `git ls-tree --name-only origin/main migrations/versions/ | tail -3`，本计划按最新是 `0139` 写；编号已被占用时顺延，并同步改 `revision` / `down_revision` 和文件名。
- 表与列（准确名称）：表 `runtime_accounts`，主键 `(provider, account)`；列 `plan_type`、`five_hour_used_pct`、`five_hour_resets_at`、`five_hour_observed_at`、`seven_day_used_pct`、`seven_day_resets_at`、`seven_day_observed_at`、`probed_at`、`observation`（JSONB，结构同 `relay_servers.quota_observation`）、`exhausted_until`、`last_limit_hit_at`、`updated_at`。`account` 是记额度用的键：Claude、Codex 是小写邮箱（`casefold`）；OpenCode 节点只报服务商名，键按席位区分，写成 `<节点报的服务商名>#<节点 id>:<席位 id>`（整体小写），每个 OpenCode 席位是一个独立的账号。给人看的账号（界面、接口的 `account`、命令行）不带节点和席位：Claude、Codex 是小写邮箱，OpenCode 仍是节点报的服务商名。
- `relay_servers.seat_quotas` 这一列保留、不再写入（移除席位时照旧删掉对应的键）；接口继续返回它。
- 节点侧的能力标志：`seat_quota_probe_v1`（Claude、Codex 声明为 `True`，OpenCode 为 `False`）。节点操作名：`seat-quota-probe`（参数 `seat_id`）。平台对没有声明的节点不发这个操作；不带 `seat_id` 的额度上报一律按当前席位处理。
- 数值约定：撞限后「是哪个窗口用完了」按用量 ≥ 90% 判断；看不出来时 30 分钟后再试。
- 加锁顺序（所有事务一致）：账号行（多行时按账号排序）→ 实例行（按 id）。不要在已经持有实例行锁之后再去锁账号行。
- 本期没有新的平台设置，也没有新的服务端文案键。
- 提交：用 Write 工具把提交说明写进 `.superpowers/auto-switch/commit-msg.txt`（已被 `.gitignore` 忽略），共三行——第一行是任务给出的主题，第二行空，第三行 `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`——再执行 `git commit -F .superpowers/auto-switch/commit-msg.txt`。`git add` 只按路径加自己改过的文件，不用 `git add -A` / `git add .`。
- 计划里的行号可能过时：按引用的原文定位代码。已有用例只因为断言了本任务有意改掉的行为而失败时，改那一处断言并在汇报里列出；其它失败要查原因，不改断言。

## Planner rulings

规格和阶段说明都没定、由本计划决定的地方：

1. `runtime_accounts` 比阶段说明多两列：`observation`（与实例的 `quota_observation` 同结构）和 `probed_at`（对应 `rate_limit_probed_at`）。没有它们就无法把账号行原样投到实例上（管理台读 `quota_observation.windows` 判断新鲜度）。
2. 上报实例自己（上报的是它的当前席位时）仍按原逻辑直接合并到自己的列上，只有别的同账号实例走投影。这样单席位节点、没报账号的旧节点行为逐字不变，读失败 / 没数据这类只关一台节点的结果也仍只记在这台上。
3. 不在迁移里回填数据，改为用到时再接上：账号行第一次写入时从上报实例现有的额度接着算；换席位时把实例上现有的额度留给旧席位的账号；新席位账号没有观测、但旧版给它存过快照时先用快照；席位清单里没有账号记录的席位显示实例额度（当前席位）或旧快照（其它席位）。
4. 同一邮箱两个工作区 / 套餐的情况沿用现有规则：投影时跳过自己记录的套餐与账号行不同的实例。这种账号的账号行会跟着最后一次上报变，是已知局限。
5. `exhausted_until` 只由撞限写入（阶段说明第 4 条），不因为窗口读到 100% 就写。清除条件取保守的：两个窗口都有数、都低于 90%、且都是撞限之后观测到的才清；只有一个窗口有数的账号等它自己过期。
6. 换席位时新席位的账号取切换前席位清单里它自己那一项，清单里没有才用切换结果里的：没升级到第 0 期的节点在切换结果里给的仍是旧账号。
7. Claude 按席位读额度由守护进程直接跑一次 `claude -p`（不经驱动），窗口随操作结果返回，由平台按账号保存；助理专用实例也接这个操作；接口记审计 `runtime.seat_quota_probe`。
8. 换席位时平台把节点能力里顶层的 `plan_type` / `account_verified` 去掉（它们是旧席位的），实例视图的 `plan_type` 先取账号额度里的、没有再取节点报的；实例视图的 `account` 是给人看的账号（邮箱小写；OpenCode 是服务商名）。
9. Codex 定时读备用席位时，读不到不上报失败。
10. OpenCode 的账号键按席位区分（主控方裁定，见 Global Constraints）：`seat_ref` 返回的 `SeatRef` 多一项 `name`（给人看的账号），键只用于 `runtime_accounts` 和键之间的比较。节点没报服务商名（未登录）的 OpenCode 席位解析不出账号；不报席位清单的旧节点按 `default` 席位算。

---

## File Structure

| 文件 | 任务 | 改什么 |
|---|---|---|
| `migrations/versions/0140_runtime_accounts.py` | 1 | 新表 |
| `coreman/core/db/models/relay.py`、`coreman/core/db/models/__init__.py` | 1 | `RuntimeAccount` 模型 |
| `tests/conftest.py` | 1 | 用例之间清空新表 |
| `coreman/core/relay/accounts.py`（新） | 1～5 | 席位 → 账号、账号行的读写与投影、撞限、换席位、席位额度视图 |
| `coreman/core/relay/quota.py` | 2、3 | `save_quota` 写账号行并投影 |
| `coreman/runtime/worker/chat/finalize.py`、`coreman/runtime/worker/cron_handler.py` | 3 | 撞限记到账号上 |
| `coreman/api/routers/runtime_seats.py` | 4、5、7 | 换席位投影、席位带额度、读额度接口 |
| `coreman/api/routers/relay_servers.py`、`coreman/api/routers/runtime_nodes.py` | 5 | 实例视图加账号与套餐、节点列表的席位带额度 |
| `coreman/admin_cli/runtimes.py` | 5、7 | `runtimes seats` 显示额度、`runtimes seat-probe` |
| `runtime_daemon/agent.py`、`runtime_daemon/daemon.py`、`runtime_daemon/README.md` | 6 | 按席位读额度、能力标志 |
| `coreman/core/relay/seat_probe.py`（新）、`coreman/core/relay/agent_client.py`、`coreman/api/routers/runtime_protocol.py` | 7 | 平台侧读席位额度 |
| `web/src/api/runtimeNodes.ts`、`web/src/api/types.ts`、`web/src/components/RuntimeSeatsDialog.vue`、`web/src/i18n/{zh,en,ja}.ts` | 8 | 席位弹框 |
| `CHANGELOG.md`、`docs/features/runtime-auto-switch.md`（新）、`docs/features/runtime-seats.md`、`docs/admin-cli.md` | 9 | 文档 |

测试文件：`tests/unit/test_runtime_accounts.py`（新）、`tests/api/test_runtime_accounts.py`（新）、`tests/api/test_runtime_seats.py`、`tests/api/test_admin_cli_runtimes.py`、`tests/integration/test_rate_limit_switch.py`、`tests/integration/test_cron_handler.py`、`tests/unit/test_runtime_seats.py`、`tests/unit/test_runtime_daemon_health.py`、`tests/unit/test_runtime_daemon_assistant.py`、`web/tests/RuntimeSeatsDialog.spec.ts`。

---

### Task 1: 账号额度表与「席位 → 账号」解析

额度属于账号，但现在没有地方按账号存。先建表、模型，再加一个把「节点 + AI + 席位」解析成账号的函数；这一步不改任何现有行为。

**Files:**
- Create: `migrations/versions/0140_runtime_accounts.py`
- Modify: `coreman/core/db/models/relay.py`（文件末尾）
- Modify: `coreman/core/db/models/__init__.py`
- Modify: `tests/conftest.py`（`BUSINESS_TABLES`）
- Create: `coreman/core/relay/accounts.py`
- Test: `tests/unit/test_runtime_accounts.py`（新）、`tests/api/test_runtime_accounts.py`（新）

**Interfaces:**
- Produces: 模型 `coreman.core.db.models.RuntimeAccount`（表 `runtime_accounts`，列见 Global Constraints）。
- Produces: `coreman.core.relay.accounts.SeatRef(account: str, active: bool, name: str)`（冻结的 dataclass）；`seat_ref(node: RuntimeNode | None, provider: str, seat_id: str | None) -> SeatRef`。`account` 是记额度用的键（解析不出为空串），只用来查 `runtime_accounts` 和互相比较；`name` 是给人看的账号；`active` 表示这个席位是不是节点上的当前席位。Claude、Codex 的 `account` 与 `name` 都是小写邮箱；OpenCode 的 `account` 是 `<服务商名>#<节点 id>:<席位 id>`（小写），`name` 是节点报的服务商名原文。后面的任务凡是要显示账号都用 `name`，不用 `account`。

- [ ] **Step 1: 写失败的测试（解析）**

新建 `tests/unit/test_runtime_accounts.py`：

```python
"""席位 → 账号的解析：额度按账号记，平台靠它知道一条上报属于哪个账号。"""

from types import SimpleNamespace

import pytest

from coreman.core.relay.accounts import SeatRef, seat_ref

SEAT = "aaaaaaaaaaaa"


def node(cap: dict, *, provider: str = "claude", node_id: str = "node-1") -> SimpleNamespace:
    return SimpleNamespace(id=node_id, capabilities={provider: cap})


SEATS = {
    "account": "A@Example.com",
    "seats": [
        {"id": "default", "account": "A@Example.com", "active": True},
        {"id": SEAT, "account": " b@example.com ", "active": False},
    ],
}


@pytest.mark.parametrize(
    "cap,seat_id,expected",
    [
        # 不带席位号（旧节点的上报）与当前席位：当前席位的账号，小写。
        (SEATS, None, SeatRef("a@example.com", True, "a@example.com")),
        (SEATS, "default", SeatRef("a@example.com", True, "a@example.com")),
        # 备用席位：它自己的账号，不是当前席位。
        (SEATS, SEAT, SeatRef("b@example.com", False, "b@example.com")),
        # 清单里没有的席位（已移除）：解析不出账号。
        (SEATS, "bbbbbbbbbbbb", SeatRef("", False, "")),
        # 旧节点不报席位清单：只有一个席位，账号取顶层那一项。
        (
            {"account": "Solo@Example.com"},
            None,
            SeatRef("solo@example.com", True, "solo@example.com"),
        ),
        (
            {"account": "Solo@Example.com"},
            "default",
            SeatRef("solo@example.com", True, "solo@example.com"),
        ),
        # 连账号都没报。
        ({}, None, SeatRef("", True, "")),
    ],
)
def test_seat_ref_resolves_the_account_of_a_seat(cap, seat_id, expected):
    assert seat_ref(node(cap), "claude", seat_id) == expected


def test_seat_ref_without_a_node_or_provider_entry():
    assert seat_ref(None, "claude", None) == SeatRef("", True, "")
    assert seat_ref(node(SEATS), "codex", SEAT) == SeatRef("", True, "")
    assert seat_ref(None, "opencode", None) == SeatRef("", True, "")


OPENCODE = {
    "account": "OpenCode-Go",
    "seats": [
        {"id": "default", "account": "OpenCode-Go", "active": True},
        {"id": SEAT, "account": "OpenCode-Go", "active": False},
        {"id": "cccccccccccc", "account": "", "active": False},
    ],
}


def test_opencode_seats_are_separate_accounts_that_show_the_same_provider_name():
    """OpenCode 只报服务商名，同名的席位各用各的 API Key：键按节点和席位区分，给人看的不变。"""
    one = node(OPENCODE, provider="opencode", node_id="node-1")
    other = node(OPENCODE, provider="opencode", node_id="node-2")
    default = seat_ref(one, "opencode", "default")
    standby = seat_ref(one, "opencode", SEAT)
    elsewhere = seat_ref(other, "opencode", "default")
    assert default == SeatRef("opencode-go#node-1:default", True, "OpenCode-Go")
    assert standby == SeatRef(f"opencode-go#node-1:{SEAT}", False, "OpenCode-Go")
    assert elsewhere == SeatRef("opencode-go#node-2:default", True, "OpenCode-Go")
    # 同一台节点的两个席位、两台节点上的同名席位：三个不同的键，显示的是同一个名字。
    assert len({default.account, standby.account, elsewhere.account}) == 3
    assert {default.name, standby.name, elsewhere.name} == {"OpenCode-Go"}
    # 不带席位号按当前席位算，和点名当前席位是同一个键。
    assert seat_ref(one, "opencode", None) == default
    # 没登录（没报服务商名）的席位解析不出账号。
    assert seat_ref(one, "opencode", "cccccccccccc") == SeatRef("", False, "")
    # 旧节点不报席位清单：只有默认席位。
    legacy = node({"account": "opencode-go"}, provider="opencode", node_id="node-3")
    assert seat_ref(legacy, "opencode", None) == SeatRef(
        "opencode-go#node-3:default", True, "opencode-go"
    )
```

- [ ] **Step 2: 写失败的测试（表）**

新建 `tests/api/test_runtime_accounts.py`：

```python
"""额度按账号记：上报写账号行，再投到当前席位是这个账号的实例上。"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RuntimeAccount


async def account(session: AsyncSession, name: str) -> RuntimeAccount | None:
    return await session.get(RuntimeAccount, ("codex", name), populate_existing=True)


async def account_keys(session: AsyncSession) -> set[tuple[str, str]]:
    return {(r.provider, r.account) for r in await session.scalars(select(RuntimeAccount))}


async def test_account_row_is_keyed_by_provider_and_account(db_session):
    db_session.add(RuntimeAccount(provider="codex", account="a@example.com"))
    db_session.add(RuntimeAccount(provider="claude", account="a@example.com"))
    await db_session.flush()
    row = await account(db_session, "a@example.com")
    assert row is not None and row.updated_at is not None
    assert row.observation is None and row.exhausted_until is None
    assert await account_keys(db_session) == {
        ("codex", "a@example.com"),
        ("claude", "a@example.com"),
    }
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_runtime_accounts.py tests/api/test_runtime_accounts.py -q`
Expected: 两个文件都在收集阶段报错（`ModuleNotFoundError: coreman.core.relay.accounts`；`ImportError: cannot import name 'RuntimeAccount'`）。

- [ ] **Step 4: 迁移**

先确认编号：`ls migrations/versions | tail -3` 与 `git ls-tree --name-only origin/main migrations/versions/ | tail -3` 的最后一个都应是 `0139_chat_session_lineage.py`。新建 `migrations/versions/0140_runtime_accounts.py`：

```python
"""`runtime_accounts`: usage quota kept per signed-in account (provider + account).

Quota belongs to the account a seat is signed in to, not to the runtime instance: the same account
on another node, or on a standby seat, shares one row. `relay_servers.rate_limit_*` and
`quota_observation` stay and become a projection of the active seat's account. Rows are created
on the first quota report or limit hit; nothing is backfilled here. Additive only: the previous
version never reads the table.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0140"
down_revision = "0139"
branch_labels = None
depends_on = None


def _time(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "runtime_accounts",
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("account", sa.Text(), nullable=False),
        sa.Column("plan_type", sa.Text(), nullable=True),
        sa.Column("five_hour_used_pct", sa.Numeric(5, 2), nullable=True),
        _time("five_hour_resets_at"),
        _time("five_hour_observed_at"),
        sa.Column("seven_day_used_pct", sa.Numeric(5, 2), nullable=True),
        _time("seven_day_resets_at"),
        _time("seven_day_observed_at"),
        _time("probed_at"),
        sa.Column("observation", postgresql.JSONB(), nullable=True),
        _time("exhausted_until"),
        _time("last_limit_hit_at"),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.PrimaryKeyConstraint("provider", "account"),
    )


def downgrade() -> None:
    op.drop_table("runtime_accounts")
```

- [ ] **Step 5: 模型**

`coreman/core/db/models/relay.py` 文件末尾（`ModelCatalog` 之后）追加：

```python
class RuntimeAccount(Base):
    """运行时账号的额度。额度属于席位登录的账号，不属于实例或席位：同一个账号在别的节点、
    在备用席位上都是这一行。实例上的 rate_limit_* / quota_observation 是当前席位账号的投影。

    `account` 是小写邮箱；OpenCode 没有邮箱，按席位区分（`服务商名#节点 id:席位 id`，见
    core/relay/accounts.py 的 seat_ref）。两个窗口的数值与实例列同一口径；
    `observation` 与 `relay_servers.quota_observation` 同结构，`probed_at` 对应
    `rate_limit_probed_at`。`exhausted_until` 是已知用完时预计恢复的时间，过了就不算用完。
    """

    __tablename__ = "runtime_accounts"
    __table_args__ = (PrimaryKeyConstraint("provider", "account"),)
    provider: Mapped[str] = mapped_column(Text)
    account: Mapped[str] = mapped_column(Text)
    plan_type: Mapped[str | None] = mapped_column(Text)
    five_hour_used_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    five_hour_resets_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    five_hour_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    seven_day_used_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    seven_day_resets_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    seven_day_observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    probed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    observation: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    exhausted_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_limit_hit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
```

（这个文件已经导入了 `PrimaryKeyConstraint`、`Numeric`、`DateTime`、`JSONB`、`Decimal`、`datetime`、`Any`、`text`、`Base`，不用加 import。）

`coreman/core/db/models/__init__.py` 里把

```python
from coreman.core.db.models.relay import (
    HEALTH_STATUSES,
    RUNTIME_ENVS,
    ModelCatalog,
    RelayServer,
)
```

改成

```python
from coreman.core.db.models.relay import (
    HEALTH_STATUSES,
    RUNTIME_ENVS,
    ModelCatalog,
    RelayServer,
    RuntimeAccount,
)
```

并在同一文件的 `__all__` 列表里 `"RelayServer",` 这一行之后加一行 `"RuntimeAccount",`。

- [ ] **Step 6: 用例之间清空新表**

`tests/conftest.py` 的 `BUSINESS_TABLES` 列表里，在 `"relay_servers",` 这一行之后加一行：

```python
    "runtime_accounts",
```

（这张表没有外键，不加的话上一条用例的账号行会留给下一条。）

- [ ] **Step 7: 席位 → 账号**

新建 `coreman/core/relay/accounts.py`：

```python
"""运行时账号：席位 → 账号的解析、账号的额度行，以及它在实例额度列上的投影。

额度属于席位登录的账号。节点在心跳的 capabilities.<AI>.seats 里上报各席位的账号，平台据此把
「节点 + AI + 席位」解析成账号，额度写在 `runtime_accounts`；实例上的 rate_limit_* 与
quota_observation 只是当前席位账号的投影，读这些列的地方不用改。

加锁顺序（所有事务一致，避免死锁）：账号行（多行时按账号排序）→ 实例行（按 id）。
"""

from __future__ import annotations

from dataclasses import dataclass

from coreman.core.db.models import RuntimeNode


@dataclass(frozen=True)
class SeatRef:
    """一个席位登录的账号。`account` 是记额度用的键（小写；读不到为空串），`active` 表示它是不是
    节点上的当前席位，`name` 是给人看的账号。

    Claude、Codex 的键就是小写邮箱，`name` 与它相同。OpenCode 节点只报服务商名，同名的几个席位
    各用各的 API Key、额度互不相干，所以键按席位区分（`服务商名#节点 id:席位 id`），`name` 仍是
    节点报的服务商名：界面、接口、命令行里只出现 `name`，不出现键。
    """

    account: str
    active: bool
    name: str


def _norm(value: object) -> str:
    return str(value or "").strip().casefold()


def seat_ref(node: RuntimeNode | None, provider: str, seat_id: str | None) -> SeatRef:
    """节点 + AI + 席位 → 账号。`seat_id` 为空（旧节点的上报不带席位号）按当前席位算；
    节点没有上报席位清单时只有一个席位，也按当前席位算。清单里找不到的席位解析不出账号。"""
    cap = ((node.capabilities or {}).get(provider) or {}) if node is not None else {}
    seats = [s for s in (cap.get("seats") or []) if isinstance(s, dict)]
    current = next((s for s in seats if s.get("active")), None)
    if current is None:
        reported, seat, active = cap.get("account"), "default", True
    elif seat_id is None or seat_id == current.get("id"):
        reported, seat, active = current.get("account"), str(current.get("id") or ""), True
    else:
        found = next((s for s in seats if s.get("id") == seat_id), None)
        reported, seat, active = (found.get("account") if found is not None else ""), seat_id, False
    key = _norm(reported)
    if provider != "opencode":
        return SeatRef(key, active, key)
    if key and node is not None:
        key = f"{key}#{node.id}:{seat}".casefold()
    return SeatRef(key, active, str(reported or "").strip())
```

- [ ] **Step 8: 跑测试确认通过，并跑迁移门禁**

Run: `uv run pytest tests/unit/test_runtime_accounts.py tests/api/test_runtime_accounts.py tests/integration/test_migrations.py tests/unit/test_migration_rules.py -q`
Expected: 全部 PASS（其中 `test_models_match_migrations` 证明模型与迁移一致）。

Run: `uv run ruff check coreman/core/relay/accounts.py coreman/core/db/models migrations/versions/0140_runtime_accounts.py tests/unit/test_runtime_accounts.py tests/api/test_runtime_accounts.py tests/conftest.py && uv run ruff format --check coreman/core/relay/accounts.py coreman/core/db/models migrations/versions/0140_runtime_accounts.py tests/unit/test_runtime_accounts.py tests/api/test_runtime_accounts.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 9: Commit**

提交说明主题：`feat(runtime): 新增按账号记额度的表与席位到账号的解析`

```bash
git add migrations/versions/0140_runtime_accounts.py coreman/core/db/models/relay.py coreman/core/db/models/__init__.py coreman/core/relay/accounts.py tests/conftest.py tests/unit/test_runtime_accounts.py tests/api/test_runtime_accounts.py
git commit -F .superpowers/auto-switch/commit-msg.txt
```

---

### Task 2: 额度上报写到账号上，再投到同账号的实例

现在 `save_quota` 把上报写到上报实例上，再按账号字符串去找「同账号的实例」各写一遍；上报必须属于当前席位，否则丢弃。改成：按上报所属席位的账号写账号行（不要求是当前席位），再把账号行投到所有当前席位是这个账号的实例上。上报实例自己（上报的是它的当前席位时）照旧直接合并，所以单席位节点、没报账号的旧节点结果不变。

**Files:**
- Modify: `coreman/core/relay/accounts.py`
- Modify: `coreman/core/relay/quota.py`（import 区、`_account`、`save_quota`、`_apply`）
- Test: `tests/api/test_runtime_accounts.py`；回归 `tests/api/test_runtime_observations.py`

**Interfaces:**
- Consumes: 任务 1 的 `RuntimeAccount`、`accounts.seat_ref`。
- Produces（`coreman.core.relay.accounts`）:
  - `QUOTA_FIELDS: tuple[str, ...]`：一份「额度状态」的六个键，就是实例上的列名 `rate_limit_5h_used_pct`、`rate_limit_5h_resets_at`、`rate_limit_7d_used_pct`、`rate_limit_7d_resets_at`、`rate_limit_probed_at`、`quota_observation`。
  - `async lock(session, provider: str, accounts: list[str]) -> dict[str, RuntimeAccount]`：取（没有就建空行）并 `FOR UPDATE` 锁住这些账号行，按账号排序；空账号跳过。
  - `relay_state(relay) -> dict[str, Any]`、`account_state(account) -> dict[str, Any]`：把实例行 / 账号行读成一份额度状态。
  - `store(account, state: Mapping[str, Any], now: datetime) -> None`：把一份额度状态写到账号行上。
  - `projection(account, *, shared_from: uuid.UUID | None) -> dict[str, Any]`：账号行投到实例列上的值。
  - `async instances_on(session, provider, account, *, among: list[uuid.UUID] | None = None) -> list[uuid.UUID]`：当前席位登录着这个账号的启用实例。
- Produces（`coreman.core.relay.quota`）: `save_quota(session, relay_id, quota)` 签名不变；`_merge(state, quota, *, now, shared_from) -> dict[str, Any] | None` 取代 `_apply`。
- 账号行的 `observation is None` 表示「这个账号还没有任何额度观测」，后面的任务都靠它判断。

- [ ] **Step 1: 写失败的测试**

把 `tests/api/test_runtime_accounts.py` 整个文件换成下面的内容（保留了任务 1 的那条用例）：

```python
"""额度按账号记：上报写账号行，再投到当前席位是这个账号的实例上。"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RuntimeAccount
from coreman.core.relay.quota import Quota, QuotaWindow, save_quota
from tests.fakes.runtime_node import add_node, add_node_relay

SEAT = "aaaaaaaaaaaa"


def caps(default: str, standby: str | None = None, *, active: str = "default") -> dict:
    seats = [{"id": "default", "account": default, "login": "ready"}]
    if standby is not None:
        seats.append({"id": SEAT, "account": standby, "login": "ready"})
    seats = [{**s, "active": s["id"] == active} for s in seats]
    current = next(s for s in seats if s["active"])
    return {
        "codex": {
            "installed": True,
            "login": "ready",
            "account": current["account"],
            "seat_switch_v1": True,
            "seats": seats,
        }
    }


async def relay_on(session: AsyncSession, name: str, capabilities: dict):
    node = await add_node(session, name=name, capabilities=capabilities)
    return await add_node_relay(session, node=node, provider="codex")


async def account(session: AsyncSession, name: str) -> RuntimeAccount | None:
    return await session.get(RuntimeAccount, ("codex", name), populate_existing=True)


async def account_keys(session: AsyncSession) -> set[tuple[str, str]]:
    return {(r.provider, r.account) for r in await session.scalars(select(RuntimeAccount))}


async def test_account_row_is_keyed_by_provider_and_account(db_session):
    db_session.add(RuntimeAccount(provider="codex", account="a@example.com"))
    db_session.add(RuntimeAccount(provider="claude", account="a@example.com"))
    await db_session.flush()
    row = await account(db_session, "a@example.com")
    assert row is not None and row.updated_at is not None
    assert row.observation is None and row.exhausted_until is None
    assert await account_keys(db_session) == {
        ("codex", "a@example.com"),
        ("claude", "a@example.com"),
    }


async def test_single_seat_report_fills_the_instance_as_before_and_the_account_row(db_session):
    relay = await relay_on(db_session, "a", caps("Solo@Example.com"))
    now = datetime.now(UTC)
    reset = now + timedelta(hours=3)
    await save_quota(
        db_session,
        relay.id,
        Quota(
            plan_type="pro",
            observed_at=now,
            five_hour=QuotaWindow(used_percentage=41, resets_at=reset),
            seven_day=QuotaWindow(used_percentage=12),
        ),
    )
    await db_session.refresh(relay)
    assert (relay.rate_limit_5h_used_pct, relay.rate_limit_7d_used_pct) == (41, 12)
    assert relay.rate_limit_5h_resets_at == reset and relay.rate_limit_probed_at == now
    assert relay.quota_observation["read_status"] == "observed"
    assert relay.quota_observation["shared_from"] is None
    row = await account(db_session, "solo@example.com")
    assert row is not None and row.plan_type == "pro"
    assert (row.five_hour_used_pct, row.seven_day_used_pct) == (41, 12)
    assert row.five_hour_resets_at == reset
    assert row.five_hour_observed_at == now and row.seven_day_observed_at == now
    assert row.probed_at == now and row.exhausted_until is None


async def test_report_without_a_known_account_only_updates_the_instance(db_session):
    relay = await add_node_relay(db_session, provider="codex")
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=23)))
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == 23
    assert await account_keys(db_session) == set()


async def test_two_nodes_on_the_same_account_show_the_same_numbers(db_session):
    a = await relay_on(db_session, "a", caps("Ops@Example.com"))
    b = await relay_on(db_session, "b", caps("ops@example.com"))
    other = await relay_on(db_session, "c", caps("dev@example.com"))
    now = datetime.now(UTC)
    await save_quota(
        db_session,
        a.id,
        Quota(
            observed_at=now,
            five_hour=QuotaWindow(used_percentage=41),
            seven_day=QuotaWindow(used_percentage=12),
        ),
    )
    await save_quota(
        db_session,
        b.id,
        Quota(observed_at=now + timedelta(seconds=5), seven_day=QuotaWindow(used_percentage=13)),
    )
    for relay in (a, b, other):
        await db_session.refresh(relay)
    # 第二次上报只带 7 天窗口：两台都是 7 天 13%，5 小时那一列按「这次没给」一起清掉。
    assert (a.rate_limit_5h_used_pct, a.rate_limit_7d_used_pct) == (None, 13)
    assert (b.rate_limit_5h_used_pct, b.rate_limit_7d_used_pct) == (None, 13)
    assert a.quota_observation["windows"] == b.quota_observation["windows"]
    assert a.quota_observation["shared_from"] == str(b.id)
    assert b.quota_observation["shared_from"] is None
    assert other.rate_limit_7d_used_pct is None
    assert await account_keys(db_session) == {("codex", "ops@example.com")}


async def test_standby_seat_report_updates_its_account_not_the_reporting_instance(db_session):
    a = await relay_on(db_session, "a", caps("a@example.com", "b@example.com"))
    b = await relay_on(db_session, "b", caps("b@example.com"))
    await save_quota(db_session, a.id, Quota(seven_day=QuotaWindow(used_percentage=7)))
    await save_quota(
        db_session, a.id, Quota(seat_id=SEAT, seven_day=QuotaWindow(used_percentage=88))
    )
    await db_session.refresh(a)
    await db_session.refresh(b)
    # 上报节点的当前席位是另一个账号：它的实例不动；当前席位是这个账号的别的节点跟着变。
    assert a.rate_limit_7d_used_pct == 7
    assert b.rate_limit_7d_used_pct == 88 and b.quota_observation["shared_from"] == str(a.id)
    row = await account(db_session, "b@example.com")
    assert row is not None and row.seven_day_used_pct == 88


async def test_first_report_after_upgrade_continues_from_the_instance_numbers(db_session):
    relay = await relay_on(db_session, "a", caps("a@example.com"))
    older = datetime.now(UTC) - timedelta(hours=1)
    relay.rate_limit_5h_used_pct, relay.rate_limit_probed_at = Decimal("30"), older
    await db_session.flush()
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=9)))
    row = await account(db_session, "a@example.com")
    assert row is not None and row.seven_day_used_pct == 9
    # 实例上原有的 5 小时数值作为历史留在账号行里，不是从空白开始。
    assert row.observation["windows"]["five_hour"]["used_percentage"] == 30
    assert row.observation["windows"]["five_hour"]["status"] == "not_provided"


async def test_failed_read_stays_on_the_reporting_instance(db_session):
    a = await relay_on(db_session, "a", caps("ops@example.com"))
    b = await relay_on(db_session, "b", caps("ops@example.com"))
    await save_quota(db_session, b.id, Quota(seven_day=QuotaWindow(used_percentage=30)))
    await save_quota(db_session, a.id, Quota(read_status="error", error_code="probe_failed"))
    await db_session.refresh(a)
    await db_session.refresh(b)
    assert a.quota_observation["read_status"] == "error" and a.rate_limit_7d_used_pct == 30
    assert b.quota_observation["read_status"] == "observed"
    row = await account(db_session, "ops@example.com")
    assert row is not None and row.observation["read_status"] == "observed"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/api/test_runtime_accounts.py -q`
Expected: `test_single_seat_report_fills_the_instance_as_before_and_the_account_row`、`test_two_nodes_on_the_same_account_show_the_same_numbers`、`test_standby_seat_report_updates_its_account_not_the_reporting_instance`、`test_first_report_after_upgrade_continues_from_the_instance_numbers`、`test_failed_read_stays_on_the_reporting_instance` 五条 FAIL（账号行不存在；备用席位的上报被丢弃）。`test_account_row_is_keyed_by_provider_and_account` 与 `test_report_without_a_known_account_only_updates_the_instance` PASS——后一条是回归保护，改动前后都应通过。

- [ ] **Step 3: 账号行的读写与投影**

`coreman/core/relay/accounts.py`：import 区改成

```python
from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RelayServer, RuntimeAccount, RuntimeNode
```

在 import 区之后、`class SeatRef` 之前加：

```python
# 一份额度状态的六项，键名就是实例上的列名：账号行与实例行用同一套规则合并上报。
QUOTA_FIELDS = (
    "rate_limit_5h_used_pct",
    "rate_limit_5h_resets_at",
    "rate_limit_7d_used_pct",
    "rate_limit_7d_resets_at",
    "rate_limit_probed_at",
    "quota_observation",
)
```

在文件末尾（`seat_ref` 之后）追加：

```python
async def lock(
    session: AsyncSession, provider: str, accounts: list[str]
) -> dict[str, RuntimeAccount]:
    """取（没有就建空行）并锁住这些账号的额度行；按账号排序加锁。空账号跳过。"""
    names = sorted({a for a in accounts if a})
    for name in names:
        await session.execute(
            insert(RuntimeAccount).values(provider=provider, account=name).on_conflict_do_nothing()
        )
    if not names:
        return {}
    rows = await session.scalars(
        select(RuntimeAccount)
        .where(RuntimeAccount.provider == provider, RuntimeAccount.account.in_(names))
        .order_by(RuntimeAccount.account)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {row.account: row for row in rows}


def relay_state(relay: RelayServer) -> dict[str, Any]:
    return {field: getattr(relay, field) for field in QUOTA_FIELDS}


def account_state(account: RuntimeAccount) -> dict[str, Any]:
    return {
        "rate_limit_5h_used_pct": account.five_hour_used_pct,
        "rate_limit_5h_resets_at": account.five_hour_resets_at,
        "rate_limit_7d_used_pct": account.seven_day_used_pct,
        "rate_limit_7d_resets_at": account.seven_day_resets_at,
        "rate_limit_probed_at": account.probed_at,
        "quota_observation": account.observation,
    }


def _decimal(value: Any) -> Decimal | None:
    return Decimal(str(value)) if value is not None else None


def _window_time(observation: Mapping[str, Any], name: str) -> datetime | None:
    try:
        return datetime.fromisoformat(
            str(((observation.get("windows") or {}).get(name) or {})["observed_at"])
        )
    except (KeyError, TypeError, ValueError):
        return None


def store(account: RuntimeAccount, state: Mapping[str, Any], now: datetime) -> None:
    """把一份额度状态写到账号行上。"""
    observation = dict(state.get("quota_observation") or {})
    observation["shared_from"] = None
    account.five_hour_used_pct = _decimal(state.get("rate_limit_5h_used_pct"))
    account.five_hour_resets_at = state.get("rate_limit_5h_resets_at")
    account.seven_day_used_pct = _decimal(state.get("rate_limit_7d_used_pct"))
    account.seven_day_resets_at = state.get("rate_limit_7d_resets_at")
    account.five_hour_observed_at = (
        _window_time(observation, "five_hour") if account.five_hour_used_pct is not None else None
    )
    account.seven_day_observed_at = (
        _window_time(observation, "seven_day") if account.seven_day_used_pct is not None else None
    )
    account.probed_at = state.get("rate_limit_probed_at")
    account.observation = observation
    account.plan_type = observation.get("plan_type")
    account.updated_at = now


def projection(account: RuntimeAccount, *, shared_from: uuid.UUID | None) -> dict[str, Any]:
    """账号行投到实例额度列上的值。`shared_from` 是带来这次数值的实例（自己上报的为空）。"""
    state = account_state(account)
    if account.observation is not None:
        state["quota_observation"] = {
            **account.observation,
            "shared_from": str(shared_from) if shared_from else None,
        }
    return state


async def instances_on(
    session: AsyncSession, provider: str, account: str, *, among: list[uuid.UUID] | None = None
) -> list[uuid.UUID]:
    """当前席位登录着这个账号的启用实例。给了 `among` 时只在这些实例里按库里最新的节点状态重查
    （拿到实例锁之后用：并发的换席位以锁内看到的为准）。"""
    stmt = (
        select(RelayServer.id, RuntimeNode)
        .join(RuntimeNode, RuntimeNode.id == RelayServer.runtime_node_id)
        .where(
            RelayServer.model_provider == provider,
            RelayServer.is_active.is_(True),
            RuntimeNode.is_active.is_(True),
        )
        .execution_options(populate_existing=True)
    )
    if among is not None:
        stmt = stmt.where(RelayServer.id.in_(among))
    rows = await session.execute(stmt)
    return [rid for rid, node in rows if seat_ref(node, provider, None).account == account]
```

- [ ] **Step 4: `save_quota` 改为写账号行并投影**

`coreman/core/relay/quota.py`。

(a) import 区：在 `import uuid` 之后加一行 `from collections.abc import Mapping`；把

```python
from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.relay.observations import matches_active_seat
```

改成

```python
from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.relay import accounts
```

(b) 删掉整个 `_account` 函数（从 `def _account(node: RuntimeNode | None, provider: str) -> str:` 到它的 `return str(account or "").strip().casefold()`，连同后面的空行）。`_older_node_observation` 与 `_shareable` 不动。

(c) 把从 `async def save_quota(` 开始到文件末尾的全部内容（原来的 `save_quota` 和 `_apply`）换成：

```python
async def save_quota(session: AsyncSession, relay_id: uuid.UUID, quota: Quota) -> None:
    """A failed/empty read never repaints old quota as fresh. Each window owns its time.

    额度属于账号：上报按它所属席位的账号写进 `runtime_accounts`（不要求是当前席位），再把账号行
    投到所有当前席位是这个账号的实例上，管理台上同账号的几行额度同时变。上报实例自己（上报的是
    它的当前席位时）照旧直接按自己的记录合并，读失败、没数据这类只关这台节点的结果也只记在它上面。
    解析不出账号（旧节点没报账号）时只写上报实例，和以前一样。
    """
    origin = await session.get(RelayServer, relay_id)
    if origin is None:
        return
    provider = origin.model_provider
    node = (
        await session.get(RuntimeNode, origin.runtime_node_id, populate_existing=True)
        if origin.runtime_node_id
        else None
    )
    ref = accounts.seat_ref(node, provider, quota.seat_id)
    # 加锁顺序：账号行 → 实例行（按 id）。能解析出账号就先锁账号行，哪怕这次不写它：同一事务
    # 里稍后记撞限（note_limit_hit）也要这把锁，先拿实例锁再拿它会和别的上报互相等。
    account = (await accounts.lock(session, provider, [ref.account])).get(ref.account)
    sharing = account is not None and _shareable(quota)
    peers = await accounts.instances_on(session, provider, ref.account) if sharing else []
    wanted = {*peers, *([relay_id] if ref.active else [])}
    locked = {
        r.id: r
        for r in await session.scalars(
            select(RelayServer)
            .where(RelayServer.id.in_(wanted))
            .order_by(RelayServer.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    # 拿到实例锁之后按库里最新的节点状态再认一次：和换席位并发时，以锁内看到的当前席位为准。
    if node is not None:
        await session.refresh(node)
    ref = accounts.seat_ref(node, provider, quota.seat_id)
    now = datetime.now(UTC)
    relay = locked.get(relay_id) if ref.active else None
    before: dict[str, Any] | None = None
    if relay is not None:
        before = accounts.relay_state(relay)
        values = _merge(before, quota, now=now, shared_from=None)
        if values is not None:
            await session.execute(
                update(RelayServer).where(RelayServer.id == relay_id).values(**values)
            )
    if not sharing or account is None or ref.account != account.account:
        return
    state = accounts.account_state(account)
    if account.observation is None and before is not None:
        # 账号行还没有记录（刚升级）：从上报实例现有的额度接着算，不从空白开始。
        state = dict(before)
    merged = _merge(state, quota.model_copy(update={"seat_id": None}), now=now, shared_from=None)
    if merged is None:
        return
    accounts.store(account, {**state, **merged}, now)
    await session.flush()
    for peer_id in await accounts.instances_on(session, provider, account.account, among=peers):
        peer = locked.get(peer_id)
        if peer is None or (peer_id == relay_id and relay is not None):
            continue
        plan = (peer.quota_observation or {}).get("plan_type")
        if account.plan_type and plan and plan != account.plan_type:
            continue  # 同一邮箱的另一个工作区 / 套餐，额度不通用
        await session.execute(
            update(RelayServer)
            .where(RelayServer.id == peer_id)
            .values(**accounts.projection(account, shared_from=relay_id))
        )


def _merge(
    state: Mapping[str, Any], quota: Quota, *, now: datetime, shared_from: uuid.UUID | None
) -> dict[str, Any] | None:
    """把一次上报并进一份额度状态（实例行或账号行，键名见 accounts.QUOTA_FIELDS），返回要改的
    列；这次上报比已有的旧、或时间在未来时返回 None，什么都不改。"""
    at = quota.observed_at or now
    if at > now + timedelta(seconds=30):
        return None
    previous = dict(state.get("quota_observation") or {})
    # Receipt timestamps, including legacy columns, cannot order node observations.
    if _older_node_observation(quota.observed_at, previous):
        return None
    metadata = {
        **previous,
        "observed_at": at.isoformat(),
        "node_observed_at": quota.observed_at.isoformat() if quota.observed_at else None,
        "last_attempt_at": now.isoformat(),
        "source": quota.source,
        "read_status": quota.read_status,
        "error_code": quota.error_code,
        "shared_from": str(shared_from) if shared_from else None,
    }
    if quota.plan_type is not None:
        metadata["plan_type"] = quota.plan_type
    if quota.account_verified is not None:
        metadata["account_verified"] = quota.account_verified
    windows = dict(previous.get("windows") or {})
    probed = state.get("rate_limit_probed_at")
    for key, native in (("five_hour", "5h"), ("seven_day", "7d")):
        old = state.get(f"rate_limit_{native}_used_pct")
        reset = state.get(f"rate_limit_{native}_resets_at")
        if key not in windows and old is not None:
            windows[key] = {
                "used_percentage": float(old),
                "resets_at": reset.isoformat() if reset else None,
                "observed_at": probed.isoformat() if probed else None,
                "applicability": "unknown",
                "status": "legacy",
            }
    applicability = {str(key): str(value) for key, value in quota.window_applicability.items()}
    # Plan labels and missing percentages are not upstream window policy.
    # Only explicit window_applicability can mark a window not_applicable.
    values: dict[str, Any] = {}
    successful_times = []
    for name, label in (("five_hour", "5h"), ("seven_day", "7d")):
        window = getattr(quota, name)
        used = window.used_percentage if window else None
        node_observed = (window.observed_at if window else None) or quota.observed_at
        prior = windows.get(name) or {}
        if (used is not None or applicability.get(name) == "not_applicable") and (
            _older_node_observation(node_observed, prior)
            or (node_observed is not None and node_observed > now + timedelta(seconds=30))
        ):
            continue
        if used is not None:
            observed = node_observed or now
            node_stamp = node_observed.isoformat() if node_observed else None
            legacy_stamp = observed.isoformat()
            if node_stamp is not None and node_stamp == prior.get("node_observed_at"):
                legacy_stamp = prior.get("legacy_observed_at") or legacy_stamp
            elif quota.source == "conversation" and (
                quota.observed_at is None or node_observed == quota.observed_at
            ):
                legacy_stamp = now.isoformat()
            windows[name] = {
                "used_percentage": used,
                "resets_at": window.resets_at.isoformat() if window.resets_at else None,
                "observed_at": observed.isoformat(),
                "node_observed_at": node_stamp,
                "legacy_observed_at": legacy_stamp,
                "applicability": "applicable",
                "status": "observed",
            }
            successful_times.append(observed)
            values[f"rate_limit_{label}_used_pct"] = used
            values[f"rate_limit_{label}_resets_at"] = window.resets_at
        elif applicability.get(name) == "not_applicable":
            windows[name] = {
                "used_percentage": None,
                "resets_at": None,
                "observed_at": (node_observed or now).isoformat(),
                "node_observed_at": node_observed.isoformat() if node_observed else None,
                "applicability": "not_applicable",
                "status": "not_applicable",
            }
            values[f"rate_limit_{label}_used_pct"] = None
            values[f"rate_limit_{label}_resets_at"] = None
        else:
            # Retain historical figures with their original time. Legacy
            # numeric columns are cleared on a partial successful report so
            # their shared timestamp cannot make a missing window look fresh.
            prior = dict(prior)
            prior.update(
                status="not_provided",
                applicability=applicability.get(name, prior.get("applicability", "unknown")),
            )
            windows[name] = prior
            if quota.five_hour or quota.seven_day:
                values[f"rate_limit_{label}_used_pct"] = None
                values[f"rate_limit_{label}_resets_at"] = None
    if successful_times:
        latest = max(successful_times)
        metadata["last_success_at"] = latest.isoformat()
        # Old consumers have only one timestamp. Use the oldest retained
        # numeric window, so a new weekly read cannot repaint an old 5h value.
        legacy_times = [
            datetime.fromisoformat(
                windows[name].get("legacy_observed_at") or windows[name]["observed_at"]
            )
            for name, label in (("five_hour", "5h"), ("seven_day", "7d"))
            if values.get(f"rate_limit_{label}_used_pct", state.get(f"rate_limit_{label}_used_pct"))
            is not None
            and windows.get(name, {}).get("observed_at")
        ]
        values["rate_limit_probed_at"] = min(legacy_times) if legacy_times else latest
    if not successful_times and not applicability and quota.read_status == "observed":
        metadata["read_status"] = "no_data"
    metadata["windows"] = windows
    values["quota_observation"] = metadata
    return values
```

`_merge` 的函数体就是原来 `_apply` 的函数体，只有这几处不同：读 `state` 里的键而不是 `relay` 的属性；`now` 由调用方传入；两处提前返回改成 `return None`；最后返回 `values` 而不是执行 `UPDATE`。

- [ ] **Step 5: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/api/test_runtime_accounts.py tests/api/test_runtime_observations.py tests/api/test_infra_relay.py tests/api/test_runtime_seats.py tests/unit/test_kb.py tests/integration/test_kb_runner.py -q`
Expected: 全部 PASS。`tests/api/test_runtime_observations.py` 里已有的用例（包括 `test_retired_seat_cannot_repaint_active_seat`、`test_quota_refresh_updates_runtimes_logged_into_same_account`、`test_shared_quota_skips_failed_reads_stale_values_and_other_plans`）一条都不用改。

Run: `uv run ruff check coreman/core/relay tests/api/test_runtime_accounts.py && uv run ruff format --check coreman/core/relay tests/api/test_runtime_accounts.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 6: Commit**

提交说明主题：`feat(runtime): 额度上报按席位的账号记，再投到同账号的实例`

```bash
git add coreman/core/relay/accounts.py coreman/core/relay/quota.py tests/api/test_runtime_accounts.py
git commit -F .superpowers/auto-switch/commit-msg.txt
```

---

### Task 3: 撞限记到账号上

一轮被归类为「额度中断」（第 0 期：`error_code == RATE_LIMITED_CODE`）时，给跑这一轮的席位的账号记下「已用完」和预计恢复的时间。这样 OpenCode 和只有 7 天窗口的账号也有「已用完」状态，第 2 期据此决定换不换。出任何错都不能让这一轮的收尾失败。

规则：`exhausted_until` 取「用量 ≥ 90% 的窗口里最早的未来重置时间」，没有就取现在 + 30 分钟。撞限之后的观测显示两个窗口都低于 90% 时清掉。

**Files:**
- Modify: `coreman/core/relay/accounts.py`
- Modify: `coreman/core/relay/quota.py`（`save_quota` 里加一行）
- Modify: `coreman/runtime/worker/chat/finalize.py`
- Modify: `coreman/runtime/worker/cron_handler.py`（`_finish`）
- Test: `tests/api/test_runtime_accounts.py`、`tests/integration/test_rate_limit_switch.py`、`tests/integration/test_cron_handler.py`

**Interfaces:**
- Consumes: 任务 2 的 `accounts.lock`、`accounts.seat_ref`、`save_quota`；第 0 期的 `coreman.core.chat.rate_limit.RATE_LIMITED_CODE`（值 `"rate_limited"`）。
- Produces（`coreman.core.relay.accounts`）:
  - `EXHAUSTED_PCT = Decimal("90")`、`RETRY_AFTER = timedelta(minutes=30)`。
  - `exhausted_until(account, now: datetime) -> datetime`。
  - `clear_if_recovered(account) -> None`。
  - `async note_limit_hit(session, relay_id: uuid.UUID, seat_id: str | None) -> None`：在保存点里执行，出错只记日志。写 `account.exhausted_until`、`account.last_limit_hit_at`。

- [ ] **Step 1: 写失败的测试（账号行）**

`tests/api/test_runtime_accounts.py`：import 区在 `from coreman.core.db.models import RuntimeAccount` 之后加一行

```python
from coreman.core.relay import accounts
```

文件末尾追加：

```python
async def test_limit_hit_marks_the_account_exhausted_until_the_window_resets(db_session):
    relay = await relay_on(db_session, "a", caps("a@example.com"))
    now = datetime.now(UTC)
    reset = now + timedelta(hours=2)
    await save_quota(
        db_session,
        relay.id,
        Quota(
            observed_at=now - timedelta(seconds=5),
            five_hour=QuotaWindow(used_percentage=100, resets_at=reset),
            seven_day=QuotaWindow(used_percentage=40, resets_at=now + timedelta(days=3)),
        ),
    )
    await accounts.note_limit_hit(db_session, relay.id, None)
    row = await account(db_session, "a@example.com")
    assert row is not None and row.exhausted_until == reset
    assert row.last_limit_hit_at is not None and row.last_limit_hit_at >= now
    # 撞限之前观测到的数值再报一次（驱动缓存），不算恢复。
    await save_quota(
        db_session,
        relay.id,
        Quota(
            observed_at=now - timedelta(seconds=1),
            five_hour=QuotaWindow(used_percentage=10),
            seven_day=QuotaWindow(used_percentage=40),
        ),
    )
    row = await account(db_session, "a@example.com")
    assert row is not None and row.exhausted_until == reset
    # 撞限之后观测到两个窗口都低于 90%：清掉。
    await save_quota(
        db_session,
        relay.id,
        Quota(
            observed_at=datetime.now(UTC),
            five_hour=QuotaWindow(used_percentage=3),
            seven_day=QuotaWindow(used_percentage=41),
        ),
    )
    row = await account(db_session, "a@example.com")
    assert row is not None and row.exhausted_until is None and row.last_limit_hit_at is not None


async def test_limit_hit_without_a_window_to_blame_retries_in_half_an_hour(db_session):
    relay = await relay_on(db_session, "a", caps("a@example.com"))
    before = datetime.now(UTC)
    await accounts.note_limit_hit(db_session, relay.id, None)
    row = await account(db_session, "a@example.com")
    assert row is not None and row.exhausted_until is not None
    assert timedelta(minutes=29) < row.exhausted_until - before < timedelta(minutes=31)
    # 只有一个窗口有数：不清，等它自己过期。
    await save_quota(
        db_session,
        relay.id,
        Quota(observed_at=datetime.now(UTC), seven_day=QuotaWindow(used_percentage=5)),
    )
    row = await account(db_session, "a@example.com")
    assert row is not None and row.exhausted_until is not None


async def test_limit_hit_on_a_standby_seat_and_unknown_accounts(db_session):
    relay = await relay_on(db_session, "a", caps("a@example.com", "b@example.com"))
    await accounts.note_limit_hit(db_session, relay.id, SEAT)
    assert (await account(db_session, "b@example.com")).exhausted_until is not None
    assert await account(db_session, "a@example.com") is None
    plain = await add_node_relay(db_session, name="plain", provider="codex")
    await accounts.note_limit_hit(db_session, plain.id, None)
    assert await account_keys(db_session) == {("codex", "b@example.com")}


async def test_limit_hit_on_one_opencode_seat_leaves_other_seats_and_nodes_alone(db_session):
    def opencode(active: str = "default") -> dict:
        seats = [
            {"id": "default", "account": "opencode-go", "login": "ready"},
            {"id": SEAT, "account": "opencode-go", "login": "ready"},
        ]
        return {
            "opencode": {
                "installed": True,
                "login": "ready",
                "account": "opencode-go",
                "seats": [{**s, "active": s["id"] == active} for s in seats],
            }
        }

    one = await add_node(db_session, name="a", capabilities=opencode())
    other = await add_node(db_session, name="b", capabilities=opencode())
    relay = await add_node_relay(db_session, node=one, provider="opencode")
    await add_node_relay(db_session, node=other, provider="opencode")
    await accounts.note_limit_hit(db_session, relay.id, None)
    # 同名的服务商，只有撞限的那个席位算用完：键里带着节点和席位。
    rows = (await db_session.scalars(select(RuntimeAccount))).all()
    assert [(r.provider, r.account) for r in rows] == [
        ("opencode", f"opencode-go#{one.id}:default")
    ]
    assert rows[0].exhausted_until is not None
    assert accounts.seat_ref(one, "opencode", SEAT).account != rows[0].account
    assert accounts.seat_ref(other, "opencode", None).account != rows[0].account
```

- [ ] **Step 2: 写失败的测试（对话）**

加到 `tests/integration/test_rate_limit_switch.py` 末尾（`seed_bot`、`chat_task`、`run`、`FakeRelay`、`RuntimeNode`、`timedelta` 这个文件都已导入）：

```python
async def test_rate_limited_turn_marks_the_seat_account_exhausted(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import RuntimeAccount

    bot, relay, _ = await seed_bot(db_session)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    node.capabilities = {
        "claude": {"installed": True, "login": "ready", "account": "Seat@Example.com"}
    }
    await db_session.commit()
    t = await chat_task(db_session, bot, "先正常跑一轮", sender="nobody")
    await run(db_engine, t, FakeRelay("normal"))
    row = await db_session.get(RuntimeAccount, ("claude", "seat@example.com"))
    assert row is None or row.exhausted_until is None
    before = datetime.now(UTC)
    t = await chat_task(db_session, bot, "跑一下", sender="nobody")
    await run(db_engine, t, FakeRelay("rate_limit"))
    row = await db_session.get(
        RuntimeAccount, ("claude", "seat@example.com"), populate_existing=True
    )
    assert row is not None and row.last_limit_hit_at is not None
    assert row.last_limit_hit_at >= before
    # 没有哪个窗口到 90%：半小时后再试。
    assert row.exhausted_until is not None
    assert timedelta(minutes=29) < row.exhausted_until - before < timedelta(minutes=31)
```

- [ ] **Step 3: 写失败的测试（定时任务）**

加到 `tests/integration/test_cron_handler.py` 末尾（`job`、`run_tick`、`claim`、`build_ctx`、`FakeRelay` 这个文件都已导入）：

```python
async def test_rate_limited_run_marks_the_seat_account_exhausted(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    from coreman.core.db.models import RelayServer, RuntimeAccount, RuntimeNode

    now = datetime.now(UTC)
    await job(db_session, now, target_chats=["test-group"])
    relay = await db_session.scalar(select(RelayServer))
    assert relay is not None
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    node.capabilities = {
        relay.model_provider: {"installed": True, "login": "ready", "account": "cron@example.com"}
    }
    await db_session.commit()
    await run_tick(make_session_factory(db_engine), now)
    task = await claim(db_session)
    fake = FakeRelay("rate_limit")
    ctx = build_ctx(db_engine, task, relay_client_factory=lambda _: fake.client())
    await CronRunHandler().run(ctx)
    row = await db_session.get(RuntimeAccount, (relay.model_provider, "cron@example.com"))
    assert row is not None and row.last_limit_hit_at is not None
    assert row.exhausted_until is not None and row.exhausted_until > now
```

- [ ] **Step 4: 跑测试确认失败**

Run: `uv run pytest tests/api/test_runtime_accounts.py tests/integration/test_rate_limit_switch.py::test_rate_limited_turn_marks_the_seat_account_exhausted tests/integration/test_cron_handler.py::test_rate_limited_run_marks_the_seat_account_exhausted -q`
Expected: 新加的六条 FAIL（`tests/api/test_runtime_accounts.py` 里的四条是 `AttributeError: module 'coreman.core.relay.accounts' has no attribute 'note_limit_hit'`；对话和定时任务两条账号行是 `None`）。

- [ ] **Step 5: 撞限与恢复的规则**

`coreman/core/relay/accounts.py`：

import 区把 `from datetime import datetime` 改成 `from datetime import UTC, datetime, timedelta`；在 `from coreman.core.db.models import RelayServer, RuntimeAccount, RuntimeNode` 之后加

```python
from coreman.core.logging import get_logger

log = get_logger(__name__)
```

在 `QUOTA_FIELDS = (...)` 那一段之后加：

```python
# 撞限后按哪些窗口估恢复时间：用量到这个百分比的窗口才算「是它用完了」。
EXHAUSTED_PCT = Decimal("90")
# 撞了限但看不出是哪个窗口：过这么久再试。
RETRY_AFTER = timedelta(minutes=30)
```

文件末尾追加：

```python
def exhausted_until(account: RuntimeAccount, now: datetime) -> datetime:
    """撞限后预计恢复的时间：用量到 90% 的窗口里最早的那个未来重置时间；看不出来就半小时后再试。"""
    resets = [
        reset
        for used, reset in (
            (account.five_hour_used_pct, account.five_hour_resets_at),
            (account.seven_day_used_pct, account.seven_day_resets_at),
        )
        if used is not None and used >= EXHAUSTED_PCT and reset is not None and reset > now
    ]
    return min(resets) if resets else now + RETRY_AFTER


def clear_if_recovered(account: RuntimeAccount) -> None:
    """撞限之后的观测显示两个窗口都低于 90%：不再算用完。只有一个窗口有数、或数值是撞限之前
    观测到的，都不清，等 `exhausted_until` 自己过期。上游明确不适用的窗口不拦着。"""
    if account.exhausted_until is None:
        return
    hit = account.last_limit_hit_at
    windows = (account.observation or {}).get("windows") or {}
    for name, used, observed in (
        ("five_hour", account.five_hour_used_pct, account.five_hour_observed_at),
        ("seven_day", account.seven_day_used_pct, account.seven_day_observed_at),
    ):
        if (windows.get(name) or {}).get("applicability") == "not_applicable":
            continue
        if used is None or used >= EXHAUSTED_PCT or observed is None:
            return
        if hit is not None and observed <= hit:
            return
    account.exhausted_until = None


async def note_limit_hit(session: AsyncSession, relay_id: uuid.UUID, seat_id: str | None) -> None:
    """一轮撞了限：给跑这一轮的席位的账号记下「已用完」和预计恢复时间。

    撞限也是一次观测，OpenCode 和只有 7 天窗口的账号靠它才有「已用完」状态。解析不出账号就不记；
    任何一步出错只记日志，不让这一轮的收尾失败（在保存点里做，出错只回滚这一步）。
    """
    try:
        async with session.begin_nested():
            relay = await session.get(RelayServer, relay_id)
            if relay is None:
                return
            node = (
                await session.get(RuntimeNode, relay.runtime_node_id, populate_existing=True)
                if relay.runtime_node_id
                else None
            )
            ref = seat_ref(node, relay.model_provider, seat_id)
            account = (await lock(session, relay.model_provider, [ref.account])).get(ref.account)
            if account is None:
                return
            now = datetime.now(UTC)
            account.exhausted_until = exhausted_until(account, now)
            account.last_limit_hit_at = now
            account.updated_at = now
            await session.flush()
    except Exception:
        log.warning("runtime_account_limit_hit_not_recorded", relay_id=str(relay_id), exc_info=True)
```

- [ ] **Step 6: 新的观测清掉「已用完」**

`coreman/core/relay/quota.py` 的 `save_quota` 里，把

```python
    accounts.store(account, {**state, **merged}, now)
    await session.flush()
```

改成

```python
    accounts.store(account, {**state, **merged}, now)
    accounts.clear_if_recovered(account)
    await session.flush()
```

- [ ] **Step 7: 对话收尾时记**

`coreman/runtime/worker/chat/finalize.py`。import 区把

```python
from coreman.core.chat.rate_limit import (
    is_rate_limited,
```

改成

```python
from coreman.core.chat.rate_limit import (
    RATE_LIMITED_CODE,
    is_rate_limited,
```

并在 `from coreman.core.relay.client import (` 这一行之前加一行

```python
from coreman.core.relay.accounts import note_limit_hit
```

然后在

```python
            if owned and quota is not None:
                await save_quota(
                    session, pre.relay.id, quota.model_copy(update={"source": "conversation"})
                )
```

之后紧接着加：

```python
            if owned and not sandboxed and verdict.error_code == RATE_LIMITED_CODE:
                # 撞限也是一次观测：给这一轮所用席位的账号记下「已用完」。放在保存额度之后，
                # 这一轮自己带回的用量不会把刚记下的状态清掉。
                await note_limit_hit(session, pre.relay.id, out.runtime_seat_id)
```

（顺序不能反：`save_quota` 先锁账号行再锁实例行，`note_limit_hit` 再锁同一账号行时已经持有，不会和别的上报互相等。）

- [ ] **Step 8: 定时任务收尾时记**

`coreman/runtime/worker/cron_handler.py`。在 `from coreman.core.relay.client import ChatRequest, IncompleteResultError, RelayError` 这一行之前加一行

```python
from coreman.core.relay.accounts import note_limit_hit
```

`_finish` 里，在

```python
            if task.cancel_requested_at is not None:
                status, error, reply, detail = "failed", "cancelled", "", None
```

之后紧接着加：

```python
            if error == RATE_LIMITED_CODE and execution_relay_id is not None:
                # 撞限也是一次观测：给这台实例当前席位的账号记下「已用完」。
                await note_limit_hit(session, execution_relay_id, None)
```

（`RATE_LIMITED_CODE` 这个文件已经导入。定时任务的流里不带席位号，按当前席位记。）

- [ ] **Step 9: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/api/test_runtime_accounts.py tests/api/test_runtime_observations.py tests/integration/test_rate_limit_switch.py tests/integration/test_cron_handler.py tests/integration/test_chat_handler.py -q`
Expected: 全部 PASS。

Run: `uv run ruff check coreman/core/relay coreman/runtime/worker/chat/finalize.py coreman/runtime/worker/cron_handler.py tests/api/test_runtime_accounts.py tests/integration/test_rate_limit_switch.py tests/integration/test_cron_handler.py && uv run ruff format --check coreman/core/relay coreman/runtime/worker/chat/finalize.py coreman/runtime/worker/cron_handler.py tests/api/test_runtime_accounts.py tests/integration/test_rate_limit_switch.py tests/integration/test_cron_handler.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 10: Commit**

提交说明主题：`feat(runtime): 撞限时给席位的账号记下已用完与预计恢复时间`

```bash
git add coreman/core/relay/accounts.py coreman/core/relay/quota.py coreman/runtime/worker/chat/finalize.py coreman/runtime/worker/cron_handler.py tests/api/test_runtime_accounts.py tests/integration/test_rate_limit_switch.py tests/integration/test_cron_handler.py
git commit -F .superpowers/auto-switch/commit-msg.txt
```

---

### Task 4: 换席位后实例上的额度换成新席位账号的

现在换席位时把旧席位的额度存进 `relay_servers.seat_quotas`，再换上新席位「上次切走时」的快照——备用席位看到的是冻结的数字。改成：节点确认切换后，在同一个事务里把实例的额度列换成新席位账号行的投影；这个账号还没有观测时清空（旧版给这个席位存过快照的先用快照）。健康字段照旧重置。`seat_quotas` 不再写入。

**Files:**
- Modify: `coreman/core/relay/accounts.py`
- Modify: `coreman/api/routers/runtime_seats.py`（模块文档、import、`QUOTA_COLUMNS`、`store_seats`、`dump_quota`、`load_quota`、`activate_seat`）
- Test: `tests/api/test_runtime_seats.py`

**Interfaces:**
- Consumes: 任务 2 的 `accounts.lock`、`relay_state`、`store`、`projection`、`QUOTA_FIELDS`、`seat_ref`。
- Produces（`coreman.core.relay.accounts`）:
  - `EMPTY_STATE: dict[str, Any]`：六个键都是 `None` 的额度状态。
  - `snapshot_state(saved: Mapping[str, Any]) -> dict[str, Any]`：把 `seat_quotas` 里的旧快照还原成额度状态。
  - `has_quota(state: Mapping[str, Any]) -> bool`。
  - `async switch_seat_quota(session, relay_id: uuid.UUID, provider: str, *, old_account: str, new_account: str, seat_id: str) -> None`：第 2 期自动换席位也调它。
- `runtime_seats.dump_quota` / `load_quota` / `QUOTA_COLUMNS` 删除（仓库里没有别的调用方）。

- [ ] **Step 1: 改测试**

`tests/api/test_runtime_seats.py`。import 区把

```python
from coreman.core.db.models import AuditLog, RuntimeNode
from coreman.core.relay.agent_client import AgentError
```

改成

```python
from coreman.core.db.models import AuditLog, RuntimeAccount, RuntimeNode
from coreman.core.relay.agent_client import AgentError
from coreman.core.relay.quota import Quota, QuotaWindow, save_quota
```

`test_admin_adds_signs_in_and_switches_a_seat` 里，把从

```python
    await db_session.refresh(relay)
    # 新席位没有采集过额度：清空；旧席位的额度存起来，切回时还原。
```

到

```python
    await db_session.refresh(relay)
    assert relay.seat_quotas == {}
```

的整段（含这两处）换成：

```python
    await db_session.refresh(relay)
    # 新席位的账号没有观测过额度：清空；旧席位的额度留在它的账号行上，不再写快照。
    assert relay.rate_limit_5h_used_pct is None and relay.rate_limit_7d_used_pct is None
    assert relay.seat_quotas is None
    old = await db_session.get(RuntimeAccount, ("claude", "a@example.com"), populate_existing=True)
    assert old is not None and old.five_hour_used_pct == Decimal("100")
    # 新席位的账号在别处观测到了额度（另一台节点、备用席位读取）。
    await save_quota(
        db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=3), plan_type="max")
    )
    await db_session.commit()
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == Decimal("3")

    back = await client.post(f"{base(node)}/default/activate")
    assert back.status_code == 200, back.text
    await db_session.refresh(relay)
    assert relay.rate_limit_5h_used_pct == Decimal("100")
    assert relay.rate_limit_5h_resets_at == datetime(2026, 11, 1, 12, tzinfo=UTC)
    assert relay.rate_limit_7d_used_pct == Decimal("80")
    assert relay.health_status == "unknown" and relay.seat_quotas is None
    again = await client.post(f"{base(node)}/{SEAT}/activate")
    assert again.status_code == 200, again.text
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == Decimal("3") and relay.rate_limit_5h_used_pct is None
    assert relay.quota_observation["plan_type"] == "max"
    back = await client.post(f"{base(node)}/default/activate")
    assert back.status_code == 200, back.text

    removed = await client.delete(f"{base(node)}/{SEAT}")
    assert removed.status_code == 200, removed.text
```

同一条用例末尾的断言列表里，`"runtime.seat_activate",` 现在有四个（多切换了两次）：

```python
    assert actions == [
        "runtime.seat_create",
        "runtime.seat_login",
        "runtime.seat_activate",
        "runtime.seat_activate",
        "runtime.seat_activate",
        "runtime.seat_activate",
        "runtime.seat_remove",
    ]
```

在这条用例之后（`test_ai_committee_manages_seats` 之前）加一条：

```python
async def test_switching_to_a_seat_uses_the_legacy_snapshot_until_its_account_reports(
    client, db_session, monkeypatch
):
    node, relay = await prepare(client, db_session)
    fake_node(monkeypatch)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats()},
    }
    relay.rate_limit_7d_used_pct = Decimal("80")
    relay.seat_quotas = {SEAT: {"rate_limit_7d_used_pct": 5.0, "rate_limit_5h_used_pct": None}}
    await db_session.commit()
    switched = await client.post(f"{base(node)}/{SEAT}/activate")
    assert switched.status_code == 200, switched.text
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == Decimal("5")
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/api/test_runtime_seats.py -q`
Expected: `test_admin_adds_signs_in_and_switches_a_seat` FAIL（`assert relay.seat_quotas is None`：现在还在写快照）。新加的快照用例 PASS——它是回归保护：旧版留下的快照在账号上报之前仍然用得上。

- [ ] **Step 3: 换席位的投影**

`coreman/core/relay/accounts.py`：

在 `QUOTA_FIELDS = (...)` 那一段之后（`EXHAUSTED_PCT` 之前）加一行：

```python
EMPTY_STATE: dict[str, Any] = dict.fromkeys(QUOTA_FIELDS)
```

在 `account_state` 之后加：

```python
def snapshot_state(saved: Mapping[str, Any]) -> dict[str, Any]:
    """旧版切席位时存在 relay_servers.seat_quotas 里的快照（JSON）还原成一份额度状态。"""
    state: dict[str, Any] = {}
    for field in QUOTA_FIELDS:
        value = saved.get(field)
        if value is not None and field.endswith("_pct"):
            value = Decimal(str(value))
        elif isinstance(value, str):
            value = datetime.fromisoformat(value)
        state[field] = value
    return state


def has_quota(state: Mapping[str, Any]) -> bool:
    return any(state.get(field) is not None for field in QUOTA_FIELDS)
```

文件末尾追加：

```python
async def switch_seat_quota(
    session: AsyncSession,
    relay_id: uuid.UUID,
    provider: str,
    *,
    old_account: str,
    new_account: str,
    seat_id: str,
) -> None:
    """节点确认换了席位之后：把实例的额度列换成新席位账号的，健康记录清空等下一次检查。

    新席位的账号还没有观测时清空额度列（旧版切走时给这个席位存过快照的先用快照），等下一次上报。
    旧席位的账号还没有记录（刚升级）时，先把实例上现有的额度留给它，换回来时不会是空的。
    """
    rows = await lock(session, provider, [old_account, new_account])
    relay = await session.get(RelayServer, relay_id, with_for_update=True, populate_existing=True)
    if relay is None:
        return
    now = datetime.now(UTC)
    current = relay_state(relay)
    old = rows.get(old_account)
    if old is not None and old.observation is None and has_quota(current):
        store(old, current, now)
    new = rows.get(new_account)
    legacy = (relay.seat_quotas or {}).get(seat_id)
    if new is not None and new.observation is not None:
        values = projection(new, shared_from=None)
    elif isinstance(legacy, dict):
        values = snapshot_state(legacy)
    else:
        values = dict(EMPTY_STATE)
    for field, value in values.items():
        setattr(relay, field, value)
    relay.model_health, relay.last_model_failure, relay.driver_health = None, None, None
    relay.health_status, relay.health_detail, relay.health_checked_at = "unknown", None, None
    relay.health_fail_count, relay.health_latency_ms = 0, None
```

- [ ] **Step 4: 接口改用投影**

`coreman/api/routers/runtime_seats.py`。

(a) 模块文档最后一行

```
切换时把旧席位的额度存进 relay_servers.seat_quotas，再换上新席位上次的额度。
```

改成

```
额度按账号记在 runtime_accounts（见 core/relay/accounts.py）：切换后实例上的额度换成新席位账号的，
各席位显示的是它的账号此刻的额度。
```

(b) import 区：删掉 `from datetime import datetime` 和 `from decimal import Decimal` 两行（下面删掉 `dump_quota` / `load_quota` 之后不再用到）；在 `from coreman.core.db.models import RelayServer, RuntimeNode, User` 之后加一行

```python
from coreman.core.relay import accounts
```

(c) 删掉 `QUOTA_COLUMNS = (...)` 整个常量，以及 `dump_quota`、`load_quota` 两个函数。

(d) `store_seats` 里把

```python
        caps = dict(node.capabilities or {})
        entry = {**(caps.get(provider) or {}), "seats": states}
        active = next((s for s in states if s.get("active")), None)
        if active is not None:
            # 节点列表显示的账号取顶层这两项：跟着当前席位立刻换，不等下一次心跳。
            entry["account"], entry["login"] = active.get("account", ""), active.get("login")
```

改成

```python
        caps = dict(node.capabilities or {})
        previous = active_seat(node, provider)
        entry = {**(caps.get(provider) or {}), "seats": states}
        active = next((s for s in states if s.get("active")), None)
        if active is not None:
            # 节点列表显示的账号取顶层这两项：跟着当前席位立刻换，不等下一次心跳。
            entry["account"], entry["login"] = active.get("account", ""), active.get("login")
            if active.get("id") != previous:
                # 套餐与验证状态是旧席位的：先去掉，下一次心跳带来新席位的。
                entry.pop("plan_type", None)
                entry.pop("account_verified", None)
```

(e) `activate_seat` 的函数体（从 `node, relay = await target(session, node_id, provider)` 到 `return`）换成：

```python
    node, relay = await target(session, node_id, provider)
    previous = active_seat(node, provider)
    old_account = accounts.seat_ref(node, provider, None).account
    # 新席位的账号取切换前清单里它自己那一项（备用席位的账号是节点逐个查出来的）；未升级的节点
    # 在切换结果里给新当前席位的仍是旧账号，不能用。清单里没有时才用切换结果里的。
    new_account = accounts.seat_ref(node, provider, seat_id).account
    result = await seat_call(relay, request, "seat-activate", {"seat_id": seat_path(seat_id)})
    seats = await store_seats(session, node_id, provider, result.get("seats"))
    if previous != seat_id:
        if not new_account:
            fresh = await session.get(RuntimeNode, node_id)
            new_account = accounts.seat_ref(fresh, provider, None).account
        await accounts.switch_seat_quota(
            session,
            relay.id,
            provider,
            old_account=old_account,
            new_account=new_account,
            seat_id=seat_id,
        )
        await audit(
            session, request, actor, "runtime.seat_activate", node_id, {"seat": [previous, seat_id]}
        )
    await session.commit()
    return {"code": 0, "data": {"seats": seats}}
```

`remove_seat` 不动（它只从 `seat_quotas` 里删掉被移除席位的键）。

- [ ] **Step 5: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py tests/api/test_runtime_accounts.py tests/api/test_runtime_nodes.py -q`
Expected: 全部 PASS。

Run: `grep -rn "dump_quota\|load_quota\|QUOTA_COLUMNS" coreman tests`
Expected: 没有输出。

Run: `uv run ruff check coreman/core/relay/accounts.py coreman/api/routers/runtime_seats.py tests/api/test_runtime_seats.py && uv run ruff format --check coreman/core/relay/accounts.py coreman/api/routers/runtime_seats.py tests/api/test_runtime_seats.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 6: Commit**

提交说明主题：`feat(runtime): 换席位后实例额度换成新席位账号的，不再存取快照`

```bash
git add coreman/core/relay/accounts.py coreman/api/routers/runtime_seats.py tests/api/test_runtime_seats.py
git commit -F .superpowers/auto-switch/commit-msg.txt
```

---

### Task 5: 接口与命令行里，每个席位显示它账号的额度

实例视图加上当前席位的账号与套餐；节点列表和席位操作的返回里，每个席位带一项 `quota`：它的账号此刻的两个窗口、观测时间，以及已知用完时的预计恢复时间。命令行 `runtimes seats` 多出「额度」「观测时间」两列。

**Files:**
- Modify: `coreman/core/relay/accounts.py`
- Modify: `coreman/api/routers/runtime_seats.py`
- Modify: `coreman/api/routers/relay_servers.py`（`relay_out`）
- Modify: `coreman/api/routers/runtime_nodes.py`（`list_nodes`）
- Modify: `coreman/admin_cli/runtimes.py`（`print_seats`）
- Test: `tests/api/test_runtime_seats.py`、`tests/api/test_admin_cli_runtimes.py`

**Interfaces:**
- Consumes: 任务 2～4 的 `accounts.seat_ref`、`account_state`、`relay_state`、`snapshot_state`、`has_quota`、`EMPTY_STATE`、`note_limit_hit`。
- Produces（`coreman.core.relay.accounts`）:
  - `async load_accounts(session) -> dict[tuple[str, str], RuntimeAccount]`（键是 `(provider, account)`）。
  - `seats_with_quota(node, provider, relay: RelayServer | None, rows, now: datetime) -> list[dict[str, Any]]`：节点上报的席位清单，每项多一个 `quota`。
- Produces（接口）:
  - 席位的 `quota`：`None`，或 `{"rate_limit_5h_used_pct": float | None, "rate_limit_5h_resets_at", "rate_limit_7d_used_pct": float | None, "rate_limit_7d_resets_at", "rate_limit_probed_at", "quota_observation": dict | None, "exhausted_until": 时间 | None}`。`exhausted_until` 只在还没到期时给出。
  - `GET /api/admin/runtime-nodes` 的 `capabilities.<AI>.seats[]`、以及席位的添加 / 完成登录 / 切换 / 移除接口返回的 `seats[]` 都带 `quota`。
  - 实例视图（`relay_out`）多两项：`account: str | None`、`plan_type: str | None`。`account` 是给人看的账号（`SeatRef.name`：邮箱小写，OpenCode 是节点报的服务商名），不是记额度用的键。席位的 `account` 仍是节点报的原文；席位的 `quota` 按键（`SeatRef.account`）查账号行，所以同名的两个 OpenCode 席位各有各的 `quota`。
- Produces（`coreman.api.routers.runtime_seats`）: `async seats_out(session, node_id, provider) -> list[dict[str, Any]]`。

- [ ] **Step 1: 写失败的测试（接口）**

加到 `tests/api/test_runtime_seats.py` 末尾：

```python
async def test_node_list_shows_each_seat_with_its_account_quota(client, db_session):
    node, relay = await prepare(client, db_session)
    node.capabilities = {
        **node.capabilities,
        "claude": {
            **node.capabilities["claude"],
            "account": "a@example.com",
            "plan_type": "max",
            "seats": seats(),
        },
    }
    await db_session.commit()
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=40)))
    await save_quota(
        db_session, relay.id, Quota(seat_id=SEAT, five_hour=QuotaWindow(used_percentage=100))
    )
    from coreman.core.relay import accounts

    await accounts.note_limit_hit(db_session, relay.id, SEAT)
    await db_session.commit()
    listed = await client.get("/api/admin/runtime-nodes")
    assert listed.status_code == 200, listed.text
    row = next(n for n in listed.json()["data"] if n["id"] == str(node.id))
    by_id = {s["id"]: s for s in row["capabilities"]["claude"]["seats"]}
    assert by_id["default"]["quota"]["rate_limit_7d_used_pct"] == 40.0
    assert by_id["default"]["quota"]["exhausted_until"] is None
    assert by_id[SEAT]["quota"]["rate_limit_5h_used_pct"] == 100.0
    assert by_id[SEAT]["quota"]["exhausted_until"] is not None
    backend = row["backends"][0]
    assert backend["account"] == "a@example.com" and backend["plan_type"] == "max"
    assert backend["rate_limit_7d_used_pct"] == 40.0


async def test_seat_operations_return_each_seat_with_its_account_quota(
    client, db_session, monkeypatch
):
    node, relay = await prepare(client, db_session)
    fake_node(monkeypatch)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats()},
    }
    relay.seat_quotas = {SEAT: {"rate_limit_7d_used_pct": 5.0}}
    await db_session.commit()
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=40)))
    await db_session.commit()
    switched = await client.post(f"{base(node)}/{SEAT}/activate")
    assert switched.status_code == 200, switched.text
    listed = {s["id"]: s for s in switched.json()["data"]["seats"]}
    assert listed[SEAT]["active"] is True and listed[SEAT]["account"] == "b@example.com"
    # 切走的席位显示它账号的额度；新席位的账号还没有观测，先用旧版留下的快照。
    assert listed["default"]["quota"]["rate_limit_7d_used_pct"] == 40.0
    assert listed[SEAT]["quota"]["rate_limit_7d_used_pct"] == 5.0
    removed = await client.delete(f"{base(node)}/{SEAT}")
    assert removed.status_code == 200, removed.text
    assert [s["id"] for s in removed.json()["data"]["seats"]] == ["default"]
    assert "quota" in removed.json()["data"]["seats"][0]


async def test_opencode_seats_show_the_provider_name_and_their_own_exhaustion(client, db_session):
    from coreman.core.relay import accounts
    from tests.fakes.runtime_node import add_node_relay

    node, _ = await prepare(client, db_session)
    listed_seats = [
        {"id": "default", "label": "", "account": "opencode-go", "login": "ready", "active": True},
        {"id": SEAT, "label": "B", "account": "opencode-go", "login": "ready", "active": False},
    ]
    node.capabilities = {
        **node.capabilities,
        "opencode": {
            "installed": True,
            "login": "ready",
            "account": "opencode-go",
            "seat_switch_v1": True,
            "seats": listed_seats,
        },
    }
    relay = await add_node_relay(db_session, node=node, provider="opencode")
    await db_session.commit()
    await accounts.note_limit_hit(db_session, relay.id, None)
    await db_session.commit()
    listed = await client.get("/api/admin/runtime-nodes")
    assert listed.status_code == 200, listed.text
    row = next(n for n in listed.json()["data"] if n["id"] == str(node.id))
    backend = next(b for b in row["backends"] if b["model_provider"] == "opencode")
    # 给人看的账号仍是服务商名，不带节点和席位。
    assert backend["account"] == "opencode-go"
    by_id = {s["id"]: s for s in row["capabilities"]["opencode"]["seats"]}
    assert by_id["default"]["account"] == "opencode-go" and by_id[SEAT]["account"] == "opencode-go"
    # 两个席位名字相同，但各是各的账号：只有撞限的那个标「已用完」。
    assert by_id["default"]["quota"]["exhausted_until"] is not None
    assert by_id[SEAT]["quota"] is None
```

- [ ] **Step 2: 写失败的测试（命令行）**

`tests/api/test_admin_cli_runtimes.py`。import 区在 `from tests.api.test_admin_cli import add_user, cli  # noqa: F401` 之前加一行

```python
from coreman.core.relay.quota import Quota, QuotaWindow, save_quota
```

`test_seats_login_switch_and_remove` 的第一行 `await online_node(db_session)` 改成 `_, relay = await online_node(db_session)`；并在

```python
    code, out, err = await cli("runtimes", "seats", "node-1", "--as", "ops")
    assert code == 0, err
    assert "bob" in out
```

之后加：

```python
    # 每个席位带着它的账号此刻的额度。
    await save_quota(db_session, relay.id, Quota(seven_day=QuotaWindow(used_percentage=34)))
    await db_session.commit()
    code, out, err = await cli("runtimes", "seats", "node-1", "claude", "--as", "ops")
    assert code == 0, err
    assert "额度" in out and "7d 34" in out
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py::test_seats_login_switch_and_remove -q`
Expected: 新加的三条接口用例 FAIL（`KeyError: 'quota'` / `KeyError: 'account'`），命令行用例 FAIL（输出里没有「额度」）。

- [ ] **Step 4: 席位额度视图**

`coreman/core/relay/accounts.py` 文件末尾追加：

```python
async def load_accounts(session: AsyncSession) -> dict[tuple[str, str], RuntimeAccount]:
    """全部账号额度行，按（AI，账号）。账号数量与登录的席位同一量级，一次取完。"""
    rows = await session.scalars(select(RuntimeAccount).limit(5000))
    return {(row.provider, row.account): row for row in rows}


def _quota_view(
    state: Mapping[str, Any] | None, exhausted: datetime | None
) -> dict[str, Any] | None:
    if (state is None or not has_quota(state)) and exhausted is None:
        return None
    view: dict[str, Any] = dict(state or EMPTY_STATE)
    for field in ("rate_limit_5h_used_pct", "rate_limit_7d_used_pct"):
        view[field] = float(view[field]) if view[field] is not None else None
    view["exhausted_until"] = exhausted
    return view


def seats_with_quota(
    node: RuntimeNode,
    provider: str,
    relay: RelayServer | None,
    rows: Mapping[tuple[str, str], RuntimeAccount],
    now: datetime,
) -> list[dict[str, Any]]:
    """节点上报的席位清单，每项加上 `quota`：这个席位的账号此刻的额度（与实例额度列同名的几项，
    外加 `exhausted_until`），没有任何数据时为 None。

    账号行还没有观测时（刚升级）：当前席位用实例上的额度，其它席位用旧版切走时存的快照。
    """
    cap = (node.capabilities or {}).get(provider) or {}
    out = []
    for seat in cap.get("seats") or []:
        if not isinstance(seat, dict):
            continue
        seat_id = str(seat.get("id") or "")
        account = rows.get((provider, seat_ref(node, provider, seat_id).account))
        legacy = (relay.seat_quotas or {}).get(seat_id) if relay is not None else None
        state: Mapping[str, Any] | None = None
        if account is not None and account.observation is not None:
            state = account_state(account)
        elif seat.get("active") and relay is not None:
            state = relay_state(relay)
        elif isinstance(legacy, dict):
            state = snapshot_state(legacy)
        exhausted = account.exhausted_until if account is not None else None
        if exhausted is not None and exhausted <= now:
            exhausted = None
        out.append({**seat, "quota": _quota_view(state, exhausted)})
    return out
```

- [ ] **Step 5: 席位接口返回带额度的清单**

`coreman/api/routers/runtime_seats.py`。

(a) import 区在 `import uuid` 之后加一行 `from datetime import UTC, datetime`。

(b) 在 `active_seat` 函数之后加：

```python
async def seats_out(
    session: AsyncSession, node_id: uuid.UUID, provider: str
) -> list[dict[str, Any]]:
    """返回给管理台的席位清单：每个席位带上它的账号此刻的额度。"""
    node = await session.get(RuntimeNode, node_id, populate_existing=True)
    if node is None:
        return []
    relay = await session.scalar(
        select(RelayServer)
        .where(RelayServer.runtime_node_id == node_id, RelayServer.model_provider == provider)
        .execution_options(populate_existing=True)
    )
    rows = await accounts.load_accounts(session)
    return accounts.seats_with_quota(node, provider, relay, rows, datetime.now(UTC))
```

(c) 四个接口都改成返回 `seats_out` 的结果：

`create_seat` 里把 `seats = await store_seats(session, node_id, provider, result.get("seats"))` 改成 `await store_seats(session, node_id, provider, result.get("seats"))`，把结尾

```python
    await session.commit()
    return {"code": 0, "data": {"seat_id": result.get("seat_id"), "seats": seats}}
```

改成

```python
    await session.commit()
    seats = await seats_out(session, node_id, provider)
    return {"code": 0, "data": {"seat_id": result.get("seat_id"), "seats": seats}}
```

`complete_login` 的结尾

```python
    seats = await store_seats(session, node_id, provider, result.get("seats"))
    await audit(session, request, actor, "runtime.seat_login", node_id, {"seat": [None, seat_id]})
    await session.commit()
    return {"code": 0, "data": {"seats": seats}}
```

改成

```python
    await store_seats(session, node_id, provider, result.get("seats"))
    await audit(session, request, actor, "runtime.seat_login", node_id, {"seat": [None, seat_id]})
    await session.commit()
    return {"code": 0, "data": {"seats": await seats_out(session, node_id, provider)}}
```

`activate_seat` 里把 `seats = await store_seats(session, node_id, provider, result.get("seats"))` 改成 `await store_seats(session, node_id, provider, result.get("seats"))`（返回值不再用到），最后一行 `return {"code": 0, "data": {"seats": seats}}` 改成

```python
    return {"code": 0, "data": {"seats": await seats_out(session, node_id, provider)}}
```

`remove_seat` 里

```python
    seats = await store_seats(session, node_id, provider, result.get("seats"))
    row = await session.get(RelayServer, relay.id, with_for_update=True)
```

改成

```python
    await store_seats(session, node_id, provider, result.get("seats"))
    row = await session.get(RelayServer, relay.id, with_for_update=True)
```

它的结尾

```python
    await audit(session, request, actor, "runtime.seat_remove", node_id, {"seat": [seat_id, None]})
    await session.commit()
    return {"code": 0, "data": {"seats": seats}}
```

改成

```python
    await audit(session, request, actor, "runtime.seat_remove", node_id, {"seat": [seat_id, None]})
    await session.commit()
    return {"code": 0, "data": {"seats": await seats_out(session, node_id, provider)}}
```

- [ ] **Step 6: 实例视图加账号与套餐**

`coreman/api/routers/relay_servers.py`。import 区把 `from coreman.core.relay import probe` 改成 `from coreman.core.relay import accounts, probe`。

`relay_out` 里，在

```python
    node = await session.get(RuntimeNode, relay.runtime_node_id) if relay.runtime_node_id else None
```

之后加一行

```python
    cap = ((node.capabilities or {}).get(relay.model_provider) or {}) if node else {}
```

并把

```python
        "seat_quotas": relay.seat_quotas or {},
```

改成

```python
        # 不再写入，只为滚动升级期间的旧前端保留；各席位的额度见节点列表里席位的 quota。
        "seat_quotas": relay.seat_quotas or {},
        # 当前席位登录的账号（给人看的那个：邮箱小写，OpenCode 是服务商名）与套餐：换席位后
        # 跟着变。套餐取账号额度里的，没有时取节点报的。
        "account": accounts.seat_ref(node, relay.model_provider, None).name or None,
        "plan_type": (relay.quota_observation or {}).get("plan_type") or cap.get("plan_type"),
```

- [ ] **Step 7: 节点列表的席位带额度**

`coreman/api/routers/runtime_nodes.py`。import 区在 `from coreman.core.relay.models import Backend` 之前加一行

```python
from coreman.core.relay import accounts
```

`list_nodes` 里把

```python
    data = []
    for n in nodes:
        backends = [
            await relay_out(session, r, catalog, names, counts)
            for r in relays
            if r.runtime_node_id == n.id
        ]
```

改成

```python
    account_rows = await accounts.load_accounts(session)
    moment = now()
    data = []
    for n in nodes:
        backends = [
            await relay_out(session, r, catalog, names, counts)
            for r in relays
            if r.runtime_node_id == n.id
        ]
        # 每个席位带上它的账号此刻的额度（额度按账号记，见 core/relay/accounts.py）。
        capabilities = dict(n.capabilities or {})
        for provider, cap in capabilities.items():
            if isinstance(cap, dict) and cap.get("seats"):
                relay = next(
                    (
                        r
                        for r in relays
                        if r.runtime_node_id == n.id and r.model_provider == provider
                    ),
                    None,
                )
                capabilities[provider] = {
                    **cap,
                    "seats": accounts.seats_with_quota(n, provider, relay, account_rows, moment),
                }
```

（`now` 这个文件已经从 `coreman.core.runtime_nodes.transport` 导入。）同一个函数里把 `"capabilities": n.capabilities,` 改成 `"capabilities": capabilities,`。

- [ ] **Step 8: 命令行显示额度**

`coreman/admin_cli/runtimes.py`。把 `print_seats` 函数换成（前面多一个 `seat_quota_text`）：

```python
def seat_quota_text(seat: dict[str, Any]) -> str:
    """席位账号此刻的额度；已知用完时带上预计恢复的时间。"""
    quota = seat.get("quota") or {}
    text = quota_text(quota)
    until = quota.get("exhausted_until")
    return f"{text}（已用完，约 {until} 恢复）" if until else text


def print_seats(rows: list[dict[str, Any]]) -> None:
    output.table(
        rows,
        [
            ("席位", "id"),
            ("名称", "label"),
            ("账号", "account"),
            ("登录", "login"),
            ("当前", lambda s: "●" if s.get("active") else ""),
            ("额度", seat_quota_text),
            ("观测时间", lambda s: (s.get("quota") or {}).get("rate_limit_probed_at")),
        ],
        empty="（节点没有上报席位，可能需要升级 Runtime）",
    )
```

- [ ] **Step 9: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py tests/api/test_runtime_nodes.py tests/api/test_relay_servers.py tests/api/test_runtime.py tests/api/test_infra_relay.py -q`
Expected: 全部 PASS。

Run: `uv run ruff check coreman/core/relay/accounts.py coreman/api/routers/runtime_seats.py coreman/api/routers/relay_servers.py coreman/api/routers/runtime_nodes.py coreman/admin_cli/runtimes.py tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py && uv run ruff format --check coreman/core/relay/accounts.py coreman/api/routers/runtime_seats.py coreman/api/routers/relay_servers.py coreman/api/routers/runtime_nodes.py coreman/admin_cli/runtimes.py tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 10: Commit**

提交说明主题：`feat(runtime): 接口与命令行里每个席位显示它账号的额度`

```bash
git add coreman/core/relay/accounts.py coreman/api/routers/runtime_seats.py coreman/api/routers/relay_servers.py coreman/api/routers/runtime_nodes.py coreman/admin_cli/runtimes.py tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py
git commit -F .superpowers/auto-switch/commit-msg.txt
```

---

### Task 6: 节点按席位读额度（`seat_quota_probe_v1`）

备用席位平时没有对话，额度没人更新。节点侧加两件事，都要升级运行时节点才生效：

- Codex：按席位的环境读额度不消耗模型用量。每小时的额度采集除了当前席位，把其余已登录的席位也各读一次，上报时带各自的席位号。
- 新操作 `seat-quota-probe`（参数 `seat_id`）：点名读某一个席位。Codex 读额度接口；Claude 的额度只随真实请求返回，所以用这个席位的环境直接跑一次最小的 CLI 请求（与健康检查同一种：只回 OK、不用工具、一轮，`stream-json` 输出里读 `rate_limit_event`）。结果随操作返回，不单独上报。OpenCode 没有额度数据。

这个任务只改 `runtime_daemon/` 与它的测试；平台侧（发操作、保存结果）在任务 7。

**Files:**
- Modify: `runtime_daemon/agent.py`（`SEAT_OPERATIONS` 之后、`Agent.seat_operation` 之后、`Agent.dispatch`）
- Modify: `runtime_daemon/daemon.py`（import、`ASSISTANT_ONLY_OPERATIONS`、新的模块级函数、`RuntimeAgent.probe_rate_limits`、`Daemon.discover`）
- Modify: `runtime_daemon/README.md`（助理专用实例接受的操作清单）
- Test: `tests/unit/test_runtime_seats.py`、`tests/unit/test_runtime_daemon_health.py`、`tests/unit/test_runtime_daemon_assistant.py`

**Interfaces:**
- Produces: 节点操作 `{"type": "seat-quota-probe", "seat_id": <席位>}` → `{"success": True, "seat_id": <席位>, "rate_limits": {...}}`。`rate_limits` 是平台 `Quota` 能解析的形状：`five_hour` / `seven_day`（各 `{"used_percentage": 0～100, "resets_at": 秒}`）、可选 `plan_type`、`observed_at`，固定带 `"seat_id"` 与 `"source": "probe"`；请求成功但没有额度数据时是 `{"read_status": "no_data", "seat_id", "source": "probe"}`。失败时抛 `OperationError`（固定文案）。
- Produces: 节点能力 `capabilities[provider]["seat_quota_probe_v1"]`：装了 CLI 的 Claude、Codex 为 `True`，OpenCode 为 `False`，没装的不带这个键。
- Produces: Codex 定时采集对每个已登录的备用席位各发一条 `relay/rate-limits` 上报，`rate_limits.seat_id` 是那个席位。未升级的平台会忽略非当前席位的上报，不报错。

- [ ] **Step 1: 写失败的测试（席位读额度）**

加到 `tests/unit/test_runtime_seats.py` 末尾（`module`、`DEFAULT`、`OperationError`、`daemon` 夹具、`json`、`sys`、`textwrap`、`Path`、`pytest` 这个文件都已有）：

```python
def test_codex_periodic_probe_reads_every_signed_in_seat(daemon, monkeypatch):
    agent = module.RuntimeAgent(daemon, "codex", "relay-codex")
    ready = daemon.seats.create("codex", "B")
    signed_out = daemon.seats.create("codex", "C")
    daemon.capabilities["codex"] = {
        "installed": True,
        "login": "ready",
        "plan_type": "pro",
        "seats": [
            {"id": DEFAULT, "login": "ready", "active": True},
            {"id": ready, "login": "ready", "active": False},
            {"id": signed_out, "login": "required", "active": False},
        ],
    }
    homes = []

    def limits(env=None):
        homes.append((env or {}).get("CODEX_HOME"))
        return {"seven_day": {"used_percentage": len(homes)}}

    reports = []
    monkeypatch.setattr(agent, "codex_limits", limits)
    monkeypatch.setattr(agent, "report", lambda endpoint, body: reports.append(body["rate_limits"]))
    agent.probe_rate_limits()
    # 当前席位照旧（带套餐）；备用席位只读已登录的，带自己的席位号。
    assert homes == [None, str(daemon.seats.directory("codex", ready))]
    assert reports == [
        {
            "seat_id": DEFAULT,
            "plan_type": "pro",
            "seven_day": {"used_percentage": 1},
            "source": "probe",
        },
        {"seven_day": {"used_percentage": 2}, "seat_id": ready, "source": "probe"},
    ]
    agent.stop.set()


def test_standby_seat_read_failure_is_not_reported(daemon, monkeypatch):
    agent = module.RuntimeAgent(daemon, "codex", "relay-codex")
    seat = daemon.seats.create("codex", "B")
    daemon.capabilities["codex"] = {
        "installed": True,
        "login": "ready",
        "seats": [
            {"id": DEFAULT, "login": "ready", "active": True},
            {"id": seat, "login": "ready", "active": False},
        ],
    }

    def limits(env=None):
        if (env or {}).get("CODEX_HOME"):
            raise OperationError("Codex 未返回额度数据")
        return {"seven_day": {"used_percentage": 9}}

    reports = []
    monkeypatch.setattr(agent, "codex_limits", limits)
    monkeypatch.setattr(agent, "report", lambda endpoint, body: reports.append(body["rate_limits"]))
    agent.probe_rate_limits()
    assert [r["seat_id"] for r in reports] == [DEFAULT]
    agent.stop.set()


def fake_claude(tmp_path, monkeypatch, output: str = "", code: int = 0) -> Path:
    """假的 claude：把收到的参数、CLAUDE_CONFIG_DIR 与当前目录记进文件，再输出 output。"""
    record = tmp_path / "claude-call.json"
    canned = tmp_path / "claude-output.txt"
    canned.write_text(output)
    script = tmp_path / "fake-claude"
    script.write_text(
        "#!"
        + sys.executable
        + "\n"
        + textwrap.dedent(
            f"""
            import json, os, sys
            call = {{"argv": sys.argv[1:], "home": os.environ.get("CLAUDE_CONFIG_DIR")}}
            call["cwd"] = os.getcwd()
            json.dump(call, open({str(record)!r}, "w"))
            sys.stdout.write(open({str(canned)!r}).read())
            sys.exit({code})
            """
        )
    )
    script.chmod(0o700)
    monkeypatch.setattr(module.shutil, "which", lambda name: str(script))
    return record


def test_claude_seat_quota_probe_sends_one_minimal_request_as_that_seat(
    daemon, monkeypatch, tmp_path
):
    events = [
        {"type": "system", "subtype": "init"},
        {
            "type": "rate_limit_event",
            "rate_limit_info": {
                "rateLimitType": "five_hour",
                "utilization": 0.425,
                "resetsAt": 1792468800,
                "unifiedWindows": {"seven_day": {"utilization": 0.07, "resetsAt": 1792900000}},
            },
        },
        {"type": "result", "result": "OK"},
    ]
    output = "not json\n" + "\n".join(json.dumps(e) for e in events) + "\n"
    record = fake_claude(tmp_path, monkeypatch, output)
    agent = module.RuntimeAgent(daemon, "claude", "relay-claude")
    seat = daemon.seats.create("claude", "张三")
    result = agent.dispatch({"type": "seat-quota-probe", "seat_id": seat})
    limits = result["rate_limits"]
    assert result["success"] is True and result["seat_id"] == seat
    assert limits["five_hour"] == {"used_percentage": 42.5, "resets_at": 1792468800}
    assert limits["seven_day"] == {"used_percentage": 7.0, "resets_at": 1792900000}
    assert limits["seat_id"] == seat and limits["source"] == "probe" and limits["observed_at"]
    call = json.loads(record.read_text())
    # 用的是这个席位的配置目录，请求与健康检查同一种：只回 OK、不用工具、一轮。
    assert call["home"] == str(daemon.seats.directory("claude", seat))
    assert call["argv"] == [
        "-p",
        "Reply OK. Do not use any tools.",
        "--verbose",
        "--output-format",
        "stream-json",
        "--max-turns",
        "1",
        "--permission-mode",
        "plan",
    ]
    assert Path(call["cwd"]).name == ".coreman-health"
    # 不换当前席位、不换驱动。
    assert daemon.seats.active("claude") == DEFAULT and daemon.driver_gen["claude"] == 0
    with pytest.raises(OperationError, match="席位不存在"):
        agent.dispatch({"type": "seat-quota-probe", "seat_id": "bbbbbbbbbbbb"})
    agent.stop.set()


def test_claude_seat_quota_probe_without_quota_events(daemon, monkeypatch, tmp_path):
    fake_claude(tmp_path, monkeypatch, json.dumps({"type": "result", "result": "OK"}) + "\n")
    agent = module.RuntimeAgent(daemon, "claude", "relay-claude")
    result = agent.dispatch({"type": "seat-quota-probe", "seat_id": DEFAULT})
    assert result["rate_limits"] == {
        "read_status": "no_data",
        "seat_id": DEFAULT,
        "source": "probe",
    }
    fake_claude(tmp_path, monkeypatch, "", code=1)
    with pytest.raises(OperationError, match="已登录"):
        agent.dispatch({"type": "seat-quota-probe", "seat_id": DEFAULT})
    opencode = module.RuntimeAgent(daemon, "opencode", "relay-opencode")
    with pytest.raises(OperationError, match="没有额度数据"):
        opencode.dispatch({"type": "seat-quota-probe", "seat_id": DEFAULT})
    agent.stop.set()
    opencode.stop.set()


def test_codex_seat_quota_probe_reads_limits_with_the_seat_environment(daemon, monkeypatch):
    agent = module.RuntimeAgent(daemon, "codex", "relay-codex")
    seat = daemon.seats.create("codex", "B")
    homes = []

    def limits(env=None):
        homes.append((env or {}).get("CODEX_HOME"))
        return {"plan_type": "pro", "five_hour": {"used_percentage": 3}}

    monkeypatch.setattr(agent, "codex_limits", limits)
    result = agent.dispatch({"type": "seat-quota-probe", "seat_id": seat})
    assert homes == [str(daemon.seats.directory("codex", seat))]
    assert result["rate_limits"] == {
        "plan_type": "pro",
        "five_hour": {"used_percentage": 3},
        "seat_id": seat,
        "source": "probe",
    }
    agent.stop.set()
```

- [ ] **Step 2: 写失败的测试（能力声明与助理实例的放行清单）**

加到 `tests/unit/test_runtime_daemon_health.py` 末尾：

```python
async def test_discovery_declares_seat_quota_probe_only_where_quota_exists(
    healing_daemon, monkeypatch
):
    daemon = healing_daemon
    await daemon.discover()
    assert daemon.capabilities["claude"]["seat_quota_probe_v1"] is True
    # 没装的 AI 不声明。
    assert "seat_quota_probe_v1" not in daemon.capabilities["codex"]
    # OpenCode 没有额度数据。
    declare_capabilities(daemon, monkeypatch, "opencode", {})
    await daemon.discover()
    assert daemon.capabilities["opencode"]["seat_quota_probe_v1"] is False
```

`tests/unit/test_runtime_daemon_assistant.py` 的 `ALLOWED_OPERATIONS` 列表末尾，在 `"seat-remove",` 之后加一行：

```python
    "seat-quota-probe",
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_runtime_seats.py tests/unit/test_runtime_daemon_health.py::test_discovery_declares_seat_quota_probe_only_where_quota_exists tests/unit/test_runtime_daemon_assistant.py::test_the_allow_list_is_exactly_what_the_platform_sends_an_assistant_node -q`
Expected: 新加的席位用例里四条 FAIL（定时采集只报了当前席位；`seat-quota-probe` 不是已知操作），`test_standby_seat_read_failure_is_not_reported` PASS（回归保护：备用席位读不到时不多报）；能力声明用例 FAIL（`KeyError: 'seat_quota_probe_v1'`），放行清单用例 FAIL（两边集合不等）。

- [ ] **Step 4: 操作入口**

`runtime_daemon/agent.py`。在

```python
SEAT_OPERATIONS = frozenset(
    {"seat-create", "seat-login-start", "seat-login-complete", "seat-activate", "seat-remove"}
)
```

之后加：

```python
# 按席位读一次额度，见 RuntimeAgent.seat_quota_probe。
SEAT_QUOTA_PROBE = "seat-quota-probe"
```

`Agent` 类里，在

```python
    def seat_operation(self, kind: str, data: dict) -> dict:
        """席位管理；由运行时守护进程实现。"""
        raise OperationError("当前环境不支持席位管理")
```

之后加：

```python
    def seat_quota_probe(self, data: dict) -> dict:
        """按席位读一次额度；由运行时守护进程实现。"""
        raise OperationError("当前环境不支持席位管理")
```

`Agent.dispatch` 里，在

```python
        if kind in SEAT_OPERATIONS:
            return self.seat_operation(kind, data)
```

之前加（不能并进 `SEAT_OPERATIONS`：`seat_operation` 的最后一个分支是「移除」）：

```python
        if kind == SEAT_QUOTA_PROBE:
            return self.seat_quota_probe(data)
```

- [ ] **Step 5: 守护进程实现**

`runtime_daemon/daemon.py`。

(a) import 区把

```python
    COMMAND_CANCEL,
    SEAT_OPERATIONS,
    Agent,
```

改成

```python
    COMMAND_CANCEL,
    SEAT_OPERATIONS,
    SEAT_QUOTA_PROBE,
    Agent,
```

(b) `ASSISTANT_ONLY_OPERATIONS` 里把

```python
        "workspace-remove",
        *SEAT_OPERATIONS,
    }
```

改成

```python
        "workspace-remove",
        *SEAT_OPERATIONS,
        SEAT_QUOTA_PROBE,
    }
```

(c) 在 `def assistant_only_refusal(` 之前加：

```python
# 能按席位读额度的 AI（节点据此声明 seat_quota_probe_v1）；OpenCode 没有额度数据。
SEAT_QUOTA_PROVIDERS = ("claude", "codex")
# Claude 按席位读额度要发一次真实请求，最多等这么久（秒）。
SEAT_PROBE_TIMEOUT = 90


def claude_rate_limit_windows(output: str) -> dict:
    """从 CLI 的 stream-json 输出里取 rate_limit_event 带的两个窗口，口径与驱动一致
    （drivers/cmd/relay-claude/rate_limits.go）：utilization 是 0..1 的比例，resetsAt 是秒。"""
    out: dict = {}
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        info = event.get("rate_limit_info") if isinstance(event, dict) else None
        if not isinstance(info, dict):
            continue
        windows = {}
        if info.get("utilization") is not None:
            windows[info.get("rateLimitType")] = info
        if isinstance(info.get("unifiedWindows"), dict):
            windows.update(info["unifiedWindows"])
        for name, window in windows.items():
            if name not in ("five_hour", "seven_day") or not isinstance(window, dict):
                continue
            used = window.get("utilization")
            if isinstance(used, bool) or not isinstance(used, (int, float)):
                continue
            entry: dict = {"used_percentage": min(100.0, max(0.0, round(used * 1000) / 10))}
            resets = window.get("resetsAt")
            if isinstance(resets, int) and not isinstance(resets, bool) and resets > 0:
                entry["resets_at"] = resets
            out[name] = entry
    return out


def claude_seat_limits(env: dict, directory: Path) -> dict:
    """用给定席位的环境发一次最小请求，读它带回的额度。Claude 的额度只随真实请求返回；请求与
    健康检查同一种（只回 OK、不用工具、一轮），在健康检查目录里跑。"""
    path = shutil.which("claude")
    if not path:
        raise OperationError("未安装 CLI")
    directory.mkdir(exist_ok=True)
    command = [
        path,
        "-p",
        "Reply OK. Do not use any tools.",
        "--verbose",
        "--output-format",
        "stream-json",
        "--max-turns",
        "1",
        "--permission-mode",
        "plan",
    ]
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=SEAT_PROBE_TIMEOUT,
            env=env,
            cwd=str(directory),
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OperationError("额度请求没有完成") from exc
    windows = claude_rate_limit_windows(proc.stdout)
    if windows:
        return {**windows, "observed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if proc.returncode != 0:
        raise OperationError("额度请求没有完成，请确认该席位已登录")
    # 请求成功但没有额度事件（按量计费的账号没有订阅窗口）。
    return {"read_status": "no_data"}
```

(d) `RuntimeAgent.probe_rate_limits` 结尾的

```python
        self._probe_rate_limits(
            context,
            read_limits,
            generation=generation,
            is_current=lambda: self.daemon.driver_gen[self.provider] == generation,
        )
```

改成

```python
        try:
            self._probe_rate_limits(
                context,
                read_limits,
                generation=generation,
                is_current=lambda: self.daemon.driver_gen[self.provider] == generation,
            )
        finally:
            if self.provider == "codex":
                self.probe_standby_seats(seat_id)
```

并在这个方法之后（仍在 `RuntimeAgent` 类里）加三个方法：

```python
    def probe_standby_seats(self, current: str) -> None:
        """Codex 按席位的环境读额度不消耗模型用量：其余已登录的席位也各读一次，带席位号上报。
        备用席位读不到不上报失败（实例上显示的不是它），也不影响别的席位。"""
        seats = self.daemon.seats
        for seat in (self.daemon.capabilities.get(self.provider) or {}).get("seats") or []:
            seat_id = seat.get("id")
            if (
                seat_id == current
                or seat.get("login") != "ready"
                or seat_id not in seats.ids(self.provider)
            ):
                continue
            try:
                limits = self.codex_limits(env=seats.env(self.provider, seat_id))
                self.report(
                    "relay/rate-limits",
                    {"rate_limits": {**limits, "seat_id": seat_id, "source": "probe"}},
                )
            except OperationError:
                continue

    def seat_limits(self, seat_id: str) -> dict:
        """按席位读一次额度：Codex 问 app-server（不消耗模型用量），Claude 发一次最小请求。"""
        env = self.daemon.seats.env(self.provider, seat_id)
        if self.provider == "codex":
            return self.codex_limits(env=env)
        if self.provider == "claude":
            return claude_seat_limits(env, self.root / ".coreman-health")
        raise OperationError("这种 AI 没有额度数据")

    def seat_quota_probe(self, data: dict) -> dict:
        """平台点名读某个席位的额度（不要求是当前席位）；结果随操作返回，由平台按账号保存。"""
        seat_id = self.daemon.seats.require(self.provider, data.get("seat_id"))
        limits = self.seat_limits(seat_id)
        return {
            "success": True,
            "seat_id": seat_id,
            "rate_limits": {**limits, "seat_id": seat_id, "source": "probe"},
        }
```

(e) `Daemon.discover` 里，在

```python
                cap["seat_switch_v1"] = True
```

之后加：

```python
                # 能按席位读额度（seat-quota-probe），Codex 还会定时读所有已登录的席位。
                cap["seat_quota_probe_v1"] = provider in SEAT_QUOTA_PROVIDERS
```

- [ ] **Step 6: 说明文档里的操作清单**

`runtime_daemon/README.md` 里「节点命令只接平台对助理所在节点会发的几种」那一条，把

```
席位的五个操作（`seat-create`、`seat-login-start`、`seat-login-complete`、`seat-activate`、`seat-remove`），
```

改成

```
席位的五个操作（`seat-create`、`seat-login-start`、`seat-login-complete`、`seat-activate`、`seat-remove`）和按席位读额度的 `seat-quota-probe`，
```

（原文在同一行里，只改这一小段，其余不动。）

- [ ] **Step 7: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/unit/test_runtime_seats.py tests/unit/test_runtime_daemon_health.py tests/unit/test_runtime_daemon_assistant.py tests/unit/test_runtime_daemon.py tests/unit/test_runtime_agent.py tests/unit/test_runtime_daemon_errors.py -q`
Expected: 全部 PASS。

Run: `uv run ruff check runtime_daemon tests/unit/test_runtime_seats.py tests/unit/test_runtime_daemon_health.py tests/unit/test_runtime_daemon_assistant.py && uv run ruff format --check runtime_daemon tests/unit/test_runtime_seats.py tests/unit/test_runtime_daemon_health.py tests/unit/test_runtime_daemon_assistant.py`
Expected: 无报错。（Go 驱动没有改动，不用跑 `go test`。）

- [ ] **Step 8: Commit**

提交说明主题：`feat(runtime-daemon): 节点按席位读额度，Codex 定时读所有已登录的席位`

```bash
git add runtime_daemon/agent.py runtime_daemon/daemon.py runtime_daemon/README.md tests/unit/test_runtime_seats.py tests/unit/test_runtime_daemon_health.py tests/unit/test_runtime_daemon_assistant.py
git commit -F .superpowers/auto-switch/commit-msg.txt
```

---

### Task 7: 平台按席位读额度：核心函数、接口、命令行

平台让节点用指定席位读一次额度，把结果按这个席位的账号保存。第 2 期会在「备用席位成为候选、它的账号 30 分钟内没有观测」时自动调同一个核心函数；这一期先给管理员一个按需入口。节点没有声明 `seat_quota_probe_v1` 时不发操作。

**Files:**
- Create: `coreman/core/relay/seat_probe.py`
- Modify: `coreman/core/relay/agent_client.py`（`OPERATIONS`）
- Modify: `coreman/api/routers/runtime_protocol.py`（`Capability`）
- Modify: `coreman/api/routers/runtime_seats.py`
- Modify: `coreman/admin_cli/runtimes.py`
- Test: `tests/api/test_runtime_seats.py`、`tests/api/test_admin_cli_runtimes.py`

**Interfaces:**
- Consumes: 任务 6 的节点操作 `seat-quota-probe` 及其返回形状；任务 2 的 `save_quota`（非当前席位的上报写到那个席位的账号上）；任务 5 的 `runtime_seats.seats_out`。
- Produces（`coreman.core.relay.seat_probe`）:
  - `CAPABILITY = "seat_quota_probe_v1"`。
  - `class SeatProbeUnsupported(Exception)`。
  - `supported(node: RuntimeNode | None, provider: str) -> bool`。
  - `async probe_seat_quota(session, relay: RelayServer, seat_id: str, cipher: Cipher | None) -> bool`：返回是否读到了用量；调用前不要持有数据库锁（它会先提交再等节点）；节点失败抛 `AgentError`；不提交保存结果，由调用方提交。
- Produces（接口）: `POST /api/admin/runtime-nodes/{node_id}/{provider}/seats/{seat_id}/quota-probe`（平台管理员、AI 委员会）→ `{"code": 0, "data": {"observed": bool, "seats": [...带 quota...]}}`；节点未声明能力或是 OpenCode 时 409；节点操作失败时 422（带节点给的原因）或 502。审计动作 `runtime.seat_quota_probe`。
- Produces（命令行）: `coreman runtimes seat-probe <节点> <AI> <席位>`。
- Produces: 平台心跳模型 `Capability.seat_quota_probe_v1: StrictBool = False`（不加的话心跳会把节点报的这个键丢掉）。

- [ ] **Step 1: 写失败的测试（接口）**

加到 `tests/api/test_runtime_seats.py` 末尾：

```python
async def test_seat_quota_probe_saves_the_standby_seat_quota_on_its_account(
    client, db_session, monkeypatch
):
    from coreman.core.relay import seat_probe

    node, relay = await prepare(client, db_session)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats()},
    }
    relay.rate_limit_7d_used_pct = Decimal("80")
    await db_session.commit()
    calls = []

    async def agent(relay, cipher, operation, payload=None):
        calls.append((operation, payload))
        return {
            "success": True,
            "seat_id": SEAT,
            "rate_limits": {"seven_day": {"used_percentage": 12.5}, "source": "probe"},
        }

    monkeypatch.setattr(seat_probe, "call_agent", agent)
    # 未升级的节点没有声明能力：不发操作。
    refused = await client.post(f"{base(node)}/{SEAT}/quota-probe")
    assert refused.status_code == 409 and "升级" in refused.json()["message"] and not calls
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seat_quota_probe_v1": True},
    }
    await db_session.commit()
    done = await client.post(f"{base(node)}/{SEAT}/quota-probe")
    assert done.status_code == 200, done.text
    assert calls == [("seat-quota-probe", {"seat_id": SEAT})]
    data = done.json()["data"]
    assert data["observed"] is True
    listed = {s["id"]: s["quota"] for s in data["seats"]}
    assert listed[SEAT]["rate_limit_7d_used_pct"] == 12.5
    # 当前席位（另一个账号）还没有账号记录：显示实例上的额度，实例也没被这次读取改动。
    assert listed["default"]["rate_limit_7d_used_pct"] == 80.0
    await db_session.refresh(relay)
    assert relay.rate_limit_7d_used_pct == Decimal("80")
    row = await db_session.get(RuntimeAccount, ("claude", "b@example.com"))
    assert row is not None and row.seven_day_used_pct == Decimal("12.5")
    action = await db_session.scalar(
        select(AuditLog.action).where(AuditLog.action == "runtime.seat_quota_probe")
    )
    assert action == "runtime.seat_quota_probe"


async def test_seat_quota_probe_without_usage_and_node_errors(client, db_session, monkeypatch):
    from coreman.core.relay import seat_probe

    node, _ = await prepare(client, db_session)
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seats": seats(), "seat_quota_probe_v1": True},
    }
    await db_session.commit()
    reply: dict = {"success": True, "rate_limits": {"read_status": "no_data"}}

    async def agent(relay, cipher, operation, payload=None):
        if isinstance(reply.get("error"), Exception):
            raise reply["error"]
        return reply

    monkeypatch.setattr(seat_probe, "call_agent", agent)
    empty = await client.post(f"{base(node)}/{SEAT}/quota-probe")
    assert empty.status_code == 200 and empty.json()["data"]["observed"] is False
    reply["error"] = AgentError("x", code="operation_failed", detail="额度请求没有完成")
    failed = await client.post(f"{base(node)}/{SEAT}/quota-probe")
    assert failed.status_code == 422 and "额度请求" in failed.json()["message"]


def test_heartbeat_keeps_the_seat_quota_probe_capability():
    from coreman.api.routers.runtime_protocol import Capability

    assert Capability.model_validate({"seat_quota_probe_v1": True}).seat_quota_probe_v1 is True
    assert Capability.model_validate({}).seat_quota_probe_v1 is False
```

- [ ] **Step 2: 写失败的测试（命令行）**

`tests/api/test_admin_cli_runtimes.py` 的 `test_seats_login_switch_and_remove` 里，在

```python
    code, _, err = await cli("runtimes", "seat-activate", "node-1", "claude", "bob", "--as", "ops")
    assert code == 1 and "--yes" in err
```

之前加：

```python
    # 按席位读额度：结果写到这个席位的账号上，席位清单里带出来。
    from coreman.core.relay import seat_probe

    async def probe_agent(relay, cipher, operation, payload=None):  # type: ignore[no-untyped-def]
        calls.append((operation, payload))
        return {"success": True, "rate_limits": {"seven_day": {"used_percentage": 12}}}

    monkeypatch.setattr(seat_probe, "call_agent", probe_agent)
    code, _, err = await cli("runtimes", "seat-probe", "node-1", "claude", "bob", "--as", "ops")
    assert code == 1 and "升级" in err
    node = await db_session.scalar(
        select(RuntimeNode)
        .where(RuntimeNode.name == "node-1")
        .execution_options(populate_existing=True)
    )
    node.capabilities = {
        **node.capabilities,
        "claude": {**node.capabilities["claude"], "seat_quota_probe_v1": True},
    }
    await db_session.commit()
    code, out, err = await cli("runtimes", "seat-probe", "node-1", "claude", "bob", "--as", "ops")
    assert code == 0, err
    assert calls[-1] == ("seat-quota-probe", {"seat_id": SEAT})
    assert "已读取席位" in out and "7d 12" in out
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py::test_seats_login_switch_and_remove -q`
Expected: 新加的三条接口用例 FAIL（`ModuleNotFoundError: coreman.core.relay.seat_probe`；`Capability` 没有 `seat_quota_probe_v1`），命令行用例 FAIL（没有 `seat-probe` 子命令）。

- [ ] **Step 4: 核心函数**

新建 `coreman/core/relay/seat_probe.py`：

```python
"""按席位读一次额度：让节点用指定席位去读（Codex 读额度接口，Claude 发一次最小请求），结果按
这个席位的账号写进 runtime_accounts。备用席位平时没有对话，靠它才知道还剩多少。

节点要声明 `seat_quota_probe_v1`；OpenCode 没有额度数据。
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.crypto import Cipher
from coreman.core.db.models import RelayServer, RuntimeNode
from coreman.core.relay.agent_client import call_agent
from coreman.core.relay.quota import parse_quota, save_quota

CAPABILITY = "seat_quota_probe_v1"


class SeatProbeUnsupported(Exception):
    """这台节点或这种 AI 读不了席位额度；`str()` 是给人看的原因。"""


def supported(node: RuntimeNode | None, provider: str) -> bool:
    cap = ((node.capabilities or {}).get(provider) or {}) if node is not None else {}
    return provider != "opencode" and cap.get(CAPABILITY) is True


async def probe_seat_quota(
    session: AsyncSession, relay: RelayServer, seat_id: str, cipher: Cipher | None
) -> bool:
    """读一次这个席位的额度并保存；返回是否读到了用量。

    调用前不要持有数据库锁：要等节点（Claude 的一次请求可能要几十秒）。节点不可达或操作失败时
    抛 AgentError；节点不支持时抛 SeatProbeUnsupported。提交由调用方做。
    """
    node = (
        await session.get(RuntimeNode, relay.runtime_node_id, populate_existing=True)
        if relay.runtime_node_id
        else None
    )
    if relay.model_provider == "opencode":
        raise SeatProbeUnsupported("OpenCode 没有额度数据")
    if not supported(node, relay.model_provider):
        raise SeatProbeUnsupported("请先升级 Runtime，再读取席位额度")
    # 等节点期间不占着事务。
    await session.commit()
    result = await call_agent(relay, cipher, "seat-quota-probe", {"seat_id": seat_id})
    quota = parse_quota(result.get("rate_limits"))
    if quota is None:
        return False
    quota = quota.model_copy(update={"seat_id": seat_id, "source": "probe"})
    await save_quota(session, relay.id, quota)
    return quota.read_status == "observed" and any(
        w is not None and w.used_percentage is not None for w in (quota.five_hour, quota.seven_day)
    )
```

`coreman/core/relay/agent_client.py` 的 `OPERATIONS` 集合里，在 `"seat-remove",` 之后加：

```python
    # 按席位读一次额度（节点声明 seat_quota_probe_v1 才发）。
    "seat-quota-probe",
```

`coreman/api/routers/runtime_protocol.py` 的 `Capability` 类里，在

```python
    seats: list[SeatState] = Field(default_factory=list, max_length=21)
```

之前加：

```python
    # 节点能按席位读额度（seat-quota-probe）。旧节点没有，管理台不给「刷新额度」。
    seat_quota_probe_v1: StrictBool = False
```

- [ ] **Step 5: 接口**

`coreman/api/routers/runtime_seats.py`。import 区把 `from coreman.core.relay import accounts` 改成 `from coreman.core.relay import accounts, seat_probe`。在 `@router.delete("/{node_id}/{provider}/seats/{seat_id}")` 之前加：

```python
@router.post("/{node_id}/{provider}/seats/{seat_id}/quota-probe")
async def probe_seat_quota(
    node_id: uuid.UUID,
    provider: Provider,
    seat_id: str,
    request: Request,
    actor: User = Depends(MANAGERS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """用这个席位读一次额度（Claude 会发一次最小请求，消耗极少量用量），写到它的账号上。"""
    _, relay = await target(session, node_id, provider)
    try:
        observed = await seat_probe.probe_seat_quota(
            session, relay, seat_path(seat_id), request.app.state.cipher
        )
    except seat_probe.SeatProbeUnsupported as exc:
        raise ApiError(409, 409, str(exc)) from exc
    except AgentError as exc:
        if exc.detail:
            raise ApiError(422, 422, exc.detail) from exc
        raise ApiError(502, 502, "席位操作未完成，请检查运行时在线状态") from exc
    await audit(
        session, request, actor, "runtime.seat_quota_probe", node_id, {"seat": [None, seat_id]}
    )
    await session.commit()
    seats = await seats_out(session, node_id, provider)
    return {"code": 0, "data": {"observed": observed, "seats": seats}}
```

- [ ] **Step 6: 命令行**

`coreman/admin_cli/runtimes.py`。`register_runtimes` 里，在

```python
    p = leaf(ops, "seat-remove", "移除席位（节点上的登录一并删除）", seat_remove)
    seat_args(p)
    add_yes(p)
```

之后加：

```python
    p = leaf(ops, "seat-probe", "用这个席位读一次额度（Claude 会发一次最小请求）", seat_probe)
    seat_args(p)
```

在 `seat_remove` 函数之后（`# ---- AI 实例 ----` 之前）加：

```python
async def seat_probe(c: AdminClient, args: argparse.Namespace) -> int:
    node = await find_node(c, args.node)
    seat = find_seat(node, args.provider, args.seat)
    data = await c.request("POST", f"{seat_base(node, args.provider)}/{seat}/quota-probe")
    done = f"已读取席位 {seat} 的额度" if data.get("observed") else f"席位 {seat} 没有读到额度数据"
    report_seats(args, data, done)
    return 0
```

- [ ] **Step 7: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py tests/api/test_runtime_protocol.py tests/api/test_relay_agent.py tests/api/test_runtime_accounts.py -q`
Expected: 全部 PASS。

Run: `uv run ruff check coreman/core/relay coreman/api/routers/runtime_seats.py coreman/api/routers/runtime_protocol.py coreman/admin_cli/runtimes.py tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py && uv run ruff format --check coreman/core/relay coreman/api/routers/runtime_seats.py coreman/api/routers/runtime_protocol.py coreman/admin_cli/runtimes.py tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py && uv run mypy coreman`
Expected: 无报错。

- [ ] **Step 8: Commit**

提交说明主题：`feat(runtime): 平台按席位读额度的接口与命令 runtimes seat-probe`

```bash
git add coreman/core/relay/seat_probe.py coreman/core/relay/agent_client.py coreman/api/routers/runtime_protocol.py coreman/api/routers/runtime_seats.py coreman/admin_cli/runtimes.py tests/api/test_runtime_seats.py tests/api/test_admin_cli_runtimes.py
git commit -F .superpowers/auto-switch/commit-msg.txt
```

---

### Task 8: 席位弹框显示各席位账号的额度

管理台的席位弹框：每个席位显示它账号此刻的额度和观测时间（取接口里席位的 `quota`，不再用实例上按席位存的旧快照）；账号已知用完时加一行「已用完，约 X 恢复」；节点声明了 `seat_quota_probe_v1` 时，已登录的席位多一个「刷新额度」。节点列表页（`RuntimeNodesView.vue`）不用改：它显示的账号取节点能力顶层的 `account`、额度取实例的列，这两处在任务 4 之后都跟着当前席位变。

**Files:**
- Modify: `web/src/api/runtimeNodes.ts`
- Modify: `web/src/api/types.ts`（`RelayOut`）
- Modify: `web/src/components/RuntimeSeatsDialog.vue`
- Modify: `web/src/i18n/zh.ts`、`web/src/i18n/en.ts`、`web/src/i18n/ja.ts`（`runtimeSeats`）
- Test: `web/tests/RuntimeSeatsDialog.spec.ts`

**Interfaces:**
- Consumes: 任务 5 的席位 `quota`、实例视图的 `account` / `plan_type`；任务 7 的 `POST …/seats/{席位}/quota-probe`（返回 `{observed, seats}`）；节点能力 `seat_quota_probe_v1`。
- Produces: `SeatQuota` 类型、`SeatState.quota?: SeatQuota | null`、`runtimeSeats.probeQuota(node, provider, seat)`；文案键 `runtimeSeats.refreshQuota`、`quotaRefreshed`、`quotaNoData`、`exhausted`。
- 兼容：接口不带 `quota`（滚动升级时旧的服务端）时退回原来的取法。

- [ ] **Step 1: 写失败的测试**

`web/tests/RuntimeSeatsDialog.spec.ts`。`vi.mock('@/api/runtimeNodes', …)` 里，在

```ts
    remove: vi.fn().mockResolvedValue({ seats: [seat('default', '', true)] }),
```

之后加一行：

```ts
    probeQuota: vi.fn().mockResolvedValue({ observed: true, seats: [] }),
```

在 `describe('RuntimeSeatsDialog', …)` 里最后一个 `it(…)` 之后（`describe` 的收尾 `})` 之前）加两条：

```ts
  it('shows each seat with its account quota and marks an exhausted account', async () => {
    const quota = (five: number | null, seven: number | null, exhausted: string | null = null) => ({
      rate_limit_5h_used_pct: five, rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: seven, rate_limit_7d_resets_at: null,
      rate_limit_probed_at: new Date().toISOString(), quota_observation: null, exhausted_until: exhausted,
    })
    const soon = new Date(Date.now() + 3600_000).toISOString()
    const past = new Date(Date.now() - 3600_000).toISOString()
    const wrapper = mountDialog({ seat_switch_v1: true, seats: [
      { ...seat('default', '', true), quota: quota(100, 40, soon) },
      // 备用席位用它账号的额度，不看实例上按席位存的旧快照（那里是 5%）。
      { ...seat('aaaaaaaaaaaa', '张三', false), quota: quota(61, null, past) },
      // 账号没有任何数据：不画进度条。
      { ...seat('bbbbbbbbbbbb', '李四', false), quota: null },
    ] })
    await flushPromises()
    expect(document.querySelectorAll('[data-test="quota-bar"]').length).toBe(4)
    expect(document.body.textContent).toContain('61%')
    expect(document.body.textContent).not.toContain('5%')
    // 只有还没到恢复时间的才标「已用完」。
    const marks = document.querySelectorAll('[data-test="seat-exhausted"]')
    expect(marks.length).toBe(1)
    expect(marks[0].textContent).toContain('已用完')
    // 未声明能力的节点没有「刷新额度」。
    expect(q('[data-test="probe-aaaaaaaaaaaa"]')).toBeNull()
    wrapper.unmount()
  })

  it('refreshes one seat quota on a runtime that supports it', async () => {
    const fresh = { rate_limit_5h_used_pct: 12, rate_limit_5h_resets_at: null, rate_limit_7d_used_pct: null, rate_limit_7d_resets_at: null, rate_limit_probed_at: new Date().toISOString(), quota_observation: null, exhausted_until: null }
    vi.mocked(runtimeSeats.probeQuota).mockResolvedValueOnce({ observed: true, seats: [{ ...seat('default', '', true), quota: null }, { ...seat('aaaaaaaaaaaa', '张三', false), quota: fresh }] } as never)
    const wrapper = mountDialog({ seat_switch_v1: true, seat_quota_probe_v1: true, seats: [{ ...seat('default', '', true), quota: null }, { ...seat('aaaaaaaaaaaa', '张三', false, 'required'), quota: null }, { ...seat('bbbbbbbbbbbb', '李四', false), quota: null }] })
    await flushPromises()
    // 未登录的席位读不了额度。
    expect(q('[data-test="probe-aaaaaaaaaaaa"]')).toBeNull()
    expect(document.querySelectorAll('[data-test="quota-bar"]').length).toBe(0)
    await click('[data-test="probe-bbbbbbbbbbbb"]')
    expect(runtimeSeats.probeQuota).toHaveBeenCalledWith('n1', 'claude', 'bbbbbbbbbbbb')
    expect(document.body.textContent).toContain('12%')
    expect(wrapper.emitted('changed')?.length).toBe(1)
    wrapper.unmount()
  })
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd web && npx vitest run tests/RuntimeSeatsDialog.spec.ts; cd ..`
Expected: 新加的两条 FAIL（备用席位显示的是旧快照的 5% 而不是 61%；没有「刷新额度」按钮）。原有三条 PASS。

- [ ] **Step 3: 类型与接口**

`web/src/api/runtimeNodes.ts`。把

```ts
export interface SeatState {
  id: string; label: string; account: string; login: 'ready' | 'required' | 'unknown'; active: boolean
}
```

改成

```ts
/** 席位的账号此刻的额度：与实例额度同名的几项，外加已知用完时预计恢复的时间。 */
export type SeatQuota = Pick<RelayOut, 'rate_limit_5h_used_pct' | 'rate_limit_5h_resets_at' | 'rate_limit_7d_used_pct' | 'rate_limit_7d_resets_at' | 'rate_limit_probed_at' | 'quota_observation'> & { exhausted_until: string | null }
export interface SeatState {
  id: string; label: string; account: string; login: 'ready' | 'required' | 'unknown'; active: boolean
  /** 额度按账号记；没有任何数据时为 null。升级前的服务端不返回这一项。 */
  quota?: SeatQuota | null
}
```

`Capability` 接口里，在

```ts
  seat_switch_v1?: boolean; seats?: SeatState[]
```

之后加：

```ts
  /** 节点能按席位读额度（席位弹框的「刷新额度」）；旧版 Daemon 缺省。 */
  seat_quota_probe_v1?: boolean
```

`runtimeSeats` 对象里，在 `remove: …` 那一项之后加：

```ts
  /** 用这个席位读一次额度；observed 为 false 表示没有读到用量。 */
  probeQuota: (node: string, provider: string, seat: string) =>
    call<{ observed: boolean; seats: SeatState[] }>(http.post(`${seatBase(node, provider)}/${seat}/quota-probe`)),
```

`web/src/api/types.ts` 的 `RelayOut` 里，把注释

```ts
  /** 没在用的席位上次采集到的额度，按席位 id；当前席位的额度在上面几列。 */
```

改成

```ts
  /** 当前席位登录的账号（邮箱小写；OpenCode 是服务商名）与套餐；换席位后跟着变。升级前的服务端不返回。 */
  account?: string | null; plan_type?: string | null
  /** 旧版切席位时存的快照，不再写入；各席位的额度见节点 capabilities 里席位的 quota。 */
```

（它下面的 `seat_quotas?: …` 那一行不动。）

- [ ] **Step 4: 弹框**

`web/src/components/RuntimeSeatsDialog.vue`。

(a) `<script setup>` 的 import 里，在 `import { errorMessage } from '@/utils/errors'` 之后加一行

```ts
import { formatDateTime } from '@/utils/format'
```

(b) 把

```ts
/** 当前席位用实例上的额度；其它席位用切走时存下的额度。 */
function quotaWindows(provider: string, seat: SeatState) {
  const backend = props.node.backends.find(b => b.model_provider === provider)
  if (!backend || seat.login === 'required') return []
  const source = seat.active ? backend : backend.seat_quotas?.[seat.id]
  if (!source) return []
  return observedQuotaWindows(source, provider)
}
```

换成

```ts
/** 每个席位显示它的账号此刻的额度（额度按账号记）。升级前的服务端不带 quota：当前席位用实例上的，其它席位用切走时存下的。 */
function quotaWindows(provider: string, seat: SeatState) {
  const backend = props.node.backends.find(b => b.model_provider === provider)
  if (!backend || seat.login === 'required') return []
  const source = seat.quota !== undefined ? seat.quota : (seat.active ? backend : backend.seat_quotas?.[seat.id])
  if (!source) return []
  return observedQuotaWindows(source, provider)
}
/** 已知用完、还没到预计恢复时间的席位：恢复时间；否则为空。 */
function exhaustedUntil(seat: SeatState) {
  const until = seat.quota?.exhausted_until
  return until && Date.parse(until) > Date.now() ? formatDateTime(until) : ''
}
const canProbe = (provider: string, seat: SeatState) =>
  props.node.capabilities[provider]?.seat_quota_probe_v1 === true && seat.login === 'ready'
async function refreshQuota(provider: string, seat: SeatState) {
  busy.value = `probe-${seat.id}`
  try {
    const result = await runtimeSeats.probeQuota(props.node.id, provider, seat.id)
    seats[provider] = result.seats
    if (result.observed) ElMessage.success(t('runtimeSeats.quotaRefreshed'))
    else ElMessage.warning(t('runtimeSeats.quotaNoData'))
    emit('changed')
  } catch (error) {
    ElMessage.error(errorMessage(error))
  } finally {
    busy.value = ''
  }
}
```

(c) 模板里 `<el-dialog` 的 `width="960px"` 改成 `width="1040px"`（多了一个按钮）。

(d) 额度那一列，把

```vue
                :state="w.state"
                :observed-at="w.observedAt"
              />
            </template>
          </el-table-column>
          <el-table-column
            :label="t('common.actions')"
            min-width="230"
          >
```

改成

```vue
                :state="w.state"
                :observed-at="w.observedAt"
              />
              <div
                v-if="exhaustedUntil(row)"
                class="seat-exhausted"
                data-test="seat-exhausted"
              >
                {{ t('runtimeSeats.exhausted', { time: exhaustedUntil(row) }) }}
              </div>
            </template>
          </el-table-column>
          <el-table-column
            :label="t('common.actions')"
            min-width="300"
          >
```

(e) 操作列里，在「移除」按钮

```vue
              <el-button
                v-if="row.id !== 'default'"
                text
                type="danger"
```

之前加：

```vue
              <el-button
                v-if="canProbe(provider, row)"
                text
                :loading="busy === `probe-${row.id}`"
                :data-test="`probe-${row.id}`"
                @click="refreshQuota(provider, row)"
              >
                {{ t('runtimeSeats.refreshQuota') }}
              </el-button>
```

(f) `<style scoped>` 里，在 `.seat-current { margin-left: 6px; }` 之后加一行

```css
.seat-exhausted { color: var(--el-color-danger); font-size: 12px; }
```

- [ ] **Step 5: 文案**

三个文件里 `runtimeSeats: { … }` 都是一整行，各自在行尾的最后一项之后加四项：

`web/src/i18n/zh.ts`：把行尾的 `expires: '{n} 分钟内有效' },` 改成

```ts
expires: '{n} 分钟内有效', refreshQuota: '刷新额度', quotaRefreshed: '额度已刷新', quotaNoData: '这个席位没有读到额度数据', exhausted: '已用完，约 {time} 恢复' },
```

`web/src/i18n/en.ts`：把行尾的 `expires: 'Valid for {n} minutes' },` 改成

```ts
expires: 'Valid for {n} minutes', refreshQuota: 'Refresh quota', quotaRefreshed: 'Quota refreshed', quotaNoData: 'No quota data came back for this seat', exhausted: 'Used up; back around {time}' },
```

`web/src/i18n/ja.ts`：把行尾的 `expires: '{n} 分間有効' },` 改成

```ts
expires: '{n} 分間有効', refreshQuota: '利用枠を更新', quotaRefreshed: '利用枠を更新しました', quotaNoData: 'このシートの利用枠データを取得できませんでした', exhausted: '使い切りました。{time} ごろ回復' },
```

（这三段在各自文件里都只出现一次；改之前用 `grep -c` 确认。）

- [ ] **Step 6: 跑测试确认通过**

Run: `cd web && npx vitest run tests/RuntimeSeatsDialog.spec.ts tests/RuntimeNodesView.spec.ts && npx vue-tsc --noEmit && npx eslint src/components/RuntimeSeatsDialog.vue src/api/runtimeNodes.ts src/api/types.ts src/i18n/zh.ts src/i18n/en.ts src/i18n/ja.ts tests/RuntimeSeatsDialog.spec.ts; cd ..`
Expected: vitest 全部 PASS；`vue-tsc` 与 `eslint` 无报错。

- [ ] **Step 7: Commit**

提交说明主题：`feat(web): 席位弹框显示各席位账号的额度，可按席位刷新`

```bash
git add web/src/api/runtimeNodes.ts web/src/api/types.ts web/src/components/RuntimeSeatsDialog.vue web/src/i18n/zh.ts web/src/i18n/en.ts web/src/i18n/ja.ts web/tests/RuntimeSeatsDialog.spec.ts
git commit -F .superpowers/auto-switch/commit-msg.txt
```

---

### Task 9: 更新日志、功能文档、静态检查

**Files:**
- Modify: `CHANGELOG.md`
- Create: `docs/features/runtime-auto-switch.md`
- Modify: `docs/features/runtime-seats.md`（「额度」一节、「实现」一节）
- Modify: `docs/admin-cli.md`（「席位」一节）

**Interfaces:**
- Consumes: 前八个任务的行为。不产生代码接口。

- [ ] **Step 1: CHANGELOG**

`CHANGELOG.md` 的 `## [Unreleased]` 下，`### Added` 标题之后的第一条之前加一条：

```markdown
- Runtime quota is now kept per signed-in account instead of per runtime instance. A new table, `runtime_accounts` (provider + lower-cased account; migration `0140`), holds the 5-hour and 7-day windows with their observation times, the plan, and `exhausted_until`. Every quota report is resolved to the account of the seat it came from (reports without a seat id count as the active seat, as before) and written to that account, including reports for a seat that is not the active one; the instance columns (`rate_limit_*`, `quota_observation`) stay and are refreshed from the account row on every instance whose active seat is that account, so the same account on two nodes always shows the same numbers and everything that reads the instance columns (the quota table in chat, the switch dialog, idle-server picking, API-task quota waits) is unchanged. A turn that ends as rate limited marks its account exhausted until the soonest future reset among windows at 90% or more, or for 30 minutes when no window explains it; a later observation with both windows under 90% clears it. Switching seats now replaces the instance's quota with the new seat's account in the same transaction (empty when that account has not been observed yet) instead of swapping per-seat snapshots; `relay_servers.seat_quotas` is no longer written. In the admin console's seat dialog, in `GET /api/admin/runtime-nodes` (each seat has a `quota`) and in `coreman runtimes seats`, every seat shows its account's current quota and observation time, with "used up, back around …" when the account is known to be exhausted; instances also return the active seat's `account` and `plan_type`. OpenCode only reports a provider name, so each OpenCode seat is its own account (keyed by provider name, node and seat) while the name shown stays the provider name. Nothing is backfilled: account rows appear with the first report after the upgrade and continue from the numbers the instance already had. See `docs/features/runtime-auto-switch.md`.
- Standby seats can have their quota read (needs runtime nodes upgraded; nodes declare `seat_quota_probe_v1`). Codex nodes read the limits of every signed-in seat during the hourly probe and report each with its seat id. For any Claude or Codex seat, "Refresh quota" in the seat dialog, `POST /api/admin/runtime-nodes/{node}/{provider}/seats/{seat}/quota-probe` and `coreman runtimes seat-probe <node> <provider> <seat>` read it on demand: Codex through the limits endpoint, Claude by sending one minimal request as that seat (it uses a very small amount of quota), without changing the active seat. OpenCode has no quota data. Nodes that have not been upgraded keep working; the action is not offered for them.
```

- [ ] **Step 2: 功能文档**

新建 `docs/features/runtime-auto-switch.md`：

```markdown
# 运行时自动切换

运行时账号的额度用完时，平台要能自己把 AI 员工换到还有余量的地方：先换本机的另一个席位，再换到别的机器，最后才换另一种 AI。这件事分期上线，设计见 [方案](../superpowers/specs/2026-11-28-runtime-auto-switch.md)。本页按期记录已经上线的部分；自动切换本身（第 2 期起）还没有上线，现在额度用完后仍由管理员手动切换（见 [运行时席位](runtime-seats.md)）。

## 额度按账号记（第 1 期）

5 小时和 7 天两个用量窗口属于登录的账号，不属于某台机器上的某个实例。以前额度存在实例上，换席位时互换快照，所以没在用的席位显示的是「上次切走时」的数字，同一个账号在另一台机器上刚更新过也看不到。现在：

- 每条额度上报（对话带回的、节点定时采集的）按它所属席位的账号记，同一个账号不管登录在几台机器、几个席位上，都是同一份数字。
- 实例上显示的额度是「当前席位的账号」的额度。一个账号的数字更新时，所有当前席位是它的实例一起变。
- 换席位后，实例上的账号和额度立刻换成新席位账号的。这个账号还没有被观测过时额度为空，等下一次对话、每小时的采集，或手动读一次（见下）。
- 一轮对话或定时任务撞了限，平台给这个账号记下「已用完」和预计恢复的时间：取用量到 90% 的窗口里最早的重置时间；看不出是哪个窗口时按 30 分钟后再试。之后观测到两个窗口都低于 90% 就清掉，否则到时间自动失效。OpenCode 没有额度数据，只有这个「已用完」状态；它的节点只报服务商名，所以每个 OpenCode 席位单独算一个账号，一个席位撞限不影响同名的其它席位。

### 在哪里看

- 「运行时管理」的节点列表：账号、两个窗口的用量，都是当前席位账号的。
- 节点的「席位」弹框：每个席位一行，显示它的账号此刻的额度和观测时间；账号已知用完时多一行「已用完，约 X 恢复」。
- 命令行：`coreman runtimes seats <节点> [AI]` 的「额度」「观测时间」两列；`coreman runtimes show <节点>` 里实例的额度。
- 聊天里的额度表、换运行时弹框照旧，读的是实例上的额度。

### 备用席位的额度

没在用的席位平时没有对话，额度不会自己更新：

- Codex：节点每小时采集额度时，把所有已登录的席位都读一遍（读额度不消耗模型用量）。
- Claude：额度只随真实请求返回。在席位弹框里点「刷新额度」，或执行 `coreman runtimes seat-probe <节点> claude <席位>`，节点用这个席位发一次最小请求（只回 OK、不用工具），读回两个窗口。会消耗极少量用量，不改变当前席位。Codex 席位也可以这样按需读。
- OpenCode：没有额度数据，没有这个操作。

这两项要升级运行时节点（节点声明 `seat_quota_probe_v1`）。没升级的节点一切照旧，只是弹框里没有「刷新额度」，备用席位的额度要等它成为当前席位后才更新。

### 设置

这一期没有新的设置，也不改变任何人看到的对话内容。

### 升级说明

- 数据库迁移 `0140` 新增 `runtime_accounts` 表，只增不减，上一个版本可以和它并存。
- 不回填数据：升级后每个账号在第一次上报时建记录，并从实例上已有的数字接着算；升级前按席位存下的快照，在对应账号有新观测之前仍会显示。
- `relay_servers.seat_quotas` 一列保留但不再写入。
- 接口：`GET /api/admin/runtime-nodes` 的每个席位多一项 `quota`，实例多 `account`、`plan_type`；新增 `POST /api/admin/runtime-nodes/{节点}/{AI}/seats/{席位}/quota-probe`（平台管理员、AI 委员会，记审计 `runtime.seat_quota_probe`）。

### 已知局限

- 同一个邮箱在同一种 AI 下有两个工作区或套餐时，它们共用一条账号记录，记录跟着最后一次上报变；各实例自己显示的额度不受影响。
- OpenCode 的席位之间不共享记录：同一个 API Key 登录在两个席位或两台机器上时，一处撞限不会让另一处显示「已用完」，要等它自己撞限。
```

- [ ] **Step 3: 席位文档里的「额度」一节**

`docs/features/runtime-seats.md`。把「## 额度」一节里的这一段

```
当前席位的额度显示在实例上，和原来一样。切换时，旧席位当时的额度存进 `relay_servers.seat_quotas`，再换上新席位上一次切走时存下的额度；从没用过的席位额度为空，等下一次对话或每小时的采集刷新。额度提醒和额度表照常按当前席位计算。
```

换成

```
额度按账号记（见 [运行时自动切换](runtime-auto-switch.md) 的「额度按账号记」）。弹框里每个席位显示的是它的账号此刻的额度和观测时间：同一个账号在别的节点上刚上报过，这里也跟着变。切换后实例上的额度立刻换成新席位账号的；这个账号还没有观测过时为空，等下一次对话、每小时的采集，或在弹框里点「刷新额度」。账号已知用完时显示「已用完，约 X 恢复」。额度提醒和额度表照常按当前席位计算。
```

「## 实现」一节里，把

```
- 接口：`POST /api/admin/runtime-nodes/{节点}/{AI}/seats`，以及 `…/seats/{席位}/login`、`…/login/complete`、`…/activate`、`DELETE …/seats/{席位}`，给平台管理员和 AI 委员会，并记审计（`runtime.seat_create`、`runtime.seat_login`、`runtime.seat_activate`、`runtime.seat_remove`）。
```

换成

```
- 接口：`POST /api/admin/runtime-nodes/{节点}/{AI}/seats`，以及 `…/seats/{席位}/login`、`…/login/complete`、`…/activate`、`…/quota-probe`、`DELETE …/seats/{席位}`，给平台管理员和 AI 委员会，并记审计（`runtime.seat_create`、`runtime.seat_login`、`runtime.seat_activate`、`runtime.seat_quota_probe`、`runtime.seat_remove`）。
- 节点声明 `seat_quota_probe_v1` 时能按席位读额度（节点操作 `seat-quota-probe`）。
```

- [ ] **Step 4: 命令行文档**

`docs/admin-cli.md` 的「### 席位」代码块里，在

```
coreman runtimes seat-remove node-1 claude bob --yes
```

之后加一行：

```
coreman runtimes seat-probe node-1 claude bob            # 用这个席位读一次额度（Claude 会发一次最小请求）
```

并在这个代码块之后的说明段落前加一句：

```
`seats` 的「额度」一列是每个席位的账号此刻的额度（额度按账号记），账号已知用完时带预计恢复时间。
```

- [ ] **Step 5: 静态检查**

Run: `uv run ruff check coreman runtime_daemon tests migrations && uv run ruff format --check coreman runtime_daemon tests migrations && uv run mypy coreman`
Expected: 无报错。

Run（公开仓库自查：新增内容里不应有本机路径，应没有输出）:

```bash
git diff main...HEAD -U0 | grep '^+' | grep -n -E '/(Users|home)/[a-z]'
```

不跑整个 pytest 测试集，不 push，不开 PR。

- [ ] **Step 6: Commit**

提交说明主题：`docs: 额度按账号记与按席位读额度的说明和更新日志`

```bash
git add CHANGELOG.md docs/features/runtime-auto-switch.md docs/features/runtime-seats.md docs/admin-cli.md
git commit -F .superpowers/auto-switch/commit-msg.txt
```

---

## Self-Review

- 规格 §4「数据」→ 任务 1（表）、任务 2（投影、快照列不再写在任务 4）。「写入」→ 任务 2（带席位号的上报按账号写）、任务 3（撞限写 `exhausted_until`）。「换席位」→ 任务 4（节点返回新账号是第 0 期做的）。「备用席位的额度」→ 任务 6（Codex 定时读、Claude 最小请求）、任务 7（按需入口；「成为候选时自动读」属于第 2 期，调 `probe_seat_quota`）。「显示」→ 任务 5（接口、命令行）、任务 8（席位弹框）；换运行时弹框、聊天里的额度表读实例列，不用改。
- 阶段说明的安全要求：单席位回归用例 `test_single_seat_report_fills_the_instance_as_before_and_the_account_row`，同账号两节点用例 `test_two_nodes_on_the_same_account_show_the_same_numbers`，都在任务 2；`tests/api/test_runtime_observations.py` 原有用例不改、全程通过。
- 名称一致：`seat_ref` / `SeatRef`、`lock`、`relay_state`、`account_state`、`store`、`projection`、`instances_on`、`note_limit_hit`、`clear_if_recovered`、`switch_seat_quota`、`load_accounts`、`seats_with_quota`、`seats_out`、`probe_seat_quota`、`seat_quota_probe_v1`、`seat-quota-probe` 在各任务里写法相同。
- 没有做的：按 100% 窗口直接写 `exhausted_until`；迁移里回填；自动换席位的任何决策（第 2 期）。
