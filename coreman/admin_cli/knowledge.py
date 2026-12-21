"""调度员知识库（平台管理员）：设置、运行记录、群与黑名单、条目与清除。

立即运行一次（`knowledge run`）要直连数据库，只能在服务器上跑，注册在 coreman.cli。
"""

from __future__ import annotations

import argparse
from datetime import datetime
from typing import Any

from coreman.admin_cli import output
from coreman.admin_cli.base import add_yes, group, leaf, require_yes
from coreman.admin_cli.client import AdminClient, CliError
from coreman.core.db.models import KNOWLEDGE_ITEM_STATUSES, KNOWLEDGE_KINDS, KNOWLEDGE_SOURCES

KB = "/api/admin/knowledge"
PLATFORMS = ("feishu", "wecom")


def register(sub: Any) -> Any:
    """注册 `knowledge` 命令组，返回子命令表，供 coreman.cli 再挂上只能在服务器上跑的 `run`。"""
    ops = group(sub, "knowledge", "调度员知识库（平台管理员）")
    leaf(ops, "status", "查看设置、条目计数和最近几次运行", status)
    p = leaf(ops, "set", "指定承接员工、开关和运行时间（只改给出的项）", set_settings)
    p.add_argument("--bot", help="承接知识库的 AI 员工标识（必须是调度员）")
    toggle = p.add_mutually_exclusive_group()
    toggle.add_argument("--enable", action="store_true", help="开启每天自动运行")
    toggle.add_argument("--disable", action="store_true", help="关闭每天自动运行")
    p.add_argument("--hour", type=int, help="每天几点开始（0-23）")
    p.add_argument("--timezone", help="上面这个钟点的时区，如 Asia/Shanghai")
    p.add_argument("--quota-7d", type=int, help="7 天额度用到百分之几就不再用")
    p.add_argument("--quota-5h", type=int, help="5 小时额度用到百分之几就不再用")
    p.add_argument(
        "--review",
        choices=("daily", "weekly", "off"),
        help="审阅通知多久发一次：每次运行后、每周汇总，或不发",
    )
    p.add_argument(
        "--review-only-me",
        action=argparse.BooleanOptionalAction,
        help="知识库通知仅发给本人，--no-review-only-me 恢复默认范围（仅平台管理员）",
    )
    p.add_argument(
        "--keywords", help="敏感群名关键词，逗号分隔，空字符串为清空；群名带其中一个就不读这个群"
    )
    p = leaf(ops, "runs", "查看运行记录（新的在前）", runs)
    p.add_argument("--limit", type=int, default=20, help="最多列出多少条（默认 20）")
    p = leaf(ops, "chats", "列出见过的群：在读的、自动跳过的（带原因）、黑名单里的", list_chats)
    p.add_argument(
        "--state",
        choices=("scanning", "skipped", "manual"),
        help="只看在读的、自动跳过的或黑名单里的",
    )
    p = leaf(ops, "exclude", "把一个群加进黑名单，并清除已经从它抽出来的条目", exclude)
    chat_args(p)
    add_yes(p)
    chat_args(leaf(ops, "include", "把一个群移出黑名单；从今天之后的对话读起", include))
    p = leaf(ops, "items", "列出条目（新的在前）", items)
    p.add_argument("--source", choices=KNOWLEDGE_SOURCES, help="按来源筛选")
    p.add_argument("--kind", choices=KNOWLEDGE_KINDS, help="按类别筛选")
    p.add_argument("--status", choices=KNOWLEDGE_ITEM_STATUSES, help="按状态筛选")
    p.add_argument("--search", metavar="关键词", help="主题或正文包含；写 K-123 按编号查")
    p.add_argument("--limit", type=int, default=50, help="最多列出多少条（默认 50）")
    p = leaf(ops, "purge", "清除指定条目；Wiki 里的内容由后台几分钟内去掉", purge)
    p.add_argument("items", nargs="+", metavar="K-编号", help="条目编号，如 K-123")
    add_yes(p)
    return ops


def chat_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("chat_id", help="群的标识（见 chats 的输出）")
    p.add_argument("--platform", default="feishu", choices=PLATFORMS)


async def status(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(KB)
    if args.json:
        output.dump(data)
        return 0
    output.fields(
        data,
        [
            ("每天自动运行", "enabled"),
            ("承接员工", "bot_key"),
            ("承接员工问题", "bot_problem"),
            ("运行时间", lambda d: f"{d['schedule']['hour']} 点（{d['schedule']['timezone']}）"),
            ("额度上限", "quota"),
            ("审阅通知", "review"),
            ("敏感群名关键词", "sensitive_keywords"),
            ("等待冷启动", "cold_start"),
            ("等待清除", "purge_pending"),
            ("条目计数", "items"),
            ("可承接的调度员", lambda d: [row["bot_key"] for row in d["candidates"]]),
        ],
    )
    print()
    print_runs(data["runs"])
    return 0


async def set_settings(c: AdminClient, args: argparse.Namespace) -> int:
    body: dict[str, Any] = {
        key: value
        for key, value in (
            ("bot_key", args.bot),
            ("hour", args.hour),
            ("timezone", args.timezone),
            ("quota_7d", args.quota_7d),
            ("quota_5h", args.quota_5h),
            ("review", args.review),
            ("review_only_me", args.review_only_me),
        )
        if value is not None
    }
    if args.enable or args.disable:
        body["enabled"] = bool(args.enable)
    if args.keywords is not None:
        body["sensitive_keywords"] = [w.strip() for w in args.keywords.split(",") if w.strip()]
    if not body:
        raise CliError("没有要修改的项")
    data = await c.request("PUT", f"{KB}/settings", body=body)
    if args.json:
        output.dump(data)
    else:
        print("已更新知识库设置")
    return 0


PHASES = (
    ("collect", "读"),
    ("cleanup", "清"),
    ("extract", "抽"),
    ("compile", "编"),
    ("recheck", "核"),
    ("tidy", "整"),
)


def minutes(seconds: float) -> str:
    return f"{seconds / 60:.1f}m" if seconds >= 60 else f"{seconds:.0f}s"


def durations(row: dict[str, Any]) -> dict[str, Any]:
    """总耗时与各阶段耗时（运行记录里有分阶段计时时）。"""
    total = ""
    if row.get("started_at") and row.get("finished_at"):
        started = datetime.fromisoformat(row["started_at"])
        spent = (datetime.fromisoformat(row["finished_at"]) - started).total_seconds()
        total = minutes(spent)
    timings = (row.get("detail") or {}).get("timings") or {}
    phases = " ".join(
        f"{label}{minutes(timings[key])}" for key, label in PHASES if timings.get(key)
    )
    return {**row, "duration": total, "phases": phases}


def print_runs(rows: list[dict[str, Any]]) -> None:
    output.table(
        [durations(row) for row in rows],
        [
            ("id", "id"),
            ("方式", "mode"),
            ("结果", "status"),
            ("后端", "provider"),
            ("开始", "started_at"),
            ("批次", "batches"),
            ("抽取", "extracted"),
            ("丢弃", "dropped"),
            ("编译", "compiled"),
            ("耗时", "duration"),
            ("阶段", "phases"),
            ("错误", "error"),
        ],
        empty="（还没有运行过）",
    )


async def runs(c: AdminClient, args: argparse.Namespace) -> int:
    rows = (await c.get(f"{KB}/runs", page=1, per_page=args.limit))["items"]
    if args.json:
        output.dump(rows)
    else:
        print_runs(rows)
    return 0


async def list_chats(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.collect(f"{KB}/chats", state=args.state)
    if args.json:
        output.dump(rows)
        return 0
    output.table(
        rows,
        [
            ("平台", "platform"),
            ("群标识", "chat_id"),
            ("群名", "name"),
            ("状态", "state"),
            ("读到", "scan_from"),
            ("加入黑名单", "excluded_at"),
        ],
        empty="（没有见过的群）",
    )
    return 0


def chat_body(args: argparse.Namespace) -> dict[str, str]:
    return {"platform": args.platform, "chat_id": args.chat_id}


async def exclude(c: AdminClient, args: argparse.Namespace) -> int:
    require_yes(args, "加进黑名单会清除从这个群抽出的条目，")
    data = await c.request("POST", f"{KB}/chats/exclude", body=chat_body(args))
    if args.json:
        output.dump(data)
    else:
        print(f"已把 {args.chat_id} 加进黑名单，清除条目 {data['purged_items']} 条")
    return 0


async def include(c: AdminClient, args: argparse.Namespace) -> int:
    await c.request("POST", f"{KB}/chats/include", body=chat_body(args))
    if args.json:
        output.dump(None)
    else:
        print(f"已把 {args.chat_id} 移出黑名单，从今天之后的对话读起")
    return 0


async def items(c: AdminClient, args: argparse.Namespace) -> int:
    rows = (
        await c.get(
            f"{KB}/items",
            source_kind=args.source,
            kind=args.kind,
            status=args.status,
            q=args.search,
            page=1,
            per_page=args.limit,
        )
    )["items"]
    if args.json:
        output.dump(rows)
        return 0
    output.table(
        rows,
        [
            ("编号", lambda r: f"K-{r['id']}"),
            ("类别", "kind"),
            ("主题", "topic"),
            ("内容", "text"),
            ("来源", "source_kind"),
            ("状态", "status"),
            ("日期", "occurred_on"),
        ],
        empty="（没有条目）",
    )
    return 0


def item_ids(values: list[str]) -> list[int]:
    try:
        return [int(value.upper().removeprefix("K-")) for value in values]
    except ValueError:
        raise CliError("条目编号要写成 K-123 这样") from None


async def purge(c: AdminClient, args: argparse.Namespace) -> int:
    ids = item_ids(args.items)
    require_yes(args, "清除条目")
    data = await c.request("POST", f"{KB}/items/purge", body={"ids": ids})
    if args.json:
        output.dump(data)
    else:
        print(f"已清除 {data['purged_items']} 条；Wiki 里的内容由后台几分钟内去掉")
    return 0
