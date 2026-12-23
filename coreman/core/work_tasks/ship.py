"""合并卡、发布卡上点了同意：平台以点的人的身份直接合并、发布，结果交回牵头的调度员。

不再另派一件 AI 子任务去合并、发布（那样要模型自己找权限、问人用谁的令牌）。部署方配一个已登记的
MCP 系统（`WORK_TASK_SHIP_SYSTEM`，token_delivery=mcp）和它的合并、发布工具
（`WORK_TASK_MERGE_TOOL`、`WORK_TASK_RELEASE_TOOL`）；平台按点的人签发这个系统的令牌
（和 AI 员工以他的身份做事时同一套签发），调一次工具。没配就照旧：答复交回调度员，由它派员工去做。

流程：
1. 点「同意」（`service.answer` → `hold` / `queue`）：只认被问的人或技术负责人；开发类任务由平台
   记「批准合并 / 批准发布」，问题子任务停在 `waiting_on.kind = ship`，还不算有结果，不交回调度员。
2. scheduler 每 5 秒 `tick`：先把这件事标成正在做并提交，再签令牌、调工具（不在事务里等网络）。
   合并前再读一次 PR：已合并就当成功；有实质改动的新提交（见 `merge_review.delta`）不合并。
3. 结果（合并后的提交、发布运行，或失败原因）写进问题子任务的结果和经过，合并卡改成结果，
   子任务完成，平台照常交回调度员。失败不重试：原因原样交回，由调度员安排修好后重新问。
   做到一半进程没了（超过 10 分钟还是「正在做」）也不重试，写明结果不明、请到 PR 上确认。
4. 工具答复这个仓库由研发本人用自己的 GitHub 个人 token 合并、上线（只有部分仓库接了发布服务）：
   批准照样算数，交回调度员派做这个 PR 的员工以点的人的身份、用他本人的个人凭证去做，不再申请授权。
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.auth.system_access import SubjectUnavailable, token_subject
from coreman.core.auth.token_providers import TokenProviderError
from coreman.core.db.models import BusinessSystem, User, WorkTask, WorkTaskEvent
from coreman.core.logging import failure_fields, get_logger
from coreman.core.systems_catalog import mcp_client
from coreman.core.systems_catalog.service import Issuance, Operator, issue_short_token
from coreman.core.work_tasks import delivery, gate, merge_review
from coreman.core.work_tasks.service import (
    SUMMARY_MAX,
    WorkTaskError,
    add_event,
    ask_to,
    clip,
    name_of,
    now,
)

log = get_logger(__name__)

RELEASE_APPROVE = {"key": "release_ok", "label": "同意发布"}
REPO_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")
ENV_NAME = re.compile(r"^[\w.-]{1,40}$")
TAG_NAME = re.compile(r"^[\w.+-]{1,100}$")
PLACEHOLDER = re.compile(r"\{(\w+)\}")
# 正在做的超过这么久还没有结果：进程多半没了，不重试，写明结果不明。
STALE = timedelta(minutes=10)
TOKEN_TTL = 300
WORDS = {"merge": "合并", "release": "发布"}
APPROVED = {"merge": "merge_approved", "release": "release_approved"}
# 发布服务对没接入的仓库的固定答复里的这句：这类仓库由研发本人用个人 token 做。
PERSONAL_TOKEN = "由研发本人用自己的 GitHub 个人 token"


@dataclass(frozen=True)
class Config:
    system: str = ""
    merge_tool: str = ""
    merge_args: str = ""
    release_tool: str = ""
    release_args: str = ""
    plan_tool: str = ""
    plan_args: str = ""

    def tool(self, action: str) -> str:
        if not self.system:
            return ""
        return self.merge_tool if action == "merge" else self.release_tool

    def args(self, action: str) -> str:
        return self.merge_args if action == "merge" else self.release_args


def config() -> Config:
    try:
        from coreman.core.config import get_settings

        s = get_settings()
    except Exception:  # noqa: BLE001 拿不到配置（如测试环境）就当没配
        return Config()
    return Config(
        system=s.work_task_ship_system.strip(),
        merge_tool=s.work_task_merge_tool.strip(),
        merge_args=s.work_task_merge_args,
        release_tool=s.work_task_release_tool.strip(),
        release_args=s.work_task_release_args,
        plan_tool=s.work_task_release_plan_tool.strip(),
        plan_args=s.work_task_release_plan_args,
    )


# ---- 发布卡 --------------------------------------------------------------------------------


def release_links(args: dict[str, Any]) -> dict[str, Any] | None:
    """`ask_human` 是不是在问发布：给了 release_repo 就是，要带上要发的环境。

    不合格抛 ValueError（原因写给员工看）。
    """
    repo_url = str(args.get("release_repo") or "").strip()
    if not repo_url:
        return None
    match = REPO_URL.match(repo_url)
    if match is None:
        raise ValueError("release_repo 要是 GitHub 仓库链接，如 https://github.com/<组织>/<仓库>")
    env = str(args.get("release_env") or "").strip()
    if not ENV_NAME.match(env):
        raise ValueError("问发布要写 release_env（要发的环境名，字母数字和 . _ -，≤40 字）")
    tag = str(args.get("release_tag") or "").strip()
    if tag and not TAG_NAME.match(tag):
        raise ValueError("release_tag 只能是字母数字和 . _ + -，≤100 字")
    report = str(args.get("report_url") or "").strip()
    if report and not report.startswith(("https://", "http://")):
        raise ValueError("report_url 要以 https:// 开头")
    owner, repo = match.groups()
    return {
        "repo_url": f"https://github.com/{owner}/{repo}",
        "owner": owner,
        "repo": repo,
        "env": env,
        **({"tag": tag} if tag else {}),
        **({"report_url": report[: merge_review.URL_MAX]} if report else {}),
    }


# 发布卡上最多列这么多个一起上线的 PR（多出的写总数）。
PLAN_PRS_MAX = 30
PLAN_TITLE_MAX = 80
PLAN_TIMEOUT = 20.0


def _plan_prs(raw: Any) -> list[dict[str, Any]]:
    out = []
    for pr in raw if isinstance(raw, list) else []:
        if not isinstance(pr, dict) or not str(pr.get("number") or "").isdigit():
            continue
        url = str(pr.get("url") or "")
        out.append(
            {
                "number": int(pr["number"]),
                "title": clip(" ".join(str(pr.get("title") or "").split()), PLAN_TITLE_MAX),
                "url": url if url.startswith("https://") else "",
                "by": clip(str(pr.get("merged_by") or ""), 40),
            }
        )
    return out


def _version(raw: Any) -> str:
    if not isinstance(raw, dict):
        return ""
    return clip(str(raw.get("tag") or "") or str(raw.get("sha") or "")[:12], 100)


def plan_of(data: dict[str, Any]) -> dict[str, Any]:
    """发布工具答复的「这次会一起上线哪些 PR」，整理成发布卡上画的样子。"""
    prs = _plan_prs(data.get("prs"))
    back = _plan_prs(data.get("rolled_back_prs"))
    plan: dict[str, Any] = {"prs": prs[:PLAN_PRS_MAX], "count": len(prs)}
    if back:
        plan["rolled_back"] = back[:PLAN_PRS_MAX]
        plan["rolled_back_count"] = len(back)
    if online := _version(data.get("online")):
        plan["online"] = online
    if target := _version(data.get("target")):
        plan["target"] = target
    if data.get("online_unknown"):
        plan["unknown"] = clip(str(data["online_unknown"]), 200)
    if data.get("same_as_online"):
        plan["same"] = True
    if data.get("unrecorded_runs"):
        plan["unrecorded"] = True
    return plan


async def release_plan(
    session: AsyncSession,
    release: dict[str, Any],
    user: User,
    bot_id: uuid.UUID | None,
    issuance: Issuance | None,
    *,
    http: httpx.AsyncClient | None = None,
) -> dict[str, Any] | None:
    """发布卡发出前查这次会一起上线哪些 PR（以被问的人的身份调只读工具）。

    没配工具返回 None（卡上不列）；查不到返回 {"error": 原因}，卡上照实写列不出来。
    """
    cfg = config()
    if issuance is None or not cfg.system or not cfg.plan_tool:
        return None
    got = await _token(
        session, cfg, cfg.plan_tool, user, name_of(user), "查发布范围", bot_id, issuance
    )
    if isinstance(got, str):
        return {"error": clip(got, 200)}
    values = {
        "owner": str(release.get("owner") or ""),
        "repo": str(release.get("repo") or ""),
        "env": str(release.get("env") or ""),
        "tag": str(release.get("tag") or ""),
    }
    try:
        # 问人的这一步在等它：查不动就不等了，卡上写列不出来。
        client = http or mcp_client.make_http(got[0], timeout=PLAN_TIMEOUT)
        try:
            result = await mcp_client.call_tool(
                got[0], got[1], cfg.plan_tool, render(cfg.plan_args, values), http=client
            )
        finally:
            if http is None:
                await client.aclose()
    except mcp_client.McpError as exc:
        return {"error": clip(exc.reason, 200)}
    if not result.ok:
        return {"error": clip(result.text or "工具没说原因", 200)}
    data = result.data
    if not data:
        try:
            parsed = json.loads(result.text)
        except ValueError:
            parsed = None
        data = parsed if isinstance(parsed, dict) else {}
    if not data:
        return {"error": "发布工具没有答复发布范围"}
    return plan_of(data)


# ---- 点了同意 ------------------------------------------------------------------------------


def approved_action(ask: dict[str, Any], option: str) -> str | None:
    if ask.get("merge") and option == merge_review.APPROVE["key"]:
        return "merge"
    if ask.get("release") and option == RELEASE_APPROVE["key"]:
        return "release"
    return None


async def hold(session: AsyncSession, row: WorkTask, user: User, option: str) -> str | None:
    """在合并卡、发布卡上点了同意：核对是谁点的，返回要平台做的事（没配平台做时 None）。

    仓库登记了放行人的只认名单里的人；没登记的只认被问的人或这件事的技术负责人。
    代表人、管理员不能替他们点同意（抛 403）。
    配了平台做时，开发类任务由平台记批准这一步（拍板人就是点的人）。
    """
    ask = row.ask or {}
    action = approved_action(ask, option)
    if action is None:
        return None
    root = await delivery.root_of(session, row)
    tech = str(((root.owners or {}).get("tech") or {}).get("id") or "")
    if gate.approvers(ask):
        if not gate.may_approve(ask, user.id):
            raise WorkTaskError(
                403, f"{WORDS[action]}要这个仓库放行名单里的人自己看过点同意，别人不能代点"
            )
    elif user.id != ask_to(row) and str(user.id) != tech:
        raise WorkTaskError(
            403, f"{WORDS[action]}要被问的人或技术负责人自己看过点同意，别人不能代点"
        )
    if not config().tool(action):
        return None
    if root.goal_kind == "development":
        stage = APPROVED[action]
        merge = ask.get("merge") or {}
        if action == "merge":
            head = str(merge.get("head") or "")
            light = bool(merge.get("light"))
            if delivery.acceptance_gap(root, user.id, head, light):
                # 缺什么那段是写给员工看的（记哪个阶段、填哪个参数），点按钮的人只要知道找谁。
                raise WorkTaskError(
                    409,
                    "还不能合并：需求负责人还没验收这张卡上的提交。请他先验收，"
                    "或让牵头的 AI 员工补好验收后重新发合并卡",
                )
            if delivery.needs_acceptance(root, head):
                # 合并卡问的就是需求负责人，或轻量通道上技术负责人看过 diff：点同意同时算验收
                # （绑定卡上的提交），先记验收再记批准合并。
                delivery.record_approval(
                    session,
                    root,
                    "accepted",
                    user,
                    {
                        **({"head": head} if head else {}),
                        **({"note": delivery.LIGHT_NOTE} if light else {}),
                    },
                )
        extra = {key: merge[key] for key in ("preview_url", "report_url", "head") if merge.get(key)}
        if merge.get("light"):
            extra["lane"] = "light"
        delivery.record_approval(session, root, stage, user, extra)
        from coreman.core.work_tasks import group_manage

        await group_manage.sync_name(session, root)
    return action


async def cleared(session: AsyncSession, root: WorkTask, user: User) -> list[str]:
    """他在这件事的合并卡、发布卡上点过同意、还没做成的：派员工以他的身份去做时写进本轮，
    不用再请他批一次。同一个 PR、同一个环境只看最近一次答复，点过同意之后又说先不的不算。"""
    events = await session.scalars(
        select(WorkTaskEvent)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            or_(WorkTask.root_id == root.id, WorkTask.parent_id == root.id),
            WorkTaskEvent.kind == "answer",
            WorkTaskEvent.actor_id == str(user.id),
        )
        .order_by(WorkTaskEvent.id.desc())
    )
    history = (root.delivery or {}).get("history") or []
    seen: set[tuple[str, str]] = set()
    lines = []
    for event in events:
        detail = event.agent_detail or {}
        merge, card = detail.get("merge") or {}, detail.get("release") or {}
        if not merge and not card:
            continue
        key = (
            ("merge", str(merge.get("pr_url")))
            if merge
            else (str(card.get("repo_url")), str(card.get("env")))
        )
        if key in seen:
            continue
        seen.add(key)
        action = approved_action(detail, str(detail.get("chosen") or ""))
        if action is None or any(
            h.get("stage") == {"merge": "merged", "release": "released"}[action]
            and (_time(h.get("at")) or event.created_at) > event.created_at
            for h in history
        ):
            continue
        what = (
            f"合并 {merge.get('pr_url')}（提交 {str(merge.get('head') or '')[:7]}）"
            if merge
            else f"把 {card.get('repo_url')} 发布到 {card.get('env')}"
            + (f"（版本 {card['tag']}）" if card.get("tag") else "")
        )
        card_name = "合并卡" if merge else "发布卡"
        lines.append(f"{name_of(user)}已在{card_name}上同意{what}")
    return lines


def manual_note(ask: dict[str, Any], option: str) -> str:
    """点了同意、但平台没配去做：交回调度员时写明，由它照旧派员工去做。"""
    action = approved_action(ask, option)
    if action is None:
        return ""
    word = WORDS[action]
    return (
        f"（平台没配{word}：先用 record_stage 记 {APPROVED[action]}（approver_id 填他），"
        f"再派做这个 PR 的 AI 员工以他的身份{word}（on_behalf_of 填他））"
    )


def queue(row: WorkTask, user: User, action: str, ask: dict[str, Any]) -> str:
    """问题子任务停在「平台正在做」：不算有结果，做完才交回调度员。返回经过里记的那句。"""
    line = f"平台正在以{name_of(user)}的身份{WORDS[action]}"
    row.status, row.closed_at = "waiting", None
    row.waiting_on = {
        "kind": "ship",
        "action": action,
        "state": "queued",
        "user_id": str(user.id),
        "ask_id": ask.get("id"),
        "human_text": line,
        "queued_at": now().isoformat(),
        **({"merge": ask["merge"]} if action == "merge" else {"release": ask["release"]}),
    }
    return line


# ---- 平台去做 ------------------------------------------------------------------------------


@dataclass
class Outcome:
    ok: bool
    line: str
    detail: dict[str, Any] = field(default_factory=dict)
    merged_commit: str = ""


def personal(action: str, reply: str, user_name: str) -> Outcome | None:
    """发布服务答复这个仓库由研发本人用个人 token 做：不算失败，交回写明怎么派。"""
    if PERSONAL_TOKEN not in reply:
        return None
    word = WORDS[action]
    return Outcome(
        True,
        f"这个仓库不经平台{word}，由研发本人用自己的 GitHub 个人 token {word}。"
        f"批准已记下：请派做这个 PR 的 AI 员工以{user_name}的身份、用他本人个人凭证里的 "
        f"GitHub token {word}（on_behalf_of 填他），不要为这个仓库申请 GitHub 授权，"
        "也不要用别人的凭证",
        {"personal_token": True, "tool": clip(reply, 300)},
    )


def render(template: str, values: dict[str, str]) -> dict[str, Any]:
    """按参数模板填工具参数：整值是 {number} 填整数，填完是空串的键不传。"""
    try:
        raw = json.loads(template)
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        raise mcp_client.McpError("参数模板不是 JSON 对象，请部署方检查配置")
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if value == "{number}" and values.get("number", "").isdigit():
            out[key] = int(values["number"])
            continue
        if isinstance(value, str):
            value = PLACEHOLDER.sub(lambda m: values.get(m.group(1), ""), value)
            if not value:
                continue
        out[key] = value
    return out


def _waiting(row: WorkTask) -> dict[str, Any]:
    return dict(row.waiting_on or {})


def shipping(row: WorkTask) -> bool:
    return row.status == "waiting" and (row.waiting_on or {}).get("kind") == "ship"


async def tick(
    factory: async_sessionmaker[AsyncSession],
    at: datetime,
    issuance: Issuance,
    *,
    base_url: str,
    http: httpx.AsyncClient | None = None,
) -> int:
    """做一遍排着的合并、发布，返回做了几件。"""
    claimed: list[int] = []
    async with factory() as session:
        rows = list(
            await session.scalars(
                select(WorkTask)
                .where(
                    WorkTask.status == "waiting",
                    WorkTask.waiting_on["kind"].astext == "ship",
                )
                .order_by(WorkTask.id)
                .limit(20)
                .with_for_update(skip_locked=True)
            )
        )
        for row in rows:
            waiting = _waiting(row)
            if waiting.get("state") == "running":
                started = _time(waiting.get("started_at"))
                if started is not None and at - started >= STALE:
                    word = WORDS.get(str(waiting.get("action")), "合并")
                    await finish(
                        session,
                        row,
                        Outcome(
                            False,
                            f"平台{word}做到一半中断了，结果不明：请到 GitHub 上确认，没成再重新问",
                            {"interrupted": True},
                        ),
                        base_url=base_url,
                    )
                continue
            waiting["state"], waiting["started_at"] = "running", at.isoformat()
            row.waiting_on = waiting
            claimed.append(row.id)
        await session.commit()
    for row_id in claimed:
        try:
            await _run(factory, row_id, issuance, base_url=base_url, http=http)
        except Exception as exc:  # noqa: BLE001 一件出错不拖累别的；留在「正在做」，超时后写明结果不明
            log.warning("work_task_ship_failed", work_task_id=row_id, **failure_fields(exc))
    return len(claimed)


def _time(raw: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


@dataclass
class _Prepared:
    action: str
    user_name: str
    url: str = ""
    token: str = ""
    failed: Outcome | None = None


async def _token(
    session: AsyncSession,
    cfg: Config,
    tool: str,
    user: User | None,
    who: str,
    word: str,
    bot_id: uuid.UUID | None,
    issuance: Issuance,
) -> tuple[str, str] | str:
    """按这个人签发平台合并、发布用的系统的令牌：返回 (MCP 地址, 令牌)，做不了时返回原因。"""
    system = await session.get(BusinessSystem, cfg.system) if cfg.system else None
    if not tool or system is None or not system.enabled:
        return f"平台没配好{word}（系统不存在或已停用），请找管理员"
    if system.token_delivery != "mcp" or not system.mcp_url:
        return f"平台{word}用的系统不是 MCP 系统，请找管理员"
    if user is None or user.status != "active":
        return f"{who}已停用，平台没法以他的身份{word}"
    try:
        subject = await token_subject(session, user)
        token = await issue_short_token(
            session,
            issuance,
            system,
            Operator(user=user, subject=subject, bot_id=bot_id),
            ttl_seconds=TOKEN_TTL,
            purpose="proxy",
        )
    except SubjectUnavailable:
        return f"{who}没有登记唯一的企业邮箱，平台算不出他的身份，没法替他{word}"
    except TokenProviderError as exc:
        return f"没能以{who}的身份签发令牌（{exc.code}），请找管理员"
    return system.mcp_url, token.value


async def _prepare(
    session: AsyncSession, row: WorkTask, cfg: Config, issuance: Issuance
) -> _Prepared:
    """找到系统、按点的人签令牌；做不了时 `failed` 写明原因。"""
    waiting = _waiting(row)
    action = str(waiting.get("action") or "merge")
    user = await session.get(User, uuid.UUID(str(waiting.get("user_id"))))
    who = name_of(user) if user else "点同意的人"
    prepared = _Prepared(action, who)
    got = await _token(
        session, cfg, cfg.tool(action), user, who, WORDS[action], row.requester_bot_id, issuance
    )
    if isinstance(got, str):
        prepared.failed = Outcome(False, got)
        return prepared
    prepared.url, prepared.token = got
    return prepared


async def _run(
    factory: async_sessionmaker[AsyncSession],
    row_id: int,
    issuance: Issuance,
    *,
    base_url: str,
    http: httpx.AsyncClient | None,
) -> None:
    cfg = config()
    async with factory() as session:
        row = await session.get(WorkTask, row_id)
        if row is None or not shipping(row):
            return
        waiting = _waiting(row)
        prepared = await _prepare(session, row, cfg, issuance)
        await session.commit()
    if prepared.failed is not None:
        outcome = prepared.failed
    elif prepared.action == "merge":
        outcome = await merge(cfg, dict(waiting.get("merge") or {}), prepared, http=http)
    else:
        outcome = await release(cfg, dict(waiting.get("release") or {}), prepared, http=http)
    async with factory() as session:
        row = await session.get(WorkTask, row_id, with_for_update=True)
        if row is None or not shipping(row):
            return
        await finish(session, row, outcome, base_url=base_url)
        await session.commit()


async def merge(
    cfg: Config,
    card: dict[str, Any],
    prepared: _Prepared,
    *,
    http: httpx.AsyncClient | None = None,
) -> Outcome:
    pr_url = str(card.get("pr_url") or "")
    match = merge_review.PR_URL.match(pr_url)
    if match is None:
        return Outcome(False, "合并卡上的 PR 链接不对，没有合并")
    owner, repo, number = match.groups()
    pr = await merge_review.read(pr_url)
    if pr is not None and pr.merged:
        return Outcome(
            True,
            "PR 已经合并了" + (f"（提交 {pr.merge_commit[:7]}）" if pr.merge_commit else ""),
            {"already_merged": True},
            pr.merge_commit,
        )
    if pr is not None and pr.state == "closed":
        return Outcome(False, "PR 已经关掉了，没有合并")
    moved = await merge_review.check_head(card)
    if moved:
        return Outcome(False, f"没有合并：{moved}", {"needs_review": True})
    head = (pr.head if pr is not None else "") or str(card.get("head") or "")
    values = {"owner": owner, "repo": repo, "number": number, "head": head}
    try:
        result = await mcp_client.call_tool(
            prepared.url,
            prepared.token,
            cfg.merge_tool,
            render(cfg.args("merge"), values),
            http=http,
        )
    except mcp_client.McpError as exc:
        return personal("merge", exc.reason, prepared.user_name) or Outcome(
            False, f"合并没成功：{exc.reason}"
        )
    if not result.ok:
        return personal("merge", result.text, prepared.user_name) or Outcome(
            False, f"合并没成功：{result.text or '工具没说原因'}", {"tool": result.text}
        )
    after = await merge_review.read(pr_url)
    if after is not None and not after.merged:
        # 工具接下了但 PR 还没合并（例如在排队）：照实交回，平台盯 PR 时合并了会自动记。
        return Outcome(
            True, f"合并请求已提交，PR 还没合并：{result.text or '—'}", {"tool": result.text}
        )
    commit = after.merge_commit if after is not None else ""
    return Outcome(
        True,
        f"平台已以{prepared.user_name}的身份合并"
        + (f"（提交 {commit[:7]}）" if commit else f"：{clip(result.text, 200)}"),
        {"tool": result.text},
        commit or "-",
    )


async def release(
    cfg: Config,
    card: dict[str, Any],
    prepared: _Prepared,
    *,
    http: httpx.AsyncClient | None = None,
) -> Outcome:
    values = {
        "owner": str(card.get("owner") or ""),
        "repo": str(card.get("repo") or ""),
        "env": str(card.get("env") or ""),
        "tag": str(card.get("tag") or ""),
    }
    try:
        result = await mcp_client.call_tool(
            prepared.url,
            prepared.token,
            cfg.release_tool,
            render(cfg.args("release"), values),
            http=http,
        )
    except mcp_client.McpError as exc:
        return personal("release", exc.reason, prepared.user_name) or Outcome(
            False, f"发布没触发成功：{exc.reason}"
        )
    if not result.ok:
        return personal("release", result.text, prepared.user_name) or Outcome(
            False, f"发布没触发成功：{result.text or '工具没说原因'}", {"tool": result.text}
        )
    return Outcome(
        True,
        f"平台已以{prepared.user_name}的身份触发发布（{values['env']}）：{clip(result.text, 300)}",
        {"tool": result.text, **({"run": result.data} if result.data else {})},
    )


async def finish(session: AsyncSession, row: WorkTask, outcome: Outcome, *, base_url: str) -> None:
    """写下结果，合并卡改成结果，问题子任务完成并照常交回调度员。"""
    from coreman.core.work_tasks import cards, flow, group_manage

    waiting = _waiting(row)
    action = str(waiting.get("action") or "merge")
    line = outcome.line if outcome.ok else outcome.line + "（平台不会自动重试）"
    row.status, row.closed_at, row.waiting_on = "done", now(), None
    row.summary = clip(f"{row.summary}；{line}" if row.summary else line, SUMMARY_MAX)
    add_event(
        session,
        row,
        kind="ship",
        actor_type="system",
        actor_id=None,
        human_text=clip(line, 300),
        detail={"action": action, "ok": outcome.ok, "result": line, **outcome.detail},
    )
    root = await delivery.root_of(session, row)
    if (
        action == "merge"
        and outcome.merged_commit
        and root.goal_kind == "development"
        and (root.delivery or {}).get("stage") in ("pr_open", "testing", "merge_approved")
    ):
        card = waiting.get("merge") or {}
        commit = outcome.merged_commit if outcome.merged_commit != "-" else ""
        delivery.record_system(
            session,
            root,
            "merged",
            url=str(card.get("pr_url") or ""),
            note=line if not commit else f"平台合并，提交 {commit[:7]}",
        )
        await group_manage.sync_name(session, root)
    if waiting.get("ask_id") and base_url:
        await cards.close_ask(session, row, str(waiting["ask_id"]), line, base_url, step="shipped")
    await flow.settle(
        session,
        row,
        before_ask=None,
        before_status="waiting",
        actor_id=None,
        base_url=base_url,
    )
