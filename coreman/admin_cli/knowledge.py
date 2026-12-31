"""调度员知识库（平台管理员）：设置、运行记录、群与黑名单、条目与清除。

立即运行一次（`knowledge run`）要直连数据库，只能在服务器上跑，注册在 coreman.cli。
"""

from __future__ import annotations

import argparse
from datetime import datetime
from typing import Any

from coreman.admin_cli import knowledge_edit, output
from coreman.admin_cli.base import add_yes, group, leaf, require_yes
from coreman.admin_cli.client import AdminClient, CliError
from coreman.core.db.models import (
    KNOWLEDGE_FEEDBACK_STATUSES,
    KNOWLEDGE_ITEM_STATUSES,
    KNOWLEDGE_KINDS,
    KNOWLEDGE_SOURCES,
    KNOWLEDGE_TOPICS,
    KNOWLEDGE_VISIBILITIES,
)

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
    p.add_argument(
        "--readers",
        choices=("off", "selected", "all"),
        help="哪些 AI 员工能查知识库：都不能、只有 --reader-bots 指定的、全部",
    )
    p.add_argument("--reader-bots", help="能查知识库的 AI 员工标识，逗号分隔，整份替换")
    p.add_argument(
        "--reader-topics",
        help=f"AI 员工能查的主题，逗号分隔（{'、'.join(KNOWLEDGE_TOPICS)}）；空字符串为全部",
    )
    p.add_argument(
        "--members-can-browse",
        action=argparse.BooleanOptionalAction,
        help="全体成员可以在网页上浏览知识库、报错",
    )
    p.add_argument(
        "--shadow",
        action=argparse.BooleanOptionalAction,
        help="每晚另外编一份影子版对照，不影响大家看到的内容",
    )
    p = leaf(ops, "pages", "列出知识库的页面，或搜索正文", list_pages)
    p.add_argument("--topic", choices=KNOWLEDGE_TOPICS, help="按主题筛选")
    p.add_argument("--visibility", choices=KNOWLEDGE_VISIBILITIES, help="按可见状态筛选")
    p.add_argument("--search", metavar="关键词", help="标题或正文包含；写 K-123 按条目编号查")
    knowledge_edit.add_edition(p)
    p.add_argument("--limit", type=int, default=50, help="最多列出多少页（默认 50）")
    p = leaf(ops, "page", "看一页的内容；也可以隐藏或放开它", show_page)
    p.add_argument("path", help="页面路径（见 pages 的输出）")
    knowledge_edit.add_edition(p)
    toggle = p.add_mutually_exclusive_group()
    toggle.add_argument("--hidden", action="store_true", help="隐藏：AI 员工查不到，成员也看不到")
    toggle.add_argument(
        "--released", action="store_true", help="放开：标了敏感词的页看过没问题，允许查和看"
    )
    p = leaf(ops, "usage", "近 30 天 AI 员工查了多少次、最常查不到什么", usage)
    p = leaf(ops, "feedback", "列出 AI 员工和成员报的错（新的在前）", feedback)
    p.add_argument("--status", choices=KNOWLEDGE_FEEDBACK_STATUSES, help="按状态筛选")
    p.add_argument("--limit", type=int, default=50, help="最多列出多少条（默认 50）")
    p = leaf(ops, "handle", "把一条反馈记为处理过、不用处理，或重新打开", handle)
    p.add_argument("id", type=int, help="反馈编号（见 feedback 的输出）")
    p.add_argument("--status", choices=KNOWLEDGE_FEEDBACK_STATUSES, default="resolved")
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
    knowledge_edit.register(ops)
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
            ("能查的 AI 员工", lambda d: readers_text(d["readers"])),
            ("能查的主题", lambda d: d["readers"]["topics"] or "全部"),
            ("全体成员可浏览", lambda d: d["readers"]["members_can_browse"]),
            ("正本在", lambda d: knowledge_edit.PLACES[d["platform"]["source"]]),
            ("每晚编影子版", lambda d: d["platform"]["shadow"]),
            ("平台还没处理的条目", lambda d: d["platform"]["waiting"]),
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
            ("readers", args.readers),
            ("members_can_browse", args.members_can_browse),
            ("shadow", args.shadow),
        )
        if value is not None
    }
    if args.enable or args.disable:
        body["enabled"] = bool(args.enable)
    for key, given in (
        ("sensitive_keywords", args.keywords),
        ("reader_bots", args.reader_bots),
        ("reader_topics", args.reader_topics),
    ):
        if given is not None:
            body[key] = [w.strip() for w in given.split(",") if w.strip()]
    if not body:
        raise CliError("没有要修改的项")
    data = await c.request("PUT", f"{KB}/settings", body=body)
    if args.json:
        output.dump(data)
    else:
        print("已更新知识库设置")
    return 0


def readers_text(readers: dict[str, Any]) -> str:
    if readers["mode"] == "selected":
        return ", ".join(readers["bot_keys"])
    return {"off": "没有开放", "all": "全部"}[readers["mode"]]


async def list_pages(c: AdminClient, args: argparse.Namespace) -> int:
    rows = (
        await c.get(
            f"{KB}/pages",
            topic=args.topic,
            visibility=args.visibility,
            edition=args.edition,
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
            ("路径", "path"),
            ("标题", "title"),
            ("可见状态", "visibility"),
            ("敏感词", lambda r: [*r["held_for"], *r["mentions"]]),
            ("命中", lambda r: " / ".join(r["snippets"])),
        ],
        empty="（没有页面）",
    )
    return 0


async def show_page(c: AdminClient, args: argparse.Namespace) -> int:
    if (args.hidden or args.released) and args.edition != "live":
        raise CliError("影子版不给别人看，不用隐藏或放开")
    page = await knowledge_edit.get_page(c, args.path, args.edition)
    if args.hidden or args.released:
        path = f"{KB}/pages/{page['id']}/visibility"
        page = await c.request("POST", path, body={"hidden": args.hidden})
    if args.json:
        output.dump(page)
    elif args.hidden or args.released:
        print(f"{page['path']} 现在是 {page['visibility']}")
    else:
        print(page["content"])
    return 0


async def usage(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{KB}/usage")
    if args.json:
        output.dump(data)
        return 0
    print(
        f"近 30 天查了 {data['searches']} 次（{data['tasks']} 轮），"
        f"没查到 {data['missed']} 次，查到后打开看的 {data['opened']} 次"
    )
    print()
    output.table(data["bots"], [("AI 员工", "name"), ("次数", "count")])
    print()
    output.table(data["missed_queries"], [("没查到的说法", "query"), ("次数", "count")])
    return 0


async def feedback(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{KB}/feedback", status=args.status, page=1, per_page=args.limit)
    if args.json:
        output.dump(data)
        return 0
    output.table(
        data["items"],
        [
            ("编号", "id"),
            ("状态", "status"),
            ("谁报的", lambda row: row["bot"] or row["user"]),
            ("页面", lambda row: row["page"] or "（缺内容）"),
            ("问题", "problem"),
        ],
    )
    return 0


async def handle(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.request("POST", f"{KB}/feedback/{args.id}", body={"status": args.status})
    if args.json:
        output.dump(data)
    else:
        print(f"反馈 {args.id} 已记为 {args.status}")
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
