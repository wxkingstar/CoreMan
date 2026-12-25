"""一件事同时在等什么：读、存、去掉已经等到的。

`waiting_on` 既写「在等什么」，也写「有一轮在排队」「暂停了」「等额度恢复」。别的事叫醒一轮时，
原来在等的 CI（`ci`）、等的子任务（`codes`）、约好的时间（`wake_at`）、人还没答的卡（`ask`）
并没有等到，先收在 `kept` 里：这一轮排着、跑着，或者停在暂停、额度这些地方时，平台不按它们叫醒；
这一轮结束又没有另作安排，就原样摆回来（见 worker 的 `settle_turn`）。等到了一样就只去掉那一样。
停下等人批准、填凭证、点写操作的确认卡时也收在 `kept` 里：他办完之前别的有了结果也不叫醒，
那一轮说不清还在等他；他办完交回员工，再接着等。等审批、等人授权也一样收着。

在等审批（`kind` 是 approval）时被别的事叫起来一轮，登记的申请记在最外面的 `approval` 上：那一轮
没有另作安排就摆回来（见 `back`）；审批有了结果、到点复查的那一轮才把它去掉。

`events` 是用 `wait_for` 等的别的事（别的 PR 合并、别的任务有结果、某个环境发布，见 awaits）：
和只约了时间的一样写成 `task`、`codes` 为空。没有新的 `kind`，但旧进程不认得这个键：发布或回退期间它
改到这件任务（排一轮、暂停），`events` 就丢了，要重新登记；只等 `events` 的，旧的巡检还会在十来分钟
后当成「在等的都有结果了」叫起来一轮。所以新旧不要长时间一起跑，回退后看一下有没有要重新登记的。

同时等几个 PR 的 CI 时，第一个仍写在 `ci`，其余写在 `ci_more`：发布期间还在跑的旧进程只认 `ci`。
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from coreman.core.db.models import WorkTask
from coreman.core.work_tasks.service import (
    KEPT,
    STUCK_TEXT_MAX,
    SUMMARY_MAX,
    ask_to,
    clip,
    holds,
)

WAKE_ZONE = ZoneInfo("Asia/Shanghai")
# 停下来等人时发的卡：批准、处理、指定处理人。验收、接不接的卡不算，另排一轮就作废。
_CARDS = ("approve", "handle", "pick")
# 这几种 `waiting_on` 本身写的就是在等什么；其余（排队、暂停、等额度……），和停下等人时先放一边
# 的（见 aside），在等的收在 `kept` 里。
_WAITS = ("human", "task", "ci")
PARTS = ("codes", "wake_on", "wake_at", "ci", "ci_more", "events")
# 断了还没重来的几轮（见 turns）：写在 `waiting_on` 最外面，不是在等的事，不跟着收进 `kept`，
# 不然已经交出去的说明等摆回来时又会再交一遍。
_TURNS = "turns"
APPROVAL = "approval"
# 由人负责期间还替它看着的 `events`，放在 `delivery` 里。
HELD_EVENTS = "held_events"
# 平台替人合并完、交回牵头的员工时跟着说的一句。
AFTER_MERGE = "要等测试环境发布完再验证的，用 wait_for 的 events 登记 deployed，不要隔一会儿来看"


def card(row: WorkTask) -> bool:
    """AI 员工手里有一张人还没答的卡：换别的事叫它起来一轮，这张卡照样能点。"""
    ask = row.ask or {}
    return (
        row.assignee_bot_id is not None
        and row.status in ("waiting", "in_progress")
        and ask.get("kind") in _CARDS
        and bool(ask.get("to_user_id"))
    )


def closed_to_others(row: WorkTask) -> bool:
    """手里的卡让别的事叫不起它：等批准的要等他点，验收、确认这些另排一轮就作废。"""
    return bool(row.ask) and (holds(row) or not card(row))


def answered_by(row: WorkTask, user_id: Any) -> bool:
    """卡上问的人自己开口了：当他答了，卡收回。批准卡除外，只认点击（见 service.holds）。"""
    ask = row.ask or {}
    return card(row) and not ask.get("holds") and str(user_id) == ask["to_user_id"]


def cis(waiting: dict[str, Any]) -> list[dict[str, Any]]:
    """在等哪几个 PR 的 CI。"""
    return [dict(ci) for ci in (waiting.get("ci"), *(waiting.get("ci_more") or [])) if ci]


def with_cis(waiting: dict[str, Any], left: list[dict[str, Any]]) -> dict[str, Any]:
    out = {k: v for k, v in waiting.items() if k not in ("ci", "ci_more")}
    if left:
        out["ci"] = left[0]
    if len(left) > 1:
        out["ci_more"] = left[1:]
    return out


def events(waiting: dict[str, Any] | None) -> list[dict[str, Any]]:
    """在等哪几样别的事发生（见 awaits），收在 `kept` 里的也算。"""
    waiting = waiting or {}
    if _nested(waiting):
        waiting = waiting.get(KEPT) or {}
    return list(waiting.get("events") or [])


def only_events(row: WorkTask) -> bool:
    """停着等别的事发生（`events`），没在等子任务。写的虽然也是 `task`，有人来说话时要和等 CI 的一样
    先收着：这一轮照样能交付、报卡住、请人批准，不能当成「还在等子任务，这一轮只回答」。"""
    waiting = row.waiting_on or {}
    return (
        row.status == "waiting"
        and waiting.get("kind") == "task"
        and not waiting.get("codes")
        and bool(waiting.get("events"))
    )


def text(waiting: dict[str, Any]) -> str:
    """给人看的一句：等哪几件事、哪几个 PR 的 CI、别的什么事、到什么时候再看。"""
    codes, prs = waiting.get("codes") or [], cis(waiting)
    when = ""
    if waiting.get("wake_at"):
        at = datetime.fromisoformat(waiting["wake_at"]).astimezone(WAKE_ZONE)
        when = f"{at:%m-%d %H:%M}（北京时间）"
    if codes:
        said = f"等 {'、'.join(codes)} 的结果" + ("和 CI" if prs else "")
    elif prs:
        numbers = [f"#{ci.get('number')}" for ci in prs]
        said = f"等 PR {'、'.join(numbers)} 的 CI 结果"
    else:
        said = ""
    if others := [str(event["what"]) for event in waiting.get("events") or []]:
        said += ("；也在等 " if said else "等 ") + "、".join(others)
    if not said:
        return f"{when}再接着做"
    return clip(said + (f"，{when}再看" if when else ""), SUMMARY_MAX)


def _nested(waiting: dict[str, Any]) -> bool:
    return waiting.get("kind") not in _WAITS or KEPT in waiting


def shape(parts: dict[str, Any]) -> dict[str, Any]:
    """按还在等的几样写成一份 `waiting_on`；什么都不等返回空。"""
    out = {key: parts[key] for key in PARTS if parts.get(key)}
    if parts.get("kind") == "human":
        return {**{k: v for k, v in parts.items() if k not in PARTS}, **out}
    if out.get("codes") or out.get("wake_at") or out.get("events"):
        out = {"kind": "task", "codes": [], **out}
    elif out.get("ci"):
        out = {"kind": "ci", **{k: v for k, v in out.items() if k != "wake_on"}}
    else:
        return {}
    return {**out, "human_text": text(out)}


def current(row: WorkTask) -> dict[str, Any]:
    """这件事还在等什么（不管此刻是停着、排着队、在跑还是暂停了），写成 `waiting_on` 的样子。

    停下等人、但没有卡（例如等他在群里补一句）的，不算：谁叫起来一轮都由那一轮接着处理。
    """
    waiting = row.waiting_on or {}
    if _nested(waiting):
        waiting = waiting.get(KEPT) or {}
    if not card(row):
        return shape({k: v for k, v in waiting.items() if k != "kind"})
    if waiting.get("kind") != "human":
        waiting = {**waiting, "human_text": str((row.ask or {}).get("question") or "等人处理")}
    waiting = {k: v for k, v in waiting.items() if k != _TURNS}
    return shape({**waiting, "kind": "human", "user_id": str(ask_to(row))})


def keep(row: WorkTask, waiting: dict[str, Any]) -> dict[str, Any]:
    """改成 `waiting`（排队、暂停、等额度这些）时，带上还在等的。"""
    kept, asked = current(row), (row.waiting_on or {}).get(APPROVAL)
    if asked and waiting.get("kind") != APPROVAL:
        waiting = {**waiting, APPROVAL: asked}
    return {**waiting, KEPT: kept} if kept else waiting


def approval(row: WorkTask) -> dict[str, Any]:
    """登记过、还没等到结果的那张审批；没有返回空。"""
    return dict((row.waiting_on or {}).get(APPROVAL) or {})


def checking(row: WorkTask) -> None:
    """审批有了结果、到点复查：不再替它等，还没批它会重新登记；别的照旧。"""
    if approval(row):
        row.waiting_on = {k: v for k, v in (row.waiting_on or {}).items() if k != APPROVAL} or None


def back(row: WorkTask, left: dict[str, Any]) -> dict[str, Any]:
    """这一轮没有另作安排：接着等 `left`；之前在等审批的，仍以等审批为主。"""
    asked = approval(row)
    if not asked:
        return left
    said = clip(f"等审批：{asked.get('what') or ''}", STUCK_TEXT_MAX)
    waiting = {"kind": APPROVAL, "human_text": said, APPROVAL: asked}
    return {**waiting, KEPT: left} if left else waiting


def queue(row: WorkTask, name: str) -> None:
    """排上了一轮，等 `name` 开始：没答的卡、还在等的都留着。"""
    row.waiting_on = keep(row, {"kind": "queue", "human_text": f"排队等{name}开始"})
    row.ask = row.ask if card(row) else None
    row.status = "waiting"


def beside(left: dict[str, Any], waiting: dict[str, Any]) -> dict[str, Any]:
    """它没有另作安排、平台让它停下等人（没跑成、没交出去）：原来在等的 CI、约好的时间照旧算数。"""
    return {**{k: v for k, v in left.items() if k in PARTS}, **waiting}


def aside(left: dict[str, Any], waiting: dict[str, Any]) -> dict[str, Any]:
    """停下等人批准、填凭证、点确认卡这些：在等的先收着，他办完之前不叫醒，之后照旧等。"""
    rest = shape({k: v for k, v in left.items() if k in PARTS})
    return {**waiting, KEPT: rest} if rest else waiting


def stop_for(row: WorkTask, waiting: dict[str, Any]) -> None:
    """停下等人点确认卡、填表单（`waiting`）：在等的先收着（见 `aside`），登记过的审批也留着。"""
    asked = approval(row)
    row.waiting_on = aside(current(row), {**waiting, APPROVAL: asked} if asked else waiting)


def owe(row: WorkTask, code: str) -> None:
    """这件子任务有了结果、它却没说要等：和还在等的放在一起，轮到它时交回；其余的等齐还是有一件就叫，
    照旧。停在等批准、暂停、等额度这些地方的收进 `kept`，在等的那一样不动。"""
    waiting, parts = row.waiting_on or {}, _parts(row)
    parts["codes"] = [*(c for c in parts.get("codes") or [] if c != code), code]
    if not _nested(waiting) and (waiting["kind"] != "human" or (card(row) and not holds(row))):
        _put(row, parts)
        return
    outer = {k: v for k, v in waiting.items() if k not in (*PARTS, KEPT)}
    row.waiting_on = aside(parts, outer)


def drop(
    row: WorkTask,
    *,
    codes: Iterable[str] = (),
    wake_at: bool = False,
    prs: Iterable[str] = (),
    events: Iterable[str] = (),
) -> None:
    """等到了：只去掉这几样（子任务编号、约好的时间、PR 链接、`events` 的 key），其余照旧等。"""
    parts = _parts(row)
    gone_codes, gone_prs, gone = set(codes), set(prs), set(events)
    parts["codes"] = [c for c in parts.get("codes") or [] if c not in gone_codes]
    parts = with_cis(parts, [ci for ci in cis(parts) if ci.get("pr_url") not in gone_prs])
    if wake_at:
        parts.pop("wake_at", None)
    parts["events"] = [event for event in parts.get("events") or [] if event["key"] not in gone]
    _put(row, parts)


def put_events(row: WorkTask, waiting: list[dict[str, Any]]) -> None:
    """`events` 换成这几样，别的在等的不动。"""
    _put(row, {**_parts(row), "events": waiting})


def hold_events(row: WorkTask, waiting: list[dict[str, Any]]) -> None:
    """整件事转给人负责了：它用 `events` 在等的事接着看，有了结果告诉他（见 awaits）；交回 AI 员工
    开工时再接着等（见 `take_events`）。空列表是没有要看的了。"""
    data = {k: v for k, v in (row.delivery or {}).items() if k != HELD_EVENTS}
    if waiting or data != (row.delivery or {}):
        row.delivery = {**data, HELD_EVENTS: waiting} if waiting else data


def held_events(row: WorkTask) -> list[dict[str, Any]]:
    return list((row.delivery or {}).get(HELD_EVENTS) or [])


def take_events(row: WorkTask) -> None:
    """交回 AI 员工开工了：由人负责期间还没等到的，接着替它等。"""
    if left := held_events(row):
        hold_events(row, [])
        mine = events(row.waiting_on)
        put_events(row, [*mine, *(e for e in left if e["key"] not in {m["key"] for m in mine})])


def _parts(row: WorkTask) -> dict[str, Any]:
    waiting = row.waiting_on or {}
    return dict((waiting.get(KEPT) or {}) if _nested(waiting) else waiting)


def _put(row: WorkTask, parts: dict[str, Any]) -> None:
    waiting, left = row.waiting_on or {}, shape(parts)
    if not _nested(waiting):
        row.waiting_on = left or None
        return
    outer = {k: v for k, v in waiting.items() if k != KEPT}
    row.waiting_on = {**outer, KEPT: left} if left else outer or None
