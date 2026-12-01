# 首次上手：一键启动与引导 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 新团队用一个 Compose 文件起全套 CoreMan，进管理台后按四步引导（访问地址 → 运行时 → 第一个 AI 员工 → 第一条消息）完成上手。

**Architecture:** 后端新增引导状态服务（按实时数据计算四步状态）与两个接口；飞书扫码人首次私聊时认领为平台管理员；安装链接支持 `~/` 主目录；`coreman setup-info` 打印首次登录信息。部署新增独立的快速体验版 Compose 模板，随发布产物生成。前端新增 `/setup` 页、路由跳转、登录页提示、首页与布局提示条。

**Tech Stack:** Python 3 / FastAPI / SQLAlchemy async / Alembic / pytest；Vue 3 + Element Plus + vue-i18n + Vitest；Docker Compose；GitHub Actions。

**Spec:** `docs/superpowers/specs/2026-12-01-first-run-onboarding.md`

## Global Constraints

- 公开仓：代码、注释、测试、文档、提交信息不得出现公司名、内部域名、内网地址、本机路径；示例用 `example.com`、`demo-bot`。提交前按维护者本机约定做敏感词自查。
- 引导管理员密码不得写进任何日志或命令输出，只有 `setup-info` 在使用者主动运行时打印（`tests/unit/test_coreman_script.py` 已有断言，保持通过）。
- 新设置键 `onboarding_completed_at`：默认 `None`，值为 ISO 8601 字符串。
- 迁移编号接在 `0178` 后：`0179`。迁移只加不改。
- 快速体验版：`COREMAN_DEPLOYMENT=quickstart`；默认宿主端口 `8080`；`PUBLIC_BASE_URL` 默认 `http://localhost:8080`；仅供体验，不提供迁移到生产的路径。
- 前端新文案 zh / en / ja 三份齐全；en 不得含中日文字符、占位符与 zh 一致（`web/tests/i18n.spec.ts`）。文案里不要出现字面 `|`。
- 运行测试：后端 `uv run pytest -n auto`（不要只跑 `-n` 子集代替全量）；前端在 `web/` 下 `npm run lint && npx vue-tsc --noEmit && npx vitest run && npm run build`。
- 不改动现有功能：现有测试全部保持通过；生产 `deploy/docker-compose.yml` 不改。

## File Structure

后端
- Modify `coreman/core/config.py`：新增 `deployment` 字段。
- Modify `coreman/core/settings_schema.py`：新增 `onboarding_completed_at` 默认值。
- Create `coreman/core/onboarding.py`：引导状态计算、完成标记。
- Create `coreman/api/routers/onboarding.py`：`GET /api/admin/onboarding`、`POST /api/admin/onboarding/complete`。
- Modify `coreman/api/main.py`：注册路由。
- Modify `coreman/api/routers/auth_wecom.py`：`/api/auth/providers` 增加 `deployment`、`first_run_hint`。
- Create `migrations/versions/0179_onboarding_completed_for_existing.py`。
- Modify `coreman/core/runtime_nodes/common.py`、`coreman/api/routers/runtime_nodes.py`、`coreman/api/routers/runtime_protocol.py`、`runtime_daemon/install.sh`：`~/` 主目录。
- Create `coreman/core/onboarding_claim.py`；Modify `coreman/runtime/worker/chat/intake.py`：扫码人认领。
- Modify `coreman/cli.py`、`deploy/coreman`：`setup-info`。

部署
- Create `deploy/quickstart/compose.yaml`（模板，含 `__IMAGE_PREFIX__`、`__IMAGE_TAG__` 占位）。
- Create `deploy/quickstart/render.sh`：渲染模板。
- Modify `.github/workflows/release.yml`、`.github/workflows/ci.yml`。
- Create `tests/unit/test_quickstart_compose.py`。

前端
- Create `web/src/api/onboarding.ts`、`web/src/i18n/onboarding.ts`、`web/src/views/SetupView.vue`、`web/src/utils/botKey.ts`、`web/src/utils/botDefaults.ts`。
- Modify `web/src/api/types.ts`、`web/src/i18n/index.ts`、`web/src/router/index.ts`、`web/src/views/LoginView.vue`、`web/src/views/HomeView.vue`、`web/src/layouts/AdminLayout.vue`、BotForm（`emptyForm` 移到 `botDefaults.ts`）。
- Tests：`web/tests/SetupView.spec.ts`、`web/tests/botKey.spec.ts`，并更新 `router.spec.ts`、`LoginView.spec.ts`、`HomeView.spec.ts` 的 mock。

文档
- Modify `README.md`、`README.en.md`：快速开始改为快速体验版。

---

### Task 1: 部署类型与引导完成设置键

**Files:**
- Modify: `coreman/core/config.py`（`image_tag` 附近，约 97-100 行）
- Modify: `coreman/core/settings_schema.py:17-69`（`SETTING_DEFAULTS`）
- Test: `tests/unit/test_config.py`、`tests/api/test_settings.py`

**Interfaces:**
- Produces: `Settings.deployment: Literal["standard", "quickstart"]`（别名 `COREMAN_DEPLOYMENT`，默认 `"standard"`）；设置键 `"onboarding_completed_at"`（默认 `None`）。

- [ ] **Step 1: 写失败的测试**

`tests/unit/test_config.py` 末尾追加（沿用文件里的 `_env(monkeypatch, ...)` 辅助函数）：

```python
def test_deployment_defaults_to_standard(monkeypatch):
    _env(monkeypatch)
    assert Settings().deployment == "standard"


def test_deployment_quickstart(monkeypatch):
    _env(monkeypatch, COREMAN_DEPLOYMENT="quickstart")
    assert Settings().deployment == "quickstart"


def test_deployment_rejects_unknown(monkeypatch):
    _env(monkeypatch, COREMAN_DEPLOYMENT="other")
    with pytest.raises(ValidationError):
        Settings()
```

`tests/api/test_settings.py` 追加：

```python
async def test_onboarding_completed_at_default_is_null(admin_client):
    data = (await admin_client.get("/api/admin/settings")).json()["data"]
    assert data["onboarding_completed_at"] is None
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/unit/test_config.py tests/api/test_settings.py -k "deployment or onboarding" -v`
Expected: FAIL（`Settings` 没有 `deployment`；设置里没有该键）

- [ ] **Step 3: 实现**

`coreman/core/config.py`，在 `image_tag` 字段后加：

```python
    deployment: Literal["standard", "quickstart"] = Field(
        default="standard", alias="COREMAN_DEPLOYMENT"
    )
```

`coreman/core/settings_schema.py` 的 `SETTING_DEFAULTS` 里加一行（放在 `bootstrap_admin_enabled` 后面）：

```python
    # 首次上手引导完成（或跳过）的时间，ISO 8601；None 表示还没完成。
    "onboarding_completed_at": None,
```

不加进 `SettingsPatch`：只能通过引导接口写。

- [ ] **Step 4: 运行确认通过**

Run: `uv run pytest tests/unit/test_config.py tests/api/test_settings.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add coreman/core/config.py coreman/core/settings_schema.py tests/unit/test_config.py tests/api/test_settings.py
git commit -m "feat: add deployment type and onboarding completion setting"
```

---

### Task 2: 引导状态服务与接口

**Files:**
- Create: `coreman/core/onboarding.py`
- Create: `coreman/api/routers/onboarding.py`
- Modify: `coreman/api/main.py`（导入约 15/82 行，注册约 208 行附近）
- Test: `tests/api/test_onboarding.py`

**Interfaces:**
- Consumes: Task 1 的设置键；`coreman.core.runtime_nodes.transport.online(node) -> bool`；`BotLease.connection_state`；`ChatLog.status / error_code / error_message`。
- Produces:
  - `async def onboarding_status(session: AsyncSession, store: SettingsStore, public_base_url: str, deployment: str) -> dict[str, Any]`
  - `async def mark_completed(store: SettingsStore, user_id: uuid.UUID) -> str`（返回写入的 ISO 时间）
  - `async def is_completed(store: SettingsStore) -> bool`
  - HTTP：`GET /api/admin/onboarding`、`POST /api/admin/onboarding/complete`（仅 `platform_admin`）。响应结构见下。

响应 `data`：

```json
{
  "completed_at": null,
  "public_base_url": "http://localhost:8080",
  "deployment": "quickstart",
  "steps": {
    "runtime": {"done": false, "nodes": [{"id": "…", "name": "…", "online": true, "providers": {"claude": {"installed": true, "login": "ready"}}}]},
    "bot": {"done": false, "bot": null},
    "first_message": {"done": false, "last": null}
  }
}
```

- `address` 步骤只在前端比较 `location.origin` 与 `public_base_url`，后端不返回它的完成状态。
- `runtime.done`：存在 `is_active` 且在线、且任一 provider `installed and login == "ready"` 的节点。`nodes` 列出最近创建的 5 个节点。
- `bot.bot`：最近创建的、`kind == "standard"` 且 `enabled` 的员工：`{"id", "name", "platform", "connection_state", "heartbeat_at"}`；`done` 为 `connection_state == "subscribed"` 且心跳在 30 秒内。
- `first_message.last`：该员工最近一条 `chat_logs`：`{"status", "error_code", "error_message", "request_at"}`；`done` 为存在 `status == "success"` 的记录。

- [ ] **Step 1: 写失败的测试** `tests/api/test_onboarding.py`

```python
from datetime import timedelta

from coreman.core.db.models.bus import BotLease
from coreman.core.db.models.logs import ChatLog
from coreman.core.timeutil import now  # 若项目里 now() 在别处，按 transport.py 的导入改
from tests.api.conftest import login_as
from tests.fakes.runtime_node import add_node
from tests.integration.worker_helpers import seed_bot


async def _status(client):
    res = await client.get("/api/admin/onboarding")
    assert res.status_code == 200
    return res.json()["data"]


async def test_fresh_install_has_nothing_done(admin_client):
    data = await _status(admin_client)
    assert data["completed_at"] is None
    assert data["deployment"] == "standard"
    assert not data["steps"]["runtime"]["done"]
    assert not data["steps"]["bot"]["done"]
    assert not data["steps"]["first_message"]["done"]


async def test_runtime_done_needs_online_node_with_ready_login(admin_client, db_session):
    await add_node(db_session, heartbeat_at=now(), capabilities={"claude": {"installed": True, "login": "required"}})
    await db_session.commit()
    assert not (await _status(admin_client))["steps"]["runtime"]["done"]
    await add_node(db_session, name="n2", heartbeat_at=now(), capabilities={"codex": {"installed": True, "login": "ready"}})
    await db_session.commit()
    assert (await _status(admin_client))["steps"]["runtime"]["done"]


async def test_offline_node_does_not_count(admin_client, db_session):
    await add_node(db_session, heartbeat_at=now() - timedelta(minutes=5))
    await db_session.commit()
    assert not (await _status(admin_client))["steps"]["runtime"]["done"]


async def test_bot_and_first_message(admin_client, db_session):
    bot = await seed_bot(db_session)
    db_session.add(BotLease(bot_id=bot.id, platform=bot.platform, connection_state="subscribed", heartbeat_at=now()))
    await db_session.commit()
    data = await _status(admin_client)
    assert data["steps"]["bot"]["done"]
    assert data["steps"]["bot"]["bot"]["id"] == str(bot.id)
    assert not data["steps"]["first_message"]["done"]

    db_session.add(ChatLog(bot_id=bot.id, bot_key=bot.bot_key, platform=bot.platform, chat_type="single",
                           chat_id="c1", status="error", error_code="runtime_busy", error_message="busy"))
    await db_session.commit()
    data = await _status(admin_client)
    assert not data["steps"]["first_message"]["done"]
    assert data["steps"]["first_message"]["last"]["error_code"] == "runtime_busy"

    db_session.add(ChatLog(bot_id=bot.id, bot_key=bot.bot_key, platform=bot.platform, chat_type="single",
                           chat_id="c1", status="success"))
    await db_session.commit()
    assert (await _status(admin_client))["steps"]["first_message"]["done"]


async def test_complete_marks_time_and_is_idempotent(admin_client):
    first = (await admin_client.post("/api/admin/onboarding/complete")).json()["data"]["completed_at"]
    assert first
    second = (await admin_client.post("/api/admin/onboarding/complete")).json()["data"]["completed_at"]
    assert second == first
    assert (await _status(admin_client))["completed_at"] == first


async def test_members_forbidden(client, db_session):
    await login_as(client, db_session, role="member")
    assert (await client.get("/api/admin/onboarding")).status_code == 403
```

实现前先核对：`seed_bot`、`ChatLog`、`BotLease` 的必填列；`now()` 的导入路径与 `transport.py` 一致。测试里缺必填列就补上，不改断言。

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/api/test_onboarding.py -v`
Expected: FAIL（404，路由不存在）

- [ ] **Step 3: 实现服务** `coreman/core/onboarding.py`

```python
"""首次上手引导：四步的完成状态都按实时数据算，不另存进度。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models.bots import Bot
from coreman.core.db.models.bus import BotLease
from coreman.core.db.models.logs import ChatLog
from coreman.core.db.models.runtime_nodes import RuntimeNode
from coreman.core.runtime_nodes.transport import now, online
from coreman.core.settings_store import SettingsStore

KEY = "onboarding_completed_at"
LEASE_FRESH = timedelta(seconds=30)


async def is_completed(store: SettingsStore) -> bool:
    return bool(await store.get(KEY))


async def mark_completed(store: SettingsStore, user_id: uuid.UUID) -> str:
    current = await store.get(KEY)
    if current:
        return str(current)
    stamp = now().isoformat()
    await store.set(KEY, stamp, updated_by=user_id)
    return stamp


def _providers(node: RuntimeNode) -> dict[str, dict[str, Any]]:
    caps = node.capabilities or {}
    return {
        p: {"installed": bool(c.get("installed")), "login": c.get("login", "unknown")}
        for p, c in caps.items()
        if isinstance(c, dict)
    }


def _ready(node: RuntimeNode) -> bool:
    return node.is_active and online(node) and any(
        c["installed"] and c["login"] == "ready" for c in _providers(node).values()
    )


async def onboarding_status(
    session: AsyncSession, store: SettingsStore, public_base_url: str, deployment: str
) -> dict[str, Any]:
    nodes = list(
        await session.scalars(select(RuntimeNode).order_by(RuntimeNode.created_at.desc()).limit(5))
    )
    runtime = {
        "done": any(_ready(n) for n in nodes),
        "nodes": [
            {"id": str(n.id), "name": n.name, "online": online(n), "providers": _providers(n)}
            for n in nodes
        ],
    }
    row = (
        await session.execute(
            select(Bot, BotLease)
            .outerjoin(BotLease, BotLease.bot_id == Bot.id)
            .where(Bot.enabled, Bot.kind == "standard")
            .order_by(Bot.created_at.desc())
            .limit(1)
        )
    ).first()
    bot_out = None
    bot_done = False
    last = None
    first_done = False
    if row is not None:
        bot, lease = row
        state = lease.connection_state if lease else "disconnected"
        beat = lease.heartbeat_at if lease else None
        bot_done = state == "subscribed" and beat is not None and now() - beat <= LEASE_FRESH
        bot_out = {
            "id": str(bot.id),
            "name": bot.name,
            "platform": bot.platform,
            "connection_state": state,
            "heartbeat_at": beat.isoformat() if beat else None,
        }
        log = await session.scalar(
            select(ChatLog).where(ChatLog.bot_id == bot.id).order_by(ChatLog.created_at.desc()).limit(1)
        )
        if log is not None:
            last = {
                "status": log.status,
                "error_code": log.error_code,
                "error_message": log.error_message,
                "request_at": log.request_at.isoformat() if log.request_at else None,
            }
        first_done = (
            await session.scalar(
                select(ChatLog.id).where(ChatLog.bot_id == bot.id, ChatLog.status == "success").limit(1)
            )
        ) is not None
    return {
        "completed_at": await store.get(KEY),
        "public_base_url": public_base_url,
        "deployment": deployment,
        "steps": {
            "runtime": runtime,
            "bot": {"done": bot_done, "bot": bot_out},
            "first_message": {"done": first_done, "last": last},
        },
    }
```

若 `now` 不在 `transport.py` 导出，改为从项目统一的时间工具导入（与 `transport.py` 里 `online()` 使用的同一个）。`ChatLog.created_at` 若无索引也可以按 `request_at` 排序（有 `chat_logs_bot_time_idx`）——优先用 `request_at`。

- [ ] **Step 4: 实现路由** `coreman/api/routers/onboarding.py`

```python
"""首次上手引导的状态与完成标记（平台管理员）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session, get_store
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.core.audit import record_audit
from coreman.core.db.models.account import User
from coreman.core.onboarding import mark_completed, onboarding_status
from coreman.core.settings_store import SettingsStore

router = APIRouter(prefix="/api/admin/onboarding", tags=["onboarding"], dependencies=[Depends(verify_csrf)])
_ADMINS = require_roles("platform_admin")


@router.get("")
async def status(
    request: Request,
    _: User = Depends(_ADMINS),
    session: AsyncSession = Depends(get_session),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    cfg = request.app.state.settings
    data = await onboarding_status(session, store, cfg.public_base_url, cfg.deployment)
    return {"code": 0, "data": data}


@router.post("/complete")
async def complete(
    request: Request,
    actor: User = Depends(_ADMINS),
    session: AsyncSession = Depends(get_session),
    store: SettingsStore = Depends(get_store),
) -> dict[str, Any]:
    stamp = await mark_completed(store, actor.id)
    await record_audit(
        session,
        action="onboarding.complete",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="settings",
        target_id="onboarding_completed_at",
        diff={"onboarding_completed_at": [None, stamp]},
        ip=client_ip(request),
    )
    await session.commit()
    return {"code": 0, "data": {"completed_at": stamp}}
```

导入路径以 `coreman/api/routers/settings.py` 实际写法为准（`User` 模型、`get_store`、`client_ip` 的模块）。`coreman/api/main.py`：在路由导入列表加 `onboarding`，在 `app.include_router(settings_router.router)` 后加 `app.include_router(onboarding.router)`。

- [ ] **Step 5: 运行确认通过**

Run: `uv run pytest tests/api/test_onboarding.py -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add coreman/core/onboarding.py coreman/api/routers/onboarding.py coreman/api/main.py tests/api/test_onboarding.py
git commit -m "feat: onboarding status and completion API"
```

---

### Task 3: 登录页公开字段与已有部署免引导迁移

**Files:**
- Modify: `coreman/api/routers/auth_wecom.py:56-72`（`/api/auth/providers`）
- Create: `migrations/versions/0179_onboarding_completed_for_existing.py`
- Test: `tests/api/test_auth_providers.py`（若已有覆盖 providers 的测试文件则追加到那里：`grep -rln "/api/auth/providers" tests`）、迁移测试见 Step 1

**Interfaces:**
- Consumes: Task 1 `Settings.deployment`、设置键；Task 2 `is_completed`。
- Produces: `/api/auth/providers` 的 `data` 增加 `deployment: "standard"|"quickstart"` 与 `first_run_hint: bool`。

`first_run_hint` 为真当且仅当：引导未完成 且 `bootstrap_admin_enabled` 为真 且 配置了引导管理员用户名和密码 且 `wecom`、`feishu` 都为假 且 没有 OIDC。

- [ ] **Step 1: 写失败的测试**

```python
async def test_providers_first_run_hint(client, app):
    data = (await client.get("/api/auth/providers")).json()["data"]
    assert data["deployment"] == "standard"
    assert data["first_run_hint"] is True


async def test_providers_hint_off_after_onboarding(client, app):
    await app.state.settings_store.set("onboarding_completed_at", "2026-12-01T00:00:00+00:00")
    data = (await client.get("/api/auth/providers")).json()["data"]
    assert data["first_run_hint"] is False


async def test_providers_hint_off_when_bootstrap_disabled(client, app):
    await app.state.settings_store.set("bootstrap_admin_enabled", False)
    data = (await client.get("/api/auth/providers")).json()["data"]
    assert data["first_run_hint"] is False
```

迁移测试：先 `grep -rln "0178\|command.upgrade" tests` 找现有迁移测试写法并照搬；断言：库里有启用的 standard 员工时，升级到 0179 后 `settings` 里出现 `onboarding_completed_at`；没有员工时不出现。若项目没有逐个迁移的测试设施，在 `tests/api/test_onboarding.py` 里直接对 `db_session` 执行迁移里同一条 SQL 文本（从迁移模块导入常量 `MARK_SQL`）验证。

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/api/test_auth_providers.py -v`
Expected: FAIL（KeyError `deployment`）

- [ ] **Step 3: 实现 providers**

在 `providers()` 里组装返回值前计算：

```python
    store = request.app.state.settings_store
    wecom_on, feishu_on = ..., ...  # 沿用现有计算结果的变量
    oidc = settings.oidc_display_name if settings.oidc_enabled else None
    first_run_hint = (
        not await is_completed(store)
        and bool(await store.get("bootstrap_admin_enabled", default=True))
        and bool(settings.bootstrap_admin_username and settings.bootstrap_admin_password)
        and not wecom_on
        and not feishu_on
        and oidc is None
    )
    return {"code": 0, "data": {"wecom": wecom_on, "feishu": feishu_on, "oidc": oidc,
                                "deployment": settings.deployment, "first_run_hint": first_run_hint}}
```

（`is_completed` 从 `coreman.core.onboarding` 导入；变量名按现有函数实际命名调整。）

- [ ] **Step 4: 实现迁移** `migrations/versions/0179_onboarding_completed_for_existing.py`

```python
"""Mark onboarding as completed on deployments that already have AI employees.

Additive only: inserts one settings row when absent; older code ignores the key.
"""

from alembic import op

revision = "0179"
down_revision = "0178"
branch_labels = None
depends_on = None

MARK_SQL = """
INSERT INTO settings (key, value)
SELECT 'onboarding_completed_at', to_jsonb(to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"+00:00"'))
WHERE EXISTS (SELECT 1 FROM bots WHERE enabled AND kind = 'standard')
ON CONFLICT (key) DO NOTHING
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(MARK_SQL)


def downgrade() -> None:
    op.execute("DELETE FROM settings WHERE key = 'onboarding_completed_at'")
```

- [ ] **Step 5: 运行确认通过**

Run: `uv run pytest tests/api/test_auth_providers.py tests/api/test_onboarding.py -v`，再跑 `uv run pytest tests -k "migration" -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add coreman/api/routers/auth_wecom.py migrations/versions/0179_onboarding_completed_for_existing.py tests/
git commit -m "feat: expose first-run hint and skip onboarding on existing deployments"
```

---
### Task 4: 安装链接支持 `~/` 主目录

**Files:**
- Modify: `coreman/core/runtime_nodes/common.py:31-43`（新增 `install_root`）
- Modify: `coreman/api/routers/runtime_nodes.py:117-124`（`InstallIn.workspace_root` 改用 `install_root`）
- Modify: `coreman/api/routers/runtime_protocol.py`（enroll 中 `body.workspace_root != link.workspace_root` 的比较，约 422 行）
- Modify: `runtime_daemon/install.sh:30`
- Test: `tests/api/test_runtime_nodes*.py`（`grep -rln "install-links" tests/api` 找到现有文件追加）、`tests/unit/test_runtime_common.py`（若无则新建）

**Interfaces:**
- Produces: `def install_root(value: str) -> str`——接受 `absolute_root` 能接受的值，另外接受 `~/<相对路径>`（不含 `..`、控制字符，`~/` 后至少一段）；`def root_matches(link_root: str, node_root: str) -> bool`——`link_root` 以 `~/` 开头时，要求 `node_root` 是绝对路径且以 `~/` 后的相对段结尾；否则要求两者相等。

- [ ] **Step 1: 写失败的测试**

```python
import pytest

from coreman.core.runtime_nodes.common import install_root, root_matches


@pytest.mark.parametrize("value", ["~/CoreMan", "~/work/ai", "/home/ai"])
def test_install_root_accepts(value):
    assert install_root(value) == value


@pytest.mark.parametrize("value", ["~", "~/", "~/../x", "~user/x", "relative", "/", "~/a\x01"])
def test_install_root_rejects(value):
    with pytest.raises(ValueError):
        install_root(value)


def test_root_matches():
    assert root_matches("~/CoreMan", "/srv/demo/CoreMan")
    assert root_matches("~/work/ai", "/home/demo/work/ai")
    assert not root_matches("~/CoreMan", "/srv/demo/Other")
    assert not root_matches("~/CoreMan", "CoreMan")
    assert root_matches("/home/ai", "/home/ai")
    assert not root_matches("/home/ai", "/home/ai2")
```

API 测试（追加到安装链接的现有测试文件）：`POST /api/admin/runtime-nodes/install-links` 传 `workspace_root="~/CoreMan"` 返回 200；传 `"~/../x"` 返回 422。enroll 测试：找到现有 enroll 测试（`grep -rn "/api/runtime/enroll" tests`），复制一个用 `~/CoreMan` 链接、上报 `/home/demo/CoreMan` 的成功用例，以及上报 `/home/demo/Other` 的失败用例（期望与现有"主目录不一致"相同的错误码）。

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/unit/test_runtime_common.py -v`
Expected: FAIL（ImportError）

- [ ] **Step 3: 实现**

`coreman/core/runtime_nodes/common.py`：

```python
def install_root(value: str) -> str:
    """安装链接上的项目主目录：绝对路径，或在目标机器上按运行用户展开的 ``~/相对路径``。"""
    if value.startswith("~/"):
        rest = value[2:]
        parts = [p for p in rest.split("/") if p]
        if not parts or ".." in parts or any(ord(c) < 32 for c in value) or "\x7f" in value:
            raise ValueError("项目主目录必须是无上级跳转的绝对路径，或以 ~/ 开头的相对路径")
        return "~/" + "/".join(parts)
    return absolute_root(value)


def root_matches(link_root: str, node_root: str) -> bool:
    """注册时核对：节点上报的绝对路径是否就是安装链接上的主目录（``~/`` 已展开）。"""
    if not link_root.startswith("~/"):
        return node_root == link_root
    if not node_root.startswith("/"):
        return False
    tail = PurePosixPath(link_root[2:]).parts
    return PurePosixPath(node_root).parts[-len(tail):] == tail
```

`InstallIn` 里把 `workspace_root` 的校验器从 `absolute_root` 换成 `install_root`（默认值 `/home/ai` 不变）。enroll 里把 `if body.workspace_root != link.workspace_root:` 改成 `if not root_matches(link.workspace_root, body.workspace_root):`；后面写节点时已用 `body.workspace_root`，保持不变。

`runtime_daemon/install.sh` 第 30 行改为：

```python
root = pathlib.Path(os.path.expanduser(cfg['workspace_root']))
cfg['workspace_root'] = str(root)
```

确认 `install.sh` 里该段之后把 `cfg` 写进节点配置、上报注册时用的是 `cfg['workspace_root']`（`grep -n "workspace_root" runtime_daemon/*.py`）；若注册上报读的是别的变量，一并改成展开后的值。`os` 在该 Python 片段里已导入（第 20 行用到 `os.getuid`）。

- [ ] **Step 4: 运行确认通过**

Run: `uv run pytest tests/unit/test_runtime_common.py tests/api -k "install or enroll" -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add coreman/core/runtime_nodes/common.py coreman/api/routers/runtime_nodes.py coreman/api/routers/runtime_protocol.py runtime_daemon/install.sh tests/
git commit -m "feat: allow ~/ workspace roots in runtime install links"
```

---

### Task 5: 飞书扫码人认领管理员身份

**Files:**
- Create: `coreman/core/onboarding_claim.py`
- Modify: `coreman/runtime/worker/chat/intake.py:113-116`
- Test: `tests/integration/test_onboarding_claim.py`

**Interfaces:**
- Consumes: Task 2 `is_completed`；`FeishuAppRegistration.owner_open_id`（`coreman/core/db/models/feishu_apps.py:54`）；`fetch_feishu_user(client, user_id)`（`coreman/core/contacts/feishu_source.py:136`）；`ContactSyncService(factory).merge_one("feishu", du)`（`coreman/core/contacts/sync.py:121`）；`collaboration_setup.credentials(bot, cipher)`；`record_audit`。
- Produces: `async def claim_owner(session: AsyncSession, *, bot: Bot, inbound: InboundEvent, chat_type: str, store: SettingsStore, cipher: Cipher, factory: async_sessionmaker, fetch: Callable[[Bot, str], Awaitable[DirectoryUser | None]] | None = None) -> bool`——认领成功返回 True。

条件（全部满足才认领）：
1. `bot.platform == "feishu"` 且 `chat_type == "single"`；
2. 引导未完成（`not await is_completed(store)`）；
3. `bot.created_by` 指向的用户 `source == "bootstrap"`；
4. 存在 `FeishuAppRegistration(bot_id=bot.id, purpose="create", status="consumed")` 且其 `owner_open_id == inbound.sender_open_id`（两者非空）；
5. `inbound.sender_platform_user_id` 非空，且 `UserIdentity(platform="feishu", platform_user_id=...)` 还不存在。

动作：用该员工的应用查通讯录取得 `DirectoryUser` → `merge_one` 建成员 → 把该用户 `role` 设为 `platform_admin`、`bot.created_by` 改为该用户 → 审计 `user.onboarding_claim` → 返回 True。查通讯录失败（`FeishuError`、超时、返回 None）时只记日志返回 False，不影响本轮对话。

- [ ] **Step 1: 写失败的测试** `tests/integration/test_onboarding_claim.py`

```python
from sqlalchemy import select

from coreman.core.contacts.types import DirectoryUser
from coreman.core.db.models.account import User, UserIdentity
from coreman.core.db.models.feishu_apps import FeishuAppRegistration
from coreman.core.onboarding_claim import claim_owner
from tests.integration.worker_helpers import seed_bot


async def _setup(db_session, *, source="bootstrap"):
    admin = User(display_name="admin", login_name="admin", role="platform_admin", source=source, status="active")
    db_session.add(admin)
    await db_session.flush()
    bot = await seed_bot(db_session, platform="feishu", created_by=admin.id)
    db_session.add(FeishuAppRegistration(bot_id=bot.id, purpose="create", status="consumed",
                                         owner_open_id="ou_owner", created_by=admin.id))
    await db_session.commit()
    return admin, bot


def _event(open_id="ou_owner", user_id="u_owner"):
    class E:  # 只用到这两个字段
        sender_open_id = open_id
        sender_platform_user_id = user_id
    return E()


async def _fetch(bot, user_id):
    return DirectoryUser(platform_user_id=user_id, name="张三", email="zhangsan@example.com",
                         mobile=None, avatar_url=None, active=True, profile={"open_id": "ou_owner"})


async def test_owner_first_private_message_becomes_admin(db_session, store, cipher, factory):
    _, bot = await _setup(db_session)
    ok = await claim_owner(db_session, bot=bot, inbound=_event(), chat_type="single",
                           store=store, cipher=cipher, factory=factory, fetch=_fetch)
    assert ok
    ident = await db_session.scalar(select(UserIdentity).where(UserIdentity.platform_user_id == "u_owner"))
    user = await db_session.get(User, ident.user_id)
    assert user.role == "platform_admin"
    await db_session.refresh(bot)
    assert bot.created_by == user.id


async def test_other_sender_is_ignored(db_session, store, cipher, factory):
    _, bot = await _setup(db_session)
    assert not await claim_owner(db_session, bot=bot, inbound=_event(open_id="ou_other"), chat_type="single",
                                 store=store, cipher=cipher, factory=factory, fetch=_fetch)


async def test_group_chat_is_ignored(db_session, store, cipher, factory):
    _, bot = await _setup(db_session)
    assert not await claim_owner(db_session, bot=bot, inbound=_event(), chat_type="group",
                                 store=store, cipher=cipher, factory=factory, fetch=_fetch)


async def test_after_onboarding_completed_is_ignored(db_session, store, cipher, factory):
    _, bot = await _setup(db_session)
    await store.set("onboarding_completed_at", "2026-12-01T00:00:00+00:00")
    assert not await claim_owner(db_session, bot=bot, inbound=_event(), chat_type="single",
                                 store=store, cipher=cipher, factory=factory, fetch=_fetch)


async def test_bot_not_created_by_bootstrap_is_ignored(db_session, store, cipher, factory):
    _, bot = await _setup(db_session, source="manual")
    assert not await claim_owner(db_session, bot=bot, inbound=_event(), chat_type="single",
                                 store=store, cipher=cipher, factory=factory, fetch=_fetch)


async def test_lookup_failure_does_not_raise(db_session, store, cipher, factory):
    _, bot = await _setup(db_session)

    async def broken(bot, user_id):
        return None

    assert not await claim_owner(db_session, bot=bot, inbound=_event(), chat_type="single",
                                 store=store, cipher=cipher, factory=factory, fetch=broken)
```

fixture `store`、`cipher`、`factory`：先在 `tests/integration/conftest.py` 与 `tests/conftest.py` 里找已有的同类 fixture（`grep -n "def cipher\|def factory\|SettingsStore(" tests -r`）；没有就在本测试文件里定义：`factory = make_session_factory(db_session.bind)`、`store = SettingsStore(factory)`、`cipher` 用测试里已有的 `Cipher` 构造方式。`seed_bot`、`FeishuAppRegistration` 缺必填列时补上。

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/integration/test_onboarding_claim.py -v`
Expected: FAIL（ImportError）

- [ ] **Step 3: 实现** `coreman/core/onboarding_claim.py`

```python
"""首次上手：引导管理员扫码建的飞书员工，扫码人第一次私聊它时认领为平台管理员。

引导管理员是本地账号，对不上飞书身份；不认领的话，扫码人自己和员工聊天时是「未知发言者」，
只发给创建者的提醒也到不了他。只在引导未完成时生效。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.audit import record_audit
from coreman.core.contacts.feishu_source import fetch_feishu_user
from coreman.core.contacts.sync import ContactSyncService
from coreman.core.contacts.types import DirectoryUser
from coreman.core.crypto import Cipher
from coreman.core.db.models.account import User, UserIdentity
from coreman.core.db.models.bots import Bot
from coreman.core.db.models.bus import InboundEvent
from coreman.core.db.models.feishu_apps import FeishuAppRegistration
from coreman.core.feishu.client import FeishuClient
from coreman.core.onboarding import is_completed
from coreman.core.settings_store import SettingsStore

log = structlog.get_logger(__name__)
Fetch = Callable[[Bot, str], Awaitable[DirectoryUser | None]]


def _bot_fetcher(cipher: Cipher) -> Fetch:
    async def fetch(bot: Bot, user_id: str) -> DirectoryUser | None:
        from coreman.core.chat.collaboration_setup import credentials

        config = credentials(bot, cipher)
        client = FeishuClient(config["app_id"], config["app_secret"])
        async with asyncio.timeout(10):
            return await fetch_feishu_user(client, user_id)

    return fetch


async def claim_owner(
    session: AsyncSession,
    *,
    bot: Bot,
    inbound: InboundEvent,
    chat_type: str,
    store: SettingsStore,
    cipher: Cipher,
    factory: async_sessionmaker[AsyncSession],
    fetch: Fetch | None = None,
) -> bool:
    open_id = inbound.sender_open_id or ""
    user_id = inbound.sender_platform_user_id or ""
    if bot.platform != "feishu" or chat_type != "single" or not open_id or not user_id:
        return False
    if await is_completed(store):
        return False
    creator = await session.get(User, bot.created_by)
    if creator is None or creator.source != "bootstrap":
        return False
    owner = await session.scalar(
        select(FeishuAppRegistration.owner_open_id).where(
            FeishuAppRegistration.bot_id == bot.id,
            FeishuAppRegistration.purpose == "create",
            FeishuAppRegistration.status == "consumed",
        )
    )
    if owner != open_id:
        return False
    exists = await session.scalar(
        select(UserIdentity.id).where(
            UserIdentity.platform == "feishu", UserIdentity.platform_user_id == user_id
        )
    )
    if exists is not None:
        return False
    try:
        du = await (fetch or _bot_fetcher(cipher))(bot, user_id)
    except Exception as exc:  # noqa: BLE001 - 认领失败不能拦住这轮对话
        log.warning("onboarding_claim_lookup_failed", bot_id=str(bot.id), error_type=type(exc).__name__)
        return False
    if du is None:
        return False
    await ContactSyncService(factory).merge_one("feishu", du)
    ident = await session.scalar(
        select(UserIdentity).where(
            UserIdentity.platform == "feishu", UserIdentity.platform_user_id == user_id
        )
    )
    if ident is None:
        return False
    user = await session.get(User, ident.user_id, populate_existing=True)
    if user is None:
        return False
    user.role = "platform_admin"
    bot.created_by = user.id
    await record_audit(
        session,
        action="user.onboarding_claim",
        actor_id=user.id,
        actor_login=user.login_name,
        target_type="bot",
        target_id=str(bot.id),
        diff={"role": ["member", "platform_admin"], "created_by": [str(creator.id), str(user.id)]},
    )
    await session.commit()
    log.info("onboarding_owner_claimed", bot_id=str(bot.id), user_id=str(user.id))
    return True
```

导入路径按实际模块核对：`FeishuClient`、`Cipher`、`structlog` 用法（看 `coreman/core/chat/human_collaboration.py` 顶部导入）。`merge_one` 在自己的会话里提交，所以之后用 `populate_existing=True` 重新读取。

- [ ] **Step 4: 接入 worker**

`coreman/runtime/worker/chat/intake.py`，把飞书分支改为：

```python
        elif bot.platform == "feishu":
            speaker = await resolve_feishu_event_speaker(
                session, bot=bot, event=inbound, cipher=ctx.cipher
            )
            if speaker.user_id is None and await claim_owner(
                session,
                bot=bot,
                inbound=inbound,
                chat_type=chat_type,
                store=ctx.settings_store,
                cipher=ctx.cipher,
                factory=ctx.session_factory,
            ):
                speaker = await resolve_feishu_event_speaker(
                    session, bot=bot, event=inbound, cipher=ctx.cipher
                )
```

先核对 `ctx` 上设置存储与会话工厂的属性名（`grep -n "class .*Context\|settings_store\|session_factory\|factory" coreman/runtime/worker/context.py`），按实际名称写。`Speaker` 的字段名以 `identity.py` 为准（`user_id`）。

- [ ] **Step 5: 运行确认通过**

Run: `uv run pytest tests/integration/test_onboarding_claim.py tests/integration -k "intake or speaker" -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add coreman/core/onboarding_claim.py coreman/runtime/worker/chat/intake.py tests/integration/test_onboarding_claim.py
git commit -m "feat: let the Feishu scanner claim the bootstrap admin's first bot"
```

---

### Task 6: `setup-info` 命令

**Files:**
- Modify: `coreman/cli.py`（`main()` 约 354-416 行）
- Modify: `deploy/coreman`（`cmd_up` 末行 442、`main` 分发 676-697、用法 648-674）
- Test: `tests/api/test_admin_cli_setup_info.py`、`tests/unit/test_coreman_script.py`

**Interfaces:**
- Produces: `coreman setup-info`：标准输出打印三行 `管理台：<PUBLIC_BASE_URL>/`、`用户名：<BOOTSTRAP_ADMIN_USERNAME>`、`密码：<BOOTSTRAP_ADMIN_PASSWORD>`；未配置引导管理员时打印 `未配置引导管理员` 并返回 1。`deploy/coreman setup-info` 通过 migrate 容器调用它。

- [ ] **Step 1: 写失败的测试**

`tests/api/test_admin_cli_setup_info.py`：

```python
from coreman.cli import main
from coreman.core.config import reset_settings_cache


def test_setup_info_prints_login(monkeypatch, capsys, api_settings):
    reset_settings_cache()
    assert main(["setup-info"]) == 0
    out = capsys.readouterr().out
    assert "http://testserver/" in out
    assert "admin" in out
    assert "pass-1234-bootstrap" in out


def test_setup_info_without_bootstrap(monkeypatch, capsys, api_settings):
    monkeypatch.delenv("BOOTSTRAP_ADMIN_USERNAME", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_PASSWORD", raising=False)
    reset_settings_cache()
    assert main(["setup-info"]) == 1
```

（`api_settings` 是 `tests/api/conftest.py` 里设置环境变量的 fixture；若它不是同步可用的，改为在测试里用 `monkeypatch.setenv` 设置同样四个必填变量。）

`tests/unit/test_coreman_script.py`：

- 新增 `test_setup_info_runs_cli`：`DRY_RUN=1` 执行 `deploy/coreman setup-info`，断言输出包含 `python -m coreman.cli setup-info`。
- 修改 `test_up_message_omits_port_80`、`test_up_message_includes_custom_port`：除原有地址断言外，断言输出包含 `deploy/coreman setup-info`。
- 现有"密码不出现在输出里"的断言保持不变。

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/api/test_admin_cli_setup_info.py tests/unit/test_coreman_script.py -v`
Expected: FAIL

- [ ] **Step 3: 实现**

`coreman/cli.py`，在 `main()` 注册子命令处加：

```python
    sub.add_parser("setup-info", help="打印管理台地址与首次登录的引导管理员账号密码")
```

分发处加：

```python
    if args.command == "setup-info":
        return _setup_info()
```

新增函数：

```python
def _setup_info() -> int:
    """只在使用者主动运行时打印；不写日志。"""
    settings = get_settings()
    if not settings.bootstrap_admin_username or not settings.bootstrap_admin_password:
        print("未配置引导管理员")
        return 1
    print(f"管理台：{settings.public_base_url}/")
    print(f"用户名：{settings.bootstrap_admin_username}")
    print(f"密码：{settings.bootstrap_admin_password}")
    return 0
```

`deploy/coreman`：

```bash
cmd_setup_info() {
  compose run --rm --no-deps migrate /app/.venv/bin/python -m coreman.cli setup-info
}
```

（参照 `cmd_admin` 的实际写法，若它对 migrate 的调用参数不同则保持一致。）在 `main` 分发里加 `setup-info) shift; cmd_setup_info "$@" ;;`，用法说明里加一行 `setup-info   打印管理台地址与首次登录账号密码`。`cmd_up` 最后一行改为：

```bash
  echo "CoreMan 已启动：管理台 $(caddy_base_url)/ ，首次登录的账号密码运行 deploy/coreman setup-info 查看"
```

中文前的变量必须写成 `${var}` 形式（已有测试 `test_shell_variables_before_non_ascii_text_are_braced`）。

- [ ] **Step 4: 运行确认通过**

Run: `uv run pytest tests/api/test_admin_cli_setup_info.py tests/unit/test_coreman_script.py -v`，并 `docker run --rm -v "$PWD:/mnt" koalaman/shellcheck:v0.11.0 /mnt/deploy/coreman`
Expected: PASS，shellcheck 无输出

- [ ] **Step 5: Commit**

```bash
git add coreman/cli.py deploy/coreman tests/api/test_admin_cli_setup_info.py tests/unit/test_coreman_script.py
git commit -m "feat: add setup-info to print first-login details on demand"
```

---
### Task 7: 快速体验版 Compose 模板、渲染与发布

**Files:**
- Create: `deploy/quickstart/compose.yaml`（模板）
- Create: `deploy/quickstart/render.sh`
- Modify: `.github/workflows/release.yml`（`runtime-bundles` 作业）
- Modify: `.github/workflows/ci.yml`（`shell-compose` 作业，约 193-212 行）
- Test: `tests/unit/test_quickstart_compose.py`

**Interfaces:**
- Produces: `deploy/quickstart/render.sh <镜像前缀> <标签>`，把模板里的 `__IMAGE_PREFIX__`、`__IMAGE_TAG__` 替换后写到标准输出。前缀为空时得到本地镜像名 `coreman-api:<标签>`；发布时为 `ghcr.io/<owner>/`。
- 发布产物 `compose.yaml`（与运行时安装包一起挂在 GitHub Release 上）。

设计要点：
- `init`（一次性，root）生成 `/run/coreman/coreman.env`（`MASTER_KEY`、`SESSION_SECRET`、`BOOTSTRAP_ADMIN_USERNAME=admin`、`BOOTSTRAP_ADMIN_PASSWORD`、`POSTGRES_PASSWORD`、`DATABASE_URL`）与 `/run/coreman/postgres_password`，已存在则不动；文件属主改为镜像里的 `coreman` 用户，权限 0600。日志只打印地址与 `docker compose run --rm setup-info`，不打印密码。
- 其他 CoreMan 服务统一用 `entrypoint: ["/bin/sh", "-c", "set -a; . /run/coreman/coreman.env; set +a; exec \"$$@\"", "--"]` 载入密钥后启动；非机密配置写在 `environment`。
- postgres 用 `POSTGRES_PASSWORD_FILE`。
- caddy 用 `caddy reverse-proxy`，不依赖仓库里的 Caddyfile。
- 只有 caddy 对外映射端口：`${COREMAN_PORT:-8080}:80`。

- [ ] **Step 1: 写失败的测试** `tests/unit/test_quickstart_compose.py`

```python
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
RENDER = ROOT / "deploy/quickstart/render.sh"
CORE = {"migrate", "storage-init", "api", "worker", "scheduler", "gateway-feishu", "gateway-wecom"}


def _render(prefix="ghcr.io/example/", tag="v9.9.9") -> tuple[str, dict]:
    text = subprocess.run([str(RENDER), prefix, tag], check=True, capture_output=True, text=True).stdout
    return text, yaml.safe_load(text)


def test_placeholders_replaced():
    text, _ = _render()
    assert "__IMAGE_" not in text
    assert "ghcr.io/example/coreman-api:v9.9.9" in text
    assert "ghcr.io/example/coreman-runtime:v9.9.9" in text


def test_empty_prefix_gives_local_images():
    text, _ = _render(prefix="", tag="dev")
    assert "image: coreman-api:dev" in text


def test_services():
    _, doc = _render()
    assert set(doc["services"]) == CORE | {"init", "postgres", "caddy", "setup-info"}
    assert doc["services"]["setup-info"]["profiles"] == ["tools"]


def test_only_caddy_publishes_ports():
    _, doc = _render()
    published = {name for name, svc in doc["services"].items() if svc.get("ports")}
    assert published == {"caddy"}
    assert doc["services"]["caddy"]["ports"] == ["${COREMAN_PORT:-8080}:80"]


def test_no_local_builds():
    _, doc = _render()
    assert all("build" not in svc for svc in doc["services"].values())


def test_core_services_load_secrets_and_mark_quickstart():
    _, doc = _render()
    for name in CORE | {"setup-info"}:
        svc = doc["services"][name]
        assert ". /run/coreman/coreman.env" in " ".join(svc["entrypoint"]), name
        assert svc["environment"]["COREMAN_DEPLOYMENT"] == "quickstart", name
        assert "secrets:/run/coreman:ro" in svc["volumes"], name


def test_init_never_prints_password():
    text, doc = _render()
    script = doc["services"]["init"]["command"][-1]
    assert "print(" in script
    assert "BOOTSTRAP_ADMIN_PASSWORD" not in "".join(
        line for line in script.splitlines() if "print(" in line
    )
```

- [ ] **Step 2: 运行确认失败**

Run: `uv run pytest tests/unit/test_quickstart_compose.py -v`
Expected: FAIL（render.sh 不存在）

- [ ] **Step 3: 写渲染脚本** `deploy/quickstart/render.sh`（`chmod +x`）

```bash
#!/usr/bin/env bash
# 渲染快速体验版 compose.yaml：render.sh <镜像前缀> <标签>
# 前缀为空得到本地镜像名（coreman-api:<标签>）；发布时为 ghcr.io/<owner>/。
set -euo pipefail
if [[ $# -ne 2 ]]; then
  echo "用法：render.sh <镜像前缀> <标签>" >&2
  exit 2
fi
prefix="$1"
tag="$2"
if [[ ! "$tag" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$ ]]; then
  echo "标签不合法：${tag}" >&2
  exit 2
fi
if [[ -n "$prefix" && ! "$prefix" =~ ^[a-z0-9._/-]+/$ ]]; then
  echo "镜像前缀须以 / 结尾：${prefix}" >&2
  exit 2
fi
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sed -e "s|__IMAGE_PREFIX__|${prefix}|g" -e "s|__IMAGE_TAG__|${tag}|g" "$here/compose.yaml"
```

- [ ] **Step 4: 写模板** `deploy/quickstart/compose.yaml`

```yaml
# CoreMan 快速体验版：仅供体验，不支持迁移到生产部署（生产请用仓库里的 deploy/coreman）。
# 使用：docker compose up -d --wait，然后 docker compose run --rm setup-info 查看首次登录信息。
name: coreman-quickstart

x-logging: &logging
  driver: json-file
  options: {max-size: "20m", max-file: "3"}

x-hc: &hc
  interval: 15s
  timeout: 5s
  retries: 4
  start_period: 20s

x-env: &env
  PUBLIC_BASE_URL: "${COREMAN_PUBLIC_URL:-http://localhost:${COREMAN_PORT:-8080}}"
  COREMAN_DEPLOYMENT: quickstart
  COREMAN_ENV: prod
  OBJECT_STORAGE: local
  LOG_LEVEL: INFO

x-load-secrets: &load_secrets
  ["/bin/sh", "-c", "set -a; . /run/coreman/coreman.env; set +a; exec \"$$@\"", "--"]

x-coreman: &coreman
  image: __IMAGE_PREFIX__coreman-runtime:__IMAGE_TAG__
  entrypoint: *load_secrets
  restart: unless-stopped
  logging: *logging
  volumes: [secrets:/run/coreman:ro, storage:/data/storage]
  depends_on:
    migrate: {condition: service_completed_successfully}
    storage-init: {condition: service_completed_successfully}
  networks: [coreman]

services:
  init:
    image: __IMAGE_PREFIX__coreman-runtime:__IMAGE_TAG__
    user: "0:0"
    restart: "no"
    network_mode: none
    volumes: [secrets:/run/coreman]
    environment:
      PUBLIC_BASE_URL: "${COREMAN_PUBLIC_URL:-http://localhost:${COREMAN_PORT:-8080}}"
    command:
      - /app/.venv/bin/python
      - -c
      - |
        import base64, os, pathlib, pwd, secrets
        d = pathlib.Path("/run/coreman")
        env, pg = d / "coreman.env", d / "postgres_password"
        if not env.exists():
            pw = secrets.token_hex(16)
            values = {
                "MASTER_KEY": base64.b64encode(os.urandom(32)).decode(),
                "SESSION_SECRET": secrets.token_urlsafe(32),
                "BOOTSTRAP_ADMIN_USERNAME": "admin",
                "BOOTSTRAP_ADMIN_PASSWORD": secrets.token_urlsafe(24),
                "POSTGRES_PASSWORD": pw,
                "DATABASE_URL": f"postgresql+asyncpg://coreman:{pw}@postgres:5432/coreman",
            }
            env.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
            pg.write_text(pw)
        user = pwd.getpwnam("coreman")
        for f in (env, pg):
            os.chown(f, user.pw_uid, user.pw_gid)
            f.chmod(0o600)
        os.chmod(pg, 0o644)
        print("CoreMan 管理台：" + os.environ["PUBLIC_BASE_URL"] + "/")
        print("首次登录的账号密码：docker compose run --rm setup-info")

  postgres:
    image: postgres:16
    restart: unless-stopped
    logging: *logging
    shm_size: 256mb
    environment:
      POSTGRES_DB: coreman
      POSTGRES_USER: coreman
      POSTGRES_PASSWORD_FILE: /run/coreman/postgres_password
    volumes: [pgdata:/var/lib/postgresql/data, secrets:/run/coreman:ro]
    depends_on:
      init: {condition: service_completed_successfully}
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U coreman -d coreman"]
      interval: 10s
      timeout: 5s
      retries: 10
    networks: [coreman]

  migrate:
    image: __IMAGE_PREFIX__coreman-api:__IMAGE_TAG__
    entrypoint: *load_secrets
    command: ["/app/.venv/bin/alembic", "upgrade", "head"]
    environment: *env
    volumes: [secrets:/run/coreman:ro]
    restart: "no"
    depends_on:
      postgres: {condition: service_healthy}
    networks: [coreman]

  storage-init:
    image: __IMAGE_PREFIX__coreman-runtime:__IMAGE_TAG__
    user: "0:0"
    entrypoint: *load_secrets
    command: ["/app/.venv/bin/python", "-m", "coreman.runtime.init_storage"]
    environment: *env
    volumes: [secrets:/run/coreman:ro, storage:/data/storage]
    depends_on:
      init: {condition: service_completed_successfully}
    network_mode: none
    restart: "no"

  api:
    image: __IMAGE_PREFIX__coreman-api:__IMAGE_TAG__
    entrypoint: *load_secrets
    command: ["/app/.venv/bin/uvicorn", "coreman.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
    environment:
      <<: *env
      COREMAN_INSTANCE_NAME: api
      FORWARDED_ALLOW_IPS: "${COREMAN_EDGE_SUBNET:-10.250.251.0/28}"
    restart: unless-stopped
    logging: *logging
    volumes: [secrets:/run/coreman:ro, storage:/data/storage]
    depends_on:
      migrate: {condition: service_completed_successfully}
      storage-init: {condition: service_completed_successfully}
    healthcheck:
      <<: *hc
      test: ["CMD", "/app/.venv/bin/python", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=3)"]
    networks: [coreman, edge]

  worker:
    <<: *coreman
    command: ["/app/.venv/bin/python", "-m", "coreman.runtime.worker"]
    environment: {<<: *env, COREMAN_INSTANCE_NAME: worker, COREMAN_SERVICE: worker}
    stop_grace_period: 300s

  scheduler:
    <<: *coreman
    command: ["/app/.venv/bin/python", "-m", "coreman.runtime.scheduler"]
    environment: {<<: *env, COREMAN_INSTANCE_NAME: scheduler, COREMAN_SERVICE: scheduler}

  gateway-feishu:
    <<: *coreman
    command: ["/app/.venv/bin/python", "-m", "coreman.runtime.gateway_feishu"]
    environment: {<<: *env, COREMAN_INSTANCE_NAME: gateway-feishu, COREMAN_SERVICE: gateway-feishu}
    stop_grace_period: 120s

  gateway-wecom:
    <<: *coreman
    command: ["/app/.venv/bin/python", "-m", "coreman.runtime.gateway_wecom"]
    environment: {<<: *env, COREMAN_INSTANCE_NAME: gateway-wecom, COREMAN_SERVICE: gateway-wecom}
    stop_grace_period: 120s

  caddy:
    image: caddy:2
    restart: unless-stopped
    logging: *logging
    command: ["caddy", "reverse-proxy", "--from", ":80", "--to", "api:8000"]
    ports: ["${COREMAN_PORT:-8080}:80"]
    volumes: [caddy_data:/data, caddy_config:/config]
    depends_on: [api]
    networks: [edge]

  setup-info:
    image: __IMAGE_PREFIX__coreman-api:__IMAGE_TAG__
    profiles: [tools]
    entrypoint: *load_secrets
    command: ["/app/.venv/bin/python", "-m", "coreman.cli", "setup-info"]
    environment: *env
    volumes: [secrets:/run/coreman:ro]
    network_mode: none
    restart: "no"

volumes:
  secrets: {}
  pgdata: {}
  storage: {}
  caddy_data: {}
  caddy_config: {}

networks:
  coreman: {}
  edge:
    ipam:
      config:
        - subnet: "${COREMAN_EDGE_SUBNET:-10.250.251.0/28}"
```

实现时核对（以生产 `deploy/docker-compose.yml` 与两个 Dockerfile 为准，按需调整模板，测试断言不变）：
- `uvicorn` 启动参数与 `deploy/Dockerfile.api` 的 `CMD` 一致（覆盖了 entrypoint 后要显式给出完整命令）。
- 生产 compose 里 runtime 类服务的健康检查端口（9101-9104）若需要，也照搬。
- `postgres` 官方镜像以 root 读取 `POSTGRES_PASSWORD_FILE`，0644 可读即可。
- 各服务在 `postgres_password`、`coreman.env` 属主为 `coreman` 时都能读（两镜像里该用户 uid 一致：`docker run --rm --entrypoint id <镜像> coreman` 核对）。
- YAML 锚点 `&load_secrets` 定义在扩展字段上，合并到服务里后 `docker compose config` 要能通过。

- [ ] **Step 5: 运行测试与 compose 校验**

Run:
```bash
uv run pytest tests/unit/test_quickstart_compose.py -v
deploy/quickstart/render.sh "" dev > "$TMPDIR/quickstart.yaml" && docker compose -f "$TMPDIR/quickstart.yaml" config --quiet
docker compose -f "$TMPDIR/quickstart.yaml" --profile tools config --quiet
docker run --rm -v "$PWD:/mnt" koalaman/shellcheck:v0.11.0 /mnt/deploy/quickstart/render.sh
```
Expected: 全部通过、无输出

- [ ] **Step 6: CI 与发布**

`.github/workflows/ci.yml` 的 `shell-compose` 作业：shellcheck 列表加入 `deploy/quickstart/render.sh`；在现有 compose 校验后加：

```yaml
      - name: Validate quickstart compose
        run: |
          deploy/quickstart/render.sh "" ci > "$RUNNER_TEMP/quickstart.yaml"
          docker compose -f "$RUNNER_TEMP/quickstart.yaml" config --quiet
          docker compose -f "$RUNNER_TEMP/quickstart.yaml" --profile tools config --quiet
```

`.github/workflows/release.yml` 的 `runtime-bundles` 作业：在第一个步骤前加 checkout（与其他作业一致，固定到同一个 action 版本、`persist-credentials: false`）；在 "Publish GitHub release" 之前加：

```yaml
      - name: Render quickstart compose
        env:
          TAG: ${{ github.ref_name }}
        run: deploy/quickstart/render.sh "ghcr.io/${GITHUB_REPOSITORY_OWNER,,}/" "$TAG" > dist/compose.yaml
```

确认 `SHA256SUMS` 的生成步骤在它之前还是之后：要求 `compose.yaml` 也进 `SHA256SUMS`，则把渲染步骤放到生成校验和之前。

- [ ] **Step 7: Commit**

```bash
git add deploy/quickstart tests/unit/test_quickstart_compose.py .github/workflows/ci.yml .github/workflows/release.yml
git commit -m "feat: add quickstart compose published with each release"
```

---
### Task 8: 前端接入：接口、文案、路由跳转、登录页与提示条

**Files:**
- Create: `web/src/api/onboarding.ts`
- Create: `web/src/i18n/onboarding.ts`
- Modify: `web/src/api/types.ts:31`（`Providers`）
- Modify: `web/src/i18n/index.ts`（按 `autoSwitch` 模块的方式合并 `onboarding`）
- Modify: `web/src/router/index.ts`（新增 `/setup` 子路由；`beforeEach` 加跳转）
- Modify: `web/src/views/LoginView.vue`（首次登录提示）
- Modify: `web/src/views/HomeView.vue`（未完成引导的提示条）
- Modify: `web/src/layouts/AdminLayout.vue:214-219`（快速体验版常驻提示）
- Create: `web/src/views/SetupView.vue`（本任务先放占位页面，只渲染标题；完整实现见 Task 9）
- Test: `web/tests/router.spec.ts`、`web/tests/LoginView.spec.ts`、`web/tests/HomeView.spec.ts`

**Interfaces:**
- Produces（`web/src/api/onboarding.ts`）：

```ts
import { call, http } from './client'

export interface OnboardingProvider { installed: boolean; login: 'ready' | 'required' | 'unknown' }
export interface OnboardingNode { id: string; name: string; online: boolean; providers: Record<string, OnboardingProvider> }
export interface OnboardingBot { id: string; name: string; platform: 'feishu' | 'wecom'; connection_state: string; heartbeat_at: string | null }
export interface OnboardingLastTurn { status: string; error_code: string | null; error_message: string | null; request_at: string | null }
export interface OnboardingStatus {
  completed_at: string | null
  public_base_url: string
  deployment: 'standard' | 'quickstart'
  steps: {
    runtime: { done: boolean; nodes: OnboardingNode[] }
    bot: { done: boolean; bot: OnboardingBot | null }
    first_message: { done: boolean; last: OnboardingLastTurn | null }
  }
}

const base = '/api/admin/onboarding'
export const onboarding = {
  status: () => call<OnboardingStatus>(http.get(base)),
  complete: () => call<{ completed_at: string }>(http.post(`${base}/complete`)),
}
```

- `Providers` 增加 `deployment?: 'standard' | 'quickstart'; first_run_hint?: boolean`。
- 路由名 `setup`；跳转规则：目标为 `home`、当前用户 `role === 'platform_admin'`、`onboarding.status()` 返回 `completed_at === null` 时跳 `setup`。查询失败时不跳。每次登录会话只查一次：结果缓存在模块级变量 `onboardingChecked`（退出登录时 `auth.user` 变空，下次登录重新查）。

- [ ] **Step 1: 写失败的测试**

`web/tests/router.spec.ts`：在已有 `vi.mock('@/api/client', ...)` 之外加

```ts
vi.mock('@/api/onboarding', () => ({ onboarding: { status: vi.fn() } }))
```

并新增：

```ts
import { onboarding } from '@/api/onboarding'

it('sends a platform admin with unfinished onboarding to setup', async () => {
  vi.mocked(api.me).mockResolvedValue({ id: 'a', role: 'platform_admin' } as never)
  vi.mocked(onboarding.status).mockResolvedValue({ completed_at: null } as never)
  await router.push('/')
  expect(router.currentRoute.value.name).toBe('setup')
})

it('keeps a platform admin on home after onboarding', async () => {
  vi.mocked(api.me).mockResolvedValue({ id: 'a', role: 'platform_admin' } as never)
  vi.mocked(onboarding.status).mockResolvedValue({ completed_at: '2026-12-01T00:00:00+00:00' } as never)
  await router.push('/')
  expect(router.currentRoute.value.name).toBe('home')
})

it('never checks onboarding for members', async () => {
  vi.mocked(api.me).mockResolvedValue({ id: 'm', role: 'member' } as never)
  await router.push('/')
  expect(onboarding.status).not.toHaveBeenCalled()
  expect(router.currentRoute.value.name).toBe('home')
})
```

（沿用该文件已有的路由重置方式；若它每个用例重新创建 router，则跟随；否则在 `beforeEach` 里调用 Step 3 导出的 `resetOnboardingCheck()`。）

`web/tests/LoginView.spec.ts` 新增：`auth.providers` 返回 `{ wecom: false, feishu: false, first_run_hint: true, deployment: 'quickstart' }` 时页面包含 `data-test="first-run-hint"` 且文本含 `docker compose run --rm setup-info`；`deployment: 'standard'` 时文本含 `deploy/coreman setup-info`；`first_run_hint: false` 时没有该元素。

`web/tests/HomeView.spec.ts`：mock 里加 `vi.mock('@/api/onboarding', ...)`；新增：平台管理员且 `completed_at === null` 时出现 `data-test="onboarding-banner"`；成员不出现。

- [ ] **Step 2: 运行确认失败**

Run（在 `web/`）：`npx vitest run tests/router.spec.ts tests/LoginView.spec.ts tests/HomeView.spec.ts`
Expected: FAIL

- [ ] **Step 3: 实现**

`web/src/i18n/onboarding.ts`（三种语言键完全一致；下面给出 zh 与 en，ja 按 zh 意思翻译）：

```ts
export const onboardingZh = {
  title: '开始使用 CoreMan',
  intro: '按下面四步完成后，就可以在飞书或企业微信里和 AI 员工聊天了。',
  skip: '跳过引导',
  skipConfirm: '跳过后可以从首页重新打开引导。确定跳过吗？',
  done: '完成',
  pending: '未完成',
  banner: '还没有完成首次上手引导。',
  bannerAction: '继续引导',
  quickstartNotice: '当前是快速体验版，仅供体验，不支持迁移到正式部署。正式使用请用 deploy/coreman 重新安装。',
  firstRunHint: '首次登录的账号密码：在部署目录运行 {command} 查看。',
  address: {
    title: '确认访问地址',
    ok: '访问地址是 {url}。',
    localhost: '当前访问地址是 localhost，运行时只能装在这台电脑上。要装到别的机器，请把访问地址改成局域网地址或域名。',
    mismatch: '浏览器地址 {browser} 与平台配置的访问地址 {url} 不一致。运行时和卡片链接都用配置的地址，请改成一致。',
    quickstartFix: '快速体验版：在部署目录运行 COREMAN_PUBLIC_URL=<地址> docker compose up -d',
  },
  runtime: {
    title: '接入运行时',
    intro: '运行时装在你自己的电脑上，直接使用这台电脑上已登录的 Claude Code、Codex 等。',
    name: '名称',
    root: '项目主目录',
    create: '生成安装命令',
    command: '在这台电脑的终端里运行：',
    copy: '复制',
    waiting: '等待安装完成…',
    noHeartbeat: '5 分钟内没有收到运行时的消息。常见原因：安装链接已过期、访问地址在那台机器上打不开、使用了私有证书。',
    loginHint: '在这台电脑的终端里运行 {command} 完成登录，页面会自动刷新。',
    boundary: 'AI 会以这台电脑当前用户的身份运行，能读写该用户可访问的文件。正式使用请改用独立的系统用户或机器。',
    prereqMac: 'macOS：需要 Git 与 Python 3。',
    prereqLinux: 'Linux：需要 Git、Python 3（Debian / Ubuntu 先安装 python3-venv），并运行 loginctl enable-linger 让运行时在退出登录后继续工作。',
  },
  bot: {
    title: '创建第一个 AI 员工',
    platform: '平台',
    feishu: '飞书',
    wecom: '企业微信',
    name: '名称',
    namePlaceholder: '例如：周报助手',
    scan: '扫码创建',
    connecting: '已创建，正在连接…',
    connectFailed: '连接状态：{state}。请到 AI 员工详情页查看。',
    wecomHint: '企业微信扫码建出的机器人默认「仅个人使用」，要让同事也能用，请在电脑端企业微信里把它改为「多人使用」。',
    needRuntime: '请先完成上一步。',
  },
  message: {
    title: '发第一条消息',
    feishu: '在飞书里搜索「{name}」，打开和它的对话，发一句话，例如：',
    wecom: '在企业微信的工作台或通讯录里找到「{name}」，发一句话，例如：',
    sample: '你好，介绍一下你能做什么',
    waiting: '等待消息…',
    failed: '这一轮没有成功：{reason}',
    noMessage: '还没有收到消息。飞书请确认你在应用的可用范围内；企业微信请确认机器人的使用模式。',
    logs: '查看对话记录',
  },
  finish: {
    title: '已经可以在聊天里使用了',
    next: '接下来可以：',
    login: '配置成员登录与通讯录同步，让同事用飞书或企业微信登录管理台',
    group: '把机器人拉进群',
    bootstrap: '完成成员登录配置后，关闭引导管理员登录',
    production: '正式使用：用 deploy/coreman 重新安装',
    enter: '进入管理台',
  },
}

export const onboardingEn: typeof onboardingZh = {
  title: 'Get started with CoreMan',
  intro: 'Finish these four steps and you can chat with your AI employee in Feishu or WeCom.',
  skip: 'Skip setup',
  skipConfirm: 'You can reopen setup from the home page. Skip it now?',
  done: 'Done',
  pending: 'Not done',
  banner: 'First-run setup is not finished.',
  bannerAction: 'Continue setup',
  quickstartNotice: 'This is the quickstart deployment, for evaluation only. It cannot be migrated to a production deployment; reinstall with deploy/coreman for real use.',
  firstRunHint: 'First sign-in credentials: run {command} in the deployment directory.',
  address: {
    title: 'Confirm the address',
    ok: 'The console address is {url}.',
    localhost: 'The address is localhost, so the runtime can only be installed on this computer. To use another machine, change the address to a LAN address or a domain.',
    mismatch: 'The browser address {browser} differs from the configured address {url}. Runtimes and card links use the configured address, so make them match.',
    quickstartFix: 'Quickstart: run COREMAN_PUBLIC_URL=<address> docker compose up -d in the deployment directory',
  },
  runtime: {
    title: 'Connect a runtime',
    intro: 'The runtime runs on your own computer and uses the Claude Code, Codex or other CLIs already signed in there.',
    name: 'Name',
    root: 'Workspace root',
    create: 'Generate install command',
    command: 'Run this in a terminal on this computer:',
    copy: 'Copy',
    waiting: 'Waiting for the install to finish…',
    noHeartbeat: 'No message from the runtime for 5 minutes. Common causes: the install link expired, the address is unreachable from that machine, or a private certificate is in use.',
    loginHint: 'Run {command} in a terminal on this computer to sign in. This page refreshes on its own.',
    boundary: 'The AI runs as the current user of this computer and can read and write that user\'s files. For real use, switch to a dedicated system user or machine.',
    prereqMac: 'macOS: requires Git and Python 3.',
    prereqLinux: 'Linux: requires Git and Python 3 (install python3-venv first on Debian or Ubuntu). Run loginctl enable-linger so the runtime keeps working after you sign out.',
  },
  bot: {
    title: 'Create your first AI employee',
    platform: 'Platform',
    feishu: 'Feishu',
    wecom: 'WeCom',
    name: 'Name',
    namePlaceholder: 'For example: Weekly report helper',
    scan: 'Scan to create',
    connecting: 'Created. Connecting…',
    connectFailed: 'Connection state: {state}. Check the AI employee\'s detail page.',
    wecomHint: 'A WeCom bot created by scanning is for personal use only by default. To let colleagues use it, switch it to multi-user mode in the WeCom desktop app.',
    needRuntime: 'Finish the previous step first.',
  },
  message: {
    title: 'Send the first message',
    feishu: 'In Feishu, search for "{name}", open the chat and send a message, for example:',
    wecom: 'In WeCom, find "{name}" in Workbench or Contacts and send a message, for example:',
    sample: 'Hi, what can you do?',
    waiting: 'Waiting for a message…',
    failed: 'This turn did not succeed: {reason}',
    noMessage: 'No message yet. In Feishu, make sure you are within the app\'s availability; in WeCom, check the bot\'s usage mode.',
    logs: 'View chat logs',
  },
  finish: {
    title: 'You can now use it in chat',
    next: 'Next you can:',
    login: 'Set up member sign-in and directory sync so colleagues can sign in with Feishu or WeCom',
    group: 'Add the bot to a group',
    bootstrap: 'Turn off bootstrap admin sign-in once member sign-in works',
    production: 'For real use: reinstall with deploy/coreman',
    enter: 'Go to the console',
  },
}

export const onboardingJa: typeof onboardingZh = {
  // zh と同じキー構成で日本語訳を入れる（キーの欠落があると型チェックで失敗する）
  ...onboardingEn,
}
```

`onboardingJa` 实际实现时逐条翻译成日文，不要留英文。`web/src/i18n/index.ts` 里按 `autoSwitch` 的方式导入并加入三种语言：`onboarding: onboardingZh` 等。

`web/src/router/index.ts`：

```ts
import { onboarding } from '@/api/onboarding'

let onboardingChecked: string | null = null  // 已检查过的用户 id
export function resetOnboardingCheck() { onboardingChecked = null }
```

`/` 的 children 里加：

```ts
{ path: 'setup', name: 'setup', component: () => import('@/views/SetupView.vue'), meta: { roles: ['platform_admin'] } },
```

`beforeEach` 里在角色检查之后、`return true` 之前加：

```ts
  if (to.name === 'home' && auth.user?.role === 'platform_admin' && onboardingChecked !== auth.user.id) {
    onboardingChecked = auth.user.id
    try {
      const status = await onboarding.status()
      if (!status.completed_at) return { name: 'setup' }
    } catch (e) {
      console.error(e)
    }
  }
```

`LoginView.vue`：`login-header` 的 `<p>` 后加

```vue
<el-alert v-if="providers?.first_run_hint" data-test="first-run-hint" type="info" :closable="false" show-icon class="login-alert">
  <template #title>
    <i18n-t keypath="onboarding.firstRunHint" tag="span">
      <template #command><code>{{ providers?.deployment === 'quickstart' ? 'docker compose run --rm setup-info' : 'deploy/coreman setup-info' }}</code></template>
    </i18n-t>
  </template>
</el-alert>
```

`HomeView.vue`：`load()` 里平台管理员额外调用 `onboarding.status()`（失败忽略），`page-header` 结束后加

```vue
<el-alert v-if="showOnboardingBanner" data-test="onboarding-banner" type="info" :closable="false" show-icon>
  <template #title>
    {{ t('onboarding.banner') }}
    <router-link :to="{ name: 'setup' }">{{ t('onboarding.bannerAction') }}</router-link>
  </template>
</el-alert>
```

其中 `const showOnboardingBanner = computed(() => auth.user?.role === 'platform_admin' && onboardingStatus.value !== null && !onboardingStatus.value.completed_at)`。

`AdminLayout.vue`：`onMounted` 时调用 `auth.providers()`（`@/api/admin`）取 `deployment`，失败忽略；`<el-main>` 里 `router-view` 前加

```vue
<el-alert v-if="deployment === 'quickstart'" data-test="quickstart-notice" type="warning" :closable="false" :title="t('onboarding.quickstartNotice')" />
```

`SetupView.vue` 占位：

```vue
<script setup lang="ts">
import { useI18n } from 'vue-i18n'
const { t } = useI18n()
</script>

<template>
  <section class="setup-view"><h2>{{ t('onboarding.title') }}</h2></section>
</template>
```

- [ ] **Step 4: 运行确认通过**

Run（在 `web/`）：`npx vitest run && npx vue-tsc --noEmit && npm run lint`
Expected: PASS（含 `i18n.spec.ts`）

- [ ] **Step 5: Commit**

```bash
git add web/src web/tests
git commit -m "feat(web): onboarding API, copy, redirect, login hint and banners"
```

---
### Task 9: 引导页 `/setup`

**Files:**
- Create: `web/src/utils/botKey.ts`
- Create: `web/src/utils/botDefaults.ts`（把 `BotForm.vue:44-67` 的 `emptyForm()` 原样移出来，BotForm 改为导入；纯移动，不改行为）
- Modify: `web/src/components/BotForm.vue`（或其实际路径）改为从 `@/utils/botDefaults` 导入
- Modify: `web/src/views/SetupView.vue`（替换 Task 8 的占位）
- Test: `web/tests/botKey.spec.ts`、`web/tests/SetupView.spec.ts`；`web/tests/BotForm.spec.ts` 保持通过

**Interfaces:**
- Consumes: Task 8 `onboarding.status / complete`；`runtimeNodes.createLink / list`（`@/api/runtimeNodes`）；`relays.list / relays.models`、`bots.validate / bots.create`、`settings.defaults`（`@/api/admin`，名称以 BotForm 实际导入为准）；`FeishuRegistrationDialog`、`WecomProvisionDialog`。
- Produces: `makeBotKey(name: string, random?: () => number): string`，结果满足 `/^[a-z0-9][a-z0-9_-]{1,49}$/`；`emptyBotForm(user)`（即原 `emptyForm`，参数与返回值不变）。

页面行为（与设计文档「引导」一节一致）：
- 每 3 秒调用 `onboarding.status()`；四步都完成时停止轮询并显示完成区。卸载时清理定时器。
- 第 1 步：比较 `window.location.origin` 与 `public_base_url`（去掉末尾 `/`）。一致即完成；`hostname` 为 `localhost` / `127.0.0.1` 时附加 `address.localhost` 说明；不一致时显示 `address.mismatch`，快速体验版再显示 `address.quickstartFix`。不一致不阻塞后续步骤。
- 第 2 步（未完成时）：表单「名称」默认 `navigator.platform` 含 `Mac` 时为 `我的 Mac`，否则 `我的电脑`（用 i18n 文案也可以，保持简单即可）；「项目主目录」默认 `~/CoreMan`。点「生成安装命令」调用 `runtimeNodes.createLink({ name, workspace_root, team_id: null, visibility: 'all', options: {...与 RuntimeNodesView 相同的默认 options} })`，显示 `command` 与复制按钮。按 `navigator.platform` 显示 macOS 或 Linux 前置条件，并显示执行边界说明 `runtime.boundary`。列出 `steps.runtime.nodes` 每个节点的各 CLI 状态：未安装 / 未登录（附 `runtime.loginHint`，命令：claude→`claude`，codex→`codex login`，opencode→`opencode auth login`，其他→CLI 名）/ 就绪。生成链接 5 分钟后仍没有任何节点时显示 `runtime.noHeartbeat`。
- 第 3 步：第 2 步未完成时显示 `bot.needRuntime` 并禁用。平台二选一（企业微信只在 `settings.defaults().wecom_qr_provisioning_enabled === true` 时可选），名称必填。点「扫码创建」：
  1. 取就绪节点：`runtimeNodes.list()` 里 `online` 且有就绪 CLI 的第一个节点 `node`；
  2. 取后端：`relays.list({ is_active: true, per_page: 200 })` 里 `runtime_node_id === node.id`、`unavailable_reason === null`、`effective_models.length > 0` 的第一个；模型取 `relays.models(relay.id)` 的 `default ?? models[0]`；
  3. 组装 `BotIn`：`{ ...emptyBotForm(auth.user), platform, name, bot_key: makeBotKey(name), relay_server_id: relay.id, model, working_dir: \`${node.workspace_root}/${bot_key}\` }`（与 BotForm `selectRelay` 的拼法一致）；
  4. `bots.validate(payload)`；若返回标识重复（409），换一次 `makeBotKey(name) + '-' + 4 位随机` 再校验；
  5. 打开对应扫码对话框；`succeeded` 时 `bots.create({ ...payload, credentials: {}, feishu_registration_id | wecom_provision_id })`。企业微信成功后显示 `bot.wecomHint`。
  创建后若 1 分钟内 `steps.bot.done` 仍为假，显示 `bot.connectFailed`（带 `connection_state`）。
- 第 4 步：第 3 步完成后显示找人说明（按平台）与示例句子；`steps.first_message.last` 为失败状态时显示 `message.failed`（原因取 `error_message ?? error_code`）与对话记录链接（`/chat-logs`）；第 3 步完成 5 分钟后仍无任何记录时显示 `message.noMessage`。
- 完成区：显示 `finish.*` 列表；「进入管理台」调用 `onboarding.complete()` 后 `router.push({ name: 'home' })`。
- 右上角「跳过引导」：`ElMessageBox.confirm(t('onboarding.skipConfirm'))` 确认后同上。

- [ ] **Step 1: 写失败的测试**

`web/tests/botKey.spec.ts`：

```ts
import { describe, expect, it } from 'vitest'
import { makeBotKey } from '@/utils/botKey'

const RE = /^[a-z0-9][a-z0-9_-]{1,49}$/

describe('makeBotKey', () => {
  it('slugs ascii names', () => {
    expect(makeBotKey('Weekly Report Bot')).toBe('weekly-report-bot')
  })
  it('falls back to a random key for non-ascii names', () => {
    const key = makeBotKey('周报助手', () => 0.5)
    expect(key).toMatch(/^bot-[a-z0-9]{6}$/)
  })
  it('always matches the backend pattern', () => {
    for (const name of ['a', '--x--', 'A'.repeat(80), '数据 Bot', '_lead']) {
      expect(makeBotKey(name)).toMatch(RE)
    }
  })
})
```

`web/tests/SetupView.spec.ts`（mock `@/api/onboarding`、`@/api/runtimeNodes`、`@/api/admin`，参照 HomeView.spec 的挂载方式，`stubs` 掉两个扫码对话框）：

```ts
it('shows the install command after generating a link', async () => {
  vi.mocked(onboarding.status).mockResolvedValue(status({ runtime: false }))
  vi.mocked(runtimeNodes.createLink).mockResolvedValue({ command: "curl -fsSL 'http://localhost:8080/x' | sh" } as never)
  const wrapper = await mountSetup()
  await wrapper.get('[data-test="create-install-link"]').trigger('click')
  await flushPromises()
  expect(runtimeNodes.createLink).toHaveBeenCalledWith(expect.objectContaining({ workspace_root: '~/CoreMan', visibility: 'all' }))
  expect(wrapper.get('[data-test="install-command"]').element).toHaveProperty('value', "curl -fsSL 'http://localhost:8080/x' | sh")
})

it('disables bot creation until a runtime is ready', async () => {
  vi.mocked(onboarding.status).mockResolvedValue(status({ runtime: false }))
  const wrapper = await mountSetup()
  expect(wrapper.get('[data-test="scan-create"]').attributes('disabled')).toBeDefined()
})

it('shows the failure reason of the last turn', async () => {
  vi.mocked(onboarding.status).mockResolvedValue(status({ runtime: true, bot: true, last: { status: 'error', error_code: 'runtime_busy', error_message: null, request_at: null } }))
  const wrapper = await mountSetup()
  expect(wrapper.text()).toContain('runtime_busy')
})

it('completes and goes home', async () => {
  vi.mocked(onboarding.status).mockResolvedValue(status({ runtime: true, bot: true, first: true }))
  vi.mocked(onboarding.complete).mockResolvedValue({ completed_at: 'x' })
  const wrapper = await mountSetup()
  await wrapper.get('[data-test="finish"]').trigger('click')
  await flushPromises()
  expect(onboarding.complete).toHaveBeenCalled()
  expect(push).toHaveBeenCalledWith({ name: 'home' })
})
```

`status(...)` 是测试内的工厂函数，按 `OnboardingStatus` 结构返回对象（`public_base_url` 取 `window.location.origin`，节点 providers 按 `runtime` 参数给 `login: 'ready'` 或 `'required'`）；`push` 通过 `vi.mock('vue-router', ...)` 里的 `useRouter: () => ({ push })` 提供。

- [ ] **Step 2: 运行确认失败**

Run（在 `web/`）：`npx vitest run tests/botKey.spec.ts tests/SetupView.spec.ts`
Expected: FAIL

- [ ] **Step 3: 实现 `web/src/utils/botKey.ts`**

```ts
const RE = /^[a-z0-9][a-z0-9_-]{1,49}$/
const ALPHABET = 'abcdefghijklmnopqrstuvwxyz0123456789'

export function randomSuffix(length: number, random: () => number = Math.random): string {
  let out = ''
  for (let i = 0; i < length; i++) out += ALPHABET[Math.floor(random() * ALPHABET.length) % ALPHABET.length]
  return out
}

/** 由名称生成机器人标识：英文名转成小写连字符；生成不出合法标识（如中文名）时用 bot-<6 位随机>。 */
export function makeBotKey(name: string, random: () => number = Math.random): string {
  const slug = name
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^[-_]+|[-_]+$/g, '')
    .slice(0, 50)
    .replace(/[-_]+$/g, '')
  return RE.test(slug) ? slug : `bot-${randomSuffix(6, random)}`
}
```

- [ ] **Step 4: 移出 `emptyBotForm`**

把 BotForm 里的 `emptyForm()` 移到 `web/src/utils/botDefaults.ts` 并导出为 `emptyBotForm`（若它依赖 `auth` store，改为接收 `user` 参数或在函数内部 `useAuthStore()`，保持与原逻辑一致），BotForm 里改为 `const emptyForm = () => emptyBotForm(...)` 调用。运行 `npx vitest run tests/BotForm.spec.ts` 确认仍通过。

- [ ] **Step 5: 实现 `web/src/views/SetupView.vue`**

按上面的「页面行为」实现。结构：

```vue
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { onboarding, type OnboardingStatus } from '@/api/onboarding'
import { runtimeNodes } from '@/api/runtimeNodes'
import { bots, relays, settings as settingsApi } from '@/api/admin'
import FeishuRegistrationDialog from '@/components/feishuApp/FeishuRegistrationDialog.vue'
import WecomProvisionDialog from '@/components/wecomBot/WecomProvisionDialog.vue'
import { useAuthStore } from '@/stores/auth'
import { emptyBotForm } from '@/utils/botDefaults'
import { makeBotKey, randomSuffix } from '@/utils/botKey'
import { errorMessage } from '@/utils/errors'

const { t } = useI18n()
const router = useRouter()
const auth = useAuthStore()
const status = ref<OnboardingStatus | null>(null)
let timer: ReturnType<typeof setInterval> | undefined
let fetching = false

async function refresh() {
  if (fetching) return
  fetching = true
  try {
    status.value = await onboarding.status()
    if (allDone.value && timer) { clearInterval(timer); timer = undefined }
  } catch (e) {
    console.error(e)
  } finally {
    fetching = false
  }
}

const origin = window.location.origin
const configured = computed(() => (status.value?.public_base_url ?? '').replace(/\/$/, ''))
const addressMatches = computed(() => configured.value === origin)
const isLocal = computed(() => ['localhost', '127.0.0.1'].includes(window.location.hostname))
const runtimeDone = computed(() => !!status.value?.steps.runtime.done)
const botDone = computed(() => !!status.value?.steps.bot.done)
const firstDone = computed(() => !!status.value?.steps.first_message.done)
const allDone = computed(() => runtimeDone.value && botDone.value && firstDone.value)

// 第 2 步
const isMac = /Mac/i.test(navigator.platform)
const link = reactive({ name: isMac ? 'My Mac' : 'My computer', workspace_root: '~/CoreMan' })
const installCommand = ref('')
const linkCreatedAt = ref<number | null>(null)
const LOGIN_COMMANDS: Record<string, string> = { claude: 'claude', codex: 'codex login', opencode: 'opencode auth login' }
async function createLink() { /* runtimeNodes.createLink(...)；成功后 installCommand、linkCreatedAt 赋值 */ }
async function copyCommand() { /* navigator.clipboard.writeText，失败时 ElMessage.info */ }

// 第 3 步
const platform = ref<'feishu' | 'wecom'>('feishu')
const botName = ref('')
const wecomEnabled = ref(false)
const payload = ref<Record<string, unknown> | null>(null)
const feishuVisible = ref(false)
const wecomVisible = ref(false)
const creating = ref(false)
const createdAt = ref<number | null>(null)
async function startScan() { /* 按「页面行为」第 3 步 1-4 组装并校验 payload，然后打开对话框 */ }
async function onFeishu(reg: { id: string }) { /* bots.create({...payload, credentials: {}, feishu_registration_id: reg.id}) */ }
async function onWecom(p: { id: string }) { /* bots.create({...payload, credentials: {}, wecom_provision_id: p.id}) */ }

async function finish() {
  try {
    await onboarding.complete()
    await router.push({ name: 'home' })
  } catch (e) {
    ElMessage.error(errorMessage(e))
  }
}
async function skip() {
  try { await ElMessageBox.confirm(t('onboarding.skipConfirm')) } catch { return }
  await finish()
}

onMounted(async () => {
  await refresh()
  try { wecomEnabled.value = (await settingsApi.defaults()).wecom_qr_provisioning_enabled === true } catch { /* 读不到就只给飞书 */ }
  timer = setInterval(() => { void refresh() }, 3000)
})
onBeforeUnmount(() => { if (timer) clearInterval(timer) })
</script>
```

模板：四个 `el-card`，每个标题旁 `el-tag`（`done` / `pending`），内容按「页面行为」；必须带上测试用到的 `data-test`：`create-install-link`、`install-command`（`el-input` textarea）、`scan-create`（第 2 步未完成时 `disabled`）、`finish`。`|` 出现在安装命令里，只作为数据渲染，不放进 i18n 文案。注释里用 `/* … */` 标出的函数体在实现时写完整，逻辑见「页面行为」，不要留空函数。

- [ ] **Step 6: 运行确认通过**

Run（在 `web/`）：`npx vitest run && npx vue-tsc --noEmit && npm run lint`
Expected: PASS

- [ ] **Step 7: Commit**

```bash
git add web/src web/tests
git commit -m "feat(web): first-run setup page"
```

---

### Task 10: 文档

**Files:**
- Modify: `README.md`、`README.en.md`（「快速开始」）
- Modify: `docs/operations.md`（新增「快速体验版」一节）
- Modify: `docs/admin-cli.md`（`setup-info`）
- Modify: `CHANGELOG.md`（Unreleased）

- [ ] **Step 1: 改 README 快速开始**

`README.md` 的「快速开始」改为两条路：

1. **快速体验（推荐先用这个）**：准备一台装有 Docker（含 Compose v2）的电脑，并在这台电脑上装好、登录 Claude Code 或 Codex 等至少一个。

```bash
mkdir coreman && cd coreman
curl -fsSLO https://github.com/wxkingstar/CoreMan/releases/latest/download/compose.yaml
docker compose up -d --wait
docker compose run --rm setup-info
```

打开打印出的地址登录，按引导完成：确认访问地址 → 在这台电脑上接入运行时 → 扫码创建第一个 AI 员工 → 在聊天里发第一条消息。说明快速体验版仅供体验，不能迁移到正式部署；端口被占用时 `COREMAN_PORT=9000 docker compose up -d`。

2. **正式部署**：保留现有「克隆仓库 + deploy/coreman」流程；第 1 步末尾的 `grep BOOTSTRAP_ADMIN_PASSWORD .env` 改为 `./deploy/coreman setup-info`。

`README.en.md` 同步英文版。

- [ ] **Step 2: 其余文档**

`docs/operations.md` 新增「快速体验版」：服务组成、密钥存放（`secrets` 卷）、`setup-info`、升级方式（换 `compose.yaml` 里的标签后 `docker compose up -d`）、不支持迁移到正式部署。`docs/admin-cli.md` 增加 `setup-info`。`CHANGELOG.md` Unreleased 下写：快速体验版 Compose、首次上手引导、安装链接支持 `~/`、`setup-info`。

- [ ] **Step 3: 自查并提交**

```bash
git add README.md README.en.md docs CHANGELOG.md
git commit -m "docs: quickstart deployment and first-run setup"
```

提交前按维护者本机约定做敏感词自查。

---

### Task 11: 全量验证与本机端到端试跑

- [ ] **Step 1: 后端全量测试**

Run: `uv run pytest -n auto`
Expected: 全部通过。失败时先判断是否本次改动引起；是就修，不是就记录（附失败输出）。

- [ ] **Step 2: 静态检查**

Run: `uv run ruff check . && uv run ruff format --check .`，以及项目 CI 里的类型检查命令（看 `.github/workflows/ci.yml` 的 Python 作业，照抄运行）。
Expected: 通过

- [ ] **Step 3: 前端全量**

Run（在 `web/`）：`npm ci && npm run lint && npx vue-tsc --noEmit && npx vitest run && npm run build`
Expected: 通过

- [ ] **Step 4: Shell 与 Compose**

Run:
```bash
docker run --rm -v "$PWD:/mnt" -w /mnt koalaman/shellcheck:v0.11.0 deploy/coreman runtime_daemon/install.sh deploy/quickstart/render.sh
docker compose --project-directory . --env-file .env.example -f deploy/docker-compose.yml config --quiet
deploy/quickstart/render.sh "" dev > "$TMPDIR/quickstart.yaml" && docker compose -f "$TMPDIR/quickstart.yaml" config --quiet
```
Expected: 无输出

- [ ] **Step 5: 本机端到端（快速体验版）**

1. 本地构建镜像：`./deploy/coreman build`，记下打出的标签（`docker images | grep coreman-api`）。
2. 渲染并启动（用独立目录与独立端口，避免影响本机已有栈；端口选未占用的，例如 18080）：

```bash
mkdir -p "$TMPDIR/qs" && deploy/quickstart/render.sh "" <标签> > "$TMPDIR/qs/compose.yaml"
cd "$TMPDIR/qs" && COREMAN_PORT=18080 docker compose up -d --wait
COREMAN_PORT=18080 docker compose run --rm setup-info
```

3. 核对：
   - `docker compose logs init` 里没有密码；
   - `curl -fsS http://localhost:18080/api/auth/providers` 返回 `first_run_hint: true`、`deployment: "quickstart"`；
   - 用 setup-info 的账号登录后，`GET /api/admin/onboarding` 返回四步均未完成；浏览器打开首页自动跳到 `/setup`，顶部显示快速体验版提示；
   - 第 2 步生成安装命令（主目录 `~/CoreMan`），命令里的地址是 `http://localhost:18080`。真机安装与扫码需要使用者本人操作，不在自动验证范围内，在结果里注明。
4. 清理：`COREMAN_PORT=18080 docker compose down -v`。

- [ ] **Step 6: 现有栈回归**

本机已有的开发栈（若在运行）不受影响：不要停止或改动它；只确认端口与 compose 项目名（`coreman-quickstart`）没有冲突。

- [ ] **Step 7: 收尾提交**

修复过程中的改动按任务归属分别提交；最后 `git status` 应干净。
