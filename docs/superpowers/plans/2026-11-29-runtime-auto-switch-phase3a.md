# 运行时全自动切换 · 第 3a 期（会话状态镜像与恢复）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 relay 会话的原生状态跟着员工的工作目录走：节点每轮结束把会话的原生文件留一份在 `<工作目录>/.coreman-state/`，下一轮开始前本机没有（或更旧）就从这里恢复；换运行时带上这个目录，有镜像的会话不再逐个搬。整件事由一个默认关闭的开关控制。

**Architecture:** 镜像与恢复只有一份实现，在节点守护进程（Python）里：对话请求带 `state_mirror` 时，守护进程开轮前恢复、写一个「这一轮开始了」的标记，响应发完之后排队把原生文件增量补进镜像目录并写清单。「一个会话由哪些文件组成」沿用换机导出的定义（从 `session_export` 抽出 `session_files`），恢复落到原生位置沿用换机导入的路径校验（`session_path`）。平台侧：设置项 `session_state_mirror`（默认 `off`）+ 节点能力 `state_mirror_v1` 决定请求里带不带这个字段；节点在流的第一帧确认，平台记到 `chat_sessions.mirrored_session_id`；换运行时在开关开着时把 `.coreman-state/` 随文件带走，并跳过镜像与原生文件一致的会话。Go 驱动不改。

**Tech Stack:** Python 3（守护进程 `runtime_daemon/` 为纯标准库 + httpx；平台为 SQLAlchemy 异步 + Alembic + pytest）；PostgreSQL。

**Spec:** `docs/superpowers/specs/2026-11-28-runtime-auto-switch.md`（§7.1 会话状态镜像、§8 与旧稿的差别、§11 的 V1～V3、§12 第 3 期）。本计划只做第 3 期的前一半（3a）：镜像、恢复、开关与能力、换机带上镜像、清理与上限、文档。**不做**「同一份目录只改绑定」和「沿革里的原生会话换回来」，那是第 3b 期；本计划为它留好接口（见各任务的 Produces 和下面「给第 3b 期的接口」）。

## Planner rulings

规格和阶段简报没有定、由本计划定下的做法，以及定错了的代价：

1. **镜像目录的布局。** `<工作目录>/.coreman-state/<后端>/<relay 会话>/` 下有 `files/<区域>/<相对路径>`（原生文件的副本，区域就是换机导出的 `project` / `worktree` / `codex` / `relay`）、`manifest.json`（最近一次完整镜像的清单：各文件字节数、写它的实例）、`turn.open`（这个会话有一轮开始了、镜像还没落好；内容是开这一轮的实例的 relay id）。恢复只认清单里的字节数，镜像到一半的内容不会被恢复出去。代价：多两个小文件；布局以后要改就得兼容旧目录。
2. **镜像过期怎么处理（`turn.open`）。** 开轮前看到标记：是本实例留下的 → 本机的原生文件最新，不恢复；是别的实例留下的 → 最多等 5 秒让那边镜像完，一直不消失就当镜像是旧的——本机什么都没有、平台又带了续接文本（`resume_fallback`）时不恢复，交给驱动用文本开新会话；其余情况恢复到清单为止。代价：极少数情况下一轮开头多等 5 秒；选「恢复旧镜像」的分支会悄悄少掉镜像失败的那一两轮。
3. **请求字段的形状。** `state_mirror: {"ttl_hours": <会话有效期>}`，节点按它清理闲置镜像；认不出的值一律当没带，不报错。代价：以后加参数只能往这个对象里加。
4. **节点怎么告诉平台「这一轮会镜像」。** 守护进程在流的第一帧（已有的 `x_runtime.seat_id` 那一帧）里加 `state_mirror: true`。它的意思是「开轮前的准备做成了，响应发完后会镜像」，不是「镜像已经成功」——镜像在响应之后才做，没法在同一条流里回报结果。镜像失败由节点自己在恢复前认出来（第 2 条）。平台记到 `chat_sessions.mirrored_session_id`（等于 `relay_session_id` 才算有）。代价：平台记的比实际乐观；第 3b 期据它做「只改绑定」时，个别会话会退回文本续接。
5. **换机时跳过哪些会话，不看第 4 条的记号，而是问源节点。** 新节点命令 `session-mirror-status` 返回 `current`（镜像完整且与本机原生文件大小一致）与 `available`（目录里有完整镜像）。换机流程本来就在调节点，多一次调用换来准确：不一致的会话照旧逐个搬，不会比今天差。代价：换机多一次节点调用。
6. **Antigravity 不镜像。** 它的会话今天就不随换机迁移（`Agent.session_areas` 对它返回空、`session_export` 跳过），原生状态不是几个可以直接拷的文件。守护进程对它不声明 `state_mirror_v1`，`ping` 的 `session_mirror` 为 0。代价：Antigravity 员工换运行时仍是文本续接。
7. **OpenCode 每轮结束导出一次。** 它的会话在自己的数据库里，镜像 = 驱动的绑定文件 + `opencode export` 的结果（直接导出到镜像目录，不落在驱动的会话目录里，否则驱动下一轮会白导入一次）。代价：开着开关时 OpenCode 每轮结束多起一次 CLI。
8. **镜像在一条独立线程里排队做，一次一个，单次最多 60 秒。** 不占这一轮的槽位；超时的留着已写的前缀，下一轮接着补。代价：镜像很慢的节点上，队列里后面的会话要等。
9. **上限与退出口放在节点的 `config.json`。** `state_mirror_max_bytes`（默认 1 GiB，一个会话的原生文件超过就不镜像并删掉它的旧镜像）；`state_mirror: false` 让这台节点不声明能力（分批上线、出问题时单独关一台）。代价：改上限要逐台改并重启。
10. **清理搭在镜像之后做。** 每个工作目录每小时最多一次，删掉闲置超过会话有效期的镜像。开关关掉以后没有请求再带这个字段，已有的镜像不会自动删。代价：关掉开关后要手工清 `.coreman-state/`。
11. **开关只进设置接口和命令行，不加设置页控件。** 这是上线前的实验开关，`coreman settings set session_state_mirror=on` 与 `PUT /api/admin/settings` 都能改。代价：管理员在页面上看不到它。
12. **带不下就不带。** 换机导出时，镜像会让整次迁移超过文件数或大小上限，或刚结束的一轮 30 秒内还没镜像完，源节点就不带镜像（`state_included: false`），平台改回逐个搬会话文件。代价：这种情况下和今天完全一样，包括单会话 256MB 的上限。
13. **后台阶段。** Claude 进程在主回合结束后继续写的内容，要到这个会话下一轮结束才进镜像；写进后台进程的一轮（`live_join`）结束后照常镜像，但开轮前不恢复。代价：第 3b 期不能把「后台任务还在跑」的会话当成镜像最新。
14. **忽略规则。** 除了简报要求的默认 `.gitignore` 加一行，镜像目录自带一个内容为 `*` 的 `.gitignore`：员工的仓库不管有没有自己的忽略规则，都不会把镜像提交进去。不改 `.git/info/exclude`。代价：`git clean -x` 仍会删掉镜像（下一轮结束会重建）。
15. **Go 驱动不改。** 恢复之后驱动照常 `--resume` / `exec resume` / 导入，续不上时已有的 `resume_fallback` 兜底。

## 给第 3b 期的接口

- 平台不问节点就能回答「这位员工的哪些会话有镜像」：`coreman.core.runtime_nodes.state_mirror.mirrored_sessions(session, bot_id, backend) -> set[uuid.UUID]`（任务 6）。语义见 ruling 4；有后台任务在跑的会话要另外排除（ruling 13）。
- 开关与能力：`state_mirror.enabled(session)`、`state_mirror.RUNTIME_CAPABILITY == "state_mirror_v1"`（任务 5）。
- 节点命令 `session-mirror-status`（任务 2）：`available` 可用来判断沿革里某个旧会话的镜像还在不在。
- 节点保证：恢复前会等别的实例把镜像做完（最多 5 秒）；镜像过期时退回文本续接而不是悄悄用旧状态（任务 2、3）。

## Global Constraints

- 这是公开仓库。代码、注释、测试、文档、提交信息里不出现任何公司名、内部域名、内部机器名或员工名、真实账号、IP 地址、本机绝对路径；示例一律用 `example.com`、`demo-bot`、`node-1`。
- 只做本计划列出的改动，不顺手改相邻代码、注释、格式。
- 注释与给人看的文案用中文，风格跟周围代码一致；CHANGELOG 的 `[Unreleased]` 条目用英文。
- 设置项 `session_state_mirror`：取值 `off` | `on`，默认 `off`。节点能力位 `state_mirror_v1`。请求字段 `state_mirror`。镜像目录 `.coreman-state`。列 `chat_sessions.mirrored_session_id`。这些名字不要改。
- **开关关着（默认）时零变化：** 平台发给节点的对话请求和换机命令里没有任何新字段；节点不建 `.coreman-state/`、不起线程、不多做任何事。任务 3、5、7 里各有测试钉住这一点，不能删。
- 镜像不能拖慢或弄坏任何一轮：只在响应发完之后做，有时限和大小上限，出错只记日志（只记类型与会话 id，不记路径和内容）。
- 节点侧 `OperationError(...)` 只能带一个固定的中文字符串（`tests/unit/test_runtime_daemon_errors.py` 会扫描）。
- 迁移只加列，开头保留 `op.execute("SET LOCAL lock_timeout = '5s'")`，上一个版本的代码不读新列也能跑。建迁移前执行 `ls migrations/versions | tail -3` 和 `git ls-tree --name-only origin/main migrations/versions/ | tail -3`，取下一个空号；本计划里写作 `NNNN`（上一个为 `PPPP`），文件名、`revision`、`down_revision` 三处一起换成实际编号。
- 节点侧的改动（`runtime_daemon/`）要升级运行时节点才生效；平台必须对没升级的节点照常工作（它们不报 `state_mirror_v1`、`ping` 里没有 `session_mirror` / `workspace_state`）。
- 跑 pytest 前先 export 任务派发里说明的三个变量（`TEST_DATABASE_URL`、`PYTEST_XDIST_WORKER`、`COREMAN_CONFIG_DIR`）。不要加 `-n`，不要跑全量测试，只跑每个任务列出的文件。
- 检查命令：`uv run pytest <文件> -q`、`uv run ruff check <改过的文件>`、`uv run ruff format --check <改过的文件>`、`uv run mypy coreman`。ruff 把中文字符按两格宽计行长（上限 100），照抄本计划的代码不会超。
- 提交：只 `git add` 自己改过的文件（按路径逐个写，不用 `-A` 或 `.`）。提交信息写进一个新文件，第一行是任务给的标题，空一行，再写**你自己这次会话规定的** `Co-Authored-By:` 行（不要照抄别的提交或本计划），然后 `git commit -F <那个文件>`。不 push，不开 PR。
- 计划里引用现有代码用的是原文，行号可能已经变了：按引用的文字定位。引用的文字对不上时，按任务写明的行为做最小的调整，并在汇报里说明。
- 本计划写在第 2b 期合入之前。第 2b 期也改 `ChatSession`、`SessionInfo`、`get_or_create`、`finalize.py`、`opening.py`，并占用下一个迁移编号：任务 5、6 里凡是引用这些地方的原文，都可能多出第 2b 期加的几行（如 `switch_notice`）。规则只有一条——本期加的字段、参数、代码一律放在它们**后面**，不要插在中间，也不要动它们。

## File Structure

| 文件 | 任务 | 改什么 |
|---|---|---|
| `runtime_daemon/state_mirror.py`（新） | 1、2、3 | 镜像、恢复、查询、清理、排队 |
| `runtime_daemon/agent.py` | 1、2、4 | 抽出 `session_files`；OpenCode 导出可指定位置；`session-mirror-status`；`ping` 两个能力位 |
| `runtime_daemon/workspace.py` | 1、4 | `STATE_DIR`；换机复制按要求带上镜像；默认 `.gitignore` |
| `runtime_daemon/daemon.py` | 3 | 请求带 `state_mirror` 时恢复、确认、镜像；声明 `state_mirror_v1` |
| `coreman/core/runtime_nodes/state_mirror.py`（新） | 5、6 | 开关、能力判断、请求参数；有镜像的会话 |
| `coreman/core/settings_schema.py` | 5 | 设置项 `session_state_mirror` |
| `coreman/api/routers/runtime_protocol.py` | 5 | 心跳能力 `state_mirror_v1` |
| `coreman/core/relay/client.py` | 5 | `ChatRequest.state_mirror` |
| `coreman/runtime/worker/chat/opening.py` | 5 | 组请求时决定带不带 |
| `migrations/versions/NNNN_chat_session_state_mirror.py`（新） | 6 | `chat_sessions.mirrored_session_id` |
| `coreman/core/db/models/bus.py`、`coreman/core/chat/sessions.py` | 6 | 列、`SessionInfo.state_mirrored`、`note_state_mirror` |
| `coreman/core/relay/sse.py`、`coreman/runtime/worker/chat/{models,converse,finalize}.py` | 6 | 读第一帧的确认，收尾时记下 |
| `coreman/core/bots/workspace_transfer.py` | 7 | 换机带上镜像；有镜像的会话不逐个搬 |
| `tests/unit/test_runtime_state_mirror.py`（新） | 1、2 | 镜像、恢复、查询、清理 |
| `tests/unit/test_runtime_daemon_state_mirror.py`（新） | 3 | 守护进程一侧 |
| `tests/unit/test_runtime_state_transfer.py`（新） | 4 | 换机带镜像（节点） |
| `tests/integration/test_state_mirror_platform.py`（新） | 5、6 | 平台一侧 |
| `tests/api/test_workspace_migration.py` 等已有测试文件 | 3、5、6、7 | 各任务追加 |
| `docs/features/runtime-auto-switch.md`、`runtime_daemon/README.md`、`CHANGELOG.md` | 8 | 说明、节点配置键、更新日志 |

---

### Task 1: 节点——把一个会话的原生文件镜像到工作目录

今天「一个会话由哪些文件组成」写在 `Agent.session_export` 里（换机导出用）。这个任务把它抽成 `session_files`，再用它实现镜像：把这些文件拷到 `<工作目录>/.coreman-state/<后端>/<会话>/files/`，对话记录只补新增的字节，做完写清单。这个任务只有函数，还没有任何地方调用它。

**Files:**
- Modify: `runtime_daemon/workspace.py`（`MEMORY_DIR` 常量之后）
- Modify: `runtime_daemon/agent.py`（`opencode_export`、`session_export` 两个方法）
- Create: `runtime_daemon/state_mirror.py`
- Create: `tests/unit/test_runtime_state_mirror.py`

**Interfaces:**
- Produces: `runtime_daemon.workspace.STATE_DIR == ".coreman-state"`。
- Produces: `Agent.session_files(working_dir: str, sid: str, *, with_worktree: bool, export: bool = True) -> tuple[dict[str, Path], list[tuple[str, Path]]] | None`——（各区域的根目录，[(区域, 文件)]），本机没有这个会话时为 `None`。`session_export` 的行为不变。
- Produces: `Agent.opencode_session(sid) -> str | None`；`Agent.opencode_export(sid, dest: Path | None = None, timeout: float = 120) -> bool`。
- Produces（`runtime_daemon/state_mirror.py`）：常量 `PROVIDERS = ("claude", "codex", "opencode")`、`MANIFEST`、`OPEN_MARK`、`FILES`、`LOG_AREAS`、`AREAS`、`OPENCODE_EXPORT`、`MAX_BYTES`、`MIRROR_SECONDS`、`RESTORE_WAIT`、`RESTORE_POLL`、`IDLE_WAIT`、`DEFAULT_TTL_HOURS`、`PRUNE_EVERY`；`class Expired(Exception)`；`session_dir(workspace, provider, sid, *, create=False) -> Path | None`；`inside(folder, *parts) -> Path | None`；`read_manifest(folder) -> dict | None`；`read_mark(folder) -> str | None`；`mark_open(agent, working_dir, sid) -> bool`；`mirror(agent, working_dir, sid, *, max_bytes=MAX_BYTES, seconds=MIRROR_SECONDS) -> str`（返回 `"mirrored"` / `"absent"` / `"oversized"`，超时抛 `Expired`）。
- 清单 `manifest.json` 的形状：`{"version": 1, "provider": ..., "session": ..., "writer": <写它的实例的 relay_id>, "updated_at": <Unix 秒>, "files": [{"area", "path", "size"}]}`。

- [ ] **Step 1: 写失败的测试**

新建 `tests/unit/test_runtime_state_mirror.py`：

```python
"""会话状态镜像：每轮结束把会话的原生文件留一份在工作目录里，换到别的实例后从这里恢复。"""

import json
import os
import uuid

import pytest

from runtime_daemon import state_mirror
from runtime_daemon.agent import Agent, OperationError
from runtime_daemon.workspace import STATE_DIR


def make_agent(tmp_path, name="a", provider="claude"):
    """一个实例：自己的 home 与驱动会话目录，工作区根目录共用（相当于共享盘上的两台节点）。"""
    root, home = tmp_path / "workspaces", tmp_path / f"home-{name}"
    root.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    return Agent(
        root=root,
        home=home,
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id=f"relay-{name}",
        provider=provider,
        sessions_dir=tmp_path / f"relay-sessions-{name}",
    )


@pytest.fixture
def agent(tmp_path):
    instance = make_agent(tmp_path)
    (instance.root / "one").mkdir()
    return instance


@pytest.fixture
def codex(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    instance = make_agent(tmp_path, provider="codex")
    (instance.root / "one").mkdir()
    return instance


def claude_session(agent, sid, text='{"type":"user"}\n' * 10):
    project = agent.claude_project_dir("one")
    (project / sid / "subagents").mkdir(parents=True, exist_ok=True)
    (project / f"{sid}.jsonl").write_text(text)
    (project / sid / "subagents/a.jsonl").write_text("{}\n")
    (agent.sessions_dir / sid).mkdir(parents=True, exist_ok=True)
    (agent.sessions_dir / sid / "claude_usage.json").write_text('{"input": 1}')
    return project / f"{sid}.jsonl"


def codex_session(agent, sid, thread=None, text='{"type":"session_meta"}\n' * 10):
    thread = thread or str(uuid.uuid4())
    rollout = agent.codex_sessions_dir() / f"2026/11/29/rollout-2026-11-29T08-00-00-{thread}.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text(text)
    (agent.sessions_dir / sid).mkdir(parents=True, exist_ok=True)
    (agent.sessions_dir / sid / "codex_thread.txt").write_text(thread)
    return rollout


def folder_of(agent, sid):
    return agent.root / "one" / STATE_DIR / agent.provider / sid


def test_claude_session_is_mirrored_into_the_working_directory(agent):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid)
    assert state_mirror.mark_open(agent, "one", sid)
    folder = folder_of(agent, sid)
    assert (folder / "turn.open").read_text() == "relay-a"

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    files = folder / "files"
    assert (files / f"project/{sid}.jsonl").read_bytes() == native.read_bytes()
    assert (files / f"project/{sid}/subagents/a.jsonl").read_text() == "{}\n"
    assert (files / f"relay/{sid}/claude_usage.json").read_text() == '{"input": 1}'
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["provider"] == "claude" and manifest["session"] == sid
    assert manifest["writer"] == "relay-a"
    assert {(f["area"], f["path"]): f["size"] for f in manifest["files"]} == {
        ("project", f"{sid}.jsonl"): native.stat().st_size,
        ("project", f"{sid}/subagents/a.jsonl"): 3,
        ("relay", f"{sid}/claude_usage.json"): 12,
    }
    # 镜像落好了：标记撤掉。目录自带忽略规则，不会被提交进员工的仓库。
    assert not (folder / "turn.open").exists()
    assert (agent.root / "one" / STATE_DIR / ".gitignore").read_text() == "*\n"


def test_only_bytes_past_the_mirrored_size_are_copied(agent):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid, "a" * 200_000)
    state_mirror.mirror(agent, "one", sid)
    copy = folder_of(agent, sid) / f"files/project/{sid}.jsonl"
    # 在镜像开头做个记号：只补新增字节的话，记号还在。
    with copy.open("r+b") as f:
        f.write(b"MARK")
    with native.open("a") as f:
        f.write("b" * 5000)

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    data = copy.read_bytes()
    assert data[:4] == b"MARK" and data[4:200_000] == b"a" * 199_996
    assert data[200_000:] == b"b" * 5000
    manifest = json.loads((folder_of(agent, sid) / "manifest.json").read_text())
    assert manifest["files"][0] == {"area": "project", "path": f"{sid}.jsonl", "size": 205_000}


@pytest.mark.parametrize("damage", ["longer", "different-tail"])
def test_mirror_that_is_not_a_prefix_of_the_source_is_copied_again_in_full(agent, damage):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid, "a" * 100_000)
    state_mirror.mirror(agent, "one", sid)
    copy = folder_of(agent, sid) / f"files/project/{sid}.jsonl"
    if damage == "longer":
        with copy.open("ab") as f:
            f.write(b"extra")
    else:
        with copy.open("r+b") as f:
            f.seek(99_990)
            f.write(b"XXXXXXXXXX")

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    assert copy.read_bytes() == native.read_bytes()


def test_session_that_does_not_exist_locally_leaves_no_files(agent):
    sid = str(uuid.uuid4())
    assert state_mirror.mirror(agent, "one", sid) == "absent"
    assert not (agent.root / "one" / STATE_DIR).exists()
    # 开过轮但没留下原生会话（如这一轮在 CLI 建会话之前就失败了）：标记不留着。
    state_mirror.mark_open(agent, "one", sid)
    assert state_mirror.mirror(agent, "one", sid) == "absent"
    assert not (folder_of(agent, sid) / "turn.open").exists()


def test_oversized_session_is_not_mirrored_and_its_old_mirror_is_removed(agent):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid)
    state_mirror.mirror(agent, "one", sid)
    assert folder_of(agent, sid).exists()
    with native.open("a") as f:
        f.write("x" * 4096)
    assert state_mirror.mirror(agent, "one", sid, max_bytes=1024) == "oversized"
    assert not folder_of(agent, sid).exists()


def test_mirror_that_runs_out_of_time_keeps_the_mark_and_resumes_later(agent):
    sid = str(uuid.uuid4())
    native = claude_session(agent, sid, "a" * 300_000)
    state_mirror.mirror(agent, "one", sid)
    with native.open("a") as f:
        f.write("b" * 1000)
    state_mirror.mark_open(agent, "one", sid)
    folder = folder_of(agent, sid)
    copy = folder / f"files/project/{sid}.jsonl"

    with pytest.raises(state_mirror.Expired):
        state_mirror.mirror(agent, "one", sid, seconds=-1)

    # 没做完：清单还是上一次的（只认 300000 字节），标记留着，别的实例据此知道镜像不是最新的。
    manifest = json.loads((folder / "manifest.json").read_text())
    assert manifest["files"][0]["size"] == 300_000 and copy.stat().st_size == 300_000
    assert (folder / "turn.open").exists()

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"
    assert copy.read_bytes() == native.read_bytes()
    assert not (folder / "turn.open").exists()


def test_codex_rollout_and_binding_are_mirrored_and_a_replaced_thread_is_dropped(codex):
    sid = str(uuid.uuid4())
    rollout = codex_session(codex, sid)
    assert state_mirror.mirror(codex, "one", sid) == "mirrored"
    files = folder_of(codex, sid) / "files"
    rel = rollout.relative_to(codex.codex_sessions_dir()).as_posix()
    assert (files / "codex" / rel).read_bytes() == rollout.read_bytes()
    assert (files / f"relay/{sid}/codex_thread.txt").exists()
    # 会话改绑了新的 thread：镜像里原来那份 rollout 不再留着。
    newer = codex_session(codex, sid, text='{"type":"session_meta"}\n')
    assert state_mirror.mirror(codex, "one", sid) == "mirrored"
    assert not (files / "codex" / rel).exists()
    assert (files / "codex" / newer.relative_to(codex.codex_sessions_dir())).exists()


def fake_opencode(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "opencode"
    fake.write_text('#!/bin/sh\nprintf \'{"info":{"id":"%s"},"messages":[]}\' "$2"\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_opencode_session_is_exported_into_the_mirror_not_the_driver_directory(
    tmp_path, monkeypatch
):
    fake_opencode(tmp_path, monkeypatch)
    agent = make_agent(tmp_path, provider="opencode")
    (agent.root / "one").mkdir()
    sid = str(uuid.uuid4())
    (agent.sessions_dir / sid).mkdir(parents=True)
    (agent.sessions_dir / sid / "opencode_session.txt").write_text("ses_abc1234567")

    assert state_mirror.mirror(agent, "one", sid) == "mirrored"

    files = folder_of(agent, sid) / "files/relay" / sid
    assert json.loads((files / "opencode_import.json").read_text())["info"]["id"] == (
        "ses_abc1234567"
    )
    assert (files / "opencode_session.txt").read_text() == "ses_abc1234567"
    # 驱动的会话目录里不多出导出文件：否则驱动下一轮会白白导入一次。
    assert not (agent.sessions_dir / sid / "opencode_import.json").exists()


def test_antigravity_sessions_are_never_mirrored(tmp_path):
    agent = make_agent(tmp_path, provider="antigravity")
    (agent.root / "one").mkdir()
    sid = str(uuid.uuid4())
    assert state_mirror.mirror(agent, "one", sid) == "absent"
    assert not (agent.root / "one" / STATE_DIR).exists()


def test_linked_state_directory_is_refused(agent, tmp_path):
    sid = str(uuid.uuid4())
    claude_session(agent, sid)
    outside = tmp_path / "outside"
    outside.mkdir()
    (agent.root / "one" / STATE_DIR).symlink_to(outside)
    assert state_mirror.mark_open(agent, "one", sid) is False
    with pytest.raises(OperationError):
        state_mirror.mirror(agent, "one", sid)
    assert list(outside.iterdir()) == []
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_runtime_state_mirror.py -q`
Expected: 收集阶段就失败，`ImportError: cannot import name 'state_mirror' from 'runtime_daemon'`。

- [ ] **Step 3: 加目录名常量**

`runtime_daemon/workspace.py`，把

```python
MEMORY_DIR = ".coreman-memory"
```

改成：

```python
MEMORY_DIR = ".coreman-memory"
# 会话状态镜像（见 state_mirror.py）：每个 relay 会话的原生文件在工作目录里留的一份副本。
STATE_DIR = ".coreman-state"
```

- [ ] **Step 4: OpenCode 导出可以指定位置**

`runtime_daemon/agent.py`。把整个 `opencode_export` 方法（从 `    def opencode_export(self, sid: str) -> bool:` 这一行起，到 `    def worktree_project_dir(self, working_dir: str, sid: str) -> Path:` 之前）换成下面两个方法：

```python
    def opencode_session(self, sid: str) -> str | None:
        """relay 会话绑定的 OpenCode 会话 ID（驱动记在 <会话>/opencode_session.txt）；没有或不合法
        时为 None。"""
        if self.sessions_dir is None:
            return None
        folder = self.sessions_dir / sid
        marker = folder / "opencode_session.txt"
        if folder.is_symlink() or not marker.is_file() or marker.is_symlink():
            return None
        session = marker.read_text(errors="replace").strip()
        return session if OPENCODE_SESSION.fullmatch(session) else None

    def opencode_export(self, sid: str, dest: Path | None = None, timeout: float = 120) -> bool:
        """把 relay 会话绑定的 OpenCode 会话导出到 <会话>/opencode_import.json；目标节点的驱动
        下一轮续聊前导入（实测 opencode import 保留会话 ID，已有同 ID 会话时合并不丢消息）。

        给了 dest 就导出到那里：会话状态镜像用，不落在驱动的会话目录里，免得驱动下一轮白导入一次。
        """
        session = self.opencode_session(sid)
        if session is None or self.sessions_dir is None:
            return False
        from .seats import cli_env

        try:
            result = subprocess.run(
                ["opencode", "export", session],
                cwd=self.home,
                env=cli_env(dict(os.environ)),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if result.returncode != 0 or not result.stdout.strip().startswith(b"{"):
            return False
        atomic_write(
            dest or self.sessions_dir / sid / "opencode_import.json",
            result.stdout.decode(errors="replace"),
        )
        return True
```

- [ ] **Step 5: 抽出「一个会话由哪些文件组成」**

同一个文件。把整个 `session_export` 方法（从 `    def session_export(self, data: dict) -> dict:` 这一行起，到 `    def session_read(self, data: dict) -> dict:` 之前）换成下面两个方法。`session_files` 里的逻辑是从原来的循环体原样搬出来的（`continue` 变成 `return None`），`session_export` 的结果不变：

```python
    def session_files(
        self, working_dir: str, sid: str, *, with_worktree: bool, export: bool = True
    ) -> tuple[dict[str, Path], list[tuple[str, Path]]] | None:
        """一个 relay 会话由哪些文件组成：Claude 的对话记录与子代理记录（Codex 是 thread 的
        rollout），以及驱动存的附件、用量基线与 thread 绑定。换机导出与会话状态镜像共用这一份定义。

        返回（各区域的根目录，[(区域, 文件)]）；本机没有这个会话时返回 None。

        with_worktree 为真时也看开发模式的 worktree：会话在自己的 worktree 里跑，对话记录按
        worktree 路径存，主目录下没有；两处都有时取最近写过的那份。export=False 时不现导出
        OpenCode 会话（镜像自己导出到镜像目录）。
        """
        bases = self.session_areas(working_dir)
        if self.provider == "codex":
            rollout = self.codex_rollout(sid)
            if rollout is None:
                return None
            candidates = [("codex", rollout)]
        elif self.provider == "antigravity":
            return None
        elif self.provider == "opencode":
            if not (self.opencode_export(sid) if export else self.opencode_session(sid)):
                return None
            candidates = []
        else:
            found = [("project", self.claude_project_dir(working_dir))]
            if with_worktree:
                found.append(("worktree", self.worktree_project_dir(working_dir, sid)))
            found = [
                (area, base)
                for area, base in found
                if (base / f"{sid}.jsonl").is_file() and not (base / f"{sid}.jsonl").is_symlink()
            ]
            if not found:
                return None
            area, base = max(found, key=lambda item: (item[1] / f"{sid}.jsonl").stat().st_mtime)
            # 子代理记录跟对话记录在同一个项目目录（主目录的或 worktree 的）。
            del bases["project"]
            bases[area] = base
            candidates = [(area, base / f"{sid}.jsonl")]
        for area, base in bases.items():
            folder = base / sid
            if not folder.is_dir() or folder.is_symlink():
                continue
            for parent, dirs, names in os.walk(folder, followlinks=False):
                dirs[:] = [d for d in dirs if not (Path(parent) / d).is_symlink()]
                candidates += [
                    (area, Path(parent) / n)
                    for n in names
                    if (Path(parent) / n).is_file() and not (Path(parent) / n).is_symlink()
                ]
        return bases, candidates

    def session_export(self, data: dict) -> dict:
        """列出要带走的会话文件（哪些文件见 session_files），每项带上所属 relay 会话。

        平台确认目标节点认得 worktree 区域时传 worktree=true。
        """
        working_dir = str(data.get("working_dir") or "")
        with_worktree = data.get("worktree") is True
        wanted = data.get("sessions")
        if not isinstance(wanted, list) or len(wanted) > 500:
            raise OperationError("会话列表无效")
        files, total, skipped = [], 0, []
        for sid in wanted:
            if not isinstance(sid, str) or not SESSION_ID.fullmatch(sid):
                raise OperationError("会话列表无效")
            found = self.session_files(working_dir, sid, with_worktree=with_worktree)
            if found is None:
                continue
            bases, candidates = found
            sizes = [(area, path, path.stat().st_size) for area, path in candidates]
            size = sum(n for _area, _path, n in sizes)
            # 一个超大的会话（长会话的 rollout 可达数百 MB）不能拖垮其他会话：只跳过它自己。
            if (
                len(sizes) > SESSION_ONE_FILES
                or size > SESSION_ONE_TOTAL
                or len(files) + len(sizes) > SESSION_FILES
                or total + size > SESSION_TOTAL
            ):
                skipped.append({"session": sid, "size": size, "files": len(sizes)})
                continue
            total += size
            for area, path, n in sizes:
                files.append(
                    {
                        "session": sid,
                        "area": area,
                        "path": path.relative_to(bases[area]).as_posix(),
                        "size": n,
                        "hash": cached_digest(self.digests, path),
                    }
                )
        return {"success": True, "files": files, "skipped": skipped}
```

- [ ] **Step 6: 实现镜像**

新建 `runtime_daemon/state_mirror.py`（常量一次给全，后面两个任务往这个文件末尾追加函数）：

```python
"""会话状态镜像：每轮结束把一个 relay 会话的原生文件留一份在员工工作目录的
`.coreman-state/<后端>/<relay 会话>/` 里。换到看得见同一份目录的实例、或目录随换机搬走之后，
下一轮开始前从这里恢复，驱动照常原生续聊。

「一个会话由哪些文件组成」沿用换机导出的定义（Agent.session_files），恢复时落到原生位置也走
换机导入的那套路径校验（Agent.session_path）。本机那份始终是工作副本，这里只是副本。

镜像目录里的东西：
- `files/<区域>/<相对路径>`：原生文件的副本。对话记录只追加，镜像时只补新增的字节。
- `manifest.json`：最近一次完整镜像的清单（各文件的字节数、是哪个实例写的）。恢复只认清单里的
  字节数，镜像到一半的内容不会被恢复出去。
- `turn.open`：这个会话有一轮开始了、它的镜像还没落好；内容是开这一轮的实例。别的实例看到它，
  就知道清单可能比实际的会话旧。

只在平台要求时工作（对话请求带 `state_mirror`）：平台没开时这里不起线程、不碰磁盘。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from pathlib import Path, PurePosixPath

from .agent import SESSION_ID, OperationError, atomic_write
from .workspace import STATE_DIR

LOG = logging.getLogger("coreman-runtime")

# 能镜像的后端。Antigravity 的会话不随换机迁移（见 Agent.session_areas），也就没有镜像。
PROVIDERS = ("claude", "codex", "opencode")
MANIFEST = "manifest.json"
OPEN_MARK = "turn.open"
FILES = "files"
# 只追加的区域：Claude 的对话记录（主目录或 worktree 下）与 Codex 的 rollout。恢复时只在本机没有
# 或比镜像短时才写；驱动会话目录（relay）里是绑定与用量基线这类小文件，跟着对话记录整份换。
LOG_AREAS = ("project", "worktree", "codex")
AREAS = (*LOG_AREAS, "relay")
# OpenCode 的会话在它的数据库里：镜像时导出成这个文件，恢复后由驱动导入
# （见 Agent.opencode_export）。
OPENCODE_EXPORT = "opencode_import.json"
COPY_CHUNK = 1024 * 1024
# 判断「镜像是不是原生文件的前缀」时比对末尾这么多字节。
TAIL = 64 * 1024
# 一个会话的原生文件超过这么大就不镜像（节点 config.json 的 state_mirror_max_bytes 可改）。
MAX_BYTES = 1024**3
MAX_FILES = 1000
MANIFEST_LIMIT = 1024 * 1024
# 一次镜像最多做这么久；没做完的部分下一轮接着补。
MIRROR_SECONDS = 60.0
# 开轮前看到别的实例留下的 turn.open 时，最多等这么久让那边镜像完。
RESTORE_WAIT = 5.0
RESTORE_POLL = 0.2
# 导出、查询前等刚结束的那一轮镜像完，最多这么久。
IDLE_WAIT = 30.0
DEFAULT_TTL_HOURS = 72
PRUNE_EVERY = 3600.0


class Expired(Exception):
    """镜像超过了时限：已写进去的部分留着（都是原生文件的前缀），下一轮接着补。"""


def session_dir(workspace: Path, provider: str, sid: str, *, create: bool = False) -> Path | None:
    """这个会话的镜像目录；路径上有链接、被文件占着，或还没有且不让建时返回 None。"""
    current = workspace
    for part in (STATE_DIR, provider, sid):
        current = current / part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            return None
        if not current.exists():
            if not create:
                return None
            current.mkdir(mode=0o700, exist_ok=True)
            if part == STATE_DIR:
                # 目录自带忽略规则：员工的仓库不管有没有自己的 .gitignore，都不会把镜像提交进去。
                atomic_write(current / ".gitignore", "*\n")
    return current


def inside(folder: Path, *parts: str) -> Path | None:
    """folder 下的一个路径；途中有链接就不用。"""
    current = folder
    for part in parts:
        current = current / part
        if current.is_symlink():
            return None
    return current


def read_manifest(folder: Path) -> dict | None:
    path = folder / MANIFEST
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > MANIFEST_LIMIT:
            return None
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list) or len(files) > MAX_FILES:
        return None
    for item in files:
        size = item.get("size") if isinstance(item, dict) else None
        if (
            not isinstance(item, dict)
            or item.get("area") not in AREAS
            or not isinstance(item.get("path"), str)
            or not isinstance(size, int)
            or isinstance(size, bool)
            or size < 0
        ):
            return None
    return data


def read_mark(folder: Path) -> str | None:
    """turn.open 里记的实例；没有这个文件返回 None，读不出来按「别的实例」算。"""
    path = folder / OPEN_MARK
    if not path.exists() and not path.is_symlink():
        return None
    try:
        return path.read_text(errors="replace").strip()[:200] if path.is_file() else ""
    except OSError:
        return ""


def mark_open(agent, working_dir: str, sid: str) -> bool:
    """记下这个会话有一轮开始了。镜像目录用不了时返回 False，这一轮就不镜像。"""
    folder = session_dir(agent.workspace(working_dir), agent.provider, sid, create=True)
    if folder is None:
        return False
    atomic_write(folder / OPEN_MARK, agent.relay_id)
    return True


def same_prefix(src: Path, dst: Path, size: int) -> bool:
    """dst 的前 size 字节是不是和 src 的一样：只比末尾一小段，够认出「同一份文件接着写」。"""
    window = min(size, TAIL)
    with src.open("rb") as a, dst.open("rb") as b:
        a.seek(size - window)
        b.seek(size - window)
        return a.read(window) == b.read(window)


def sync_file(src: Path, dst: Path, size: int, deadline: float, invalidate) -> None:
    """把 src 的前 size 字节镜像到 dst：dst 已是它的前缀就只补后面的，否则整份重写。

    重写之前先调 invalidate()（作废清单）：重写到一半的文件不能按旧清单恢复出去。
    """
    have = dst.stat().st_size if dst.is_file() and not dst.is_symlink() else -1
    if 0 <= have <= size and same_prefix(src, dst, have):
        offset = have
    else:
        offset = 0
        invalidate()
        if dst.is_symlink() or dst.exists():
            dst.unlink()
    dst.parent.mkdir(parents=True, exist_ok=True)
    with src.open("rb") as reader, dst.open("ab") as writer:
        os.chmod(dst, 0o600)
        reader.seek(offset)
        left = size - offset
        while left > 0:
            if time.monotonic() > deadline:
                raise Expired
            chunk = reader.read(min(COPY_CHUNK, left))
            if not chunk:
                break
            writer.write(chunk)
            left -= len(chunk)


def drop(workspace: Path, provider: str, sid: str) -> None:
    folder = session_dir(workspace, provider, sid)
    if folder is not None:
        shutil.rmtree(folder, ignore_errors=True)


def mirror(
    agent,
    working_dir: str,
    sid: str,
    *,
    max_bytes: int = MAX_BYTES,
    seconds: float = MIRROR_SECONDS,
) -> str:
    """把会话的原生文件镜像到工作目录。返回 mirrored / absent（本机没有这个会话）/ oversized。

    超时抛 Expired：清单不更新、turn.open 留着，别的实例据此知道镜像不是最新的。
    """
    if agent.provider not in PROVIDERS or not SESSION_ID.fullmatch(sid):
        return "absent"
    deadline = time.monotonic() + seconds
    workspace = agent.workspace(working_dir)
    found = agent.session_files(working_dir, sid, with_worktree=True, export=False)
    if found is None:
        folder = session_dir(workspace, agent.provider, sid)
        if folder is not None and read_manifest(folder) is None:
            # 这一轮没留下原生会话，也没有更早的镜像：没有什么可过期的，不留标记。
            (folder / OPEN_MARK).unlink(missing_ok=True)
        return "absent"
    bases, candidates = found
    entries = [
        (area, path.relative_to(bases[area]).as_posix(), path, path.stat().st_size)
        for area, path in candidates
        # 驱动会话目录里还没导入的那份导出不算会话的一部分：镜像自己现导一份。
        if not (area == "relay" and path.name == OPENCODE_EXPORT)
    ]
    total = sum(size for _area, _rel, _path, size in entries)
    if len(entries) > MAX_FILES or total > max_bytes:
        drop(workspace, agent.provider, sid)
        return "oversized"
    folder = session_dir(workspace, agent.provider, sid, create=True)
    if folder is None:
        raise OperationError("会话状态镜像目录不可用")

    def invalidate() -> None:
        (folder / MANIFEST).unlink(missing_ok=True)

    listed = []
    for area, rel, path, size in entries:
        dst = inside(folder, FILES, area, *PurePosixPath(rel).parts)
        if dst is None:
            raise OperationError("会话状态镜像目录不可用")
        sync_file(path, dst, size, deadline, invalidate)
        listed.append({"area": area, "path": rel, "size": size})
    if agent.provider == "opencode":
        dst = inside(folder, FILES, "relay", sid, OPENCODE_EXPORT)
        invalidate()
        left = max(1.0, deadline - time.monotonic())
        if dst is None or not agent.opencode_export(sid, dst, timeout=left):
            raise OperationError("OpenCode 会话导出失败")
        size = dst.stat().st_size
        if total + size > max_bytes:
            drop(workspace, agent.provider, sid)
            return "oversized"
        listed.append({"area": "relay", "path": f"{sid}/{OPENCODE_EXPORT}", "size": size})
    # 清单之外的旧副本删掉（如换了 thread 之后原来那份 rollout）。
    keep = {(item["area"], item["path"]) for item in listed}
    root = folder / FILES
    for parent, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(parent) / d).is_symlink()]
        for name in names:
            path = Path(parent) / name
            rel = path.relative_to(root).as_posix()
            area, _, rest = rel.partition("/")
            if (area, rest) not in keep:
                path.unlink(missing_ok=True)
    atomic_write(
        folder / MANIFEST,
        json.dumps(
            {
                "version": 1,
                "provider": agent.provider,
                "session": sid,
                "writer": agent.relay_id,
                "updated_at": int(time.time()),
                "files": listed,
            }
        ),
    )
    (folder / OPEN_MARK).unlink(missing_ok=True)
    return "mirrored"
```

- [ ] **Step 7: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_runtime_state_mirror.py -q`
Expected: 全部 PASS。

- [ ] **Step 8: 回归（导出的行为没有变）**

Run: `uv run pytest tests/unit/test_runtime_switch_transfer.py tests/unit/test_runtime_agent.py tests/unit/test_runtime_daemon_errors.py tests/unit/test_runtime_bundle.py tests/api/test_workspace_migration.py -q`
Expected: 全部 PASS，不需要改任何已有断言。

- [ ] **Step 9: 静态检查**

Run: `uv run ruff check runtime_daemon tests/unit/test_runtime_state_mirror.py && uv run ruff format --check runtime_daemon tests/unit/test_runtime_state_mirror.py`
Expected: 无输出错误。

- [ ] **Step 10: Commit**

```bash
git add runtime_daemon/workspace.py runtime_daemon/agent.py runtime_daemon/state_mirror.py tests/unit/test_runtime_state_mirror.py
# 标题：feat(runtime): 会话的原生文件可以镜像到工作目录
git commit -F <提交信息文件>
```

---

### Task 2: 节点——开轮前从镜像恢复；查询镜像情况；按有效期清理

**Files:**
- Modify: `runtime_daemon/state_mirror.py`（文件末尾追加）
- Modify: `runtime_daemon/agent.py`（`live_sessions` 之后、`session_read` 之前、`dispatch` 里、`ping` 的返回值里）
- Test: `tests/unit/test_runtime_state_mirror.py`（追加）

**Interfaces:**
- Consumes（任务 1）：`state_mirror` 里的常量、`session_dir`、`inside`、`read_manifest`、`read_mark`、`mark_open`、`mirror`；`Agent.session_files`、`Agent.session_path`、`Agent.opencode_session`。
- Produces: `state_mirror.install(source, target, size)`；`state_mirror.restore(agent, working_dir, sid, *, has_fallback=False, wait=RESTORE_WAIT) -> str`（`"none"` / `"restored"` / `"stale"`）；`state_mirror.status(agent, working_dir, sids) -> {"current": [...], "available": [...]}`；`state_mirror.prune(workspace: Path, ttl_hours: int, now: float | None = None) -> int`。
- Produces: `Agent.state_mirror_idle(working_dir: str, timeout: float) -> bool`（普通 `Agent` 恒返回 `True`，任务 3 在 `RuntimeAgent` 里覆盖）。
- Produces: 节点命令 `session-mirror-status`，参数 `working_dir`、`bot_id`、`sessions`（会话 id 列表，最多 500），返回 `{"success": true, "current": [...], "available": [...]}`；`ping` 多一项 `"session_mirror"`（Claude / Codex / OpenCode 为 1，其余为 0）。

- [ ] **Step 1: 写失败的测试**

`tests/unit/test_runtime_state_mirror.py`。先把文件开头的

```python
import json
import os
import uuid
```

改成：

```python
import json
import os
import threading
import time
import uuid
```

再把下面这些追加到文件末尾（与上面的最后一个测试之间空两行）：

```python
# ---- 恢复 ----


def two_instances(tmp_path):
    a, b = make_agent(tmp_path, "a"), make_agent(tmp_path, "b")
    (a.root / "one").mkdir()
    return a, b


def test_restore_when_the_session_is_missing_locally(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    native = claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)

    assert state_mirror.restore(b, "one", sid) == "restored"

    restored = b.claude_project_dir("one") / f"{sid}.jsonl"
    assert restored.read_bytes() == native.read_bytes()
    assert restored.stat().st_mode & 0o777 == 0o600
    assert (b.claude_project_dir("one") / sid / "subagents/a.jsonl").exists()
    assert (b.sessions_dir / sid / "claude_usage.json").read_text() == '{"input": 1}'
    # 已经和镜像一样新：再来一次什么都不做。
    assert state_mirror.restore(b, "one", sid) == "none"


def test_restore_is_skipped_when_the_local_session_is_newer(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid, "old\n")
    state_mirror.mirror(a, "one", sid)
    local = claude_session(b, sid, "old\nand newer turns on this instance\n")
    (b.sessions_dir / sid / "claude_usage.json").write_text('{"input": 2}')

    assert state_mirror.restore(b, "one", sid) == "none"

    assert local.read_text() == "old\nand newer turns on this instance\n"
    assert (b.sessions_dir / sid / "claude_usage.json").read_text() == '{"input": 2}'


def test_restore_replaces_a_shorter_local_session_and_its_baseline(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    local = claude_session(b, sid, "old\n")
    (b.sessions_dir / sid / "claude_usage.json").write_text('{"input": 0}')
    native = claude_session(a, sid, "old\nturns that happened on the other instance\n")
    state_mirror.mirror(a, "one", sid)

    assert state_mirror.restore(b, "one", sid) == "restored"

    assert local.read_bytes() == native.read_bytes()
    assert (b.sessions_dir / sid / "claude_usage.json").read_text() == '{"input": 1}'


def test_restore_copies_only_the_bytes_the_manifest_lists(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    native = claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    # 之后的一轮镜像到一半：副本比清单长，多出来的半行不能恢复出去。
    with (folder_of(a, sid) / f"files/project/{sid}.jsonl").open("ab") as f:
        f.write(b'{"type":"assis')

    assert state_mirror.restore(b, "one", sid) == "restored"

    assert (b.claude_project_dir("one") / f"{sid}.jsonl").read_bytes() == native.read_bytes()


def test_own_open_mark_means_the_local_session_is_the_newest(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    claude_session(a, sid, "old\n")
    state_mirror.mirror(a, "one", sid)
    # b 上跑过一轮（标记是它的）、镜像没做成，本机的原生文件又没了：不拿旧镜像盖回来。
    state_mirror.mark_open(b, "one", sid)
    assert state_mirror.restore(b, "one", sid, wait=0) == "none"
    assert not (b.claude_project_dir("one") / f"{sid}.jsonl").exists()


def test_stale_mirror_is_left_alone_when_the_platform_sent_a_text_fallback(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    native = claude_session(a, sid, "old\n")
    state_mirror.mirror(a, "one", sid)
    # a 上又开了一轮，它的镜像一直没落好：清单比实际的会话旧。
    state_mirror.mark_open(a, "one", sid)

    assert state_mirror.restore(b, "one", sid, has_fallback=True, wait=0) == "stale"
    assert not (b.claude_project_dir("one") / f"{sid}.jsonl").exists()
    # 没有续接文本可用：恢复到清单为止，总比从空会话开始强。
    assert state_mirror.restore(b, "one", sid, has_fallback=False, wait=0) == "restored"
    assert (b.claude_project_dir("one") / f"{sid}.jsonl").read_bytes() == native.read_bytes()


def test_stale_mirror_still_replaces_an_older_local_session(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    local = claude_session(b, sid, "old\n")
    claude_session(a, sid, "old\nnewer\n")
    state_mirror.mirror(a, "one", sid)
    state_mirror.mark_open(a, "one", sid)

    assert state_mirror.restore(b, "one", sid, has_fallback=True, wait=0) == "restored"
    assert local.read_text() == "old\nnewer\n"


def test_restore_waits_for_another_instance_to_finish_mirroring(tmp_path):
    a, b = two_instances(tmp_path)
    sid = str(uuid.uuid4())
    native = claude_session(a, sid)
    state_mirror.mark_open(a, "one", sid)
    # a 的镜像稍后才落好。
    timer = threading.Timer(0.3, lambda: state_mirror.mirror(a, "one", sid))
    timer.start()
    started = time.monotonic()
    try:
        assert state_mirror.restore(b, "one", sid, has_fallback=True, wait=5) == "restored"
    finally:
        timer.join()
    assert time.monotonic() - started < 4
    assert (b.claude_project_dir("one") / f"{sid}.jsonl").read_bytes() == native.read_bytes()


def test_manifest_cannot_point_at_another_session(tmp_path):
    a, b = two_instances(tmp_path)
    sid, victim = str(uuid.uuid4()), str(uuid.uuid4())
    claude_session(a, sid)
    state_mirror.mirror(a, "one", sid)
    folder = folder_of(a, sid)
    manifest = json.loads((folder / "manifest.json").read_text())
    planted = folder / f"files/relay/{victim}/claude_usage.json"
    planted.parent.mkdir(parents=True)
    planted.write_text("{}")
    manifest["files"].append({"area": "relay", "path": f"{victim}/claude_usage.json", "size": 2})
    (folder / "manifest.json").write_text(json.dumps(manifest))

    assert state_mirror.restore(b, "one", sid) == "none"
    assert not (b.sessions_dir / victim).exists()
    assert not (b.claude_project_dir("one") / f"{sid}.jsonl").exists()


def test_codex_session_is_restored_with_its_binding(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_HOME", raising=False)
    a = make_agent(tmp_path, "a", provider="codex")
    b = make_agent(tmp_path, "b", provider="codex")
    (a.root / "one").mkdir()
    sid = str(uuid.uuid4())
    rollout = codex_session(a, sid)
    state_mirror.mirror(a, "one", sid)

    assert state_mirror.restore(b, "one", sid) == "restored"

    rel = rollout.relative_to(a.codex_sessions_dir())
    assert (b.codex_sessions_dir() / rel).read_bytes() == rollout.read_bytes()
    assert (b.sessions_dir / sid / "codex_thread.txt").read_text() == (
        a.sessions_dir / sid / "codex_thread.txt"
    ).read_text()
    assert b.codex_rollout(sid) == b.codex_sessions_dir() / rel


def test_opencode_export_is_handed_to_the_driver_of_another_instance(tmp_path, monkeypatch):
    fake_opencode(tmp_path, monkeypatch)
    a = make_agent(tmp_path, "a", provider="opencode")
    b = make_agent(tmp_path, "b", provider="opencode")
    (a.root / "one").mkdir()
    sid = str(uuid.uuid4())
    (a.sessions_dir / sid).mkdir(parents=True)
    (a.sessions_dir / sid / "opencode_session.txt").write_text("ses_abc1234567")
    state_mirror.mirror(a, "one", sid)
    # 写镜像的实例自己不用恢复。
    assert state_mirror.restore(a, "one", sid) == "none"

    assert state_mirror.restore(b, "one", sid) == "restored"

    assert (b.sessions_dir / sid / "opencode_session.txt").read_text() == "ses_abc1234567"
    # 驱动下一轮续聊前会导入这份导出（见驱动的 importCarried）。
    assert (b.sessions_dir / sid / "opencode_import.json").exists()


def test_backends_without_mirrors_are_never_restored(tmp_path):
    agent = make_agent(tmp_path, provider="antigravity")
    (agent.root / "one").mkdir()
    planted = agent.root / "one" / STATE_DIR / "antigravity" / str(uuid.uuid4())
    planted.mkdir(parents=True)
    (planted / "manifest.json").write_text('{"files": []}')
    assert state_mirror.restore(agent, "one", planted.name) == "none"


# ---- 查询与清理 ----


def test_status_tells_current_mirrors_from_available_ones(tmp_path):
    a, b = two_instances(tmp_path)
    current, grown, open_turn, missing = (str(uuid.uuid4()) for _ in range(4))
    for sid in (current, grown, open_turn):
        claude_session(a, sid)
        state_mirror.mirror(a, "one", sid)
    with (a.claude_project_dir("one") / f"{grown}.jsonl").open("a") as f:
        f.write("后台任务又写了一段\n")
    state_mirror.mark_open(a, "one", open_turn)

    result = a.dispatch(
        {
            "type": "session-mirror-status",
            "working_dir": "one",
            "bot_id": "b1",
            "sessions": [current, grown, open_turn, missing],
        }
    )

    assert result["success"] is True
    assert result["current"] == [current]
    assert result["available"] == [current, grown]
    # 别的实例看得到这份目录：镜像可用，但它本机没有这些会话，谈不上一致。
    other = state_mirror.status(b, "one", [current, grown, open_turn, missing])
    assert other == {"current": [], "available": [current, grown]}
    with pytest.raises(OperationError):
        a.dispatch(
            {
                "type": "session-mirror-status",
                "working_dir": "one",
                "bot_id": "b1",
                "sessions": ["../x"],
            }
        )


def test_ping_reports_whether_sessions_can_be_mirrored(tmp_path):
    assert make_agent(tmp_path).dispatch({"type": "ping"})["session_mirror"] == 1
    other = make_agent(tmp_path, provider="antigravity")
    assert other.dispatch({"type": "ping"})["session_mirror"] == 0


def test_prune_removes_mirrors_idle_longer_than_the_session_ttl(agent):
    fresh, idle = str(uuid.uuid4()), str(uuid.uuid4())
    for sid in (fresh, idle):
        claude_session(agent, sid)
        state_mirror.mirror(agent, "one", sid)
    old = time.time() - 73 * 3600
    for path in (folder_of(agent, idle), folder_of(agent, idle) / "manifest.json"):
        os.utime(path, (old, old))
    stray = agent.root / "one" / STATE_DIR / "claude" / "not-a-session"
    stray.mkdir()
    os.utime(stray, (old, old))

    assert state_mirror.prune(agent.root / "one", 72) == 1

    assert folder_of(agent, fresh).exists() and not folder_of(agent, idle).exists()
    assert stray.exists()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_runtime_state_mirror.py -q`
Expected: 新加的测试 FAIL（`AttributeError: module 'runtime_daemon.state_mirror' has no attribute 'restore'`、`status`、`prune`；`session-mirror-status` 报「不支持的操作」；`KeyError: 'session_mirror'`），任务 1 的测试仍 PASS。

- [ ] **Step 3: 恢复、查询、清理**

把下面这些追加到 `runtime_daemon/state_mirror.py` 末尾（与 `mirror` 之间空两行）：

```python
def install(source: Path, target: Path, size: int) -> None:
    """把镜像里的一份文件（前 size 字节）装到原生位置：先写临时文件再原子替换，与换机导入一致。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.parent / f".{target.name}.coreman-{os.urandom(8).hex()}"
    try:
        with source.open("rb") as reader, part.open("wb") as writer:
            left = size
            while left > 0:
                chunk = reader.read(min(COPY_CHUNK, left))
                if not chunk:
                    raise OperationError("会话状态镜像不完整")
                writer.write(chunk)
                left -= len(chunk)
        part.chmod(0o600)
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)


def restore(
    agent,
    working_dir: str,
    sid: str,
    *,
    has_fallback: bool = False,
    wait: float = RESTORE_WAIT,
) -> str:
    """开轮前：本机没有这个会话的原生文件、或比镜像短时，从镜像恢复。返回 none / restored / stale。

    - turn.open 是本实例留下的：本机上一轮之后还没镜像成，本机的原生文件才是最新的，不恢复。
    - 是别的实例留下的：那边可能正在镜像，等一小会儿。一直不消失就当镜像是旧的：本机什么都没有、
      平台又带了续接文本时不恢复（返回 stale，由驱动用文本开新会话，不悄悄丢掉最近几轮），
      其余情况恢复到清单为止（总比本机更旧的那份新）。
    """
    if agent.provider not in PROVIDERS or not SESSION_ID.fullmatch(sid):
        return "none"
    folder = session_dir(agent.workspace(working_dir), agent.provider, sid)
    if folder is None:
        return "none"
    mark = read_mark(folder)
    if mark == agent.relay_id:
        return "none"
    deadline = time.monotonic() + wait
    while mark is not None and time.monotonic() < deadline:
        time.sleep(RESTORE_POLL)
        mark = read_mark(folder)
    manifest = read_manifest(folder)
    if (
        manifest is None
        or manifest.get("provider") != agent.provider
        or manifest.get("session") != sid
    ):
        return "none"
    thread = ""
    if agent.provider == "codex":
        binding = inside(folder, FILES, "relay", sid, "codex_thread.txt")
        if binding is not None and binding.is_file():
            thread = binding.read_text(errors="replace").strip()
    plan = []
    for item in manifest["files"]:
        area, rel, size = item["area"], item["path"], item["size"]
        parts = PurePosixPath(rel).parts
        # 只恢复属于这个会话的文件：清单在员工写得到的目录里，不能凭它去动别的会话。
        if area == "codex":
            owned = bool(thread) and rel.endswith(f"-{thread}.jsonl")
        else:
            owned = parts[:1] in ((sid,), (f"{sid}.jsonl",))
        source = inside(folder, FILES, area, *parts)
        try:
            target = agent.session_path(working_dir, area, rel)
        except OperationError:
            return "none"
        usable = source is not None and source.is_file() and source.stat().st_size >= size
        if not owned or not usable:
            if area in LOG_AREAS or not owned:
                return "none"
            continue
        plan.append((area, source, target, size))

    def short(target: Path, size: int) -> bool:
        return not target.is_file() or target.stat().st_size < size

    logs = [step for step in plan if step[0] in LOG_AREAS]
    if logs:
        behind = any(short(target, size) for _area, _source, target, size in logs)
        empty = not any(target.is_file() for _area, _source, target, _size in logs)
    else:
        # OpenCode 没有可比大小的原生文件：镜像是别的实例写的、或本机没有绑定，就算落后。
        bound = agent.opencode_session(sid) is not None
        behind = manifest.get("writer") != agent.relay_id or not bound
        empty = not bound
    if not plan or not behind:
        return "none"
    if mark is not None and has_fallback and empty:
        return "stale"
    for area, source, target, size in plan:
        if area in LOG_AREAS and not short(target, size):
            continue
        install(source, target, size)
    return "restored"


def status(agent, working_dir: str, sids: list[str]) -> dict:
    """这些会话的镜像情况。

    available：这个目录里有完整的镜像（有清单、没有未落好的一轮）。
    current：在此之上，镜像与本机的原生文件一致，换走时不用再逐个搬会话文件。
    """
    current, available = [], []
    if agent.provider not in PROVIDERS:
        return {"current": current, "available": available}
    workspace = agent.workspace(working_dir)
    for sid in sids:
        folder = session_dir(workspace, agent.provider, sid)
        manifest = read_manifest(folder) if folder is not None else None
        if (
            folder is None
            or manifest is None
            or read_mark(folder) is not None
            or manifest.get("provider") != agent.provider
            or manifest.get("session") != sid
        ):
            continue
        available.append(sid)
        found = agent.session_files(working_dir, sid, with_worktree=True, export=False)
        if found is None:
            continue
        bases, candidates = found
        native = {
            (area, path.relative_to(bases[area]).as_posix()): path.stat().st_size
            for area, path in candidates
            if not (area == "relay" and path.name == OPENCODE_EXPORT)
        }
        listed = {
            (item["area"], item["path"]): item["size"]
            for item in manifest["files"]
            if not (item["area"] == "relay" and item["path"].endswith("/" + OPENCODE_EXPORT))
        }
        # OpenCode 的会话在数据库里比不了大小：清单是本实例写的、之后没有新的一轮，就是一致的。
        if native == listed and (
            agent.provider != "opencode" or manifest.get("writer") == agent.relay_id
        ):
            current.append(sid)
    return {"current": current, "available": available}


def prune(workspace: Path, ttl_hours: int, now: float | None = None) -> int:
    """删掉闲置超过会话有效期的镜像：平台那边这些会话早已换新，留着只占地方。返回删了几个。"""
    base = workspace / STATE_DIR
    if base.is_symlink() or not base.is_dir():
        return 0
    cutoff = (time.time() if now is None else now) - ttl_hours * 3600
    removed = 0
    for provider in PROVIDERS:
        folder = base / provider
        if folder.is_symlink() or not folder.is_dir():
            continue
        for entry in folder.iterdir():
            if entry.is_symlink() or not entry.is_dir() or not SESSION_ID.fullmatch(entry.name):
                continue
            stamps = [
                path.lstat().st_mtime
                for path in (entry, entry / MANIFEST, entry / OPEN_MARK)
                if path.exists() or path.is_symlink()
            ]
            if max(stamps) < cutoff:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
    return removed
```

- [ ] **Step 4: Agent 上的等待钩子**

`runtime_daemon/agent.py`，把

```python
    def live_sessions(self) -> list[str]:
        """本实例处于后台阶段的会话（进程长驻、后台任务还在跑）；由运行时守护进程提供。"""
        return []
```

改成：

```python
    def live_sessions(self) -> list[str]:
        """本实例处于后台阶段的会话（进程长驻、后台任务还在跑）；由运行时守护进程提供。"""
        return []

    def state_mirror_idle(self, working_dir: str, timeout: float) -> bool:
        """等这个工作目录里刚结束的轮次把会话状态镜像完（见 state_mirror）；由守护进程提供。"""
        return True
```

- [ ] **Step 5: 节点命令 `session-mirror-status`**

同一个文件，在 `    def session_read(self, data: dict) -> dict:` 之前加一个方法：

```python
    def session_mirror_status(self, data: dict) -> dict:
        """这些会话在工作目录里的镜像情况（见 state_mirror.status）。"""
        from . import state_mirror

        working_dir = str(data.get("working_dir") or "")
        wanted = data.get("sessions")
        if (
            not isinstance(wanted, list)
            or len(wanted) > 500
            or any(not isinstance(sid, str) or not SESSION_ID.fullmatch(sid) for sid in wanted)
        ):
            raise OperationError("会话列表无效")
        # 刚结束的那一轮可能还在镜像：等它落好再看。
        self.state_mirror_idle(working_dir, state_mirror.IDLE_WAIT)
        return {"success": True, **state_mirror.status(self, working_dir, wanted)}
```

`dispatch` 里，把

```python
            if kind in {"session-export", "session-read", "session-import"}:
                from .workspace import Workspace

                # 只为本员工自己的工作目录读写会话。
                Workspace(self, data)
```

改成：

```python
            if kind in {
                "session-export",
                "session-read",
                "session-import",
                "session-mirror-status",
            }:
                from .workspace import Workspace

                # 只为本员工自己的工作目录读写会话。
                Workspace(self, data)
                if kind == "session-mirror-status":
                    return self.session_mirror_status(data)
```

- [ ] **Step 6: `ping` 报告能力**

同一个文件 `dispatch` 的 `ping` 返回值里，把

```python
                "workspace_probe": 1,
```

改成：

```python
                "workspace_probe": 1,
                # 能报告各会话的镜像是否与本机一致（session-mirror-status），一致的不用再逐个搬。
                "session_mirror": 1 if self.provider in ("claude", "codex", "opencode") else 0,
```

- [ ] **Step 7: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/unit/test_runtime_state_mirror.py tests/unit/test_runtime_switch_transfer.py tests/unit/test_runtime_daemon_errors.py -q`
Expected: 全部 PASS。

- [ ] **Step 8: 静态检查**

Run: `uv run ruff check runtime_daemon tests/unit/test_runtime_state_mirror.py && uv run ruff format --check runtime_daemon tests/unit/test_runtime_state_mirror.py`

- [ ] **Step 9: Commit**

```bash
git add runtime_daemon/state_mirror.py runtime_daemon/agent.py tests/unit/test_runtime_state_mirror.py
# 标题：feat(runtime): 开轮前可从工作目录里的镜像恢复会话，并能查询与清理镜像
git commit -F <提交信息文件>
```

---

### Task 3: 节点——守护进程只在请求要求时镜像，并声明能力

守护进程代理每一个对话请求。请求带 `state_mirror`（一个对象）时：开轮前恢复并写 `turn.open`，在流的第一帧告诉平台，响应发完之后排队镜像。不带时一切照旧：不建目录、不起线程。

**Files:**
- Modify: `runtime_daemon/state_mirror.py`（import 区、文件末尾追加）
- Modify: `runtime_daemon/daemon.py`（import 区、`RuntimeAgent`、`Daemon.__init__`、`discover`、`execute`）
- Create: `tests/unit/test_runtime_daemon_state_mirror.py`
- Test: `tests/unit/test_runtime_daemon_health.py`（追加）

**Interfaces:**
- Consumes（任务 1、2）：`state_mirror.mirror`、`restore`、`mark_open`、`prune`、`PROVIDERS`、`MAX_BYTES`、`DEFAULT_TTL_HOURS`、`PRUNE_EVERY`；`Agent.state_mirror_idle`。
- Produces: `state_mirror.Turn`（`provider`、`working_dir`、`session_id`、`ttl_hours`、`marked`）；`state_mirror.MirrorQueue(agents, max_bytes=None)`，方法 `admit(provider, working_dir, session_id, spec) -> Turn | None`、`prepare(turn, *, restore_first=True, has_fallback=False)`、`finish(turn)`、`wait_idle(working_dir, timeout) -> bool`，属性 `thread`、`active`。
- Produces: `Daemon.state_mirror`（一个 `MirrorQueue`）；`RuntimeAgent.state_mirror_idle` 等这个工作目录的镜像做完。
- Produces（节点对平台的约定）：对话请求体里的 `state_mirror` 不转给驱动；这一轮会镜像时，流的第一帧是 `{"x_runtime": {"seat_id": ..., "state_mirror": true}, "choices": []}`；心跳能力 `state_mirror_v1`（Claude / Codex / OpenCode 为真；Antigravity、助理专用实例、`config.json` 里 `"state_mirror": false` 的节点为假）。
- 节点 `config.json` 的两个可选键：`state_mirror_max_bytes`（正整数，默认 1 GiB）、`state_mirror`（`false` 时不声明能力）。

- [ ] **Step 1: 写失败的测试（对话请求）**

新建 `tests/unit/test_runtime_daemon_state_mirror.py`：

```python
"""会话状态镜像在守护进程这一侧：只在请求带 state_mirror 时工作，响应发完才镜像，开轮前恢复。"""

import base64
import json
import logging
import uuid
from pathlib import Path

import httpx
import pytest

from runtime_daemon import state_mirror
from runtime_daemon.agent import Agent
from runtime_daemon.workspace import STATE_DIR
from tests.unit.runtime_daemon_support import make_daemon

STREAM = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'


def make_agent(tmp_path, root, name):
    home = tmp_path / f"home-{name}"
    home.mkdir(exist_ok=True)
    return Agent(
        root=root,
        home=home,
        api_url="http://localhost",
        token="x" * 32,
        relay_id=f"relay-{name}",
        sessions_dir=tmp_path / f"relay-sessions-{name}",
    )


@pytest.fixture
def daemon(tmp_path):
    instance = make_daemon(tmp_path)
    instance.socket_dir = tmp_path / "sock"
    root = Path(instance.config["workspace_root"])
    instance.agents["claude"] = make_agent(tmp_path, root, "a")
    (root / "one").mkdir()
    return instance


class FakeDriver:
    """假驱动：记下收到的请求体；on_request 用来模拟 CLI 在这一轮里写会话文件。"""

    def __init__(self, monkeypatch, on_request=None, reply=None):
        self.bodies: list[dict] = []
        self.on_request, self.reply = on_request, reply
        real = httpx.AsyncHTTPTransport

        def transport(*, uds=None, **kwargs):
            if uds is None:
                return real(**kwargs)
            return httpx.MockTransport(self.handle)

        monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport)

    def handle(self, request):
        body = json.loads(request.content) if request.content else {}
        self.bodies.append(body)
        if self.on_request is not None:
            self.on_request(body)
        if isinstance(self.reply, Exception):
            raise self.reply
        if self.reply is not None:
            return self.reply
        return httpx.Response(200, content=STREAM, headers={"content-type": "text/event-stream"})


def chat(sid, **extra):
    body = {"working_dir": "one", "session_id": sid, "stream": True, "messages": [], **extra}
    return {
        "id": "call-1",
        "provider": "claude",
        "method": "POST",
        "path": "/v1/chat/completions",
        "body": base64.b64encode(json.dumps(body).encode()).decode(),
    }


async def run(daemon, cmd):
    sent: list[dict] = []

    async def send_frames(identity, frames):
        sent.extend(frames)

    daemon.send_frames = send_frames
    await daemon.execute(cmd)
    assert sent and sent[-1]["done"] is True
    return sent


def first_event(frames):
    payload = b"".join(base64.b64decode(frame["data"]) for frame in frames)
    return json.loads(payload.split(b"\n\n", 1)[0].removeprefix(b"data: "))


def native_file(daemon, sid):
    return daemon.agents["claude"].claude_project_dir("one") / f"{sid}.jsonl"


def write_native(daemon, sid, text):
    path = native_file(daemon, sid)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write(text)


def mirror_dir(daemon, sid):
    return Path(daemon.config["workspace_root"]) / "one" / STATE_DIR / "claude" / sid


def settle(daemon):
    root = Path(daemon.config["workspace_root"])
    assert daemon.state_mirror.wait_idle(str(root / "one"), 5)


async def test_request_without_the_field_leaves_no_trace(daemon, monkeypatch):
    sid = str(uuid.uuid4())
    driver = FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, '{"type":"user"}\n'))

    frames = await run(daemon, chat(sid))

    root = Path(daemon.config["workspace_root"])
    assert not (root / "one" / STATE_DIR).exists()
    # 不起线程、不登记任何一轮：平台没开时节点上没有多余的工作。
    assert daemon.state_mirror.thread is None and daemon.state_mirror.active == {}
    assert first_event(frames) == {"x_runtime": {"seat_id": "default"}, "choices": []}
    assert "state_mirror" not in driver.bodies[0]


async def test_turn_is_mirrored_after_the_response_and_acknowledged(daemon, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="coreman-runtime")
    sid = str(uuid.uuid4())
    during: dict = {}

    def cli(body):
        write_native(daemon, sid, '{"type":"user"}\n')
        folder = mirror_dir(daemon, sid)
        during["open"] = (folder / "turn.open").read_text()
        during["manifest"] = (folder / "manifest.json").exists()

    driver = FakeDriver(monkeypatch, cli)
    order: list[bool] = []
    finish = daemon.state_mirror.finish
    sent_before_finish: list[dict] = []

    async def send_frames(identity, frames):
        sent_before_finish.extend(frames)

    def recording_finish(turn):
        order.append(bool(sent_before_finish) and sent_before_finish[-1].get("done") is True)
        finish(turn)

    daemon.state_mirror.finish = recording_finish
    daemon.send_frames = send_frames
    await daemon.execute(chat(sid, state_mirror={"ttl_hours": 72}))
    settle(daemon)

    # 开轮时已有标记、还没有清单；镜像排在最后一帧发出之后。
    assert during == {"open": "relay-a", "manifest": False}
    assert order == [True]
    folder = mirror_dir(daemon, sid)
    assert (folder / f"files/project/{sid}.jsonl").read_text() == '{"type":"user"}\n'
    assert (folder / "manifest.json").exists() and not (folder / "turn.open").exists()
    # 这项要求只给守护进程看，不转给驱动；平台从第一帧知道这一轮会镜像。
    assert "state_mirror" not in driver.bodies[0]
    assert first_event(sent_before_finish) == {
        "x_runtime": {"seat_id": "default", "state_mirror": True},
        "choices": [],
    }
    # 每次镜像在 runtime.log 里留一行结果与耗时。
    assert f"state mirror mirrored: provider=claude session={sid} seconds=" in caplog.text


@pytest.mark.parametrize("failure", ["connect-error", "http-500"])
async def test_failed_turn_is_still_mirrored(daemon, monkeypatch, failure):
    sid = str(uuid.uuid4())
    reply = (
        httpx.ConnectError("gone")
        if failure == "connect-error"
        else httpx.Response(500, json={"error": {"message": "boom"}})
    )
    FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, '{"type":"user"}\n'), reply)

    frames = await run(daemon, chat(sid, state_mirror={"ttl_hours": 72}))
    settle(daemon)

    if failure == "connect-error":
        assert frames[-1]["error"] == "execution_failed"
    folder = mirror_dir(daemon, sid)
    assert (folder / f"files/project/{sid}.jsonl").read_text() == '{"type":"user"}\n'
    assert not (folder / "turn.open").exists()


async def test_session_is_restored_from_the_mirror_before_the_driver_runs(
    daemon, monkeypatch, tmp_path
):
    sid = str(uuid.uuid4())
    # 另一个实例（看得见同一份工作目录）上聊过，镜像在目录里；本机没有这个会话。
    other = make_agent(tmp_path, Path(daemon.config["workspace_root"]), "b")
    project = other.claude_project_dir("one")
    project.mkdir(parents=True)
    (project / f"{sid}.jsonl").write_text("earlier turns\n")
    state_mirror.mirror(other, "one", sid)
    seen: list[str] = []
    FakeDriver(monkeypatch, lambda body: seen.append(native_file(daemon, sid).read_text()))

    await run(daemon, chat(sid, state_mirror={"ttl_hours": 72}))
    settle(daemon)

    assert seen == ["earlier turns\n"]


async def test_turn_written_into_a_live_process_is_not_restored_first(
    daemon, monkeypatch, tmp_path
):
    sid = str(uuid.uuid4())
    other = make_agent(tmp_path, Path(daemon.config["workspace_root"]), "b")
    project = other.claude_project_dir("one")
    project.mkdir(parents=True)
    (project / f"{sid}.jsonl").write_text("earlier turns\n")
    state_mirror.mirror(other, "one", sid)
    seen: list[bool] = []
    FakeDriver(monkeypatch, lambda body: seen.append(native_file(daemon, sid).exists()))

    await run(daemon, chat(sid, state_mirror={"ttl_hours": 72}, live_join=True))
    settle(daemon)

    # 后台阶段的进程正写着本机的文件：不拿镜像去盖。
    assert seen == [False]


@pytest.mark.parametrize("value", [True, "on", ["x"], 1])
async def test_unrecognised_field_is_treated_as_absent(daemon, monkeypatch, value):
    sid = str(uuid.uuid4())
    driver = FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, "x\n"))

    frames = await run(daemon, chat(sid, state_mirror=value))

    root = Path(daemon.config["workspace_root"])
    assert not (root / "one" / STATE_DIR).exists() and daemon.state_mirror.thread is None
    assert first_event(frames) == {"x_runtime": {"seat_id": "default"}, "choices": []}
    assert "state_mirror" not in driver.bodies[0]


async def test_broken_mirror_directory_never_fails_the_turn(daemon, monkeypatch, tmp_path):
    sid = str(uuid.uuid4())
    outside = tmp_path / "outside"
    outside.mkdir()
    (Path(daemon.config["workspace_root"]) / "one" / STATE_DIR).symlink_to(outside)
    driver = FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, "x\n"))

    frames = await run(daemon, chat(sid, state_mirror={"ttl_hours": 72}))
    settle(daemon)

    # 镜像做不了：这一轮照常跑完，只是不告诉平台有镜像。
    assert len(driver.bodies) == 1 and "error" not in frames[-1]
    assert first_event(frames) == {"x_runtime": {"seat_id": "default"}, "choices": []}
    assert list(outside.iterdir()) == []


async def test_oversized_session_stops_being_mirrored_and_acknowledged(
    tmp_path, monkeypatch, caplog
):
    instance = make_daemon(tmp_path, state_mirror_max_bytes=8)
    instance.socket_dir = tmp_path / "sock"
    root = Path(instance.config["workspace_root"])
    instance.agents["claude"] = make_agent(tmp_path, root, "a")
    (root / "one").mkdir()
    sid = str(uuid.uuid4())
    FakeDriver(monkeypatch, lambda body: write_native(instance, sid, "more than eight bytes\n"))

    first = await run(instance, chat(sid, state_mirror={"ttl_hours": 72}))
    settle(instance)
    second = await run(instance, chat(sid, state_mirror={"ttl_hours": 72}))

    assert first_event(first)["x_runtime"].get("state_mirror") is True
    assert not mirror_dir(instance, sid).exists()
    assert "state mirror oversized: provider=claude" in caplog.text
    assert "state_mirror" not in first_event(second)["x_runtime"]
    assert not mirror_dir(instance, sid).exists()


async def test_idle_mirrors_are_pruned_with_the_ttl_from_the_request(daemon, monkeypatch):
    import os
    import time

    sid, idle = str(uuid.uuid4()), str(uuid.uuid4())
    stale = mirror_dir(daemon, idle)
    stale.mkdir(parents=True)
    old = time.time() - 30 * 3600
    os.utime(stale, (old, old))
    FakeDriver(monkeypatch, lambda body: write_native(daemon, sid, "x\n"))

    await run(daemon, chat(sid, state_mirror={"ttl_hours": 24}))
    settle(daemon)

    assert mirror_dir(daemon, sid).exists() and not stale.exists()
```

- [ ] **Step 2: 写失败的测试（能力位）**

追加到 `tests/unit/test_runtime_daemon_health.py` 末尾（`healing_daemon`、`declare_capabilities` 是这个文件里已有的夹具与助手）：

```python
@pytest.mark.parametrize(
    "provider,expected",
    [("claude", True), ("codex", True), ("opencode", True), ("antigravity", False)],
)
async def test_state_mirror_capability_is_declared_by_the_daemon_per_backend(
    healing_daemon, monkeypatch, provider, expected
):
    """会话状态镜像是守护进程自己的能力，不看驱动；Antigravity 的会话不随换机迁移，不声明。"""
    declare_capabilities(healing_daemon, monkeypatch, provider, {})
    await healing_daemon.discover()
    assert healing_daemon.capabilities[provider]["state_mirror_v1"] is expected


@pytest.mark.parametrize("reason", ["assistant-only", "switched-off"])
async def test_node_can_stay_out_of_state_mirroring(healing_daemon, reason):
    # 助理专用实例只跑沙箱里的轮次；config.json 里 state_mirror 为 false 的节点由运维排除在外。
    if reason == "assistant-only":
        healing_daemon.assistant_only = True
    else:
        healing_daemon.config["state_mirror"] = False
    await healing_daemon.discover()
    assert healing_daemon.capabilities["claude"]["state_mirror_v1"] is False
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_runtime_daemon_state_mirror.py tests/unit/test_runtime_daemon_health.py -q`
Expected: 新文件里的测试全部 FAIL（`AttributeError: 'Daemon' object has no attribute 'state_mirror'`，或请求体里还带着 `state_mirror`）；`test_runtime_daemon_health.py` 里新加的两组 FAIL（`KeyError: 'state_mirror_v1'`），原有的仍 PASS。

- [ ] **Step 4: 排队做镜像的类**

`runtime_daemon/state_mirror.py`。import 区把

```python
import json
import logging
import os
import shutil
import time
from pathlib import Path, PurePosixPath
```

改成：

```python
import json
import logging
import os
import queue
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
```

再把下面这些追加到文件末尾（与 `prune` 之间空两行）：

```python
@dataclass
class Turn:
    """一轮要镜像的对话：开轮时登记，响应发完后排队镜像。"""

    provider: str
    working_dir: str
    session_id: str
    ttl_hours: int = DEFAULT_TTL_HOURS
    # 开轮前的准备（恢复、写 turn.open）做成了：只有这样的一轮结束后才镜像，也才告诉平台。
    marked: bool = False


class MirrorQueue:
    """守护进程里排队做镜像的地方：一轮的响应发完之后才镜像，一次只做一个，不占这一轮的槽位。

    第一次有带 state_mirror 的请求结束时才起线程；平台没开时这里不起线程、不碰磁盘。
    """

    def __init__(self, agents: dict, max_bytes: object = None) -> None:
        self.agents = agents
        valid = isinstance(max_bytes, int) and not isinstance(max_bytes, bool) and max_bytes > 0
        self.max_bytes = max_bytes if valid else MAX_BYTES
        self.jobs: queue.SimpleQueue[Turn] = queue.SimpleQueue()
        self.lock = threading.Condition()
        # 各工作目录里已经开轮、镜像还没做完的轮数（见 wait_idle）。
        self.active: dict[str, int] = {}
        # 超过大小上限的会话：之后不再试，也不再告诉平台它有镜像。
        self.oversized: set[tuple[str, str]] = set()
        self.pruned: dict[str, float] = {}
        self.thread: threading.Thread | None = None

    def admit(self, provider: str, working_dir: object, session_id: object, spec: object):
        """这一轮要不要镜像；要就登记并返回 Turn（之后必须交给 finish），否则返回 None。

        在事件循环里调，不碰磁盘。spec 是请求里的 state_mirror，认不出就当没带。
        """
        if (
            not isinstance(spec, dict)
            or provider not in PROVIDERS
            or provider not in self.agents
            or not isinstance(working_dir, str)
            or not working_dir
            or not isinstance(session_id, str)
            or not SESSION_ID.fullmatch(session_id)
            or (provider, session_id) in self.oversized
        ):
            return None
        ttl = spec.get("ttl_hours")
        valid = isinstance(ttl, int) and not isinstance(ttl, bool) and 1 <= ttl <= 720
        turn = Turn(provider, working_dir, session_id, ttl if valid else DEFAULT_TTL_HOURS)
        with self.lock:
            self.active[working_dir] = self.active.get(working_dir, 0) + 1
        return turn

    def prepare(self, turn: Turn, *, restore_first: bool = True, has_fallback: bool = False):
        """开轮前（在线程里调）：先从镜像恢复，再记下这一轮开始了。出错只记日志，这一轮不镜像。"""
        agent = self.agents[turn.provider]
        try:
            if restore_first:
                outcome = restore(
                    agent, turn.working_dir, turn.session_id, has_fallback=has_fallback
                )
                if outcome != "none":
                    LOG.info(
                        "state mirror %s: provider=%s session=%s",
                        outcome,
                        turn.provider,
                        turn.session_id,
                    )
            turn.marked = mark_open(agent, turn.working_dir, turn.session_id)
        except Exception as exc:  # noqa: BLE001 镜像出任何问题都不能拦住这一轮
            LOG.warning(
                "state mirror unavailable: provider=%s session=%s %s",
                turn.provider,
                turn.session_id,
                type(exc).__name__,
            )

    def finish(self, turn: Turn) -> None:
        """这一轮的响应已经发完（或已失败、被取消）：排队镜像，不等它。"""
        self.jobs.put(turn)
        with self.lock:
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(
                    target=self.run, daemon=True, name="coreman-state-mirror"
                )
                self.thread.start()

    def run(self) -> None:
        while True:
            turn = self.jobs.get()
            try:
                if turn.marked:
                    self.mirror_one(turn)
            except Exception as exc:  # noqa: BLE001 镜像失败只记日志
                LOG.warning(
                    "state mirror failed: provider=%s session=%s %s",
                    turn.provider,
                    turn.session_id,
                    type(exc).__name__,
                )
            finally:
                with self.lock:
                    left = self.active.get(turn.working_dir, 1) - 1
                    if left > 0:
                        self.active[turn.working_dir] = left
                    else:
                        self.active.pop(turn.working_dir, None)
                    self.lock.notify_all()

    def mirror_one(self, turn: Turn) -> None:
        agent = self.agents[turn.provider]
        started = time.monotonic()
        outcome = mirror(agent, turn.working_dir, turn.session_id, max_bytes=self.max_bytes)
        if outcome == "oversized":
            self.oversized.add((turn.provider, turn.session_id))
        # 每次镜像记一行结果与耗时：上线前核对大会话的镜像开销就看它。
        LOG.log(
            logging.WARNING if outcome == "oversized" else logging.INFO,
            "state mirror %s: provider=%s session=%s seconds=%.2f",
            outcome,
            turn.provider,
            turn.session_id,
            time.monotonic() - started,
        )
        last = self.pruned.get(turn.working_dir)
        if last is None or time.monotonic() - last >= PRUNE_EVERY:
            self.pruned[turn.working_dir] = time.monotonic()
            prune(agent.workspace(turn.working_dir), turn.ttl_hours)

    def wait_idle(self, working_dir: str, timeout: float) -> bool:
        """等这个工作目录里已经开轮的镜像都做完；超时返回 False。"""
        with self.lock:
            return self.lock.wait_for(lambda: not self.active.get(working_dir), timeout)
```

- [ ] **Step 5: 守护进程接上**

`runtime_daemon/daemon.py`，共九处，按引用的原文定位。

import 区，把

```python
from runtime_daemon.seats import SeatLogins, Seats, opencode_auth_file
```

改成：

```python
from runtime_daemon.seats import SeatLogins, Seats, opencode_auth_file
from runtime_daemon.state_mirror import PROVIDERS as MIRROR_PROVIDERS
from runtime_daemon.state_mirror import MirrorQueue
```

`RuntimeAgent` 里，把

```python
    def live_sessions(self) -> list[str]:
        return self.daemon.live_table.ids() if self.provider == "claude" else []
```

改成：

```python
    def live_sessions(self) -> list[str]:
        return self.daemon.live_table.ids() if self.provider == "claude" else []

    def state_mirror_idle(self, working_dir: str, timeout: float) -> bool:
        return self.daemon.state_mirror.wait_idle(str(self.workspace(working_dir)), timeout)
```

`Daemon.__init__` 里，把

```python
        self.agents: dict[str, RuntimeAgent] = {}
```

改成：

```python
        self.agents: dict[str, RuntimeAgent] = {}
        # 会话状态镜像（见 state_mirror）：对话请求带 state_mirror 时才工作。
        self.state_mirror = MirrorQueue(self.agents, self.config.get("state_mirror_max_bytes"))
```

`discover` 里，把

```python
            cap["memory_layout_v1"] = True
```

改成：

```python
            cap["memory_layout_v1"] = True
            # 也是守护进程自己的能力：每轮结束把会话状态镜像到工作目录、开轮前恢复（见
            # state_mirror）。Antigravity 的会话不随换机迁移；助理专用实例只跑沙箱里的轮次；
            # config.json 里 state_mirror 设为 false 的节点不参与（平台就不会向它要镜像）。
            cap["state_mirror_v1"] = (
                provider in MIRROR_PROVIDERS
                and not self.assistant_only
                and self.config.get("state_mirror", True) is not False
            )
```

`execute` 开头，把

```python
        operation_name = ""
        chat_gen = None
```

改成：

```python
        operation_name = ""
        chat_gen = None
        mirror_turn = None
```

`execute` 里取出请求字段（放在沙箱分支之前，这样助理在沙箱里的一轮既不镜像，字段也不会传进沙箱）。把

```python
            if command["path"] == "/v1/chat/completions" and "sandbox" in data:
```

改成：

```python
            # 会话状态镜像的要求只给守护进程看，不转给驱动。
            chat = command["path"] == "/v1/chat/completions"
            mirror_spec = data.pop("state_mirror", None) if chat else None
            if command["path"] == "/v1/chat/completions" and "sandbox" in data:
```

`execute` 里开轮前的准备（要在换成开发模式 worktree 之前：镜像目录在员工的主工作目录里）。把

```python
            if command["path"] == "/v1/chat/completions" and not live_join:
                await self.attach_memory(provider, data)
```

改成：

```python
            if command["path"] == "/v1/chat/completions" and not live_join:
                await self.attach_memory(provider, data)
            if mirror_spec is not None:
                mirror_turn = self.state_mirror.admit(
                    provider, data.get("working_dir"), data.get("session_id"), mirror_spec
                )
            if mirror_turn is not None:
                # 开轮前先从镜像恢复（本机没有这个会话的原生文件、或比镜像旧），再记下这一轮开始了。
                # 写进后台阶段的进程时不恢复：那个进程正写着本机的文件。
                await asyncio.to_thread(
                    self.state_mirror.prepare,
                    mirror_turn,
                    restore_first=not live_join,
                    has_fallback=bool(data.get("resume_fallback")),
                )
```

`execute` 里流的第一帧。把

```python
                            await frames.add(
                                (
                                    "data: "
                                    + json.dumps({"x_runtime": {"seat_id": seat}, "choices": []})
                                    + "\n\n"
                                ).encode()
                            )
```

改成：

```python
                            runtime: dict = {"seat_id": seat}
                            if mirror_turn is not None and mirror_turn.marked:
                                # 告诉平台：这一轮结束后会把会话状态镜像到工作目录。
                                runtime["state_mirror"] = True
                            await frames.add(
                                (
                                    "data: "
                                    + json.dumps({"x_runtime": runtime, "choices": []})
                                    + "\n\n"
                                ).encode()
                            )
```

`execute` 的 `finally`。把

```python
        finally:
            self.task_info.pop(identity, None)
            self.live_calls.discard(identity)
```

改成：

```python
        finally:
            if mirror_turn is not None:
                # 响应已经发完（或这一轮已失败、被取消）：排队镜像，不等它。
                self.state_mirror.finish(mirror_turn)
            self.task_info.pop(identity, None)
            self.live_calls.discard(identity)
```

- [ ] **Step 6: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_runtime_daemon_state_mirror.py tests/unit/test_runtime_daemon_health.py -q`
Expected: 全部 PASS。

- [ ] **Step 7: 回归**

Run: `uv run pytest tests/unit/test_runtime_daemon.py tests/unit/test_runtime_daemon_live.py tests/unit/test_runtime_daemon_assistant.py tests/unit/test_runtime_daemon_errors.py tests/unit/test_runtime_daemon_protocol.py tests/unit/test_runtime_seats.py tests/unit/test_runtime_bundle.py tests/unit/test_runtime_state_mirror.py -q`
Expected: 全部 PASS，不需要改任何已有断言（不带 `state_mirror` 的请求，第一帧与以前逐字节相同）。

- [ ] **Step 8: 静态检查**

Run: `uv run ruff check runtime_daemon tests/unit/test_runtime_daemon_state_mirror.py tests/unit/test_runtime_daemon_health.py && uv run ruff format --check runtime_daemon tests/unit/test_runtime_daemon_state_mirror.py tests/unit/test_runtime_daemon_health.py`

- [ ] **Step 9: Commit**

```bash
git add runtime_daemon/state_mirror.py runtime_daemon/daemon.py tests/unit/test_runtime_daemon_state_mirror.py tests/unit/test_runtime_daemon_health.py
# 标题：feat(runtime): 守护进程按请求镜像会话状态（响应发完后做），并声明 state_mirror_v1
git commit -F <提交信息文件>
```

---

### Task 4: 节点——换机复制按要求带上 `.coreman-state/`；默认 `.gitignore` 排除它

今天换机复制不带任何 `.coreman-` 开头的东西。平台在换机的每一步都带上 `state_mirror: true` 时，源节点把 `.coreman-state/` 里的文件加进清单，目标节点放行这个目录。带不下、或刚结束的一轮还没镜像完，就不带，并在导出结果里说明。

**Files:**
- Modify: `runtime_daemon/workspace.py`（`forbidden`、`GITIGNORE`、`Workspace.__init__`、`Workspace.path`、`Workspace.export`，新增 `Workspace.state_files`）
- Modify: `runtime_daemon/agent.py`（`ping` 的返回值）
- Create: `tests/unit/test_runtime_state_transfer.py`

**Interfaces:**
- Consumes（任务 1、2）：`workspace.STATE_DIR`；`state_mirror.mirror`、`restore`、`IDLE_WAIT`；`Agent.state_mirror_idle(working_dir, timeout) -> bool`。
- Produces: `workspace-export` 带 `state_mirror: true` 时，结果多一项 `state_included: bool`（不带这个参数时结果里没有这一项）；`workspace-import` / `pack` / `unpack` / `finish` / `read` 带同一个参数时放行 `.coreman-state/` 下的路径。
- Produces: `ping` 多一项 `"workspace_state": 1`。
- Produces: `forbidden(name, transfer=False, state=False)`。

- [ ] **Step 1: 写失败的测试**

新建 `tests/unit/test_runtime_state_transfer.py`：

```python
"""换机复制带上会话状态镜像（.coreman-state/）：只在平台要求时带，带不下就不带。"""

import subprocess
import uuid

import pytest

from runtime_daemon import state_mirror, workspace
from runtime_daemon.agent import Agent, OperationError
from runtime_daemon.workspace import STATE_DIR


@pytest.fixture
def agent(tmp_path):
    root, home = tmp_path / "workspaces", tmp_path / "home"
    root.mkdir()
    home.mkdir()
    return Agent(
        root=root,
        home=home,
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id="relay-a",
        sessions_dir=tmp_path / "relay-sessions",
    )


def call(agent, kind, working_dir, **kw):
    return agent.dispatch(
        {"type": "workspace-" + kind, "working_dir": working_dir, "bot_id": "b1", **kw}
    )


def mirrored_session(agent, working_dir="one"):
    """在 working_dir 里建一个聊过的 Claude 会话并镜像好，返回 (会话 id, 原生对话记录)。"""
    sid = str(uuid.uuid4())
    project = agent.claude_project_dir(working_dir)
    project.mkdir(parents=True, exist_ok=True)
    native = project / f"{sid}.jsonl"
    native.write_text('{"type":"user"}\n' * 50)
    assert state_mirror.mirror(agent, working_dir, sid) == "mirrored"
    return sid, native


def pack_to(agent, source, target, **extra):
    """整包换机的全过程；extra 是平台在每一步都带上的参数（如 state_mirror=True）。"""
    export = call(agent, "export", source, **extra)
    transfer = str(uuid.uuid4())
    manifest = export["manifest"]
    step = {"transfer_id": transfer, **extra}
    call(agent, "import", target, manifest=manifest, **step)
    packed = call(agent, "pack", source, action="create", manifest=manifest, **step)
    part = call(agent, "pack", source, action="read", offset=0, length=workspace.CHUNK, **step)
    assert part["eof"] is True
    call(agent, "unpack", target, action="write", offset=0, data=part["data"], **step)
    call(
        agent, "unpack", target, action="extract", size=packed["size"], hash=packed["hash"], **step
    )
    call(agent, "pack", source, action="remove", **step)
    call(agent, "finish", target, manifest=manifest, replace=True, repos=[], **step)
    return export


def state_paths(manifest):
    return [entry["path"] for entry in manifest if entry["path"].startswith(STATE_DIR + "/")]


def test_ping_reports_that_transfers_can_carry_the_mirror(agent):
    assert agent.dispatch({"type": "ping"})["workspace_state"] == 1


def test_default_gitignore_excludes_the_state_directory(agent):
    call(agent, "init", "one")
    folder = agent.root / "one"
    subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
    ignored = subprocess.run(
        [
            "git",
            "-c",
            "core.excludesFile=/dev/null",
            "check-ignore",
            "--no-index",
            f"{STATE_DIR}/claude/x/manifest.json",
            "AGENTS.md",
        ],
        cwd=folder,
        capture_output=True,
        text=True,
    ).stdout.split()
    assert ignored == [f"{STATE_DIR}/claude/x/manifest.json"]


def test_export_leaves_the_mirror_behind_unless_the_platform_asks(agent):
    call(agent, "init", "one")
    sid, _ = mirrored_session(agent)

    plain = call(agent, "export", "one")
    asked = call(agent, "export", "one", state_mirror=True)

    # 平台没要求：和以前一样不带，结果里也没有多出来的字段。
    assert state_paths(plain["manifest"]) == [] and "state_included" not in plain
    assert asked["state_included"] is True
    assert set(state_paths(asked["manifest"])) == {
        f"{STATE_DIR}/.gitignore",
        f"{STATE_DIR}/claude/{sid}/manifest.json",
        f"{STATE_DIR}/claude/{sid}/files/project/{sid}.jsonl",
    }
    assert asked["total_size"] > plain["total_size"]


def test_mirror_travels_with_the_pack_and_restores_on_the_target(agent):
    call(agent, "init", "one")
    (agent.root / "one/notes.md").write_text("work files\n")
    sid, native = mirrored_session(agent)

    export = pack_to(agent, "one", "two", state_mirror=True)

    assert export["state_included"] is True
    target = agent.root / "two"
    assert (target / "notes.md").read_text() == "work files\n"
    assert (target / STATE_DIR / "claude" / sid / "manifest.json").exists()
    # 目标上的下一轮开始前：会话从随文件带来的镜像恢复到这个目录对应的原生位置。
    assert state_mirror.restore(agent, "two", sid) == "restored"
    restored = agent.claude_project_dir("two") / f"{sid}.jsonl"
    assert restored.read_bytes() == native.read_bytes()


def test_mirror_is_left_out_when_it_would_push_the_transfer_over_the_limit(agent, monkeypatch):
    call(agent, "init", "one")
    (agent.root / "one/notes.md").write_text("work files\n")
    mirrored_session(agent)
    plain = call(agent, "export", "one")
    monkeypatch.setattr(workspace, "MAX_TOTAL", plain["total_size"] + 10)

    asked = call(agent, "export", "one", state_mirror=True)

    # 不因为镜像让本来能成的换机失败：清单与不带镜像时一样，平台改回逐个搬会话文件。
    assert asked["state_included"] is False
    assert asked["manifest"] == plain["manifest"] and asked["total_size"] == plain["total_size"]


def test_mirror_is_left_out_while_a_turn_is_still_being_mirrored(agent):
    call(agent, "init", "one")
    mirrored_session(agent)
    waited: list[tuple[str, float]] = []

    def busy(working_dir, timeout):
        waited.append((working_dir, timeout))
        return False

    agent.state_mirror_idle = busy

    asked = call(agent, "export", "one", state_mirror=True)

    assert asked["state_included"] is False and state_paths(asked["manifest"]) == []
    assert waited == [(str(agent.root / "one"), state_mirror.IDLE_WAIT)]


def test_target_accepts_state_paths_only_with_the_flag(agent):
    entry = {
        "path": f"{STATE_DIR}/claude/{uuid.uuid4()}/manifest.json",
        "size": 2,
        "hash": "a" * 64,
        "mode": 0o600,
    }
    with pytest.raises(OperationError, match="不允许访问"):
        call(agent, "import", "two", transfer_id=str(uuid.uuid4()), manifest=[entry])
    accepted = call(
        agent,
        "import",
        "two",
        transfer_id=str(uuid.uuid4()),
        manifest=[entry],
        state_mirror=True,
    )
    assert accepted["received"] == 0
    # 放行的只是顶层这一个目录名：别的保留目录带着这个参数也进不来。
    for path in (".coreman-memory/MEMORY.md", f"{STATE_DIR}/.coreman-memory/MEMORY.md"):
        with pytest.raises(OperationError, match="不允许访问"):
            call(
                agent,
                "import",
                "three",
                transfer_id=str(uuid.uuid4()),
                manifest=[{**entry, "path": path}],
                state_mirror=True,
            )
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_runtime_state_transfer.py -q`
Expected: 全部 FAIL（`KeyError: 'workspace_state'`、`KeyError: 'state_included'`、`.gitignore` 没有忽略镜像目录、带参数的导入仍报「该文件路径不允许访问」）。

- [ ] **Step 3: 放行规则与默认 `.gitignore`**

`runtime_daemon/workspace.py`。把

```python
def forbidden(name, transfer=False):
    """transfer=True 用于换机复制：.git 随工作目录一起迁移，文件管理里仍然看不到它。
```

改成：

```python
def forbidden(name, transfer=False, state=False):
    """transfer=True 用于换机复制：.git 随工作目录一起迁移，文件管理里仍然看不到它。
    再加 state=True（平台要求带上会话状态镜像）时，放行工作目录顶层的 .coreman-state/。
```

同一个函数里，把

```python
    if transfer and ".git" in parts[:-1] and parts[-1].endswith(".lock"):
        return True
    return any(
```

改成：

```python
    if transfer and ".git" in parts[:-1] and parts[-1].endswith(".lock"):
        return True
    if transfer and state and parts[:1] == (STATE_DIR,):
        # 只放行顶层这一个目录名：它里面的路径照常检查。
        parts = parts[1:]
    return any(
```

`GITIGNORE` 模板里，把

```python
/{MEMORY_DIR}/
.env
```

改成：

```python
/{MEMORY_DIR}/
/{STATE_DIR}/
.env
```

- [ ] **Step 4: `Workspace` 记下平台的要求，路径检查按它放行**

`Workspace.__init__` 里，把

```python
        self.checked_repos = set()
        self.bot = str(data.get("bot_id") or "")
```

改成：

```python
        self.checked_repos = set()
        # 平台要求换机复制带上会话状态镜像（.coreman-state/）；两端都报 workspace_state 时才会传。
        self.state = data.get("state_mirror") is True
        self.bot = str(data.get("bot_id") or "")
```

`Workspace.path` 里两处。把

```python
        if p.is_absolute() or ".." in p.parts or forbidden(name, transfer):
```

改成：

```python
        if p.is_absolute() or ".." in p.parts or forbidden(name, transfer, self.state):
```

把

```python
        if forbidden(rel, transfer):
            raise self.error("链接目标不允许访问")
```

改成：

```python
        if forbidden(rel, transfer, self.state):
            raise self.error("链接目标不允许访问")
```

- [ ] **Step 5: 导出时带上镜像**

`Workspace.export` 的结尾。把

```python
        return {
            "manifest": manifest,
            "excluded": excluded[:1000],
            "total_size": total,
            "repos": descriptors,
        }

    def shareable(self, rel):
```

改成（`export` 的返回改为先组结果，再加一个新方法 `state_files`）：

```python
        result = {
            "manifest": manifest,
            "excluded": excluded[:1000],
            "total_size": total,
            "repos": descriptors,
        }
        if self.state:
            # 镜像带不下（会让整次迁移超限）、或刚结束的一轮还没镜像完，就不带：平台据此改回逐个
            # 搬会话文件，不会因为镜像让本来能成的换机失败。
            extra, size = self.state_files()
            fits = (
                extra is not None
                and len(manifest) + len(extra) <= max_files
                and total + size <= max_total
            )
            if fits:
                manifest += extra
                result["total_size"] = total + size
            result["state_included"] = fits
        return result

    def state_files(self):
        """会话状态镜像（.coreman-state/）里随换机带走的文件：(清单项, 总大小)。刚结束的一轮还没
        镜像完时返回 (None, 0)。只带普通文件，不跟链接。"""
        from .state_mirror import IDLE_WAIT

        if not self.agent.state_mirror_idle(str(self.root), IDLE_WAIT):
            return None, 0
        base = self.root / STATE_DIR
        entries, total = [], 0
        if base.is_symlink() or not base.is_dir():
            return entries, total
        for parent, dirs, files in os.walk(base, followlinks=False):
            here = Path(parent)
            dirs[:] = [d for d in dirs if not (here / d).is_symlink()]
            for name in files:
                path = here / name
                rel = path.relative_to(self.root).as_posix()
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or forbidden(rel, transfer=True, state=True)
                    or not self.shareable(rel)
                ):
                    continue
                size = path.stat().st_size
                total += size
                entries.append(
                    {
                        "path": rel,
                        "size": size,
                        "hash": cached_digest(self.agent.digests, path),
                        "mode": stat.S_IMODE(path.stat().st_mode) & 0o777,
                    }
                )
        return entries, total

    def shareable(self, rel):
```

- [ ] **Step 6: `ping` 报告能力**

`runtime_daemon/agent.py` 的 `ping` 返回值里，把

```python
                "workspace_probe": 1,
                # 能报告各会话的镜像是否与本机一致（session-mirror-status），一致的不用再逐个搬。
                "session_mirror": 1 if self.provider in ("claude", "codex", "opencode") else 0,
```

改成：

```python
                "workspace_probe": 1,
                # 换机复制可带上工作目录里的会话状态镜像（.coreman-state/），平台要求时才带。
                "workspace_state": 1,
                # 能报告各会话的镜像是否与本机一致（session-mirror-status），一致的不用再逐个搬。
                "session_mirror": 1 if self.provider in ("claude", "codex", "opencode") else 0,
```

- [ ] **Step 7: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/unit/test_runtime_state_transfer.py tests/unit/test_runtime_workspace.py tests/unit/test_runtime_workspace_hostile.py tests/unit/test_runtime_switch_transfer.py tests/unit/test_runtime_direct_transfer.py tests/api/test_workspace_migration.py -q`
Expected: 全部 PASS，不需要改任何已有断言（不带 `state_mirror` 的换机，清单与结果和以前一样）。

- [ ] **Step 8: 静态检查**

Run: `uv run ruff check runtime_daemon tests/unit/test_runtime_state_transfer.py && uv run ruff format --check runtime_daemon tests/unit/test_runtime_state_transfer.py`

- [ ] **Step 9: Commit**

```bash
git add runtime_daemon/workspace.py runtime_daemon/agent.py tests/unit/test_runtime_state_transfer.py
# 标题：feat(runtime): 换机复制可按平台要求带上会话状态镜像，默认 .gitignore 排除它
git commit -F <提交信息文件>
```

---

### Task 5: 平台——开关、节点能力、请求字段

平台只在三个条件同时满足时向节点要镜像：设置项 `session_state_mirror` 为 `on`、员工所在节点的这种后端声明了 `state_mirror_v1`、员工不是个人助理（它的目录在沙箱里，守护进程不能往里写会话记录）。其余情况请求体和今天一模一样。

**Files:**
- Create: `coreman/core/runtime_nodes/state_mirror.py`
- Modify: `coreman/core/settings_schema.py`（`SETTING_DEFAULTS`、`SettingsPatch`）
- Modify: `coreman/api/routers/runtime_protocol.py`（`Capability`）
- Modify: `coreman/core/relay/client.py`（`ChatRequest`）
- Modify: `coreman/runtime/worker/chat/opening.py`（import、组 `ChatRequest` 处）
- Create: `tests/integration/test_state_mirror_platform.py`
- Test: `tests/unit/test_settings_schema.py`、`tests/api/test_settings.py`（追加）

**Interfaces:**
- Consumes（节点约定，任务 3）：请求体字段 `state_mirror: {"ttl_hours": int}`；心跳能力 `state_mirror_v1`。
- Produces: 设置项 `session_state_mirror`（`"off"` | `"on"`，默认 `"off"`）。
- Produces（`coreman/core/runtime_nodes/state_mirror.py`）：`SETTING_KEY = "session_state_mirror"`、`RUNTIME_CAPABILITY = "state_mirror_v1"`；`async enabled(session: AsyncSession) -> bool`（直接读库）；`async request_field(session, store: SettingsStore, bot: Bot, relay: RelayServer | None, backend: str) -> dict[str, Any] | None`。
- Produces: `ChatRequest.state_mirror: dict[str, Any] | None = None`；`to_body()` 只在它不为 `None` 且不是沙箱里的一轮时带上 `state_mirror`。

- [ ] **Step 1: 写失败的测试（请求字段）**

新建 `tests/integration/test_state_mirror_platform.py`（`seed_bot`、`chat_task`、`run`、`FakeRelay` 都是已有的测试助手）：

```python
"""会话状态镜像在平台一侧：什么时候向节点要镜像，以及记下节点确认过的会话。"""

from types import SimpleNamespace

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import RelayServer, RuntimeNode, Setting
from coreman.core.db.session import make_session_factory
from coreman.core.runtime_nodes import state_mirror
from coreman.core.settings_store import SettingsStore
from tests.fakes.fake_relay import FakeRelay
from tests.integration.test_chat_handler import chat_task, run
from tests.integration.worker_helpers import seed_bot


async def turn_on(session: AsyncSession) -> None:
    session.add(Setting(key=state_mirror.SETTING_KEY, value="on"))
    await session.commit()


async def declare(session: AsyncSession, relay: RelayServer, backend: str = "claude") -> None:
    """员工所在节点声明能镜像会话状态。"""
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    assert node is not None
    node.capabilities = {
        **node.capabilities,
        backend: {**node.capabilities[backend], state_mirror.RUNTIME_CAPABILITY: True},
    }
    await session.commit()


async def test_setting_is_off_by_default_and_nothing_is_asked_of_the_node(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await declare(db_session, relay)
    fake = FakeRelay("normal")

    await run(db_engine, await chat_task(db_session, bot, "你好"), fake)

    assert "state_mirror" not in fake.requests[0]
    assert await state_mirror.enabled(db_session) is False


async def test_node_is_asked_only_when_the_setting_is_on_and_it_declares_the_capability(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await turn_on(db_session)
    fake = FakeRelay("normal")
    # 节点还没升级：不向它要。
    await run(db_engine, await chat_task(db_session, bot, "第一问"), fake)
    assert "state_mirror" not in fake.requests[0]

    await declare(db_session, relay)
    await run(db_engine, await chat_task(db_session, bot, "第二问"), fake)

    # 带上会话有效期，节点按它清理闲置的镜像。
    assert fake.requests[1]["state_mirror"] == {"ttl_hours": 72}
    assert await state_mirror.enabled(db_session) is True


async def test_session_ttl_setting_travels_with_the_request(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    await turn_on(db_session)
    await declare(db_session, relay)
    db_session.add(Setting(key="session_ttl_hours", value=24))
    await db_session.commit()
    fake = FakeRelay("normal")

    await run(db_engine, await chat_task(db_session, bot, "你好"), fake)

    assert fake.requests[0]["state_mirror"] == {"ttl_hours": 24}


async def test_personal_assistants_are_never_mirrored(
    db_engine: AsyncEngine, db_session: AsyncSession
) -> None:
    _, relay, _ = await seed_bot(db_session)
    await turn_on(db_session)
    await declare(db_session, relay)
    store = SettingsStore(make_session_factory(db_engine))
    assistant = SimpleNamespace(kind="assistant")
    employee = SimpleNamespace(kind="bot")

    assert await state_mirror.request_field(db_session, store, employee, relay, "claude") == {  # type: ignore[arg-type]
        "ttl_hours": 72
    }
    assert await state_mirror.request_field(db_session, store, assistant, relay, "claude") is None  # type: ignore[arg-type]
    # 这个节点上别的后端没声明能力：也不要。
    assert await state_mirror.request_field(db_session, store, employee, relay, "codex") is None  # type: ignore[arg-type]


def test_platform_keeps_the_capability_from_heartbeats() -> None:
    from coreman.api.routers.runtime_protocol import Capability

    stored = Capability.model_validate({"state_mirror_v1": True}).model_dump()
    assert stored["state_mirror_v1"] is True
    assert Capability.model_validate({}).state_mirror_v1 is False


def test_sandboxed_requests_never_carry_the_field() -> None:
    from coreman.core.relay.client import ChatRequest

    base = {
        "model": "m",
        "system_prompt": "s",
        "user_content": "u",
        "working_dir": "/data/skills/demo-bot",
        "session_id": "s1",
        "backend": "claude",
    }
    assert "state_mirror" not in ChatRequest(**base).to_body()
    asked = ChatRequest(**base, state_mirror={"ttl_hours": 72}).to_body()
    assert asked["state_mirror"] == {"ttl_hours": 72}
    sandboxed = ChatRequest(
        **base, state_mirror={"ttl_hours": 72}, sandbox=True, transcript={"transfer": "t"}
    ).to_body()
    assert "state_mirror" not in sandboxed
```

- [ ] **Step 2: 写失败的测试（设置项）**

`tests/unit/test_settings_schema.py`：`test_patch_partial_and_bounds` 里那个设置键的集合断言，把

```python
        "auto_switch_mode",
        "prompt_org_context",
```

改成：

```python
        "auto_switch_mode",
        "session_state_mirror",
        "prompt_org_context",
```

并在文件末尾追加：

```python
def test_session_state_mirror_defaults_to_off_and_accepts_two_values() -> None:
    assert SETTING_DEFAULTS["session_state_mirror"] == "off"
    for value in ("off", "on"):
        assert SettingsPatch(session_state_mirror=value).changes() == {
            "session_state_mirror": value
        }
    with pytest.raises(ValidationError):
        SettingsPatch(session_state_mirror="observe")
```

`tests/api/test_settings.py` 末尾追加：

```python
async def test_session_state_mirror_defaults_to_off_and_only_accepts_on_or_off(
    admin_client: httpx.AsyncClient,
) -> None:
    url = "/api/admin/settings"
    assert (await admin_client.get(url)).json()["data"]["session_state_mirror"] == "off"
    for bad in (None, "observe", True):
        assert (await admin_client.put(url, json={"session_state_mirror": bad})).status_code == 422
    r = await admin_client.put(url, json={"session_state_mirror": "on"})
    assert r.status_code == 200 and r.json()["data"]["session_state_mirror"] == "on"
```

- [ ] **Step 3: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_state_mirror_platform.py tests/unit/test_settings_schema.py tests/api/test_settings.py -q`
Expected: `test_state_mirror_platform.py` 收集失败（`ImportError: cannot import name 'state_mirror' from 'coreman.core.runtime_nodes'`）；两个设置测试文件里新加的测试和改过的集合断言 FAIL，其余 PASS。

- [ ] **Step 4: 设置项**

`coreman/core/settings_schema.py`。`SETTING_DEFAULTS` 里，把

```python
    "auto_switch_mode": "observe",
    # 提示词段落：默认值由 CoreMan 提供，管理台可逐段覆盖。
```

改成：

```python
    "auto_switch_mode": "observe",
    # 会话状态镜像：节点每轮结束把会话的原生文件留一份在员工工作目录里，换到看得见同一份目录的
    # 实例后原生续聊。要先在一对节点上人工验证过（见 docs/features/runtime-auto-switch.md）再开。
    "session_state_mirror": "off",
    # 提示词段落：默认值由 CoreMan 提供，管理台可逐段覆盖。
```

`SettingsPatch` 里，把

```python
    auto_switch_mode: Literal["off", "observe", "on"] | None = None
```

改成：

```python
    auto_switch_mode: Literal["off", "observe", "on"] | None = None
    session_state_mirror: Literal["off", "on"] | None = None
```

- [ ] **Step 5: 心跳里保留节点的能力位**

`coreman/api/routers/runtime_protocol.py` 的 `Capability`（没列在这个模型里的键会在心跳入库时被丢掉）。把

```python
    seat_quota_probe_v1: StrictBool = False
    seats: list[SeatState]
```

改成：

```python
    seat_quota_probe_v1: StrictBool = False
    # 守护进程能把会话状态镜像到工作目录、开轮前恢复（见 runtime_daemon/state_mirror.py）。
    # 旧节点没有，平台不向它要镜像。
    state_mirror_v1: StrictBool = False
    seats: list[SeatState]
```

- [ ] **Step 6: 开关与能力判断**

新建 `coreman/core/runtime_nodes/state_mirror.py`：

```python
"""会话状态镜像（平台一侧的开关与判断）。

节点每轮结束把会话的原生文件留一份在员工工作目录的 `.coreman-state/` 里，换到看得见同一份目录的
实例、或目录随换机搬走之后原生续聊（节点一侧见 runtime_daemon/state_mirror.py）。真机验证做完
之前默认关：设置项 `session_state_mirror` 为 `on` 才会向节点要镜像。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, Setting
from coreman.core.settings_store import SettingsStore

SETTING_KEY = "session_state_mirror"
RUNTIME_CAPABILITY = "state_mirror_v1"


async def enabled(session: AsyncSession) -> bool:
    """全平台开关，直接读库：换运行时这类低频流程用，改了立刻生效。"""
    row = await session.get(Setting, SETTING_KEY, populate_existing=True)
    return row is not None and row.value == "on"


async def request_field(
    session: AsyncSession,
    store: SettingsStore,
    bot: Bot,
    relay: RelayServer | None,
    backend: str,
) -> dict[str, Any] | None:
    """这一轮要不要请节点镜像会话状态：要就返回随请求带的参数，否则返回 None。

    三个条件都满足才要：开关开着；不是个人助理（它的目录在沙箱里，守护进程不能往里写会话记录）；
    员工所在节点声明了能力。参数里带会话有效期，节点按它清理闲置的镜像。
    """
    if await store.get(SETTING_KEY, default="off") != "on" or is_assistant(bot):
        return None
    if relay is None or relay.runtime_node_id is None:
        return None
    node = await session.get(RuntimeNode, relay.runtime_node_id)
    capability = ((node.capabilities if node else None) or {}).get(backend) or {}
    if not isinstance(capability, dict) or capability.get(RUNTIME_CAPABILITY) is not True:
        return None
    return {"ttl_hours": int(await store.get("session_ttl_hours", default=72))}
```

- [ ] **Step 7: 请求体**

`coreman/core/relay/client.py` 的 `ChatRequest`。把

```python
    live_owner: str = ""
    live_deadline: int | None = None
    live_join: bool = False

    def __post_init__
```

改成：

```python
    live_owner: str = ""
    live_deadline: int | None = None
    live_join: bool = False
    # 请节点这一轮镜像会话状态（见 core/runtime_nodes/state_mirror.py）；None 表示不要。
    state_mirror: dict[str, Any] | None = None

    def __post_init__
```

`to_body` 的说明里，把

```python
        `worktree`、`sandbox` 为真才带（后者连同 `transcript`）；`session_id` 原样透传（cron 与
        体检传空字符串）。
```

改成：

```python
        `worktree`、`sandbox` 为真才带（后者连同 `transcript`）；`session_id` 原样透传（cron 与
        体检传空字符串）；`state_mirror` 不为 None 且不是沙箱里的一轮才带。
```

`to_body` 的结尾，把

```python
            if self.live_join:
                body["live_join"] = True
        return body
```

改成：

```python
            if self.live_join:
                body["live_join"] = True
        if self.state_mirror is not None and not self.sandbox:
            body["state_mirror"] = dict(self.state_mirror)
        return body
```

- [ ] **Step 8: 组请求时决定带不带**

`coreman/runtime/worker/chat/opening.py`。import 区把

```python
from coreman.core.runtime_nodes import dev_preview
```

改成：

```python
from coreman.core.runtime_nodes import dev_preview, state_mirror
```

组请求的地方（`transcript` 不为空就是个人助理在沙箱里的一轮）。把

```python
        request = ChatRequest(
            model=bot.model,
            system_prompt=system_prompt,
```

改成：

```python
        # 个人助理在沙箱里的一轮不镜像会话状态；其余由开关与节点能力决定。
        mirror = (
            None
            if transcript is not None
            else await state_mirror.request_field(session, ctx.settings_store, bot, relay, backend)
        )
        request = ChatRequest(
            model=bot.model,
            system_prompt=system_prompt,
```

同一个 `ChatRequest(...)` 调用的末尾，把

```python
            live_deadline=live.deadline if live else None,
            live_join=joined,
        )
```

改成：

```python
            live_deadline=live.deadline if live else None,
            live_join=joined,
            state_mirror=mirror,
        )
```

- [ ] **Step 9: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/integration/test_state_mirror_platform.py tests/unit/test_settings_schema.py tests/api/test_settings.py tests/unit/test_assistant_chat_request.py tests/unit/test_relay_chat_stream.py tests/integration/test_chat_handler.py tests/api/test_admin_cli_platform.py -q`
Expected: 全部 PASS。`tests/unit/test_assistant_chat_request.py` 里对默认请求体的整体断言不用改：它钉住的正是「不要镜像时请求体没有新字段」。

- [ ] **Step 10: 静态检查**

Run: `uv run ruff check coreman tests/integration/test_state_mirror_platform.py tests/unit/test_settings_schema.py tests/api/test_settings.py && uv run ruff format --check coreman tests/integration/test_state_mirror_platform.py tests/unit/test_settings_schema.py tests/api/test_settings.py && uv run mypy coreman`

- [ ] **Step 11: Commit**

```bash
git add coreman/core/runtime_nodes/state_mirror.py coreman/core/settings_schema.py coreman/api/routers/runtime_protocol.py coreman/core/relay/client.py coreman/runtime/worker/chat/opening.py tests/integration/test_state_mirror_platform.py tests/unit/test_settings_schema.py tests/api/test_settings.py
# 标题：feat(worker): 会话状态镜像的开关（默认关）与节点能力，开着时才随对话请求向节点要镜像
git commit -F <提交信息文件>
```

---

### Task 6: 平台——记下节点确认会镜像的会话

节点在流的第一帧里说明这一轮结束后会不会镜像（任务 3）。平台把它记到会话上：`chat_sessions.mirrored_session_id` 等于 `relay_session_id` 就是「最近一轮确认过」。本期没有别的代码读它，它是给第 3b 期（同一份目录只改绑定）用的：那时平台要不问节点就知道哪些会话可以直接带过去。和上一轮结果一样时不写库，所以开关关着时每轮没有多余的写入。

**Files:**
- Create: `migrations/versions/NNNN_chat_session_state_mirror.py`
- Modify: `coreman/core/db/models/bus.py`（`ChatSession`）
- Modify: `coreman/core/chat/sessions.py`（`SessionInfo`、`get_or_create`，新增 `note_state_mirror`）
- Modify: `coreman/core/relay/sse.py`（`RuntimeObservationEvent`、`SseParser.feed_line`）
- Modify: `coreman/runtime/worker/chat/models.py`（`Outcome`）、`coreman/runtime/worker/chat/converse.py`（`_apply`）、`coreman/runtime/worker/chat/finalize.py`（`_finalize`）
- Modify: `coreman/core/runtime_nodes/state_mirror.py`（import、文件末尾追加）
- Test: `tests/integration/test_state_mirror_platform.py`（追加）、`tests/unit/test_sse_parser.py`（追加）

**Interfaces:**
- Consumes（节点约定，任务 3）：第一帧 `{"x_runtime": {"seat_id": ..., "state_mirror": true}, "choices": []}`。
- Consumes（任务 5）：`tests/integration/test_state_mirror_platform.py` 及其中的 `turn_on`、`declare`。
- Produces: 列 `chat_sessions.mirrored_session_id UUID NULL`；`ChatSession.mirrored_session_id`。
- Produces: `SessionInfo.state_mirrored: bool`；`sessions.note_state_mirror(session, *, bot_id, session_key, relay_session_id, mirrored: bool)`。
- Produces: `RuntimeObservationEvent(seat_id: str, state_mirror: bool = False)`；`Outcome.state_mirrored: bool`。
- Produces: `state_mirror.mirrored_sessions(session, bot_id: uuid.UUID, backend: str) -> set[uuid.UUID]`。

- [ ] **Step 1: 写失败的测试**

`tests/integration/test_state_mirror_platform.py`。先把 import 区的

```python
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import RelayServer, RuntimeNode, Setting
from coreman.core.db.session import make_session_factory
from coreman.core.runtime_nodes import state_mirror
from coreman.core.settings_store import SettingsStore
from tests.fakes.fake_relay import FakeRelay
```

改成：

```python
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.db.models import ChatSession, RelayServer, RuntimeNode, Setting
from coreman.core.db.session import make_session_factory
from coreman.core.runtime_nodes import state_mirror
from coreman.core.settings_store import SettingsStore
from tests.fakes import fake_relay
from tests.fakes.fake_relay import FakeRelay
```

再把下面这些追加到文件末尾（与上面的最后一个测试之间空两行）：

```python
def mirrored_scenario(monkeypatch: pytest.MonkeyPatch, *, acknowledged: bool) -> None:
    """节点在流的第一帧里说明这一轮会不会镜像（守护进程加的 x_runtime 帧）。"""
    runtime = {"seat_id": "default", **({"state_mirror": True} if acknowledged else {})}
    first = fake_relay._chunk(None, usage=None, extra={"x_runtime": runtime})
    monkeypatch.setitem(
        fake_relay.SCENARIOS, "observed", lambda: [first, *fake_relay.SCENARIOS["normal"]()]
    )


async def test_acknowledged_turn_marks_the_session_as_mirrored_and_a_later_plain_turn_clears_it(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, relay, _ = await seed_bot(db_session)
    fake = FakeRelay("observed")

    async def row() -> ChatSession:
        found = await db_session.scalar(
            select(ChatSession)
            .where(ChatSession.bot_id == bot.id)
            .execution_options(populate_existing=True)
        )
        assert found is not None
        return found

    mirrored_scenario(monkeypatch, acknowledged=True)
    await run(db_engine, await chat_task(db_session, bot, "第一问"), fake)
    first = await row()
    assert first.mirrored_session_id == first.relay_session_id
    assert await state_mirror.mirrored_sessions(db_session, bot.id, "claude") == {
        first.relay_session_id
    }
    assert await state_mirror.mirrored_sessions(db_session, bot.id, "codex") == set()

    # 之后的一轮节点没有确认（开关关了、换到了没升级的节点）：不再算有镜像。
    mirrored_scenario(monkeypatch, acknowledged=False)
    await run(db_engine, await chat_task(db_session, bot, "第二问"), fake)
    assert (await row()).mirrored_session_id is None
    assert await state_mirror.mirrored_sessions(db_session, bot.id, "claude") == set()


async def test_renewed_session_is_not_counted_as_mirrored(
    db_engine: AsyncEngine, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coreman.core.chat import sessions

    bot, _, _ = await seed_bot(db_session)
    mirrored_scenario(monkeypatch, acknowledged=True)
    await run(db_engine, await chat_task(db_session, bot, "第一问"), FakeRelay("observed"))
    # 换运行时带不走原生会话：会话键换了新的 relay 会话，旧会话的记号自然对不上。
    await sessions.carry_over(db_session, bot.id, backend="claude", keep=set())
    await db_session.commit()

    assert await state_mirror.mirrored_sessions(db_session, bot.id, "claude") == set()
```

`tests/unit/test_sse_parser.py` 末尾追加：

```python
def test_node_says_whether_the_turn_will_be_mirrored() -> None:
    parser = SseParser("claude")
    line = 'data: {"x_runtime":{"seat_id":"default","state_mirror":true},"choices":[]}'
    assert parser.feed_line(line) == [RuntimeObservationEvent("default", True)]
    # 只认字面的 true；没带就是没有。
    for value in ("yes", 1, False):
        runtime = {"seat_id": "default", "state_mirror": value}
        line = "data: " + json.dumps({"x_runtime": runtime, "choices": []})
        assert parser.feed_line(line) == [RuntimeObservationEvent("default", False)]
    assert parser.feed_line('data: {"x_runtime":{"seat_id":"default"},"choices":[]}') == [
        RuntimeObservationEvent("default")
    ]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/integration/test_state_mirror_platform.py tests/unit/test_sse_parser.py -q`
Expected: 新加的三个测试 FAIL（`ChatSession` 没有 `mirrored_session_id`；`RuntimeObservationEvent` 只接受一个参数），其余 PASS。

- [ ] **Step 3: 迁移**

先按 Global Constraints 里的两条命令确认下一个空号，把下面的 `NNNN`、`PPPP` 和文件名换成实际编号。新建 `migrations/versions/NNNN_chat_session_state_mirror.py`：

```python
"""`chat_sessions.mirrored_session_id`: the relay session whose latest turn the runtime node
acknowledged it would mirror into the working directory (`.coreman-state/`).

A later phase reads it to decide, without asking any node, whether a session can simply be
re-bound to another instance that sees the same directory. NULL, or a value different from
`relay_session_id`, means "not known to be mirrored". Additive only: the previous version never
reads or writes the column.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "NNNN"
down_revision = "PPPP"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("chat_sessions", sa.Column("mirrored_session_id", sa.Uuid(), nullable=True))


def downgrade() -> None:
    op.drop_column("chat_sessions", "mirrored_session_id")
```

- [ ] **Step 4: 模型与会话**

`coreman/core/db/models/bus.py` 的 `ChatSession`：新列加在这个类的最后一个字段之后（下面引用的是写本计划时的最后一个字段；它后面要是已经有第 2b 期加的 `switch_notice`，就加在 `switch_notice` 之后）。把

```python
    # 引用回复已带进这个 relay 会话的 API 任务：{"relay_session_id", "ids"}；会话换新即作废。
    api_tasks_loaded: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
```

改成：

```python
    # 引用回复已带进这个 relay 会话的 API 任务：{"relay_session_id", "ids"}；会话换新即作废。
    api_tasks_loaded: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 最近一轮由节点确认会做状态镜像的 relay 会话（见 core/runtime_nodes/state_mirror.py）。
    # 为空或与 relay_session_id 不同，都表示「不确定有镜像」；会话换新后自然对不上，不用另外清。
    mirrored_session_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
```

`coreman/core/chat/sessions.py`。`SessionInfo` 的新字段必须是这个数据类的**最后一个**字段（`get_or_create` 按位置传前面的字段，插在中间会让别的值错位；`lineage` 后面要是已经有 `switch_notice`，就加在 `switch_notice` 之后）。把

```python
    # 这个会话键从上次换新以来用过的 relay 会话（旧 → 新）：续接文本按它取全。
    lineage: tuple[uuid.UUID, ...] = ()
```

改成：

```python
    # 这个会话键从上次换新以来用过的 relay 会话（旧 → 新）：续接文本按它取全。
    lineage: tuple[uuid.UUID, ...] = ()
    # 这个 relay 会话的上一轮由节点确认做了状态镜像（见 note_state_mirror）。
    state_mirrored: bool = False
```

`get_or_create` 结尾的 `return SessionInfo(...)` 里，新值用关键字参数传、放在最后一个参数之后（最后一个参数要是已经变成第 2b 期的 `notice,`，就加在它后面）。把

```python
        forked,
        tuple(uuid.UUID(item["id"]) for item in lineage),
    )
```

改成：

```python
        forked,
        tuple(uuid.UUID(item["id"]) for item in lineage),
        state_mirrored=bool(fresh and row is not None and row.mirrored_session_id == sid),
    )
```

在 `settle_fork` 之前加一个函数。把

```python
async def settle_fork(
```

改成：

```python
async def note_state_mirror(
    session: AsyncSession,
    *,
    bot_id: uuid.UUID,
    session_key: str,
    relay_session_id: uuid.UUID,
    mirrored: bool,
) -> None:
    """记下这个 relay 会话的最近一轮有没有被节点确认做状态镜像。"""
    await session.execute(
        update(ChatSession)
        .where(
            ChatSession.bot_id == bot_id,
            ChatSession.session_key == session_key,
            ChatSession.relay_session_id == relay_session_id,
        )
        .values(mirrored_session_id=relay_session_id if mirrored else None)
    )


async def settle_fork(
```

- [ ] **Step 5: 读第一帧里的确认**

`coreman/core/relay/sse.py`。把

```python
    seat_id: str


@dataclass(frozen=True)
class ActualModelEvent:
```

改成：

```python
    seat_id: str
    # 节点确认这一轮结束后会把会话状态镜像到工作目录（`x_runtime.state_mirror`）。
    state_mirror: bool = False


@dataclass(frozen=True)
class ActualModelEvent:
```

`SseParser.feed_line` 里，把

```python
                out.append(RuntimeObservationEvent(seat))
```

改成：

```python
                out.append(RuntimeObservationEvent(seat, runtime.get("state_mirror") is True))
```

`coreman/runtime/worker/chat/models.py` 的 `Outcome`，把

```python
    runtime_seat_id: str | None = None
    actual_model: str | None = None
```

改成：

```python
    runtime_seat_id: str | None = None
    # 节点确认这一轮结束后会做会话状态镜像（流的第一帧 `x_runtime.state_mirror`）。
    state_mirrored: bool = False
    actual_model: str | None = None
```

`coreman/runtime/worker/chat/converse.py` 的 `_apply`，把

```python
        if isinstance(event, RuntimeObservationEvent):
            out.runtime_seat_id = event.seat_id
            return
```

改成：

```python
        if isinstance(event, RuntimeObservationEvent):
            out.runtime_seat_id = event.seat_id
            out.state_mirrored = event.state_mirror
            return
```

- [ ] **Step 6: 收尾时记下**

`coreman/runtime/worker/chat/finalize.py` 的 `_finalize`（`owned`、`sandboxed`、`out`、`pre`、`intake` 都是这个方法里已有的变量）。新代码写在收尾事务里、紧挨着那个事务的 `await session.commit()` 之前；`settle_fork` 那一段和提交之间要是已经有别的代码，放在那些代码之后。把

```python
                await sessions.settle_fork(
                    session,
                    bot_id=intake.bot.id,
                    session_key=intake.session_key,
                    relay_session_id=pre.info.relay_session_id,
                )
            await session.commit()
```

改成：

```python
                await sessions.settle_fork(
                    session,
                    bot_id=intake.bot.id,
                    session_key=intake.session_key,
                    relay_session_id=pre.info.relay_session_id,
                )
            # 这一轮有没有被节点确认做状态镜像：和上一轮不一样才写。沙箱里的帧不可信，按没有算。
            mirrored = out.state_mirrored and not sandboxed
            if owned and mirrored != pre.info.state_mirrored:
                await sessions.note_state_mirror(
                    session,
                    bot_id=intake.bot.id,
                    session_key=intake.session_key,
                    relay_session_id=pre.info.relay_session_id,
                    mirrored=mirrored,
                )
            await session.commit()
```

- [ ] **Step 7: 有镜像的会话**

`coreman/core/runtime_nodes/state_mirror.py`。import 区把

```python
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.db.models import Bot, RelayServer, RuntimeNode, Setting
```

改成：

```python
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.assistants.records import is_assistant
from coreman.core.db.models import Bot, ChatSession, RelayServer, RuntimeNode, Setting
```

文件末尾追加（与 `request_field` 之间空两行）：

```python
async def mirrored_sessions(
    session: AsyncSession, bot_id: uuid.UUID, backend: str
) -> set[uuid.UUID]:
    """这位员工在这种后端上，哪些 relay 会话的最近一轮由节点确认做了状态镜像。

    只看平台自己记的（ChatSession.mirrored_session_id），不问节点：节点确认的是「这一轮结束后会
    镜像」，镜像没做成时节点恢复前自己认得出来、退回文本续接。
    """
    rows = await session.scalars(
        select(ChatSession.relay_session_id).where(
            ChatSession.bot_id == bot_id,
            ChatSession.backend == backend,
            ChatSession.mirrored_session_id == ChatSession.relay_session_id,
        )
    )
    return set(rows)
```

- [ ] **Step 8: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/integration/test_state_mirror_platform.py tests/unit/test_sse_parser.py tests/integration/test_migrations.py tests/unit/test_migration_rules.py tests/integration/test_chat_sessions.py tests/integration/test_chat_handler.py tests/integration/test_cron_handler.py tests/unit/test_relay_chat_stream.py -q`
Expected: 全部 PASS（`test_migrations.py` 核对模型与迁移一致）。

- [ ] **Step 9: 静态检查**

Run: `uv run ruff check coreman migrations tests/integration/test_state_mirror_platform.py tests/unit/test_sse_parser.py && uv run ruff format --check coreman migrations tests/integration/test_state_mirror_platform.py tests/unit/test_sse_parser.py && uv run mypy coreman`

- [ ] **Step 10: Commit**

```bash
git add migrations/versions/NNNN_chat_session_state_mirror.py coreman/core/db/models/bus.py coreman/core/chat/sessions.py coreman/core/relay/sse.py coreman/runtime/worker/chat/models.py coreman/runtime/worker/chat/converse.py coreman/runtime/worker/chat/finalize.py coreman/core/runtime_nodes/state_mirror.py tests/integration/test_state_mirror_platform.py tests/unit/test_sse_parser.py
# 标题：feat(worker): 记下节点确认会做状态镜像的会话
git commit -F <提交信息文件>
```

---

### Task 7: 平台——换运行时：镜像随文件走，有镜像的会话不再逐个搬

开关开着时：跨存储复制把 `.coreman-state/` 一并带走（两端节点 `ping` 都报 `workspace_state`）；目标看得到镜像（同一份目录、共享盘，或镜像已随文件搬过去）时，先问源节点哪些会话的镜像与原生文件一致（`session-mirror-status`，两端都报 `session_mirror`），这些直接算带到，其余照旧经平台逐块搬。开关关着时发给节点的命令和今天完全一样。

**Files:**
- Modify: `coreman/core/bots/workspace_transfer.py`（import、`copy_files`、`copy_sessions`、`prepare_switch`）
- Test: `tests/api/test_workspace_migration.py`（追加）

**Interfaces:**
- Consumes（任务 5）：`coreman.core.runtime_nodes.state_mirror.enabled(session) -> bool`。
- Consumes（节点约定，任务 2、4）：`ping` 的 `session_mirror`、`workspace_state`；`session-mirror-status` 返回的 `current`；`workspace-export` 结果里的 `state_included`；换机各步命令带 `state_mirror: true`。
- Produces: `copy_files(..., with_state: bool = False) -> bool`（镜像是否随文件到了目标）；`copy_sessions(..., *, mirror_visible: bool = False) -> set[uuid.UUID]`。

- [ ] **Step 1: 写失败的测试**

追加到 `tests/api/test_workspace_migration.py` 末尾（`_real_agents` 是这个文件里已有的助手：源、目标各一个真实的节点 Agent，平台对节点的调用直接落到它们身上，`seen` 记下每次调用）：

```python
async def _mirrored_claude_session(db_session, bot, agent, key="u1", *, mirror=True):
    """给员工建一个聊过的 Claude 会话（原生文件在 agent 上），mirror=True 时节点已镜像好。"""
    from coreman.core.chat import sessions
    from runtime_daemon import state_mirror as node_mirror

    info = await sessions.get_or_create(
        db_session,
        bot_id=bot.id,
        session_key=key,
        backend="claude",
        ttl_hours=72,
        speaker_user_id=None,
    )
    await db_session.commit()
    sid = str(info.relay_session_id)
    project = agent.claude_project_dir(bot.working_dir)
    project.mkdir(parents=True, exist_ok=True)
    (project / f"{sid}.jsonl").write_text('{"type":"user"}\n' * 20)
    if mirror:
        assert node_mirror.mirror(agent, bot.working_dir, sid) == "mirrored"
    return sid


async def _turn_on_state_mirror(db_session):
    from coreman.core.db.models import Setting

    db_session.add(Setting(key="session_state_mirror", value="on"))
    await db_session.commit()


async def test_sessions_with_a_current_mirror_are_not_copied_one_by_one(
    db_session, monkeypatch, tmp_path
):
    """目标看得到同一份目录里的镜像：镜像与原生文件一致的会话直接算带到，其余照旧逐个搬。"""
    from coreman.core.bots.workspace_transfer import copy_sessions
    from runtime_daemon import state_mirror as node_mirror

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    mirrored = await _mirrored_claude_session(db_session, bot, agents[old.id], "u1")
    plain = await _mirrored_claude_session(db_session, bot, agents[old.id], "u2", mirror=False)
    seen.clear()

    copied = await copy_sessions(
        db_session, bot, old, target, bot.working_dir, bot.working_dir, None, mirror_visible=True
    )

    assert copied == {uuid.UUID(mirrored), uuid.UUID(plain)}
    exports = [p for op, p in seen if op == "session-export"]
    assert [p["sessions"] for p in exports] == [[plain]]
    moved = {p["path"] for op, p in seen if op == "session-import"}
    assert moved == {f"{plain}.jsonl"}
    # 有镜像的那个：目标节点下一轮开始前自己从工作目录恢复。
    assert node_mirror.restore(agents[target.id], bot.working_dir, mirrored) == "restored"
    restored = agents[target.id].claude_project_dir(bot.working_dir) / f"{mirrored}.jsonl"
    assert restored.read_text() == '{"type":"user"}\n' * 20


@pytest.mark.parametrize("case", ["not-visible", "old-target"])
async def test_sessions_are_copied_as_before_without_a_visible_mirror(
    db_session, monkeypatch, tmp_path, case
):
    """开关关着（或镜像没随文件到目标）、或目标节点没升级：不问镜像，全部照旧逐个搬。"""
    from coreman.core.bots import workspace_transfer

    bot, old, target, agents, seen = await _real_agents(
        db_session, tmp_path, monkeypatch, shared=True
    )
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    real = workspace_transfer.call_agent

    async def legacy(relay, cipher, operation, payload=None):
        result = await real(relay, cipher, operation, payload)
        if operation == "ping" and relay.id == target.id:
            result = {k: v for k, v in result.items() if k != "session_mirror"}
        return result

    if case == "old-target":
        monkeypatch.setattr(workspace_transfer, "call_agent", legacy)
    seen.clear()

    copied = await workspace_transfer.copy_sessions(
        db_session,
        bot,
        old,
        target,
        bot.working_dir,
        bot.working_dir,
        None,
        mirror_visible=case == "old-target",
    )

    assert copied == {uuid.UUID(sid)}
    operations = [op for op, _ in seen]
    assert "session-mirror-status" not in operations and "session-import" in operations


async def test_cross_storage_switch_carries_the_mirror_instead_of_copying_sessions(
    client, db_session, monkeypatch, tmp_path
):
    """开关开着的跨存储换机：.coreman-state/ 随文件一起到目标，会话不再逐个搬，映射原样保留。"""
    from coreman.core.chat import sessions
    from runtime_daemon import state_mirror as node_mirror

    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    await _turn_on_state_mirror(db_session)
    seen.clear()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )

    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    moved = tmp_path / "destination" / bot.bot_key
    assert (moved / ".coreman-state" / "claude" / sid / "manifest.json").exists()
    operations = [op for op, _ in seen]
    assert "session-mirror-status" in operations
    assert "session-export" not in operations and "session-import" not in operations
    # 换机的每一步都带着这个参数，两端节点才放行镜像目录。
    steps = [p for op, p in seen if op.startswith("workspace-") and op != "workspace-info"]
    assert steps and all(p.get("state_mirror") is True for p in steps)
    (row,) = await sessions.list_for_bot(db_session, bot.id)
    await db_session.refresh(row)
    assert str(row.relay_session_id) == sid and str(row.inherited_from) == sid
    # 目标上的下一轮开始前，会话从带过来的镜像恢复。
    assert node_mirror.restore(agents[target.id], bot.working_dir, sid) == "restored"
    assert (agents[target.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()


async def test_cross_storage_switch_is_unchanged_while_the_setting_is_off(
    client, db_session, monkeypatch, tmp_path
):
    """开关默认关：镜像目录不随换机走，会话照旧逐个搬，发给节点的命令里没有新参数。"""
    bot, old, target, agents, seen = await _real_agents(db_session, tmp_path, monkeypatch)
    sid = await _mirrored_claude_session(db_session, bot, agents[old.id])
    seen.clear()
    await login_existing(client, db_session, await db_session.get(User, bot.created_by))

    response = await client.post(
        f"/api/admin/bots/{bot.id}/switch-relay",
        json={"relay_server_id": str(target.id), "workspace_mode": "copy"},
        headers={"If-Match": str(bot.version)},
    )

    assert response.status_code == 200, response.text
    await db_session.refresh(bot)
    assert not (tmp_path / "destination" / bot.bot_key / ".coreman-state").exists()
    operations = [op for op, _ in seen]
    assert "session-mirror-status" not in operations and "session-import" in operations
    assert not any("state_mirror" in p for _, p in seen)
    assert (agents[target.id].claude_project_dir(bot.working_dir) / f"{sid}.jsonl").exists()
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/api/test_workspace_migration.py -q -k "mirror or setting_is_off"`
Expected: `test_sessions_with_a_current_mirror_are_not_copied_one_by_one`、`test_sessions_are_copied_as_before_without_a_visible_mirror`（两组参数）FAIL（`copy_sessions() got an unexpected keyword argument 'mirror_visible'`）；`test_cross_storage_switch_carries_the_mirror_instead_of_copying_sessions` FAIL（镜像目录没到目标）；`test_cross_storage_switch_is_unchanged_while_the_setting_is_off` 这时就是 PASS——它钉住的是现状，改完之后必须仍然 PASS。

- [ ] **Step 3: import**

`coreman/core/bots/workspace_transfer.py`，把

```python
from coreman.core.relay.agent_client import AgentError, call_agent
from coreman.core.timeutils import utcnow
```

改成：

```python
from coreman.core.relay.agent_client import AgentError, call_agent
from coreman.core.runtime_nodes import state_mirror
from coreman.core.timeutils import utcnow
```

- [ ] **Step 4: 复制文件时带上镜像**

`copy_files`。签名与开头，把

```python
    *,
    occupied: bool,
    capability: dict[str, Any],
) -> None:
    """用源目录完全覆盖目标目录（含 .git）；目标原有内容整体替换掉。

    两端都支持时，有远端的仓库由目标节点重新克隆，只复制改动、未跟踪文件和未推送的提交；
    克隆不了的仓库（没有凭证、远端不可达）退回整仓复制。
    """
    src = {"working_dir": bot.working_dir, "bot_id": str(bot.id)}
```

改成：

```python
    *,
    occupied: bool,
    capability: dict[str, Any],
    with_state: bool = False,
) -> bool:
    """用源目录完全覆盖目标目录（含 .git）；目标原有内容整体替换掉。

    两端都支持时，有远端的仓库由目标节点重新克隆，只复制改动、未跟踪文件和未推送的提交；
    克隆不了的仓库（没有凭证、远端不可达）退回整仓复制。

    with_state（会话状态镜像开着）且两端都报 workspace_state 时，请源节点把工作目录里的
    `.coreman-state/` 一并带走。返回镜像是否真的随文件到了目标：源节点带不下时不带。
    """
    src: dict[str, Any] = {"working_dir": bot.working_dir, "bot_id": str(bot.id)}
```

同一个函数里，把

```python
        src = {**src, "limits": "direct"}
        dst = {**dst, "limits": "direct"}
```

改成：

```python
        src = {**src, "limits": "direct"}
        dst = {**dst, "limits": "direct"}
    state_capable = source_capability.get("workspace_state") and capability.get("workspace_state")
    if with_state and state_capable:
        # 两端每一步都带上：源节点导出、打包，目标节点校验清单、解包时才放行这个目录。
        src = {**src, "state_mirror": True}
        dst = {**dst, "state_mirror": True}
```

函数结尾（`workspace-finish` 调用之后），把

```python
            "replace": True,
            "repos": cloned,
        },
    )


async def transfer_pack(
```

改成：

```python
            "replace": True,
            "repos": cloned,
        },
    )
    return export.get("state_included") is True


async def transfer_pack(
```

- [ ] **Step 5: 有镜像的会话不逐个搬**

`copy_sessions`。签名与说明，把

```python
    cipher: Cipher | None,
    progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> set[uuid.UUID]:
    """把会话文件搬到目标运行时，返回搬成功的 relay 会话；搬不了的由调用方改为文本续接。
```

改成：

```python
    cipher: Cipher | None,
    progress: Callable[[int, int], Awaitable[None]] | None = None,
    *,
    mirror_visible: bool = False,
) -> set[uuid.UUID]:
    """把会话文件搬到目标运行时，返回搬成功的 relay 会话；搬不了的由调用方改为文本续接。

    mirror_visible：目标看得到这份工作目录里的会话状态镜像（同一份目录，或镜像已随文件搬过去）。
    这时先问源节点哪些会话的镜像与原生文件一致，这些不用再搬，直接算带到了：目标节点下一轮
    开始前会从镜像恢复。
```

函数体里（`copied` 是函数开头已有的集合；出错时函数末尾照旧返回它），把

```python
            pings = [await call_agent(relay, cipher, "ping") for relay in (source, target)]
            if any(ping.get(SESSION_CAPABILITY[provider]) != 1 for ping in pings):
                return set()
            listing = await call_agent(
                source,
                cipher,
                "session-export",
                {
                    "working_dir": source_dir,
                    "bot_id": str(bot.id),
                    "sessions": [str(row.relay_session_id) for row in rows],
```

改成：

```python
            pings = [await call_agent(relay, cipher, "ping") for relay in (source, target)]
            wanted = [str(row.relay_session_id) for row in rows]
            if mirror_visible and all(ping.get("session_mirror") == 1 for ping in pings):
                try:
                    status = await call_agent(
                        source,
                        cipher,
                        "session-mirror-status",
                        {"working_dir": source_dir, "bot_id": str(bot.id), "sessions": wanted},
                    )
                except AgentError as exc:
                    # 问不到就照旧逐个搬。
                    log.warning("session_mirror_status_failed", bot_id=str(bot.id), code=exc.code)
                else:
                    current = {sid for sid in status.get("current") or [] if sid in wanted}
                    copied |= {uuid.UUID(sid) for sid in current}
                    wanted = [sid for sid in wanted if sid not in current]
            if not wanted or any(ping.get(SESSION_CAPABILITY[provider]) != 1 for ping in pings):
                return copied
            listing = await call_agent(
                source,
                cipher,
                "session-export",
                {
                    "working_dir": source_dir,
                    "bot_id": str(bot.id),
                    "sessions": wanted,
```

- [ ] **Step 6: 换运行时流程里接上**

`prepare_switch`。把

```python
            bot.workspace_phase = "共享存储，跳过文件复制" if shared else "准备目标工作文件"
            await session.commit()  # Snapshot survives subsequent transfer failure.
```

改成：

```python
            bot.workspace_phase = "共享存储，跳过文件复制" if shared else "准备目标工作文件"
            await session.commit()  # Snapshot survives subsequent transfer failure.
            # 会话状态镜像开着时，目标看得到镜像（同一份目录，或镜像随文件搬了过去）的会话
            # 不用逐个搬。
            mirroring = await state_mirror.enabled(session)
            mirror_visible = mirroring and (same_directory or shared)
```

把

```python
            elif old:
                await copy_files(
                    bot,
                    old,
                    target,
                    directory,
                    cipher,
                    operation_id,
                    occupied=occupied,
                    capability=capability,
                )
```

改成：

```python
            elif old:
                mirror_visible = await copy_files(
                    bot,
                    old,
                    target,
                    directory,
                    cipher,
                    operation_id,
                    occupied=occupied,
                    capability=capability,
                    with_state=mirroring,
                )
```

把

```python
                carried = await copy_sessions(
                    session, bot, old, target, bot.working_dir, directory, cipher, report
                )
```

改成：

```python
                carried = await copy_sessions(
                    session,
                    bot,
                    old,
                    target,
                    bot.working_dir,
                    directory,
                    cipher,
                    report,
                    mirror_visible=mirror_visible,
                )
```

- [ ] **Step 7: 跑测试确认通过，并跑回归**

Run: `uv run pytest tests/api/test_workspace_migration.py tests/integration/test_switch_jobs.py tests/integration/test_rate_limit_switch.py tests/api/test_bots_extra.py tests/api/test_memory_transfer.py -q`
Expected: 全部 PASS，不需要改任何已有断言。其中 `test_ordinary_cross_node_switch_keeps_its_node_command_sequence` 和 `test_cross_node_copy_ships_one_pack_when_both_runtimes_support_it` 钉住开关关着时发给节点的命令序列没有变。

- [ ] **Step 8: 静态检查**

Run: `uv run ruff check coreman tests/api/test_workspace_migration.py && uv run ruff format --check coreman tests/api/test_workspace_migration.py && uv run mypy coreman`

- [ ] **Step 9: Commit**

```bash
git add coreman/core/bots/workspace_transfer.py tests/api/test_workspace_migration.py
# 标题：feat(runtime): 换运行时带上会话状态镜像，镜像与原生文件一致的会话不再逐个搬
git commit -F <提交信息文件>
```

---

### Task 8: 文档、更新日志、静态检查

**Files:**
- Modify: `docs/features/runtime-auto-switch.md`（文件末尾加一节）
- Modify: `runtime_daemon/README.md`（「config.json 里的可选键」那张表）
- Modify: `CHANGELOG.md`（`## [Unreleased]` → `### Added` 的最前面）

**Interfaces:**
- Consumes: 前七个任务的全部名字（设置项、能力位、目录、节点配置键、日志行、迁移编号）。文档里的迁移编号写任务 6 实际用的那个。

- [ ] **Step 1: 功能说明**

在 `docs/features/runtime-auto-switch.md` 末尾追加下面这一节（把 `NNNN` 换成任务 6 实际的迁移编号）：

````markdown

## 会话状态跟着工作目录（第 3a 期）

换运行时最容易丢的是对话上下文：会话的原生记录存在每台节点自己的目录里，换机时要经平台一块一块搬，搬不动（单个会话超过 256MB、超时）就悄悄退回「把最近的对话当文字带过去」。这一期让会话的原生记录在员工的工作目录里留一份副本，目录到哪，会话就能在哪接着聊。

**默认关闭。** 这套做法依赖三件还没有在真机上验证过的事（见下面「打开之前要验证的三件事」），所以由一个开关控制，默认 `off`。关着的时候没有任何变化：平台发给节点的请求和换机命令里没有新字段，节点不建目录、不多做任何事。

这一期还**没有**做「同一份目录只改绑定、不隔离不等待」，那是下一期；这一期换运行时的流程（隔离、等当前一轮、搬文件）不变，变的只是会话怎么带过去。

### 开关

- 平台设置 `session_state_mirror`：`off`（默认）或 `on`。用 `coreman settings set session_state_mirror=on`，或 `PUT /api/admin/settings`（平台管理员）。设置页暂时没有这一项。
- 只对声明了 `state_mirror_v1` 的节点生效，也就是升级到带这项能力的运行时版本的节点；没升级的节点照旧。
- 想让某台已升级的节点先不参与（分批上线，或它的盘很慢）：在这台节点的 `config.json` 里加 `"state_mirror": false` 后重启服务，它就不再声明这项能力。
- 个人助理不镜像（它的目录在沙箱里）；Antigravity 的会话不镜像（它的会话本来就不随换机迁移，换运行时仍是文字续接）。

### 镜像放在哪、里面有什么

`<工作目录>/.coreman-state/<后端>/<relay 会话 id>/`：

| 内容 | 说明 |
|---|---|
| `files/` | 原生文件的副本。Claude：对话记录与子代理记录；Codex：这个会话的 rollout 与它绑定的 thread；OpenCode：会话绑定和一份导出（`opencode export` 的结果）。另有驱动存的用量基线 |
| `manifest.json` | 最近一次完整镜像的清单：每个文件的字节数、是哪个实例写的。恢复只认清单里的字节数 |
| `turn.open` | 这个会话有一轮开始了、镜像还没落好时才有。别的实例看到它，就知道清单可能比实际的会话旧 |

员工自己读得到这个目录，也就读得到自己的会话记录（方案里确认过的取舍）。目录自带忽略规则，不会被提交进员工的仓库；新建工作目录的默认 `.gitignore` 也排除了它。员工把它删了（例如 `git clean -x`）没有关系，下一轮结束会从本机重新镜像。文件管理里看不到它。

### 什么时候镜像，什么时候恢复

- **每轮结束后镜像**（成功、失败、撞限、被停下都算），在回复发完之后做，不影响回复速度；出错只在节点的 `runtime.log` 里记一行。对话记录只追加，所以每次只补新增的字节。每次镜像记一行 `state mirror mirrored: provider=… session=… seconds=…`。
- **每轮开始前检查一次**：本机没有这个会话的原生文件、或比镜像短，就先从镜像恢复，再照常原生续聊。恢复了会记一行 `state mirror restored: …`。平时这一步只是读一个小文件。
- 镜像没做成（节点重启、超时、盘满）时不会悄悄用旧状态冒充：别的实例开轮前看到 `turn.open` 会先等几秒；一直等不到、本机又什么都没有时，改用平台带的文字续接开新会话（记一行 `state mirror stale: …`）。
- Claude 的后台任务在主回合结束后继续写的内容，要到这个会话下一轮结束才进镜像。

### 换运行时的变化（开关开着时）

- **换到另一份存储（复制当前文件）**：`.coreman-state/` 随工作目录一起到目标节点（两端节点都要升级）。镜像与原生文件一致的会话不再经平台逐个搬，目标节点下一轮开始前自己恢复。
- **换到共享盘上的另一台**：镜像本来就在同一份目录里，同样不再逐个搬。
- 镜像不完整或比原生文件旧的会话（比如有后台任务还在写）照旧逐个搬；镜像会让整次迁移超过文件数或大小上限时，这次换机不带镜像，全部照旧逐个搬。也就是说最差和今天一样。
- 换机带不走原生会话时的文字续接仍然是最后一道保险。

### 上限与清理

- 一个会话的原生文件超过 1 GiB 就不镜像，并删掉它已有的镜像，`runtime.log` 里记一行 `state mirror oversized: …`。上限在节点 `config.json` 的 `state_mirror_max_bytes`（字节数），改完重启服务。
- 一次镜像最多做 60 秒，没做完的下一轮接着补（日志里是 `state mirror failed: … Expired`）。一台节点同一时刻只做一个镜像。
- 闲置超过会话有效期（设置 `session_ttl_hours`，默认 72 小时）的镜像会被删掉；这件事搭在镜像之后做，每个工作目录每小时最多一次。
- 把开关关掉以后，已有的镜像不会自动删除，也不会再更新。要清就删掉各工作目录下的 `.coreman-state/`。

### 打开之前要验证的三件事

这三件事只能在真机上看。先只让一对节点参与：只升级这两台，或在其它已升级的节点上加 `"state_mirror": false`；再把开关设为 `on`，用一位测试员工做下面的检查。节点的日志在它的数据目录里：守护进程是 `runtime.log`，驱动是 `claude.log`、`codex.log`。

1. **恢复出来的会话能原生续聊（Codex 与 Claude 各做一遍）。**
   - 在节点 A 上和测试员工聊两轮，让它记住一个只在对话里出现过的词。确认 A 上 `<工作目录>/.coreman-state/<后端>/<会话>/manifest.json` 存在、旁边没有 `turn.open`。
   - 把员工换到节点 B（共享盘，或「复制当前文件」）。
   - 在 B 上问它那个词。要同时满足：答得出；B 的 `runtime.log` 有 `state mirror restored`；Codex 的 `codex.log` 有 `Resuming codex thread_id=…`，且之后**没有** `resumed thread has no rollout`；Claude 的 `claude.log` 里**没有** `Resume session not found`。光看答得出不够：续不上时平台带的文字续接也能让它答出来。
2. **两台节点上工作目录的路径不同时也能续聊。** 让 B 的项目主目录与 A 不同，用「复制当前文件」换过去，重复第 1 条的检查，Codex 与 Claude 各一遍。
3. **大会话的镜像开销。** 找一个原生记录有几百 MB 的会话（或在测试节点上造一个），聊几轮，看 `runtime.log` 里连续几行 `state mirror mirrored … seconds=`：第一次是整份拷贝，可能要分几轮才补完（中间会有 `Expired`）；补完之后每轮应当在一秒以内。如果一直补不完，或每轮都要好几秒，这台节点（或它的盘）先不要参与。

三件事都通过，再让其余节点参与。任何一件不通过，把开关改回 `off`：平台立刻不再向节点要镜像，换运行时回到原来的做法。

### 升级说明

- 需要升级运行时节点；没升级的节点一切照旧。平台和节点谁先升级都可以。
- 数据库迁移 `NNNN`：`chat_sessions.mirrored_session_id`，只加一列，上一个版本可以和它并存。这一列记的是「节点确认过最近一轮会做镜像」的会话，这一期没有功能读它，是给下一期用的。
- 开关关着时不改变任何人看到的内容，也不改变发给节点的任何请求。

### 已知局限

- 镜像在回复之后才做，所以平台记下的「这个会话有镜像」只代表节点答应了会做；真没做成时由节点在恢复前认出来，退回文字续接。
- OpenCode 的会话在它自己的数据库里，开着开关时每轮结束要多跑一次 `opencode export`。
- 开发模式 worktree 里的文件本身仍然不随换机复制（那是后面一期的事）；它的 Claude 对话记录在镜像里，会随目录走。
````

- [ ] **Step 2: 节点配置键**

`runtime_daemon/README.md` 的「config.json 里的可选键」表格里，在以 `dev_preview` 开头的那一行之前加两行：

```markdown
| `state_mirror` | 设为 `false` 时本节点不声明 `state_mirror_v1`，平台就不会让它镜像会话状态（见 `docs/features/runtime-auto-switch.md`「会话状态跟着工作目录」）；不写等于参与 |
| `state_mirror_max_bytes` | 一个会话的原生文件超过这么多字节就不镜像，默认 1073741824（1 GiB） |
```

- [ ] **Step 3: 更新日志**

`CHANGELOG.md`，在 `## [Unreleased]` 下 `### Added` 的第一条之前加三条（把 `NNNN` 换成实际的迁移编号）：

```markdown
- Session state mirror, off by default (needs runtime nodes upgraded; nodes declare `state_mirror_v1`). With the platform setting `session_state_mirror` set to `on` (`off` by default; `coreman settings set session_state_mirror=on` or `PUT /api/admin/settings`, no control on the settings page yet), a runtime node keeps a copy of each relay session's native files in the employee's working directory, under `.coreman-state/<backend>/<relay session>/`: Claude conversation and sub-agent records, the Codex rollout with its thread binding, an exported OpenCode session, and the driver's usage baseline. The copy is updated after every turn (success, failure, limit hit or stop), after the reply has been sent, appending only the new bytes; before a turn the node restores the session from it when the local files are missing or shorter. A mirror that could not be completed is recognised (`turn.open`) and the node falls back to the platform's text continuation instead of resuming older state. Antigravity sessions and personal assistants are never mirrored. With the setting off nothing changes: requests carry no new field and nodes create no files. The three things to verify by hand on one node pair before turning it on are listed in `docs/features/runtime-auto-switch.md`.
- Runtime switch with the session state mirror on: `.coreman-state/` travels with the working directory when files are copied to another node (both nodes report `workspace_state` in `ping`), and sessions whose mirror matches the native files (`session-mirror-status`, nodes reporting `session_mirror`) are no longer copied one by one through the platform, on shared storage as well. Sessions without a current mirror are copied as before; when the mirror would push the transfer over its file or size limit it is left behind and all sessions are copied as before. New node settings in `config.json`: `state_mirror` (`false` keeps a node out) and `state_mirror_max_bytes` (default 1 GiB per session). Mirrors idle longer than `session_ttl_hours` are removed.
- `chat_sessions.mirrored_session_id` (migration `NNNN`, additive) records the relay session whose latest turn the node acknowledged it would mirror; nothing reads it yet.
```

- [ ] **Step 4: 自查公开仓库约束**

Run: `git diff -U0 -- docs CHANGELOG.md runtime_daemon/README.md | grep '^+'`
Expected: 通读输出的新增文字，里面不能有本机绝对路径、公司名、内部域名、机器名或员工名、真实账号、IP 地址。

- [ ] **Step 5: 全部改动的静态检查**

Run: `uv run ruff check runtime_daemon coreman migrations tests && uv run ruff format --check runtime_daemon coreman migrations tests && uv run mypy coreman`
Expected: 全部通过。Go 驱动没有改动，不用跑 Go 的检查；前端没有改动。不跑全量 pytest（CI 会跑）。

- [ ] **Step 6: 把本期的测试文件再跑一遍**

Run: `uv run pytest tests/unit/test_runtime_state_mirror.py tests/unit/test_runtime_daemon_state_mirror.py tests/unit/test_runtime_state_transfer.py tests/unit/test_runtime_daemon_health.py tests/unit/test_sse_parser.py tests/unit/test_settings_schema.py tests/integration/test_state_mirror_platform.py tests/api/test_settings.py tests/api/test_workspace_migration.py -q`
Expected: 全部 PASS。

- [ ] **Step 7: Commit**

```bash
git add docs/features/runtime-auto-switch.md runtime_daemon/README.md CHANGELOG.md
# 标题：docs: 会话状态镜像（第 3a 期）的说明、节点配置键与更新日志
git commit -F <提交信息文件>
```

不 push，不开 PR。
