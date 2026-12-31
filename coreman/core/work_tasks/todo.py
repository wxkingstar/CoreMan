"""要人做的每一件事，用三句话说清：要你做什么、你点了之后会怎样、为什么找你。

卡片、任务页、每天的汇总和群里的提醒都用这里的同一句，不各写各的。合并、发布、验收、批准这些
由平台按卡上的内容写；普通问题用问的员工写的（ask_human 的 `todo`、`then`），没写的按选项写。
"""

from __future__ import annotations

from typing import Any

from coreman.core.db.models import WorkTask
from coreman.core.work_tasks import merge_review
from coreman.core.work_tasks.service import ACCEPT, OWNER_KINDS, clip, plain_line, why_of

DO_MAX = 40
THEN_MAX = 40
SHOWN_MAX = 120
LABELS = {"todo": "要你做", "then": "你点了之后", "why": "为什么找你"}


def _first(ask: dict[str, Any]) -> str:
    options = ask.get("options") or []
    return str(options[0]["label"]) if options else ""


def his_own(ask: dict[str, Any]) -> bool:
    """派给他、要他自己动手做的事。"""
    return ask.get("kind") == ACCEPT and not ask.get("proposal")


def do_of(row: WorkTask, ask: dict[str, Any]) -> str:
    """要他做什么：一句话，看完就知道动哪只手。说不出比问题更多的返回空。"""
    label = _first(ask)
    if ask.get("notice"):
        return "看一眼就行，不用回复；要改的点「改一下」"
    if merge := ask.get("merge"):
        look = "看下面的 diff" if merge.get("light") else "看改了什么、哪些没测到"
        return f"{look}，没问题就点「{label}」"
    if ask.get("release"):
        return f"看这次会发什么，没问题就点「{label}」"
    if ask.get("acceptance") is not None:
        checks = len(ask.get("checks") or [])
        look = f"照下面 {checks} 条打开看一遍" if checks else "照下面写的打开看一遍"
        if ask.get("again") and ask.get("changes"):
            look = f"你在 {ask['again']} 看过，这次只看变了的：{look}"
        return f"{look}，都对就点「{label}」，不对的写哪里不对"
    if items := ask.get("items"):
        return f"下面 {len(items)} 条逐条选好，点「{label}」；没改的按推荐"
    if ask.get("proposal") or ask.get("kind") == "approve":
        return f"看下面要做什么，同意就点「{label}」"
    if ask.get("kind") == "review":
        return "看交付的结果，可以就点「通过」，不行就点「退回」并写哪里不行"
    if steps := (ask.get("steps") or {}).get("todo"):
        return clip(plain_line(str(steps)), SHOWN_MAX)
    if his_own(ask):
        first = next((line for line in (row.brief or "").splitlines() if line.strip()), "")
        return clip(plain_line(row.summary or first), SHOWN_MAX)
    if ask.get("todo"):
        return str(ask["todo"])
    if ask.get("kind") == "question" or ask.get("choices"):
        return "从下面选一个，都不合适就写你的想法" if label else "把你的答复写在下面"
    return ""


def then_of(ask: dict[str, Any]) -> str:
    """点了之后会怎样。"""
    if ask.get("notice"):
        return ""
    if merge := ask.get("merge"):
        return _after_merge(merge_review.each(merge))
    if release := ask.get("release"):
        cards = merge_review.each(release)
        if not all(card.get("workflow") for card in cards):
            return ""
        if len(cards) > 1:
            return "平台以你的身份依次发布，跟到都发布完成"
        return f"平台以你的身份发布到 {env_name(cards[0])}，跟到发布完成"
    if ask.get("acceptance") is not None:
        return "通过了就接着合并、上线；写了问题的先去改，改好再请你看"
    if ask.get("items"):
        return "AI 员工按你选的接着做"
    if proposal := ask.get("proposal"):
        return f"{proposal['bot_name']}以你的身份照这个方案去做，做完告诉你结果"
    if ask.get("kind") == "approve":
        return "AI 员工接着做，做完告诉你结果"
    if his_own(ask):
        return why_of(ask).removeprefix("做完点「已完成」，")
    return str(ask.get("then") or "")


def why(ask: dict[str, Any]) -> str:
    """为什么找他；派给他做的事里那句写的是做完之后怎样，算在 `then_of` 里。"""
    return "" if his_own(ask) else why_of(ask)


def lines(row: WorkTask, ask: dict[str, Any]) -> list[tuple[str, str]]:
    """卡片开头的几句：（说的是什么，内容）。要他自己安排给谁的（退回、没人接）照原来的说明写。"""
    said = {"todo": do_of(row, ask), "then": then_of(ask), "why": why(ask)}
    if ask.get("kind") in OWNER_KINDS:
        return []
    return [(key, text) for key, text in said.items() if text]


def env_name(release: dict[str, Any]) -> str:
    """要发的环境；登记的最后一个写明是正式环境。"""
    return f"{release['env']}" + ("（正式环境）" if release.get("last") else "")


def _after_merge(cards: list[dict[str, Any]]) -> str:
    if len(cards) > 1:
        return f"平台以你的身份{_in_order(cards)}"
    merge = cards[0]
    if into := merge.get("into"):
        return f"平台以你的身份合进 {into}，不是主干：合并后不会上线"
    release = merge.get("release")
    if not release:
        return "平台以你的身份合并，不发布" if merge.get("held") else "平台以你的身份合并"
    then = ("上线到" if release.get("last") else "发布到") + f" {env_name(release)}"
    if release.get("verify"):
        return (
            f"平台以你的身份合并，构建好先由 AI 员工在测试环境复测，通过了就{then}"
            "；没通过、没等到结论的不上线，会告诉你"
        )
    return f"平台以你的身份合并，构建好就{then}"


def _in_order(cards: list[dict[str, Any]]) -> str:
    """几个 PR 点了同意之后怎么做：同一个仓库的只发布一次。"""
    targets: dict[str, dict[str, None]] = {}
    live = tested = False
    only: list[str] = []
    for card, name in zip(cards, merge_review.names(cards), strict=True):
        if release := card.get("release"):
            live = live or bool(release.get("last"))
            tested = tested or bool(release.get("verify"))
            targets.setdefault(env_name(release), {})[merge_review.repo_name(card)] = None
        else:
            only.append(name)
    line = "按这个顺序合并（等每个都能合并了才开始）"
    if not targets:
        return line
    where = (
        f"到 {next(iter(targets))}"
        if len(targets) == 1 and not only
        else "：" + "，".join(f"{'、'.join(repos)} 到 {env}" for env, repos in targets.items())
    )
    word = ("依次" if sum(map(len, targets.values())) > 1 else "一起") + (
        "上线" if live else "发布"
    )
    after = "，都合并、构建好后" + ("先由 AI 员工在测试环境复测，都通过了" if tested else "")
    return f"{line}{after}{word}{where}" + (f"；{'、'.join(only)} 只合并" if only else "")
