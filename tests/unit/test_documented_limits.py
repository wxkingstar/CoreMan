"""文档里写明的时长和上限：代码里的值与文档一致，平台与节点各写一份的也一致。

改这里的数值时，文档（与另一端）要一起改；行为本身由各功能自己的用例覆盖。
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from typing import Any

import pytest

from coreman.core.bots import workspace_env, workspace_transfer
from coreman.core.db.models import Bot, RelayServer
from coreman.core.errors import ApiError
from runtime_daemon import workspace as node_workspace

DOCS = Path(__file__).resolve().parents[2] / "docs"
SWITCH = "features/runtime-auto-switch.md"
CATALOG = "business-system-catalog.md"
CREDENTIALS = "features/personal-credentials.md"
MIB, GIB = 1024**2, 1024**3

# 模块（省略 coreman.core.）、常量、文档写的值、哪份文档、文档里的原话。
LIMITS: list[tuple[str, str, Any, str, str]] = [
    # 换运行时与自动切换
    ("bots.auto_switch", "PLAN_KEPT", 20, SWITCH, "当时排出的候选（前 20 个）"),
    ("bots.auto_switch_act", "TURN_BUDGET_SECONDS", 60, SWITCH, "会花最多 60 秒"),
    ("bots.auto_switch_act", "HERD_WINDOW", timedelta(minutes=10), SWITCH, "预留的是十分钟内"),
    ("bots.rebind", "PROBE_SECONDS", 20, SWITCH, "探测 20 秒内没有结果"),
    ("bots.workspace_transfer", "SWITCH_TIMEOUT", 25 * 60, SWITCH, "完整的时限（25 分钟）"),
    (
        "bots.workspace_transfer",
        "FENCE_WINDOW",
        timedelta(minutes=30),
        SWITCH,
        "隔离的期限也跟着往后延（30 分钟）",
    ),
    ("bots.workspace_transfer", "MAX_FILES", 50_000, SWITCH, "经平台中转 5 万个文件或 4G"),
    ("bots.workspace_transfer", "MAX_TOTAL", 4 * GIB, SWITCH, "经平台中转 5 万个文件或 4G"),
    (
        "bots.workspace_transfer",
        "DIRECT_MAX_FILES",
        200_000,
        SWITCH,
        "局域网直连 20 万个文件或 32G",
    ),
    ("bots.workspace_env", "DIRECT_MAX_TOTAL", 32 * GIB, SWITCH, "局域网直连 20 万个文件或 32G"),
    # 换底座后的接续摘要
    ("chat.handoff", "MAX_TURNS", 60, SWITCH, "最多取最近 60 轮"),
    ("chat.handoff", "TIMEOUT_SECONDS", 30, SWITCH, "整个请求最多等 30 秒"),
    ("chat.handoff", "BREAK_SECONDS", 5 * 60, SWITCH, "5 分钟内不再问它"),
    ("chat.handoff", "MAX_RESPONSE_BYTES", 1_000_000, SWITCH, "回答最多读 1 MB"),
    ("chat.session_carry", "MAX_TURNS", 20, SWITCH, "这个会话照旧带最近 20 轮原文"),
    # 群聊
    ("chat.decider", "TIMEOUT_SECONDS", 3, "feishu.md", "超时（3 秒）"),
    ("chat.dispatch", "LIMIT_SECONDS", 60, "feishu.md", "定时任务和凭证，最长 60 秒"),
    ("chat.group_history", "TIMEOUT_SECONDS", 5, "feishu.md", "10 分钟内不再试，最多等 5 秒"),
    ("chat.group_observe", "CONTEXT_LIMIT", 20, "feishu.md", "最近 30 分钟内的 20 条群消息"),
    (
        "chat.group_observe",
        "CONTEXT_WINDOW",
        timedelta(minutes=30),
        "feishu.md",
        "最近 30 分钟内的 20 条群消息",
    ),
    ("chat.solo_group", "TIMEOUT_SECONDS", 5, "feishu.md", "超时（5 秒）或报错都按普通群"),
    ("chat.solo_group", "CACHE_SECONDS", 3600, "feishu.md", "单人群记一小时"),
    (
        "chat.bot_collaboration",
        "TIMEOUT_SECONDS",
        1800,
        "features/feishu-bot-collaboration.md",
        "等待反馈的时长统一为 1800 秒",
    ),
    # 技能与凭证
    (
        "knowledge.local_install",
        "TOKEN_TTL",
        timedelta(minutes=30),
        "skills-management.md",
        "绑定本人和技能，30 分钟内有效",
    ),
    (
        "knowledge.mcp_pool",
        "CAPABILITY_TTL",
        12 * 3600,
        "skills-management.md",
        "签一个 12 小时有效",
    ),
    (
        "personal_credentials.policy",
        "REQUEST_TTL",
        timedelta(hours=1),
        CREDENTIALS,
        "表单 1 小时内有效",
    ),
    ("personal_credentials.policy", "MAX_VALUE", 4096, CREDENTIALS, "网页上限 4096"),
    # 业务系统
    ("systems_catalog.fetch", "TIMEOUT_SECONDS", 15, CATALOG, "超时 15 秒"),
    ("systems_catalog.loader", "MAX_NODES", 2_000_000, CATALOG, "节点（上限 200 万）"),
    ("systems_catalog.context", "PERMISSIONS_RETRY_SECONDS", 60, CATALOG, "60 秒后再试"),
    ("systems_catalog.proxy", "READ_TIMEOUT", 60, CATALOG, "读操作超时 60 秒"),
    ("systems_catalog.proxy", "CALL_TIMEOUT", 30, CATALOG, "写操作 30 秒"),
    ("systems_catalog.proxy", "MAX_RESPONSE_BYTES", 5 * MIB, CATALOG, "响应最多读 5 MiB"),
    ("systems_catalog.uploads", "UPLOAD_LIMIT", 30 * MIB, CATALOG, "单个文件不超过 30 MB"),
    ("systems_catalog.confirm", "MAX_ITEMS", 50, CATALOG, "每批最多 50 项"),
    ("systems_catalog.confirm", "MAX_VALUE", 500, CATALOG, "每个值最多 500 字符"),
    ("systems_catalog.confirm", "CARD_TEXT_MAX", 12_000, "tower-approval.md", "正文超过 12000 字"),
    (
        "systems_catalog.confirm",
        "KEEP",
        timedelta(hours=24),
        "tower-approval.md",
        "保留到第一次发卡后 24 小时",
    ),
    ("systems_catalog.batch", "PREVIEW_MAX", 50, CATALOG, "最多 50 项预览"),
]


@pytest.mark.parametrize(
    ("module", "name", "value", "page", "said"),
    LIMITS,
    ids=[f"{module}.{name}" for module, name, *_ in LIMITS],
)
def test_the_limit_is_the_one_the_docs_promise(
    module: str, name: str, value: Any, page: str, said: str
) -> None:
    assert getattr(import_module(f"coreman.core.{module}"), name) == value
    assert said in (DOCS / page).read_text(encoding="utf-8"), f"{page} 不再写着「{said}」"


def test_platform_and_node_agree_on_what_a_full_copy_may_carry() -> None:
    """两端各写了一份：不一致时，大目录换机要到员工停下来之后才被节点拒绝。"""
    ours = (
        workspace_transfer.MAX_FILES,
        workspace_transfer.MAX_TOTAL,
        workspace_transfer.DIRECT_MAX_FILES,
        workspace_env.DIRECT_MAX_TOTAL,
    )
    theirs = (
        node_workspace.MAX_FILES,
        node_workspace.MAX_TOTAL,
        node_workspace.DIRECT_MAX_FILES,
        node_workspace.DIRECT_MAX_TOTAL,
    )
    assert ours == theirs == (50_000, 4 * GIB, 200_000, 32 * GIB)


def test_the_early_copy_is_offered_half_of_what_the_route_may_carry() -> None:
    """预同步带的依赖目录合计不超过这条路上限的一半：中转 2G，直连 16G。"""
    sizes = {"small": 1 * GIB, "medium": 2 * GIB, "large": 12 * GIB, "huge": 20 * GIB}
    entries = tuple(
        workspace_env.Entry(path, "node", "npm", None, files=n, size=size)
        for n, (path, size) in enumerate(sizes.items(), 1)
    )
    plan = workspace_env.EnvPlan(entries, tuple(sizes), frozenset(), False)
    assert workspace_env.presync_carry(plan, direct=False) == ("small",)
    assert workspace_env.presync_carry(plan, direct=True) == ("small", "medium", "large")


@pytest.mark.parametrize(
    ("direct", "files", "refused"),
    [(False, 2, False), (False, 3, True), (True, 3, False), (True, 5, False), (True, 6, True)],
)
async def test_an_oversized_file_list_stops_before_the_target_is_touched(
    monkeypatch: pytest.MonkeyPatch, direct: bool, files: int, refused: bool
) -> None:
    """清单条数超过这条路的上限就停：目标节点一个文件也没收到；直连按放宽的那一档算。"""
    monkeypatch.setattr(workspace_transfer, "MAX_FILES", 2)
    monkeypatch.setattr(workspace_transfer, "DIRECT_MAX_FILES", 5)
    zone = {"zone": "z1", "address": "192.0.2.1:47801", "fingerprint": "a" * 64}
    ping = {"workspace_protocol": 1, "workspace_pack": 1, "workspace_replace": True}
    if direct:
        ping["workspace_direct"] = zone
    listed = [{"path": f"f{n}.txt", "size": 1, "hash": "0" * 64} for n in range(files)]
    source, target = (
        RelayServer(id=uuid.uuid4(), runtime_node_id=uuid.uuid4(), model_provider="claude")
        for _ in range(2)
    )
    received: list[str] = []

    async def node(relay: RelayServer, _cipher: object, operation: str, _payload: Any = None):
        if relay is target:
            received.append(operation)
        if operation == "ping":
            return ping
        return {"manifest": listed, "repos": []} if operation == "workspace-export" else {}

    async def pack(*args: Any, **_kwargs: Any) -> Any:
        received.append("pack")
        return args[5]

    monkeypatch.setattr(workspace_transfer, "call_agent", node)
    monkeypatch.setattr(workspace_transfer, "transfer_pack", pack)

    async def copy() -> None:
        await workspace_transfer.copy_files_once(
            Bot(id=uuid.uuid4(), bot_key="demo", name="demo", working_dir="/ws/demo"),
            source,
            target,
            "/ws/demo",
            None,
            uuid.uuid4(),
            occupied=False,
            capability=ping,
        )

    if not refused:
        await copy()
        assert received == ["workspace-import", "pack", "workspace-finish"]
        return
    with pytest.raises(ApiError, match="源文件清单无效"):
        await copy()
    assert received == []
