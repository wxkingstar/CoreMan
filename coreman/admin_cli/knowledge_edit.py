"""平台保管知识库之后的命令：换正本、和影子版对照、待处理、改句改页、历史与撤销。

都经管理接口执行；正本还在承接员工工作目录里时，改内容的命令会被接口拒绝。
"""

from __future__ import annotations

import argparse
from typing import Any

from coreman.admin_cli import output
from coreman.admin_cli.base import add_yes, leaf, require_yes
from coreman.admin_cli.client import AdminClient, CliError

KB = "/api/admin/knowledge"
EDITIONS = ("live", "shadow")
PLACES = {"platform": "平台", "workspace": "承接员工的工作目录"}
ACTIONS = {"edit": "改好", "confirm": "确认", "withdraw": "撤下", "restore": "放回"}


def register(ops: Any) -> None:
    p = leaf(ops, "compare", "影子版和现在这一份的对照，以及最近几晚的落句结果", compare)
    p = leaf(ops, "switch", "换正本：交给平台保管，或 30 天内退回工作目录", switch)
    p.add_argument("to", choices=tuple(PLACES))
    add_yes(p)
    p = leaf(ops, "todo", "等管理员定的句子，以及没处理的反馈、扣下的页有多少", todo)
    p.add_argument("--limit", type=int, default=50, help="最多列出多少条（默认 50）")
    p = leaf(ops, "sentences", "逐句列出一页，带编号和状态", sentences)
    p.add_argument("path", help="页面路径（见 pages 的输出）")
    add_edition(p)
    p = leaf(ops, "add-sentence", "在一页里写一句；编译不会改人写的句", add_sentence)
    p.add_argument("path", help="页面路径")
    p.add_argument("text", help="这句话")
    p.add_argument("--section", default="", help="放在哪个小节，不写放在页首")
    p = leaf(ops, "sentence", "改一句、确认、撤下，或把撤下和被取代的放回来", change_sentence)
    p.add_argument("path", help="页面路径")
    p.add_argument("id", help="句子编号，如 S-12（见 sentences 的输出）")
    p.add_argument("action", choices=tuple(ACTIONS))
    p.add_argument("--text", help="改好的这句话（edit 时必填）")
    p.add_argument("--reason", default="", help="为什么改，记进历史")
    p = leaf(ops, "edit-page", "改一页的标题、说明，或把它并进另一页", edit_page)
    p.add_argument("path", help="页面路径")
    p.add_argument("--title", help="新标题")
    p.add_argument("--summary", help="一句话说明：什么时候该读这一页")
    p.add_argument("--merge-into", metavar="页面路径", help="并进哪一页；旧路径会指到那里")
    p = leaf(ops, "history", "改动历史（新的在前）", history)
    p.add_argument("path", nargs="?", help="只看这一页的")
    add_edition(p)
    p.add_argument("--limit", type=int, default=50, help="最多列出多少条（默认 50）")
    p = leaf(ops, "undo", "撤销一处改动", undo)
    p.add_argument("id", type=int, help="改动编号（见 history 的输出）")


def add_edition(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--edition", choices=EDITIONS, default="live", help="现在这一份，或正在试跑的影子版"
    )


async def get_page(c: AdminClient, path: str, edition: str = "live") -> dict[str, Any]:
    params = {"path": path, "edition": edition}
    page: dict[str, Any] = await c.request("GET", f"{KB}/page", params=params)
    return page


def one_line(text: str | None) -> str:
    return " ".join((text or "").split())


async def compare(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{KB}/compare")
    if args.json:
        output.dump(data)
        return 0
    output.table(
        [{"name": name, **data[key]} for key, name in (("live", "现在"), ("shadow", "影子版"))],
        [
            ("", "name"),
            ("页", "pages"),
            ("现行句", "current"),
            ("待确认", "unconfirmed"),
            ("字数", "chars"),
        ],
    )
    for key, name in (("only_live", "只有现在有的页"), ("only_shadow", "只有影子版有的页")):
        if data[key]:
            print(f"\n{name}：{'、'.join(data[key])}")
    print()
    output.table(
        [
            {
                "at": run["at"],
                "error": run["error"],
                **{
                    key: sum(int(row.get(key) or 0) for row in run["results"])
                    for key in ("placed", "skipped", "failed", "downgraded")
                },
            }
            for run in data["runs"]
        ],
        [
            ("运行", "at"),
            ("落句", "placed"),
            ("跳过", "skipped"),
            ("没落下", "failed"),
            ("降为待确认", "downgraded"),
            ("错误", "error"),
        ],
        empty="（影子版还没有跑过）",
    )
    return 0


async def switch(c: AdminClient, args: argparse.Namespace) -> int:
    require_yes(args, f"把知识库的正本换到{PLACES[args.to]}")
    data = await c.request("POST", f"{KB}/source", body={"to": args.to})
    if args.json:
        output.dump(data)
    else:
        print(f"知识库的正本现在在{PLACES[data['source']]}")
    return 0


async def todo(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.get(f"{KB}/todo", page=1, per_page=args.limit)
    if args.json:
        output.dump(data)
        return 0
    print(
        f"待确认 {data['total']} 句，没处理的反馈 {data['feedback']} 条，扣下的页 {data['held']} 页"
    )
    print()
    output.table(
        data["items"],
        [
            ("编号", lambda r: f"S-{r['id']}"),
            ("页面", "page"),
            ("内容", lambda r: one_line(r["text"])),
            ("来源", "sources"),
            ("和它不同的现行说法", lambda r: one_line((r["against"] or {}).get("text"))),
        ],
        empty="（没有待确认的句子）",
    )
    return 0


async def sentences(c: AdminClient, args: argparse.Namespace) -> int:
    rows = (await get_page(c, args.path, args.edition))["statements"]
    if args.json:
        output.dump(rows)
        return 0
    output.table(
        rows,
        [
            ("编号", lambda r: f"S-{r['id']}"),
            ("状态", "status"),
            ("谁写的", "origin"),
            ("小节", "section"),
            ("内容", lambda r: one_line(r["text"])),
        ],
        empty="（这一页还没有内容）",
    )
    return 0


async def add_sentence(c: AdminClient, args: argparse.Namespace) -> int:
    page = await get_page(c, args.path)
    data = await c.request(
        "POST",
        f"{KB}/pages/{page['id']}/statements",
        body={"version": page["version"], "section": args.section, "text": args.text},
    )
    if args.json:
        output.dump(data)
    else:
        print(f"已在 {page['path']} 写下 S-{data['id']}")
    return 0


async def change_sentence(c: AdminClient, args: argparse.Namespace) -> int:
    number = args.id.upper().removeprefix("S-")
    if not number.isdigit():
        raise CliError("句子编号要写成 S-12 这样")
    if (args.action == "edit") != (args.text is not None):
        raise CliError("--text 只和 edit 一起用，而且必须写")
    page = await get_page(c, args.path)
    if int(number) not in {row["id"] for row in page["statements"]}:
        raise CliError(f"{page['path']} 里没有 S-{number}")
    body = {"version": page["version"], "action": args.action, "reason": args.reason}
    if args.text is not None:
        body["text"] = args.text
    data = await c.request("PATCH", f"{KB}/statements/{number}", body=body)
    if args.json:
        output.dump(data)
    else:
        print(f"S-{data['id']} 已{ACTIONS[args.action]}")
    return 0


async def edit_page(c: AdminClient, args: argparse.Namespace) -> int:
    fields = {"title": args.title, "summary": args.summary, "merge_into": args.merge_into}
    body = {key: value for key, value in fields.items() if value is not None}
    if not body:
        raise CliError("没有要修改的项")
    page = await get_page(c, args.path)
    body["version"] = page["version"]
    data = await c.request("PATCH", f"{KB}/pages/{page['id']}", body=body)
    if args.json:
        output.dump(data)
    elif args.merge_into:
        print(f"{page['path']} 已并进 {data['path']}")
    else:
        print(f"已更新 {data['path']}")
    return 0


async def history(c: AdminClient, args: argparse.Namespace) -> int:
    params = {"edition": args.edition, "page": 1, "per_page": args.limit}
    if args.path:
        params["path"] = args.path
    rows = (await c.request("GET", f"{KB}/revisions", params=params))["items"]
    if args.json:
        output.dump(rows)
        return 0
    output.table(
        rows,
        [
            ("编号", "id"),
            ("时间", "created_at"),
            ("谁", lambda r: r["user"] or "编译"),
            ("改动", "action"),
            ("页面", "page"),
            ("句子", "statement"),
            ("原来", lambda r: one_line(r["before"])),
            ("现在", lambda r: one_line(r["after"])),
            ("原因", "reason"),
        ],
        empty="（还没有改动）",
    )
    return 0


async def undo(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.request("POST", f"{KB}/revisions/{args.id}/undo")
    if args.json:
        output.dump(data)
    else:
        print(f"已撤销改动 {args.id}，S-{data['id']} 回到之前的样子")
    return 0
