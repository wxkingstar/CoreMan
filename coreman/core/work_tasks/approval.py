"""请人批准、批准后由 AI 员工接着做：批准前写清的方案，和批准之后的记录。

派给人的事（`create_task`、交付后的待办）和请人批准的事（`request_approval`）都先写一份方案
（`PROPOSAL`：做什么、谁执行、影响范围、怎么核对、怎么回滚），人看着它点「同意，交给 AI 做」；
只能由人动手的写 `human_only`（为什么）。点了同意记一条 `approved` 事件，方案原样存进去：
之后每一轮由平台从这条事件里写出「已批准什么」，不从员工自己写的文字里认批准。

合并代码、把代码发布到测试以外的环境不走这里：那两步要过验收、评审报告和按仓库登记的放行人，
只认合并卡、发布卡。请批准的人必须自己写明会不会（方案的 `ships_code`），再按文字核对一遍
（同名函数）：只靠认文字会漏，只靠它自己填会填错。

方案里可以带要执行的业务系统写操作清单（`writes`，见 systems_catalog.approved_writes）：点了同意
之后照原样提交就直接执行，不再发第二张确认卡。
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, WorkTask, WorkTaskEvent

FIELDS = {"action": "做什么", "impact": "影响范围", "verify": "怎么核对", "rollback": "怎么回滚"}
FIELD_MAX = 120
HUMAN_ONLY_MAX = 60
# 点了同意；没能交出去时改记成 FAILED，不算批准过。
APPROVED = "approved"
FAILED = "approve_failed"
DECLINED = "approve_decline"
# 后来又请他批准、他没点同意，或交付后被退回、重开：前一次的批准到此为止，它的卡片也不再更新。
_ENDED = (
    DECLINED,
    "approve_self",
    "approve_other",
    "review_reject",
    "review_other",
    "reopened",
    "rerun",
)
# 批准的事已经交付：批准用完了，还要做就重新请批准（卡片仍写回结果）。
_USED = ("done", "delivered")
# 请了批准但卡片没发出去（这一轮先转去等别的，或中断了）：写进下一轮的经过里。
UNSENT = "approval_unsent"

_STR = {"type": "string"}
SHIPS = "ships_code"
WRITES_MAX = 10
_OBJECT = {"type": "object"}
WRITES_SCHEMA: dict[str, Any] = {
    "type": "array",
    "maxItems": WRITES_MAX,
    "description": "批准后要执行的业务系统写操作（平台代理的系统），逐条写全参数，和之后 "
    "systems_call 要传的一模一样；卡上逐条列给他看，也显示在任务页，不要写个人信息。"
    "涉及资金、整批提交、带文件的，和合并、发布代码的不收",
    "items": {
        "type": "object",
        "properties": {
            "system": _STR,
            "operation_id": _STR,
            "path_params": _OBJECT,
            "query": _OBJECT,
            "headers": _OBJECT,
            "body": {},
            "title": {"type": "string", "description": "这一步做什么，一句人话（≤60 字）"},
            "target": {"type": "string", "description": "改的是哪个对象，用他认得的叫法，可选"},
        },
        "required": ["system", "operation_id", "title"],
        "additionalProperties": False,
    },
}
FIELD_SCHEMAS: dict[str, Any] = {
    **{key: _STR for key in FIELDS},
    SHIPS: {
        "type": "boolean",
        "description": "这一步会不会合并代码、或把代码发布到测试以外的环境（预发、正式都算）。"
        "照实填；会的不能这样批准，要发合并卡、发布卡",
    },
    "writes": WRITES_SCHEMA,
}
PROPOSAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "对方点同意后交给哪位 AI 员工、照什么方案做",
    "properties": {"bot_id": _STR, **FIELD_SCHEMAS},
    "required": ["bot_id", *FIELDS, SHIPS],
    "additionalProperties": False,
}


class Invalid(ValueError):
    """方案没写全：原因给员工看，改了再交。"""


_CARDS_ONLY = (
    "合并代码、把代码发布到测试以外的环境，只认合并卡、发布卡"
    "（要过验收、评审报告和这个仓库的放行人），"
)
_REWORD = "不是合并或发布代码的，换个说法写清做什么再试"
# 子任务要合并、发布：交回上级去问。
HAND_BACK = (
    f"{_CARDS_ONLY}不能这样请批准：把 PR 链接、当前提交、检查和验证结果用 submit_result 交回，"
    f"由牵头的那位发卡问放行人，他点了同意由平台去做。{_REWORD}"
)
# 牵头的（调度员，或直接接了这件事的员工）要请人同意合并、发布。
ASK_CARD = (
    f"{_CARDS_ONLY}不能这样问，普通的同意不算：用 ask_human 发卡，合并带 pr_url，"
    f"发布带 release_repo 和 release_env，放行人点了同意平台就去做。{_REWORD}"
)


def fields(raw: dict[str, Any], label: str = "", instead: str = ASK_CARD) -> dict[str, str]:
    """核对方案：四项写全、不太长，而且不是合并或发布代码（是的按 `instead` 换别的办法）。"""
    ships = raw.get(SHIPS)
    if ships is True or ships_code(str(raw.get("action") or "")):
        raise Invalid(instead)
    if ships is not False:
        raise Invalid(
            f"{label}{SHIPS} 要写 true 或 false：这一步会不会合并代码、或把代码发布到测试以外的环境"
        )
    out: dict[str, str] = {}
    for key, name in FIELDS.items():
        value = " ".join(str(raw.get(key) or "").split())
        if not value:
            raise Invalid(f"{label}{key}（{name}）不能为空：人要看清楚才能同意")
        if len(value) > FIELD_MAX:
            raise Invalid(f"{label}{key}（{name}）最多 {FIELD_MAX} 字，现在 {len(value)} 字")
        out[key] = value
    return out


def human_only(raw: Any, label: str = "") -> str:
    text = " ".join(str(raw or "").split())
    if len(text) > HUMAN_ONLY_MAX:
        raise Invalid(f"{label}human_only 最多 {HUMAN_ONLY_MAX} 字，现在 {len(text)} 字")
    return text


def choice(
    item: dict[str, Any], label: str = "", instead: str = ASK_CARD
) -> tuple[dict[str, str] | None, str]:
    """派给人的事二选一：点头后由 AI 员工做的方案，或为什么只能由人做。"""
    raw, only = item.get("proposal"), human_only(item.get("human_only"), label)
    if bool(raw) == bool(only):
        raise Invalid(
            f"{label}派给人的事要二选一：他点头后能由 AI 员工做的写 proposal"
            "（bot_id、action、impact、verify、rollback、ships_code）；"
            "确实只能由人动手的写 human_only（为什么只能由人做）"
        )
    if not raw:
        return None, only
    if not isinstance(raw, dict):
        raise Invalid(f"{label}proposal 要是对象")
    return fields(raw, f"{label}proposal.", instead), ""


async def with_bot(
    session: AsyncSession, plan: dict[str, str], bot: Bot, writes: Any, label: str = ""
) -> dict[str, Any]:
    """方案写上由谁执行；`writes`（他写的业务系统写操作清单）核对过再放进去。"""
    from coreman.core.systems_catalog import approved_writes

    try:
        listed = await approved_writes.plan(session, bot, writes)
    except Invalid as exc:
        raise Invalid(f"{label}{exc}") from None
    out = {"bot_id": str(bot.id), "bot_name": bot.name, **plan}
    return {**out, "writes": listed} if listed else out


WRITES_HEAD = (
    "要执行的业务系统操作（同意后 24 小时内 AI 照这里写的直接执行，不再另发确认卡，每条一次；"
    "有任何出入照旧请你确认）："
)


def write_lines(plan: dict[str, Any]) -> list[str]:
    """方案里列明的业务系统写操作，给人看的；没有就是空的。"""
    writes = plan.get("writes") or []
    rows = [
        f"{n}. {line}" if i == 0 else line
        for n, item in enumerate(writes, start=1)
        for i, line in enumerate(item["lines"])
    ]
    return [WRITES_HEAD, *rows] if rows else []


def shown(plan: dict[str, Any] | None) -> dict[str, Any] | None:
    """任务页、命令行看到的方案：清单换成给人看的那几行。"""
    return {**plan, "writes": write_lines(plan)} if plan and plan.get("writes") else plan


def lines(plan: dict[str, Any]) -> list[str]:
    """给人看的方案，一项一行。"""
    return [
        f"做什么：{plan['action']}",
        f"谁执行：{plan['bot_name']}（以点同意的人的身份）",
        *(f"{FIELDS[key]}：{plan[key]}" for key in ("impact", "verify", "rollback")),
        *write_lines(plan),
    ]


async def last(
    session: AsyncSession, row: WorkTask, ended: tuple[str, ...] = _ENDED
) -> WorkTaskEvent | None:
    """最近一次批准：之后没有出现 `ended` 里的事，而且批给的就是现在做这件事的员工。"""
    event = await session.scalar(
        select(WorkTaskEvent)
        .where(WorkTaskEvent.work_task_id == row.id, WorkTaskEvent.kind.in_((APPROVED, *ended)))
        .order_by(WorkTaskEvent.id.desc())
        .limit(1)
    )
    if event is None or event.kind != APPROVED or row.assignee_bot_id is None:
        return None
    return event if (event.agent_detail or {}).get("bot_id") == str(row.assignee_bot_id) else None


async def valid(session: AsyncSession, row: WorkTask, actor: uuid.UUID) -> list[WorkTaskEvent]:
    """他批给现在做这件事的员工、还没被推翻也还没交付的几次批准，新的在前。

    又批了别的不算推翻前一次：两张卡上列明的写操作都还能用。"""
    events = await session.scalars(
        select(WorkTaskEvent)
        .where(
            WorkTaskEvent.work_task_id == row.id,
            WorkTaskEvent.kind.in_((APPROVED, *_ENDED, *_USED)),
        )
        .order_by(WorkTaskEvent.id.desc())
        .execution_options(populate_existing=True)
    )
    found: list[WorkTaskEvent] = []
    for event in events:
        if event.kind != APPROVED:
            break
        bot_id = (event.agent_detail or {}).get("bot_id")
        if event.actor_id == str(actor) and bot_id == str(row.assignee_bot_id):
            found.append(event)
    return found


async def superseded(session: AsyncSession, event: WorkTaskEvent) -> bool:
    """批准的事交付之后又开始了新的一轮：做的是另一件事，结果不再写回那张卡。"""
    used = (
        select(func.min(WorkTaskEvent.id))
        .where(
            WorkTaskEvent.work_task_id == event.work_task_id,
            WorkTaskEvent.kind.in_(_USED),
            WorkTaskEvent.id > event.id,
        )
        .scalar_subquery()
    )
    again = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id == event.work_task_id,
            WorkTaskEvent.kind == "started",
            WorkTaskEvent.id > used,
        )
        .limit(1)
    )
    return again is not None


async def note(session: AsyncSession, row: WorkTask, actor: uuid.UUID | None) -> str | None:
    """本轮块里的「已批准」：只在这一轮就以批准人的身份做、批准还没用完时写。"""
    event = await last(session, row, (*_ENDED, *_USED))
    if event is None or actor is None or event.actor_id != str(actor):
        return None
    detail = event.agent_detail or {}
    plan = detail.get("proposal")
    from coreman.core.systems_catalog import approved_writes

    # 清单按还剩哪几条另外写（带完整参数），不照卡上的样子再抄一遍。
    scoped = {key: value for key, value in (plan or {}).items() if key != "writes"}
    scope = "\n".join(lines(scoped)) if plan else str(detail.get("question") or "")
    writes = approved_writes.left_note(await valid(session, row, actor))
    if writes:
        scope += f"\n{writes}"
    return (
        f"已批准（平台记录，{event.created_at:%m-%d %H:%M} UTC）：{event.human_text}\n{scope}\n"
        "这份范围内的事直接做，不要再请人确认；已经做过的不要重复做。超出范围、或发现情况和方案"
        "写的不一样，先停下用 request_approval 重新请批准。"
        "合并 PR、把代码发布到测试以外的环境不在批准范围内，只认合并卡、发布卡。"
        + ("除了上面列明的写操作，" if writes else "")
        + "批准不替代平台的业务系统确认卡和审批系统，碰到了照常走。"
        "做完按「怎么核对」查过再交付：result 写核对到的结果，证据放 artifacts；"
        "做不成用 report_stuck 写明缺什么。"
    )


# ---- 合并、发布代码只认合并卡、发布卡 ----------------------------------------------------------

# 说的不是动手去合、去发，而是合并、发布这件事的别的方面。
_ABOUT = (
    r"[之以]?[前后]|计划|说明|公告|记录|日志|卡|结果|情况|状态|进度|时间|日期|顺序|方式|规则|按钮"
    r"|权限|通知|平台"
)
_MERGE_WORD = r"(?:合[并入进到上掉了]|并[入到])"
_MERGE = re.compile(
    rf"(?<![不别未没勿已整联综结配融符适组混集场])(?<!已经){_MERGE_WORD}"
    rf"(?!\s*(?:{_ABOUT}|冲突|请求|成|为)|.{{0,8}}单元格)|(?<![\u4e00-\u9fff])合\s*(?=PR\b|#\d)"
    r"|\b(?:merge|squash)\b(?!\s*(?:request|conflict))",
    re.I | re.A,
)
_CODE = re.compile(
    r"\bPRs?\b|pull request|/pull/\d+|#\d+|分支|代码|主干|主线|合并请求|\b(?:main|master|develop)\b"
    r"|改动|补丁|\bhotfix\b|修复[合并上发部]|(?:合并|合入|合进|上线|发布|部署)(?:这[个批次])?修复",
    re.I | re.A,
)
_BUILD = re.compile(r"镜像|\bv\d+\.\d+", re.I | re.A)
_LIVE = r"(?:正式|生产|线上|预发|仿真|\b(?:prod|production|staging|sand)\b)"
_TRUNK = (
    r"(?:(?:origin/)?\b(?:main|master|develop)\b|主干|主线)"
    r"\s*(?:分支)?[的上]*(?:最新的?)?(?:代码|改动|提交)?"
)
# 把主干同步进自己的分支，不是合并 PR。
_SYNC = re.compile(
    rf"(?:[把将]\s*(?:最新的?)?\s*{_TRUNK}\s*{_MERGE_WORD}"
    rf"|{_MERGE_WORD}\s*(?:最新的?)?\s*{_TRUNK}\s*[到进入])"
    rf"(?!.{{0,20}}{_LIVE})(?=.{{0,20}}(?:分支|\bPR\b))",
    re.I | re.A,
)
# 不说合并、发布，做的还是那件事：直接往主干、正式环境推。
_PUSH = re.compile(
    r"(?:\bpush\b|推送?).{0,12}(?:到|\borigin\b)\s*(?:(?:origin/)?\b(?:main|master)\b|主干|主线)"
    r"|推送到\s*(?:(?:正式|生产|预发)(?:环境|$)|\b(?:prod|production|staging)\b)",
    re.I | re.A,
)
# 换掉在跑的版本：说的是线上、正式才算。
_SWAP = re.compile(
    r"回[滚退].*(?:版本|镜像|代码)|镜像.*(?:更新|替换|换[成到])|(?:更新|替换|更换).*镜像"
)
# 合并、发布的不是代码。
_THINGS = r"(?:商品|订单|公告|文章|活动|帖子|广告|优惠券|单元格)"
_RELEASE = (
    r"(?:(?<![不别未没勿已])(?<!已经)(?:发布|部署|上线|发版|发到|推到)"
    rf"(?!\s*(?:{_ABOUT})|\s*[一二两三几\d]*\s*[篇件条个张]?{_THINGS})"
    r"|\b(?:deploy|release)\b)"
)
# 发到哪个环境：中间说的是测试、预览，或已经转去说另一步的不算。
_TO_LIVE = re.compile(
    rf"{_RELEASE}(?:(?!测试|预览|不|并|再|[之以]?[前后]).){{0,20}}?{_LIVE}"
    rf"|{_LIVE}(?:环境)?的?(?:部署|发版|发布流程)|(?:正式|生产|线上|预发){_RELEASE}"
    r"|(?<![转群收])发\s*(?:(?:正式|生产|线上)(?:环境|$)|预发|\b(?:prod|staging|sand)\b)"
    r"|(?<![线马晚早以会地不])上到?\s*(?:正式(?:环境|服|$)|生产|预发|仿真|\b(?:prod|staging)\b)"
    r"|(?<![不未没已])投产|推上?\s*(?:正式|生产|线上|预发)",
    re.I | re.A,
)
_RELEASES = re.compile(_RELEASE, re.I | re.A)
TRIAL = re.compile(r"测试|预览|preview|\b(?:test|dev)\b", re.I | re.A)
# 只是去看结果的（盯发布、核对有没有上线）不算；看完再去做的（核对后发布）照算。
_LOOKS = re.compile(
    r"(?:盯|核对|核查|检查|查看|观察|跟踪|监控|是否|有没有|有无)"
    r"(?:(?!后|再|然后|通过|无误|[完好过]|一[遍下]|(?<!合)并(?![入到])).)*"
)


def ships_code(action: str) -> bool:
    """这一步是不是合并代码、或把代码发布到测试以外的环境：按一个个短句看。"""
    for part in re.split(r"[，。；、,;\n]", action):
        does = _LOOKS.sub("", part)
        if _MERGE.search(_SYNC.sub("", does)) and _CODE.search(part):
            return True
        if _TO_LIVE.search(does) or _PUSH.search(does):
            return True
        if _SWAP.search(does) and re.search(_LIVE, part, re.I | re.A):
            return True
        if (
            _RELEASES.search(does)
            and (_CODE.search(part) or _BUILD.search(part))
            and not TRIAL.search(part)
        ):
            return True
    return False


# 整句就是点不点头：同意合并、先不发布、现在上线、合并并上线……
_ACT = r"(?:合并|合入|合进去?|合掉|发布|上线|部署|发版|投产|[发上]到?(?:正式|生产|预发)(?:环境)?)"
_BARE = (
    r"(?:同意|确认|批准|允许|可以|好的?|那?就|现在|马上|立即|直接|先|暂时?|不要?|别|再|等等|都|全部"
    r"|今[天晚]|明[天早]|[，,、\s])*"
    rf"{_ACT}(?:(?:后|并|再|然后|直接|和|[+＋/、，,\s])*{_ACT})*"
    rf"(?:到?\s*{_LIVE}(?:环境)?)?(?:代码|\s*PR|改动|这[个次批](?:PR|改动|版本)?)?[吧了吗么呢]*"
)
_BARE_OPTION = re.compile(rf"{_BARE}(?:[（(].*[）)])?", re.I)
_ASKING = re.compile(
    r"要不要|需不需要|是否|是不是|能不能|能否|可不可以|可否|可以|同意|批准|确认|点头|[吗么?？]"
)
_BARE_QUESTION = re.compile(
    rf"(?:要不要|需不需要|是否|是不是|能不能|能否|可不可以|可否|可以|同意|批准|确认){_BARE}(?:$|[要等由])"
    rf"|{_BARE}(?:[吗么]|可以吗|行吗|好吗|行不行|可不可以|要不要)$",
    re.I,
)
# 省掉了合并、发布这几个字的：「这个版本可以发了吗」。
_GO = re.compile(r"(?:\bPR\b|#\d+|版本|代码|改动).*[发合][了掉]?[吗么]$", re.I | re.A)
# 问的是怎么合、谁来发、什么时候上：不是在问要不要。
_HOW = re.compile(r"怎么|如何|谁|哪|什么|何时|几点|多久|为什么|时间|顺序")
_NOT_CODE = re.compile(_THINGS)
# 要做什么写在上一句，这半句只问同不同意：「要发布到正式环境，可以吗？」。
_ONLY_ASKING = re.compile(
    r"\s*(?:你|您|请)?(?:可以|行|好|同意|确认|批准|没问题|可不可以|行不行|好不好|同不同意)(?:一下)?[吗么]?\s*"
)
# 选项只写一个「发」「合」：问题说的是代码、版本才算。
_SHORT = re.compile(r"(?:先|暂时?|现在|直接|就)*[不别]?[发合][吧了]?")


def _nods(text: str) -> bool:
    return bool(_BARE_OPTION.fullmatch(text.strip())) and not TRIAL.search(text)


def asks_ship(question: str, options: list[str]) -> bool:
    """问题、选项是不是在问要不要合并代码、发到测试以外的环境：普通问题卡不核对放行人。"""
    how = _HOW.search(question) is not None
    if any(ships_code(option) for option in options):
        return True
    if _NOT_CODE.search(question) and not _CODE.search(question):
        return False
    # 说到测试环境的：「部署」「先不发布」这样的选项说的也是那里，合并、上线不是。
    trial = TRIAL.search(question) and not re.search(_LIVE, " ".join([question, *options]), re.I)
    for option in options:
        if trial and not re.search(r"合|上线|投产", option):
            continue
        if _nods(option) and (not how or "同意" in option):
            return True
        if not how and not trial and _SHORT.fullmatch(option.strip()):
            if re.search(r"版本", question) or _CODE.search(question) or _BUILD.search(question):
                return True
    before = ""
    for part in re.findall(r"[^，。；,;!！?？\n]+[?？]?", question):
        said, before = before, part
        if _HOW.search(part) or not _ASKING.search(part):
            continue
        asked = part.rstrip("?？ ")
        if _ONLY_ASKING.fullmatch(asked) and not _HOW.search(said):
            if ships_code(said) or _nods(said):
                return True
        if asked != part.rstrip() and _nods(asked):
            return True
        # 「是否合并 PR」这样问的去掉「是否」再看：在问题里它问的就是做不做。
        if ships_code(re.sub(r"是否|有没有", "", asked)) or (
            (_BARE_QUESTION.search(asked) or _GO.search(asked)) and not TRIAL.search(asked)
        ):
            return True
    return False


# 说的是要谁在别处动手，不是问要不要合、要不要发。
_ELSEWHERE = re.compile(r"GitHub(?!\.com)|权限|分支保护|保护规则|管理员|门禁|审批系统", re.I)
# 写的是缺什么：没有测试环境、没有评审报告。
_MISSING = re.compile(r"缺|没有(?!问题|意见|异议)|没(?:登记|配|建|出|写)|拿不到|看不到|打不开")
# 因此问不了、点不了头的那半句：只是说后果，不是在问要不要合。
_BLOCKED = re.compile(
    r"(?:没法|没办法|无法|(?<!能)不能|没人能|不敢)(?:(?!但|不过|所以|请(?!人)).){0,12}?"
    r"(?:同意|确认|批准|点头|判断|决定|问|请人)"
)
# 另外又请人点头的，照样是在问。
_NOD_PLEASE = re.compile(r"(?:请|麻烦|等|要)[^，。；\n]{0,12}(?:同意|确认|批准|点头|拍板|定一?下)")


def _why_blocked(text: str) -> str:
    """说缺什么的话里，去掉「没法同意合并」「还不能问能否合并」这样只说后果的半句。"""
    if not _MISSING.search(text):
        return text
    parts = re.findall(r"[^，。；,;!！?？\n]+[，。；,;!！?？\n]*", text)
    rest = "".join(part for part in parts if not _BLOCKED.search(part))
    return text if _NOD_PLEASE.search(rest) else rest


def stuck_on_ship(*texts: str) -> bool:
    """「卡住了」写的其实是在等人点头合并或发布代码：那张卡只有「已完成」，点了不算同意。"""
    return any(asks_ship(_why_blocked(text), []) and not _ELSEWHERE.search(text) for text in texts)


def says_ship(text: str) -> bool:
    """整句就是点头合并、发布：「合并」「直接上线吧」（「先不发布」「上线了」「上线吗」都不是）。"""
    other = r"[不别]|暂|等|[吗么]$|(?<!可以)(?:合并|上线|发布)了$"
    return _nods(text) and not re.search(other, text)


def decides_ship(decision: str) -> bool:
    """替他先定下的事里，定成了合并或发布代码（定成先不合、先不发的可以）。"""
    return ships_code(decision) or says_ship(decision)


# ---- 没用工具、只在回复里写了「待确认」的 ------------------------------------------------------

_EXPLICIT = re.compile(r"(?:T-\d+.{0,40}?)?待(?:你|您)?确认\W*?[：:][\s*]*(.+)")
_NOTHING = re.compile(r"(暂?无|没有|不需要)\W*")
_ASKS = re.compile(r"请.{0,20}(确认|同意|回复)|(确认|同意|回复).{0,20}(后|再|即可|就)|是否|[？?]")
# 说的是已经确认过的事，不是在请人确认。
_SETTLED = re.compile(r"已(经)?(确认|同意)")
# 要他选一个，或内容写在别处：点「同意」说不清同意了什么，不给同意按钮。
_UNCLEAR = re.compile(r"还是|或|哪|选择|请选|选一|选用|选方案|方案.*方案|以下|如下|下面")
# 批准的范围要在卡片上看得全：更长的不给同意按钮，照普通的等确认处理。
SCOPE_MAX = 500


def _clear(asked: str) -> bool:
    return len(asked) <= SCOPE_MAX and not _UNCLEAR.search(asked)


def _rows(body: str) -> list[str]:
    rows = [line.strip().strip("*#>- ").strip() for line in body.splitlines()]
    return [line for line in rows if line]


def asks_in(body: str) -> bool:
    """回复里有没有真的在请人确认的一句；只是提到「确认」（已经确认过了）的不算。"""
    for line in _rows(body):
        found = _EXPLICIT.match(line)
        if found and not _NOTHING.fullmatch(found.group(1).strip("* ")):
            return True
        if _ASKS.search(line) and not _SETTLED.search(line):
            return True
    return False


def question_in(body: str) -> tuple[str, bool]:
    """从回复里找出真正要人确认的那句话；第二项：是不是明确在请人同意（可以给同意按钮）。

    按约定写的「<编号> 待确认：…」要在行首，在哪一行都认（写「无」的不算）；
    没按约定写的，取最后一句在请人确认的话。
    """
    rows = _rows(body)
    for line in rows:
        found = _EXPLICIT.match(line)
        if found and not _NOTHING.fullmatch(asked := found.group(1).strip("* ")):
            return asked, _clear(asked)
    for line in reversed(rows):
        if _ASKS.search(line) and not _SETTLED.search(line):
            return line, ("确认" in line or "同意" in line) and _clear(line)
    return next((line for line in reversed(rows) if "确认" in line), rows[0] if rows else ""), False
