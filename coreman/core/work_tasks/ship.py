"""合并卡、发布卡上点了同意：平台以点的人的身份合并、发布上线，做完把结果交回牵头的调度员。

人只点一次，后面平台自己做完：不派 AI 子任务去合并、发布，也不用人守着。
1. 点「同意」（`service.answer` → `hold` / `queue`）：只认放行名单里的人（没登记的仓库认被问的人
   或技术负责人）；开发类任务由平台记「批准合并 / 批准发布」，问题子任务停在
   `waiting_on.kind = ship`，还不算有结果，不交回调度员。
2. 要做的几步排在 `waiting_on.steps`：合并 → 等主干构建 → 发布。仓库登记了发布步骤时，一次同意
   从合并一路做到发完第一个环境，后面每个环境单独要一次同意。scheduler 每 5 秒 `tick`：
   认领一件，看一眼 GitHub、最多做一个动作，把做到哪写回去；进程没了从落库的地方接着做。
   一张卡上有几个 PR 的，先等每个都能合并了，按卡上的顺序全部合并，再依次发布（同一个仓库的几个
   合完只发一次）；哪一步没成就停下，后面的不做。每一步怎么做见 `ship_steps`。触发发布之前再看
   一次会带上什么、主干构建过没过（`_check`）：发到最后一个环境、有他在卡上没看过的，停下交回，
   写明是什么，重新发卡请他看（见 `ship_scope`）。一步就到最后环境的仓库，构建好之后先派 AI 员工
   在测试环境复测，通过了才接着上线（见 `retest`）。重新问时没有要他再看的变化，就沿用上次的同意
   接着做（见 `carry`）。
3. 身份：优先用点的人自己存的 GitHub 令牌（个人凭证 `GITHUB_PERSONAL_TOKEN`）；没有、或没有权限时，
   部署方配了已登记的 MCP 系统（`WORK_TASK_SHIP_SYSTEM`，token_delivery=mcp）就按点的人签发
   它的令牌、调它的合并、发布工具，并带上他本人点过同意的证明（`ship_proof`），不用他到那边再
   确认；都不行就私信请他填一份令牌，填好接着做。内部系统
   （`repo_gates.kind = internal`）的放行人是系统负责人，多半没有 GitHub 账号：不请他填，
   写明 MCP 系统为什么没做成，交回调度员去给他开权限。
4. 做完或做不成：结果写进问题子任务的结果和经过，卡片改成结果，子任务完成，平台照常交回
   调度员，写明接下来做什么。做不成的不从头重试：原因原样交回，由调度员安排处理好后重新问。
5. 整件事暂停时平台停在原地，不合并、不触发发布，继续推进后从原来的地方接着做；已经触发的发布
   在 GitHub 上停不了，它的结果也等继续后再看。
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Any

import httpx
from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.api_tasks.service import feishu_user_id
from coreman.core.audit import record_audit
from coreman.core.auth.system_access import SubjectUnavailable, token_subject
from coreman.core.auth.token_providers import TokenProviderError
from coreman.core.bus import outbox
from coreman.core.chat.liveness import escape_markdown
from coreman.core.db.models import (
    WORK_TASK_OPEN,
    BusinessSystem,
    CredentialRequest,
    OutboxItem,
    RepoGate,
    User,
    WorkTask,
    WorkTaskEvent,
)
from coreman.core.logging import failure_fields, get_logger
from coreman.core.systems_catalog import mcp_client
from coreman.core.systems_catalog.service import Issuance, Operator, issue_short_token
from coreman.core.work_tasks import (
    delivery,
    gate,
    github_person,
    merge_review,
    progress,
    retest,
    ship_proof,
    ship_scope,
    ship_steps,
    ship_wait,
)
from coreman.core.work_tasks.github_person import Person, Refused, Unavailable
from coreman.core.work_tasks.service import (
    SUMMARY_MAX,
    WorkTaskError,
    add_event,
    clip,
    name_of,
    now,
)
from coreman.core.work_tasks.ship_steps import Done, Failed, Later, parse_time
from coreman.core.work_tasks.waits import AFTER_MERGE

log = get_logger(__name__)

RELEASE_APPROVE = {"key": "release_ok", "label": "同意发布"}
REPO_URL = re.compile(r"^https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")
ENV_NAME = re.compile(r"^[\w.-]{1,40}$")
TAG_NAME = re.compile(r"^[\w.+-]{1,100}$")
PLACEHOLDER = re.compile(r"\{(\w+)\}")
TOKEN_TTL = 300
WORDS = {"merge": "合并", "release": "发布"}
APPROVED = {"merge": "merge_approved", "release": "release_approved"}
# 发布服务对没接入的仓库的固定答复里的这句：这类仓库由研发本人用个人 token 做。
PERSONAL_TOKEN = "由研发本人用自己的 GitHub 个人 token"
# 发布服务答复点的人在它那里没有权限。
DENIED = re.compile(
    r"无权限|没有权限|没有.{0,20}授权|未授权|permission denied|forbidden|not authorized", re.I
)
# 发布服务也写成没有权限、其实只是这次没执行的：要本人确认的没确认或作废了、刚做过还不知道结果、
# 次数到上限、写操作被暂停了。
NOT_RUN = re.compile(r"确认|结果未知|上限|暂停")
# 他本人在发布服务那边拒绝了；括号里是确认单和他写的原因。
DECLINED = re.compile(r"拒绝了这次操作(?:（(.*)）)?")

# 本人看着卡片点的同意。命令行和令牌（api）可能在 Agent 手里，在 GitHub 上批准的没看过卡片。
ON_CARD = ("web", "feishu")

# 一次 tick 最多看这么多件；同一次认领里最多连着走这么多步。
ROWS_MAX = 200
ROUNDS_MAX = 20
# 认领了这么久还没写回来：进程多半没了，别的进程接着做。
STALE = timedelta(minutes=5)
# GitHub 用不了：隔 15 秒起翻倍、最长 5 分钟再试，连着这么多次（约 2 小时）才算做不成。
ERRORS_MAX = 25
CRASHES_MAX = 5
CRASH_WAIT = timedelta(seconds=60)
# 合并工具说接下了、PR 还没合并：最多等这么久。
QUEUED_WAIT = timedelta(minutes=10)
# 工具可能等他本人确认了才答复。
CALL_TIMEOUT = 120.0
# 工具说还没执行、在等他本人确认：隔这么久再问一次，最多等这么久。
CONFIRM_POLL = 30
CONFIRM_WAIT = timedelta(minutes=50)
TOKEN_POLL = 15
# 等他填令牌时，原来的令牌隔这么久再试一次：他可能只在 GitHub 上给它补了权限。
TOKEN_PROBE = timedelta(minutes=2)
TOKEN_ASKS_MAX = 3
# 整件事暂停时隔这么多秒看一眼继续了没有；暂停的时间不算进这几种等待。
PAUSED_POLL = 15
WAITS = ("head_at", "quiet_at", "unknown_at", "run_at", "confirm_at", "others_at")
# 等一起上线的别的任务复测完：隔这么多秒再核对一次。
OTHERS_POLL = 30


@dataclass(frozen=True)
class Config:
    system: str = ""
    # 和那个系统共用的密钥，签本人点过的同意（见 `ship_proof`）。
    key: str = field(default="", repr=False)
    merge_tool: str = ""
    merge_args: str = ""
    release_tool: str = ""
    release_args: str = ""
    plan_tool: str = ""
    plan_args: str = ""
    # 发布失败的原因对得上这些（正则）的，隔一段时间再发一次，例如在等别人先确认。
    retry_on: tuple[str, ...] = ()

    def tool(self, action: str) -> str:
        if not self.system:
            return ""
        return self.merge_tool if action == "merge" else self.release_tool

    def args(self, action: str) -> str:
        return self.merge_args if action == "merge" else self.release_args

    def patterns(self) -> list[re.Pattern[str]]:
        found = []
        for text in self.retry_on:
            try:
                found.append(re.compile(text))
            except re.error:
                log.warning("work_task_release_retry_on_invalid")
        return found


def config() -> Config:
    try:
        from coreman.core.config import get_settings

        s = get_settings()
    except Exception:  # noqa: BLE001 拿不到配置（如测试环境）就当没配
        return Config()
    return Config(
        system=s.work_task_ship_system.strip(),
        key=s.work_task_ship_key.get_secret_value() if s.work_task_ship_key else "",
        merge_tool=s.work_task_merge_tool.strip(),
        merge_args=s.work_task_merge_args,
        release_tool=s.work_task_release_tool.strip(),
        release_args=s.work_task_release_args,
        plan_tool=s.work_task_release_plan_tool.strip(),
        plan_args=s.work_task_release_plan_args,
        retry_on=tuple(s.work_task_release_retry_on),
    )


# ---- 仓库登记的发布步骤 --------------------------------------------------------------------


def registered(found: RepoGate | None, env: str = "") -> dict[str, Any] | None:
    """这个仓库登记的发布步骤里发到 `env` 的那一步（不给就是第一步），按写进卡片的样子；
    没登记返回 None。登记了、但没有这个环境时抛 ValueError（原因写给员工看）。"""
    steps = list(found.releases or []) if found is not None else []
    if not steps:
        return None
    names = [str(step["env"]) for step in steps]
    if env and env not in names:
        raise ValueError(f"这个仓库登记的发布环境是 {'、'.join(names)}，release_env 填其中一个")
    at = names.index(env) if env else 0
    workflows = [str(step["workflow"]) for step in steps]
    return {
        "env": names[at],
        "workflow": workflows[at],
        # 别的环境也用这个流程：从运行记录看不出一次运行发的是哪个环境。
        **({"shared": True} if workflows.count(workflows[at]) > 1 else {}),
        "inputs": dict(steps[at].get("inputs") or {}),
        # 执行表结构改动时另外带的参数（见 `ship_steps.runs_migrations`）。
        **({"migrate": dict(extra)} if (extra := steps[at].get("migrate_inputs")) else {}),
        **({"before": names[at - 1]} if at else {}),
        **({"last": True} if at == len(names) - 1 else {"next_env": names[at + 1]}),
    }


def attach_release(merge: dict[str, Any], found: RepoGate | None) -> None:
    """合并卡：仓库登记了发布步骤时带上第一步，点一次同意就能合并完接着发。"""
    match = merge_review.PR_URL.match(str(merge.get("pr_url") or ""))
    step = registered(found)
    if found is not None and found.by_hand:
        merge["by_hand"] = True
    if step is None or match is None or merge.get("into"):
        # 不是合进默认分支的，发布流程发不到这次的改动。
        return
    owner, repo, _ = match.groups()
    merge["release"] = {
        "repo_url": f"https://github.com/{owner}/{repo}",
        "owner": owner,
        "repo": repo,
        **step,
        # 一步就到最后环境的：合并后先在测试环境复测，通过了才接着上线（见 `retest`）；登记里能关。
        **({"verify": True} if step.get("last") and _verifies(found) else {}),
    }


def _verifies(found: RepoGate | None) -> bool:
    return found is not None and all(
        step.get("verify") is not False for step in found.releases or []
    )


def attach_step(release: dict[str, Any], found: RepoGate | None, root: WorkTask | None) -> None:
    """发布卡：带上这次合并的提交和登记的这一步。没填版本的，后面的环境发前一个环境现在跑着的
    那个版本（验过的就是它）：之后又合并的还没到那里，不在这次里。"""
    repo = gate.normalize(str(release["repo_url"]))
    if root is not None and (sha := delivery.merge_sha(root, repo)):
        release["merge_sha"] = sha
    step = registered(found, str(release["env"]))
    if step is None:
        return
    release.update(step)
    if release.get("tag") or root is None or not step.get("before"):
        return
    before = delivery.latest(root, repo, step["before"])
    if before is not None and before.get("merge_sha"):
        release["merge_sha"] = before["merge_sha"]
        if before.get("tag"):
            release["tag"] = str(before["tag"])


# 合并卡上让这个 PR 先只合并的原因（卡上的键 → `held` 里的写法）。
ALSO = {"migrations": "schema", "money": "money"}


def hold_back(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """合并卡上这次先不发布的，把 `release` 换成 `held`（为什么）：

    - 别的仓库后面还有环境、这个一步就到正式环境的（with）：点的是「发到前面的环境」，不能让它跟着
      上线；等 `after` 里的仓库发正式时一起发。
    - 卡上有 PR 带表结构改动的（schema）：只合并，发布另外用发布卡问，写明要执行哪些。
    - 卡上有 PR 涉及钱、价格、预约报价的（money，员工发卡时写明）：同样只合并，上线另问一次。

    以前发出去的卡没有分开写，点了以后也按这个做。
    """
    after = [merge_review.repo_name(c) for c in cards if (c.get("release") or {}).get("next_env")]
    schema = any(card.get("migrations") for card in cards)
    money = any(card.get("money") for card in cards)
    out = []
    for card in cards:
        release = card.get("release")
        why: dict[str, Any] = {}
        if release and after and release.get("last"):
            # 它自己也带表结构改动、涉及钱的一起记下：等着一起发的时候也要写给调度员。
            own = [one for one in cards if _same_repo(one, card)]
            also = next((key for key in ALSO if any(one.get(key) for one in own)), "")
            why = {
                "why": "with",
                "after": list(dict.fromkeys(after)),
                **({"also": ALSO[also]} if also else {}),
            }
        elif release and (schema or money):
            why = {"why": "schema" if schema else "money"}
        if release and why:
            held = {key: value for key, value in release.items() if key != "plan"}
            card = {key: value for key, value in card.items() if key != "release"}
            card["held"] = {**held, **why}
        out.append(card)
    return out


def release_options(release: dict[str, Any]) -> list[dict[str, str]]:
    """发布卡上的选项：发到登记的最后一个环境的写明是上线。"""
    live = [bool(card.get("last")) for card in merge_review.each(release)]
    if all(live):
        return [{**RELEASE_APPROVE, "label": "同意上线（正式环境）"}]
    return [
        {**RELEASE_APPROVE, "label": "同意发布（含正式环境）"} if any(live) else {**RELEASE_APPROVE}
    ]


def stopped(root: WorkTask | None, release: dict[str, Any]) -> dict[str, Any]:
    """上次发到这个环境时停下来、要重新问的是什么（见 `_stopped`）。"""
    kept = ((root.delivery or {}) if root is not None else {}).get("stopped") or {}
    found = kept.get(repo_of(release)) or {}
    return found if found.get("env") == release.get("env") else {}


async def note_broken(root: WorkTask | None, release: dict[str, Any]) -> None:
    """发布卡：这次合并在主干上的构建没过的，写明是哪一项。平台读不到时按上次停下时看到的写；
    不记合并提交的任务（不是开发类），看的也是上次停下时的那个提交。"""
    known, note = stopped(root, release).get("broken") or {}, None
    sha = str(release.get("merge_sha") or known.get("sha") or "")
    if not sha or not release.get("workflow") or "replaces" in release:
        return
    if merge_review.token():
        path, latest = ship_steps.repo_path(release), not release.get("tag")
        async with httpx.AsyncClient(timeout=PLAN_TIMEOUT) as http:
            note = await ship_steps.broken(_reads(http), path, sha, latest=latest)
    if note is None:
        note = known.get("note") if known.get("sha") == sha else ""
    if note:
        release["broken"] = {"sha": sha, "note": note}


def merge_options(merge: dict[str, Any]) -> list[dict[str, str]]:
    """合并卡上的选项：仓库登记了发布步骤时，一次同意连着发到第一个环境。"""
    options = [dict(merge_review.APPROVE)]
    cards = merge_review.each(merge)
    if any(card.get("held") for card in cards) and not any(card.get("release") for card in cards):
        options = [{"key": merge_review.APPROVE["key"], "label": "同意，只合并"}]
    if releases := [card["release"] for card in cards if card.get("release")]:
        envs = {str(release["env"]) for release in releases}
        both, only = (
            ("同意，合并并上线（正式环境）", "只合并，先不上线")
            if all(release.get("last") for release in releases)
            else (
                "同意，合并并发布" + (f"到 {envs.pop()}" if len(envs) == 1 else ""),
                "只合并，先不发布",
            )
        )
        options = [
            {"key": merge_review.SHIP_KEY, "label": both},
            {"key": merge_review.APPROVE["key"], "label": only},
        ]
    if merge.get("light"):
        # 轻量通道：技术负责人看了 diff 觉得不该走快速通道，一键退回完整流程。
        options.append(dict(merge_review.FULL_FLOW))
    return options


async def busy(
    session: AsyncSession,
    root: WorkTask | None,
    *,
    pr_url: str = "",
    repo_url: str = "",
    env: str = "",
) -> str:
    """平台正在合并这个 PR（含合并后接着发布）、或正在把这个仓库发到这个环境：那件问题的编号。"""
    if root is None:
        return ""
    rows = await session.scalars(
        select(WorkTask).where(
            or_(WorkTask.root_id == root.id, WorkTask.parent_id == root.id),
            WorkTask.status == "waiting",
            WorkTask.waiting_on["kind"].astext == "ship",
        )
    )
    for row in rows:
        waiting = _state(row.waiting_on)
        if pr_url:
            same = any(merge_review.same_pr(url, pr_url) for url in waiting.get("prs") or [])
        else:
            same = any(
                step["do"] == "release"
                and repo_of(step["card"]) == gate.normalize(repo_url)
                and step["card"].get("env") == env
                for step in waiting["steps"]
            )
        if same:
            return row.code
    return ""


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
        **merge_review.said(args),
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
    elif gone := data.get("rolled_back_commits"):
        # 会撤下的提交查不到对应的 PR：列不出来，也要写明。
        plan["rolled_back_commits"] = gone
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
    if data.get("other_commits"):
        # 平台自己算的（见 `ship_steps.going_live`）：主干上看不出是哪个 PR 的提交；没列全。
        plan["others"] = [str(sha) for sha in data["other_commits"]][:PLAN_PRS_MAX]
        plan["others_count"] = len(data["other_commits"])
    if data.get("incomplete"):
        plan["incomplete"] = True
    return plan


def rolls_back(plan: dict[str, Any] | None) -> bool:
    """卡上写明了会撤下线上已有的改动。"""
    return bool(plan and (plan.get("rolled_back") or plan.get("rolled_back_commits")))


async def release_plans(
    session: AsyncSession,
    releases: list[dict[str, Any]],
    user: User,
    bot_id: uuid.UUID | None,
    issuance: Issuance | None,
) -> list[dict[str, Any] | None]:
    """发卡前查每个仓库这次会一起上线哪些 PR：以被问的人的身份调发布服务的只读工具；没配、或它
    答不了的，仓库登记了发布步骤就由平台照 GitHub 上的发布记录自己算。

    都不行的：没配返回 None（卡上不列），查不到返回 {"error": 原因}，卡上照实写列不出来。
    """
    cfg = config()
    got: tuple[str, str] | str | None = None
    if issuance is not None and cfg.system and cfg.plan_tool:
        got = await _token(
            session, cfg, cfg.plan_tool, user, name_of(user), "查发布范围", bot_id, issuance
        )

    async def one(release: dict[str, Any]) -> dict[str, Any] | None:
        asked = await _asked_plan(cfg, got, release) if got is not None else None
        if asked is not None and not asked.get("error"):
            return asked
        return await _own_plan(release) or asked

    return list(await asyncio.gather(*(one(release) for release in releases)))


async def _own_plan(release: dict[str, Any]) -> dict[str, Any] | None:
    """平台用自己的只读令牌算；没配令牌、仓库没登记发布步骤（没有发布记录可看）返回 None。"""
    if not merge_review.token() or not release.get("workflow"):
        return None
    async with httpx.AsyncClient(timeout=PLAN_TIMEOUT) as http:
        return plan_of(await ship_steps.going_live(_reads(http), release))


def _reads(http: httpx.AsyncClient) -> ship_steps.Reader:
    """平台用自己的只读令牌读 GitHub；读不到返回 None。"""

    async def get(path: str) -> Any:
        return await merge_review._get(path.removeprefix("/repos/"), http=http)

    return get


async def running(release: dict[str, Any]) -> tuple[ship_steps.Record | None, bool | None]:
    """平台用自己的只读令牌看这个环境现在跑着哪个版本、包不包含这次合并（None = 看不出来）；没配
    令牌、没有发布记录的是 (None, None)。"""
    if not merge_review.token():
        return None, None
    repo, sha = ship_steps.repo_path(release), str(release.get("merge_sha") or "")
    async with httpx.AsyncClient(timeout=PLAN_TIMEOUT) as http:
        get = _reads(http)
        online = await ship_steps.live(get, repo, str(release["env"]))
        if online is None or not sha:
            return online, None
        return online, await ship_steps.covers(get, repo, sha, online.sha)


async def _asked_plan(
    cfg: Config, got: tuple[str, str] | str, release: dict[str, Any]
) -> dict[str, Any]:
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
        async with mcp_client.make_http(got[0], timeout=PLAN_TIMEOUT) as client:
            result = await mcp_client.call_tool(
                got[0], got[1], cfg.plan_tool, render(cfg.plan_args, values), http=client
            )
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
    if ask.get("merge") and option in merge_review.APPROVE_KEYS:
        return "merge"
    if ask.get("release") and option == RELEASE_APPROVE["key"]:
        return "release"
    return None


def plan_steps(ask: dict[str, Any], option: str) -> list[dict[str, Any]]:
    """点了同意后平台要做的几步。登记了发布流程、没指定版本的，发布前先等主干构建好。

    有几项的先看每个 PR 能不能合并（ready），全部合并完再按同样的顺序发布，同一个仓库只发一次；
    每步带着是哪个 PR、哪个仓库（name），写进结果和进展里的每句话前面。有要先复测的（verify），
    各仓库的构建都等好、复测通过了，再依次发布。
    """
    steps: list[dict[str, Any]] = []
    builds: list[dict[str, Any]] = []
    releases: list[dict[str, Any]] = []
    if approved_action(ask, option) == "merge":
        cards = hold_back(merge_review.each(ask["merge"]))
        if len(cards) > 1:
            steps.append({"do": "ready", "card": {}})
        steps += [
            {"do": "merge", "card": card, "name": name}
            for card, name in zip(cards, merge_review.names(cards), strict=True)
        ]
        both = option == merge_review.SHIP_KEY
        going = [card["release"] for card in cards if both and card.get("release")]
    else:
        cards = going = merge_review.each(ask["release"])
    for release in _once(going):
        # 卡上列的发布范围只带编号，触发之前和现在的比（见 `_check`）；沿用上次同意的，比的是他那次
        # 看过的（`seen` 已经写好）。是不是回滚要告诉发布服务。
        card = {key: value for key, value in release.items() if key != "plan"}
        card.setdefault("seen", ship_scope.seen(release.get("plan")))
        if any(
            "migrations" not in one for one in cards if one.get("pr_url") and _same_repo(one, card)
        ):
            card["schema"] = {**(card.get("schema") or {"prs": []}), "unknown": True}
        if rolls_back(release.get("plan")):
            card["rollback"] = True
        name = merge_review.repo_name(card)
        if card.get("workflow") and not card.get("tag"):
            builds.append({"do": "build", "card": card, "name": name})
        releases.append({"do": "release", "card": card, "name": name})
    if tested := [step["card"] for step in releases if step["card"].get("verify")]:
        prs = [
            *(str(one["pr_url"]) for one in cards if one.get("pr_url")),
            *(url for card in tested for url in card.get("verify_prs") or []),
        ]
        steps += [*builds, _verify(tested, prs, cards), *releases]
    else:
        by_repo = {repo_of(step["card"]): step for step in builds}
        for step in releases:
            steps += [one for one in (by_repo.get(repo_of(step["card"])), step) if one]
    if len(cards) == 1:
        for step in steps:
            step.pop("name")
    return steps


def _verify(
    tested: list[dict[str, Any]], prs: list[str], cards: list[dict[str, Any]]
) -> dict[str, Any]:
    """上线前复测这一步：测哪几个仓库（`tested`）、哪几个 PR，带上卡上它们的报告。"""
    repos = {repo_of(card) for card in tested}
    reports = [card.get("report_url") for card in cards if repo_of(card) in repos]
    return {
        "do": "verify",
        # 空着：服务退回还没有这一步的版本时，它会把不认识的步骤当发布做，不能让它有东西可发。
        "card": {},
        "cards": tested,
        "name": "上线前",
        "prs": [url for url in prs if gate.normalize(url) in repos],
        "reports": list(dict.fromkeys(str(url) for url in reports if url)),
    }


def _same_repo(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return repo_of(a) == repo_of(b)


def _once(releases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一个仓库有几个 PR 的：发布只留一次。"""
    found: dict[str, dict[str, Any]] = {}
    for release in releases:
        found.setdefault(repo_of(release), release)
    return list(found.values())


async def able(session: AsyncSession, ask: dict[str, Any], action: str, user: User) -> bool:
    """平台能不能做：配了工具，或能用他自己的 GitHub 令牌做（合并，或仓库登记了发布步骤）。
    登记了的、研发还没存令牌也算能做：私信请他填一份就接着做。"""
    if config().tool(action):
        return True
    cards = merge_review.each(ask[action])
    known = all(card.get("release") or card.get("workflow") for card in cards)
    if await github_person.has_token(session, user.id):
        return known or action == "merge"
    return known and await _may_fill(session, cards)


async def _may_fill(session: AsyncSession, cards: list[dict[str, Any]]) -> bool:
    """没存 GitHub 令牌的人能不能请他填一份：这些仓库里有研发放行的才行。都是内部系统的，
    放行的是系统负责人，多半没有 GitHub 账号。"""
    found = [await gate.lookup(session, repo_of(card)) for card in cards]
    return any(row is None or row.kind != "internal" for row in found)


def permitted(root: WorkTask, ask: dict[str, Any], user_id: uuid.UUID) -> bool:
    """合并卡、发布卡他能不能点同意：仓库登记了放行人的只认名单里的人；没登记的只认被问的人
    或这件事的技术负责人。代表人、管理员不能替他们点。"""
    if gate.approvers(ask):
        return gate.may_approve(ask, user_id)
    tech = ((root.owners or {}).get("tech") or {}).get("id")
    return str(user_id) in (str(ask.get("to_user_id") or ""), str(tech or ""))


async def hold(
    session: AsyncSession,
    row: WorkTask,
    user: User,
    option: str,
    *,
    how: str = "",
    channel: str = "web",
) -> str | None:
    """在合并卡、发布卡上点了同意：核对是谁点的（不能点的抛 403），返回要平台做的事
    （平台做不了时 None）。平台做时，由平台记批准这一步。`how`：不是在卡上点的，怎么同意的；
    `channel`：从哪里答的，涉及钱、有表结构改动的合并只认在卡上点的。"""
    ask = row.ask or {}
    action = approved_action(ask, option)
    if action is None:
        return None
    root = await delivery.root_of(session, row)
    if not permitted(root, ask, user.id):
        who = "这个仓库放行名单里的人" if gate.approvers(ask) else "被问的人或技术负责人"
        raise WorkTaskError(403, f"{WORDS[action]}要{who}自己看过点同意，别人不能代点")
    if action == "merge" and channel not in ON_CARD:
        from coreman.core.work_tasks import early_approval  # 它引用本模块

        for card in merge_review.each(ask["merge"]):
            if why := await early_approval.must_click(session, root, card):
                raise WorkTaskError(403, f"{why}：要他本人在飞书的卡片或任务页上点同意")
    if not await able(session, ask, action, user):
        return None
    # GitHub 通知、平台合并发布时也在改这一行；两张卡前后脚点同意时，后一张要看得到前一张。
    await session.refresh(root, with_for_update=True)
    for card in merge_review.each(ask[action]):
        if doing := await busy(
            session,
            root,
            pr_url=str(card.get("pr_url") or ""),
            repo_url=str(card.get("repo_url") or ""),
            env=str(card.get("env") or ""),
        ):
            raise WorkTaskError(409, f"{doing} 已经点过同意，平台正在做，不用再点")
    await approve(session, root, user, ask, action, how=how)
    return action


async def unready(
    session: AsyncSession, root: WorkTask, user_id: uuid.UUID, ask: dict[str, Any]
) -> str:
    """这张合并卡由他点同意还差什么，写给点的人看；空 = 他可以点（发布卡、不是开发类的不看）。

    发卡时是按问的那个人核对的；名单里别的人也能点，换人点的时候也要再看一遍。
    """
    if root.goal_kind != "development" or not ask.get("merge"):
        return ""
    for card in merge_review.each(ask["merge"]):
        url, light = str(card["pr_url"]), bool(card.get("light"))
        # 已经合并了的（几个 PR 一起问，它只差发布）不用再验收。
        if card.get("merged"):
            continue
        if delivery.acceptance_gap(root, user_id, url, str(card.get("head") or ""), light):
            # 缺什么那段是写给员工看的（记哪个阶段、填哪个参数），点按钮的人只要知道找谁。
            return (
                "需求负责人还没验收这张卡上的提交。请他先验收，"
                "或让牵头的 AI 员工补好验收后重新发合并卡"
            )
        if light or str(user_id) in delivery.settlers(root):
            continue
        if wrong := await delivery.complaints(session, root, url):
            return (
                f"有人验收时说有问题、还没有复验通过：{wrong}。"
                "请他复验通过，或请需求负责人、技术负责人看过再定"
            )
    return ""


async def approve(
    session: AsyncSession,
    root: WorkTask,
    user: User,
    ask: dict[str, Any],
    action: str,
    *,
    carried: str = "",
    how: str = "",
) -> None:
    """开发类任务由平台记批准这一步，拍板人就是点的人。`carried`：沿用上次的同意时，沿用自哪里；
    `how`：不是在卡上点的（在 GitHub 上批准的），照实写。"""
    if root.goal_kind != "development":
        return
    how = carried or how or "在卡上点了同意"
    merge = ask.get("merge") or {}
    light = bool(merge.get("light"))
    # 已经合并了的（几个 PR 一起问，它只差发布）不用再验收。
    prs = {
        str(card["pr_url"]): str(card.get("head") or "")
        for card in (merge_review.each(merge) if action == "merge" else [])
        if not card.get("merged")
    }
    if why := await unready(session, root, user.id, ask):
        raise WorkTaskError(409, f"还不能合并：{why}")
    if unseen := {
        url: head for url, head in prs.items() if delivery.needs_acceptance(root, url, head)
    }:
        # 合并卡问的就是需求负责人，或轻量通道上技术负责人看过 diff：点同意同时算验收
        # （绑定卡上的提交），先记验收再记批准合并。
        delivery.record_approval(
            session,
            root,
            "accepted",
            user,
            {**delivery.bound(unseen), **({"note": delivery.LIGHT_NOTE} if light else {})},
            how=how,
        )
    extra = {key: merge[key] for key in ("preview_url", "report_url", "head") if merge.get(key)}
    if light:
        extra["lane"] = "light"
    if len(prs) > 1:
        extra["prs"] = list(prs)
    if not any(card.get("next_env") for card in merge_review.each(ask.get("release") or {})):
        # 登记了好几个环境的，发到最后一个才算上线：前面的环境不记批准发布。
        if carried:
            extra["note"] = carried
        delivery.record_approval(session, root, APPROVED[action], user, extra, how=how)
    from coreman.core.work_tasks import group_manage

    await group_manage.sync_name(session, root)


async def void(
    session: AsyncSession, given: WorkTaskEvent, *, built: bool = False, own: bool = False
) -> bool:
    """他这次点了同意（`given`），后来（包括沿用这次同意再做的时候）在发布服务那边拒绝了、一直
    没确认，或平台停下来要他看过新卡再点（`reask`），或不知道发没发出去（`interrupted`，沿用就
    可能重复发布）：这次同意不能再用。`built`：因为主干构建没过停下的，现在构建好了，不算。`own`：
    只问他还同不同意自己这几个 PR 上线，平台因为别的停下的都不算。"""
    stopped = WorkTaskEvent.agent_detail["reask"].astext
    asked_again = (
        []
        if own
        else [
            stopped != "build" if built else stopped.is_not(None),
            WorkTaskEvent.agent_detail.has_key("interrupted"),
        ]
    )
    again = select(WorkTaskEvent.work_task_id).where(
        WorkTaskEvent.kind == "ship",
        WorkTaskEvent.agent_detail["carried"].astext == str(given.id),
    )
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            or_(
                WorkTaskEvent.work_task_id == given.work_task_id,
                WorkTaskEvent.work_task_id.in_(again),
            ),
            WorkTaskEvent.kind == "ship",
            or_(
                WorkTaskEvent.agent_detail.has_key("confirm"),
                *asked_again,
            ),
        )
        .limit(1)
    )
    return found is not None


async def withdrawn(
    session: AsyncSession,
    root: WorkTask,
    given: WorkTaskEvent,
    action: str,
    same: Callable[[dict[str, Any]], bool],
) -> bool:
    """他点了同意（`given`）之后，又为同一件（`same`）发过卡，那张没人点就收掉了：多半是他打字说
    先不合、先不发，调度员按提示记成完成或取消的。原来那次同意不能再用。还没答的不算改口。"""
    later = (WorkTaskEvent.id > given.id, WorkTaskEvent.work_task_id != given.work_task_id)
    return await unclicked(session, root, action, same, *later)


async def unclicked(
    session: AsyncSession,
    root: WorkTask,
    action: str,
    same: Callable[[dict[str, Any]], bool],
    *after: ColumnElement[bool],
) -> bool:
    """为同一件（`same`）发过的卡，有没有没人点就收掉了的；`after`：只看这样收掉的（按收掉的那条
    经过说）。"""
    ended = (
        select(WorkTaskEvent.work_task_id)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            delivery.under(root),
            WorkTask.status.in_(("done", "cancelled")),
            WorkTaskEvent.kind.in_(("done", "cancelled")),
            *after,
        )
    )
    replied = select(WorkTaskEvent.work_task_id).where(
        WorkTaskEvent.work_task_id.in_(ended), WorkTaskEvent.kind == "answer"
    )
    cards = await session.scalars(
        select(WorkTaskEvent.agent_detail).where(
            WorkTaskEvent.work_task_id.in_(ended),
            WorkTaskEvent.work_task_id.not_in(replied),
            WorkTaskEvent.kind == "asked",
        )
    )
    return any(did == action and same(card) for one in cards for did, card, _ in answered(one))


async def cleared(session: AsyncSession, root: WorkTask, user: User) -> list[str]:
    """他在这件事的合并卡、发布卡上点过同意、还没做成的：派员工以他的身份去做时写进本轮，
    不用再请他批一次。同一个 PR、同一个环境只看最近一次答复，点过同意之后又说先不的不算
    （在发布服务那边拒绝了也是），点过同意的那件后来取消了的不算；平台自己正在做的也不列，免得员工再
    做一遍。他同意的是复测通过后再上线的，还没通过的也不列：重新问时平台会先复测。前面各批的已经交付：
    只留还开着的 PR 的合并。没在卡上点、平台按 GitHub 上的批准办的（`exact`）不列：没合成的重新问，
    由平台再核对。同意之后有人在 PR 上说过话、要求修改的也不列：重新问，平台看要不要他再点。
    整件事暂停着的一件都不列：点过同意的现在也不做。"""
    if progress.is_paused(root):
        return []
    opened = delivery.open_prs(root)
    events = await session.execute(
        select(WorkTaskEvent, WorkTask.status, WorkTask.root_id, WorkTask.parent_id)
        .join(WorkTask, WorkTask.id == WorkTaskEvent.work_task_id)
        .where(
            delivery.under(root),
            WorkTaskEvent.kind == "answer",
            WorkTaskEvent.actor_id == str(user.id),
        )
        .order_by(WorkTaskEvent.id.desc())
    )
    seen: set[tuple[str, str]] = set()
    lines = []
    for event, status, *above in events:
        for action, card, agreed in answered(event.agent_detail or {}):
            merging = action == "merge"
            kept = merging and merge_review.pr_key(str(card.get("pr_url"))) in opened
            if root.id not in above and not kept:
                continue
            key = (
                ("merge", str(card.get("pr_url")))
                if merging
                else (str(card.get("repo_url")), str(card.get("env")))
            )
            if key in seen:
                continue
            seen.add(key)
            if (
                not agreed
                or card.get("exact")
                or status == "cancelled"
                or _did(root, action, card, event.created_at)
                or await void(session, event)
                or await withdrawn(session, root, event, action, partial(_same_card, card))
                or (card.get("verify") and not await retest.cleared(session, event))
                or (root.goal_kind != "development" and await _took(session, event))
                or await _second_thoughts(session, root, user, event, action, card)
            ):
                continue
            if await busy(
                session,
                root,
                pr_url=key[1] if merging else "",
                repo_url="" if merging else key[0],
                env="" if merging else key[1],
            ):
                continue
            what = (
                f"合并 {card.get('pr_url')}（提交 {str(card.get('head') or '')[:7]}）"
                if merging
                else f"把 {card.get('repo_url')} 发布到 {card.get('env')}"
                + (f"（版本 {card['tag']}）" if card.get("tag") else "")
            )
            name = "合并卡" if (event.agent_detail or {}).get("merge") else "发布卡"
            lines.append(f"{name_of(user)}已在{name}上同意{what}")
    return lines


async def _second_thoughts(
    session: AsyncSession,
    root: WorkTask,
    user: User,
    given: WorkTaskEvent,
    action: str,
    card: dict[str, Any],
) -> bool:
    """他同意之后有没有人在这几个 PR 上说过话、要求修改；一轮开始时用，只看 GitHub 通知过的。"""
    from coreman.core.work_tasks import carry, early_approval  # 它们引用本模块

    prs = [card]
    if action == "release":
        repo = gate.normalize(str(card.get("repo_url") or ""))
        prs = carry.shipped(root, repo, carry.merged_by(given.agent_detail, card), card.get("plan"))
    for pr in prs:
        if await early_approval.doubted(session, root, pr, user, given.created_at, read=False):
            return True
    return False


async def _took(session: AsyncSession, given: WorkTaskEvent) -> bool:
    """这次同意平台自己接过去做了。不是开发类的不记合并、发布，看不出做成了没有：不能再叫员工做
    一遍，没做成的重新问一次，平台沿用这次同意接着做。"""
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(WorkTaskEvent.work_task_id == given.work_task_id, WorkTaskEvent.kind == "ship")
        .limit(1)
    )
    return found is not None


def answered(detail: dict[str, Any]) -> list[tuple[str, dict[str, Any], bool]]:
    """一次答复涉及的合并、发布，各自同意了没有。"""
    chosen = str(detail.get("chosen") or "")
    if merge := detail.get("merge"):
        cards = hold_back(merge_review.each(merge))
        return [
            *(
                ("merge", card, chosen in merge_review.APPROVE_KEYS)
                for card in cards
                if not card.get("merged")
            ),
            *(
                ("release", card["release"], chosen == merge_review.SHIP_KEY)
                for card in cards
                if card.get("release")
            ),
            # 这次先不发布的（见 `hold_back`）只问了合并，上线另问一次：之前连着上线的同意不能再拿来
            # 上线。
            *(("release", card["held"], False) for card in cards if card.get("held")),
        ]
    if release := detail.get("release"):
        agreed = chosen == RELEASE_APPROVE["key"]
        return [("release", card, agreed) for card in merge_review.each(release)]
    return []


def _did(root: WorkTask, action: str, card: dict[str, Any], since: datetime) -> bool:
    """他同意之后已经合并、发过了。"""
    data = root.delivery or {}

    def after(entry: dict[str, Any]) -> bool:
        return (parse_time(entry.get("at")) or since) > since

    def same(entry: dict[str, Any]) -> bool:
        # 一件事有几个 PR：合并的是不是这一个。没写是哪个的（员工自己记的）照样算。
        return action != "merge" or not entry.get("url") or _same_pr(entry, card)

    stage = "merged" if action == "merge" else "released"
    if any(h.get("stage") == stage and after(h) and same(h) for h in data.get("history") or []):
        return True
    return action == "release" and any(
        d.get("conclusion") == "success"
        and d.get("repo") == repo_of(card)
        and d.get("env") == card.get("env")
        and after(d)
        for d in data.get("deployments") or []
    )


def _same_card(card: dict[str, Any], other: dict[str, Any]) -> bool:
    """合并的是同一个 PR，或发布的是同一个仓库、同一个环境。"""
    if card.get("pr_url"):
        return merge_review.same_pr(str(card["pr_url"]), str(other.get("pr_url") or ""))
    return repo_of(card) == repo_of(other) and card.get("env") == other.get("env")


def _same_pr(entry: dict[str, Any], card: dict[str, Any]) -> bool:
    return merge_review.same_pr(str(entry.get("url") or ""), str(card.get("pr_url") or ""))


def manual_note(ask: dict[str, Any], option: str, *, led: bool = True) -> str:
    """点了同意、但平台没配去做：交回时写明，由员工照旧去做。`led`：是不是调度员牵头的事；直接派给
    员工的不记阶段，他就是代表人时自己做。"""
    action = approved_action(ask, option)
    if action is None:
        return ""
    word = WORDS[action]
    if not led:
        return (
            f"（平台没配{word}：他同意的就是这张卡上写的，由你去{word}。你这一轮就是以他的身份做的，"
            f"直接{word}；不是的，用 create_task 派 AI 员工以他的身份{word}（on_behalf_of 填他））"
        )
    cards = merge_review.each(ask[action])
    if action == "release" and any(card.get("next_env") for card in cards):
        # 后面还有环境要发：发到最后一个才记批准发布。
        noted = ""
    else:
        where = "，url 写 PR" if action == "merge" else "，url 写仓库、release_env 写卡上的环境"
        noted = f"先用 record_stage 记 {APPROVED[action]}（approver_id 填他{where}），再"
    return f"（平台没配{word}：{noted}派做这个 PR 的 AI 员工以他的身份{word}（on_behalf_of 填他））"


def queue(
    row: WorkTask,
    user: User,
    action: str,
    ask: dict[str, Any],
    option: str,
    agreed: dict[str, str],
) -> str:
    """问题子任务停在「平台正在做」：不算有结果，做完才交回调度员。返回经过里记的那句。

    `agreed`：他在哪张卡上（code）、什么时候（at）、从哪里（channel）点的同意。
    """
    steps = plan_steps(ask, option)
    row.status, row.closed_at = "waiting", None
    row.waiting_on = {
        "kind": "ship",
        "action": action,
        "state": "queued",
        "user_id": str(user.id),
        "ask_id": ask.get("id"),
        "human_text": (line := _doing(name_of(user), steps)),
        "queued_at": now().isoformat(),
        "agreed": agreed,
        "steps": steps,
        "memo": {},
        # 接着发布时也算在做这几个 PR（见 `busy`）。
        **({"prs": prs} if (prs := _prs(steps)) else {}),
    }
    return line


def _prs(steps: list[dict[str, Any]]) -> list[str]:
    return [str(step["card"].get("pr_url") or "") for step in steps if step["do"] == "merge"]


def _doing(who: str, steps: list[dict[str, Any]]) -> str:
    """平台正在做什么，写在卡片上的一句。"""
    merges = [step for step in steps if step["do"] == "merge" and not step["card"].get("merged")]
    releases = [step["card"] for step in steps if step["do"] == "release"]
    envs = "、".join(dict.fromkeys(str(card.get("env")) for card in releases))
    if not merges:
        what = f"把 {len(releases)} 个仓库" if len(releases) > 1 else ""
        return f"平台正在以{who}的身份{what}发布到 {envs}"
    line = f"平台正在以{who}的身份合并" + (f" {len(merges)} 个 PR" if len(merges) > 1 else "")
    if any(step["do"] == "verify" for step in steps):
        return f"{line}，合并后先在测试环境复测，通过了接着发布到 {envs}"
    return line + (f"，合并后接着发布到 {envs}" if envs else "")


# ---- 平台去做：认领、走一步、写回来 --------------------------------------------------------


Factory = async_sessionmaker[AsyncSession]


@dataclass(frozen=True)
class NeedToken:
    """他没有能用的 GitHub 令牌：私信请他填一份，填好接着做。"""


Outcome = Later | Done | Failed | NeedToken


@dataclass
class _Job:
    """认领的一件：这一步要用的都先读好，和外部打交道时不占着数据库。"""

    factory: Factory
    issuance: Issuance
    cfg: Config
    at: datetime
    # 做到哪了（`waiting_on` 的副本）：这一步直接改它，做完写回去。
    waiting: dict[str, Any]
    user_id: uuid.UUID
    who: str
    bot_id: uuid.UUID | None
    gh: Person
    # 没有能用的 GitHub 令牌时能不能请他填（见 `_may_fill`；存过的人可以请他换一份）。
    may_fill: bool
    # 等构建、核对线上版本按哪次合并的提交（见 `_sha`）；这个仓库最后一次合并的提交。
    sha: str
    last: str
    # 这件事里别的没记过合并的 PR（见 `others`）；发布成功后读一遍它们现在什么样，记在 `seen`。
    others: list[str] = field(default_factory=list)
    # 这件事在这个仓库合并过的 PR：发布卡没列出范围时，它们不算多带的。
    mine: set[int] = field(default_factory=set)
    seen: dict[str, merge_review.PullRequest] = field(default_factory=dict)
    # 哪一件合并、发布问题。
    row_id: int = 0
    # 只在这次认领里有效的记号：刚写下「正在触发」（mcp，断了再来的进程没有它，就不会重复发布）、
    # 正在用原来的令牌再试一次（probe）。
    fresh: set[str] = field(default_factory=set)

    @property
    def step(self) -> dict[str, Any]:
        step: dict[str, Any] = self.waiting["steps"][0]
        return step

    @property
    def rest(self) -> list[dict[str, Any]]:
        """做完这一步后面还有哪些。"""
        rest: list[dict[str, Any]] = self.waiting["steps"][1:]
        return rest

    @property
    def do(self) -> str:
        return str(self.step["do"])

    @property
    def action(self) -> str:
        return _action(self.do)

    @property
    def card(self) -> dict[str, Any]:
        card: dict[str, Any] = self.step["card"]
        return card

    @property
    def memo(self) -> dict[str, Any]:
        memo: dict[str, Any] = self.waiting["memo"]
        return memo


def _action(do: str) -> str:
    return "merge" if do in ("ready", "merge") else "release"


def repo_of(card: dict[str, Any]) -> str:
    """合并卡、发布卡上这一项是哪个仓库的（`<组织>/<仓库>`）。"""
    return gate.normalize(str(card.get("pr_url") or card.get("repo_url") or ""))


def _state(raw: dict[str, Any] | None) -> dict[str, Any]:
    """做到哪了。升级之前排上的没有步骤清单，补成现在的样子。"""
    waiting = copy.deepcopy(raw or {})
    if "pr_url" in waiting:
        waiting["prs"] = [waiting.pop("pr_url")]
    if "steps" not in waiting:
        action = "release" if waiting.get("action") == "release" else "merge"
        card = waiting.pop(action, None) or {}
        waiting["steps"] = [{"do": action, "card": card}]
        # 正在触发发布时断的：不知道触发没触发。
        cut = action == "release" and waiting.get("state") == "running"
        waiting["memo"] = {"mcp": "sending"} if cut else {}
        waiting["prs"] = _prs(waiting["steps"])
    if merged := waiting.get("merged"):
        # 以前只记了提交。
        waiting["merged"] = {
            repo: {"sha": one} if isinstance(one, str) else one for repo, one in merged.items()
        }
    _add_verify(waiting)
    return waiting


def _add_verify(waiting: dict[str, Any]) -> None:
    """卡上写着先复测再上线、步骤却是升级之前的进程排的（没有复测这一步，也没复测过）：在上线之前
    补上。已经触发过的那次发布拦不住了，只管它后面的。"""
    steps, memo = waiting["steps"], waiting.get("memo") or {}
    if waiting.get("retested") or any(step["do"] == "verify" for step in steps):
        return
    sent = steps[0]["do"] == "release" and any(
        memo.get(k) for k in ("run", "tried", "sending", "mcp", "last")
    )
    first = next(
        (
            at
            for at, step in enumerate(steps)
            if at >= int(sent) and step["do"] == "release" and step["card"].get("verify")
        ),
        None,
    )
    if first is None:
        return
    rest = steps[first:]
    tested = [step["card"] for step in rest if step["card"].get("verify")]
    merges = [step["card"] for step in steps if step["do"] == "merge"]
    added = _verify(tested, [str(url) for url in waiting.get("prs") or []], merges)
    if not _several(steps[0]):
        added.pop("name")
    waiting["steps"] = [
        *steps[:first],
        *(step for step in rest if step["do"] == "build"),
        added,
        *(step for step in rest if step["do"] != "build"),
    ]
    if first == 0:
        # 记着的是发布那一步核对过什么：复测完再重新核对。
        waiting["memo"] = {}


def _sha(root: WorkTask, waiting: dict[str, Any], card: dict[str, Any]) -> str:
    """这一步等构建、核对线上版本按哪次合并：这张卡自己合并的（读不到提交就是空，不能拿以前的
    合并去核对）；写明了版本的、发到后面环境的，按卡上写的那次；其余按最后一次合并。"""
    repo = repo_of(card)
    if mine := (waiting.get("merged") or {}).get(repo):
        return str(mine.get("sha") or "")
    if card.get("tag") or card.get("before"):
        return str(card.get("merge_sha") or "")
    return delivery.merge_sha(root, repo)


def _due(waiting: dict[str, Any], at: datetime) -> bool:
    claimed = parse_time(waiting.get("claimed_at"))
    if claimed is not None and at - claimed < STALE:
        return False
    later = parse_time(waiting.get("next_at"))
    return later is None or later <= at


async def tick(
    factory: Factory,
    at: datetime,
    issuance: Issuance,
    *,
    base_url: str,
    http: httpx.AsyncClient | None = None,
) -> int:
    """把到点的合并、发布各往前推一步，返回推了几件。`http`：连 GitHub 用的（测试里替换）。"""
    async with factory() as session:
        rows = await session.execute(
            select(WorkTask.id, WorkTask.waiting_on)
            .where(WorkTask.status == "waiting", WorkTask.waiting_on["kind"].astext == "ship")
            .order_by(WorkTask.id)
            .limit(ROWS_MAX)
        )
        due = [row_id for row_id, waiting in rows if _due(waiting, at)]
    if not due:
        return 0
    client = http or httpx.AsyncClient(timeout=github_person.TIMEOUT)
    done, start = 0, time.monotonic()
    try:
        for row_id in due:
            # 前面几件可能花了好几分钟：认领时间按现在记，不然刚认领就算过期、被别的进程接走。
            moment = at + timedelta(seconds=int(time.monotonic() - start))
            if not await _claim(factory, row_id, moment):
                continue
            done += 1
            try:
                await _run(factory, row_id, moment, issuance, client, base_url=base_url)
            except Exception as exc:  # noqa: BLE001 一件出错不拖累别的，过一会儿从落库的地方再来
                log.warning("work_task_ship_failed", work_task_id=row_id, **failure_fields(exc))
                await _crashed(factory, row_id, moment, base_url=base_url)
    finally:
        if http is None:
            await client.aclose()
    return done


async def _claim(factory: Factory, row_id: int, at: datetime) -> bool:
    async with factory() as session:
        row = await session.get(
            WorkTask, row_id, with_for_update={"skip_locked": True}, populate_existing=True
        )
        if row is None or not progress.shipping(row) or not _due(row.waiting_on or {}, at):
            return False
        row.waiting_on = {**_state(row.waiting_on), "claimed_at": at.isoformat()}
        await session.commit()
        return True


async def _claimed(
    session: AsyncSession, row_id: int, at: datetime, *, lock: bool = False
) -> WorkTask | None:
    """还归这次认领管（没被取消、没被别的进程接走）的那件。"""
    row = await session.get(
        WorkTask, row_id, with_for_update=True if lock else None, populate_existing=True
    )
    if row is None or not progress.shipping(row):
        return None
    return row if (row.waiting_on or {}).get("claimed_at") == at.isoformat() else None


async def _run(
    factory: Factory,
    row_id: int,
    at: datetime,
    issuance: Issuance,
    client: httpx.AsyncClient,
    *,
    base_url: str,
) -> None:
    cfg, fresh = config(), set[str]()
    for _ in range(ROUNDS_MAX):
        async with factory() as session:
            row = await _claimed(session, row_id, at)
            if row is None:
                return
            job, result = await _load(session, row, factory, issuance, cfg, client, at, fresh)
        if result is None:
            try:
                result = await _step(job)
                job.waiting.pop("errors", None)
            except Unavailable:
                result = _backoff(job)
            result = _named(job.step, result)
        async with factory() as session:
            row = await _claimed(session, row_id, at, lock=True)
            if row is None:
                return
            again = await _save(session, row, job, result, base_url=base_url)
            await session.commit()
        if not again:
            return
    log.warning("work_task_ship_rounds", work_task_id=row_id)


async def _load(
    session: AsyncSession,
    row: WorkTask,
    factory: Factory,
    issuance: Issuance,
    cfg: Config,
    client: httpx.AsyncClient,
    at: datetime,
    fresh: set[str],
) -> tuple[_Job, Outcome | None]:
    """这一步要用的东西。第二项非空：现在还不能做（整件事暂停、在等他填令牌、他停用了），
    直接按它处理。"""
    waiting = _state(row.waiting_on)
    user_id = uuid.UUID(str(waiting["user_id"]))
    user = await session.get(User, user_id)
    who = name_of(user) if user is not None else "点同意的人"
    found = await github_person.tokens(session, issuance.cipher, user_id, row.requester_bot_id)
    root = await delivery.root_of(session, row)
    step = waiting["steps"][0]
    repo = repo_of(step["card"])
    job = _Job(
        factory=factory,
        issuance=issuance,
        cfg=cfg,
        at=at,
        waiting=waiting,
        user_id=user_id,
        who=who,
        bot_id=row.requester_bot_id,
        gh=Person(client, [token.value for token in found], merge_review.token()),
        may_fill=bool(found)
        or await _may_fill(session, [s["card"] for s in waiting["steps"] if s["card"]]),
        sha=_sha(root, waiting, step["card"]),
        last=delivery.merge_sha(root, repo),
        others=await others(session, root, {repo}) if step["do"] == "release" else [],
        mine=own_prs(root, repo),
        row_id=row.id,
        fresh=fresh,
    )
    if job.do == "verify":
        # 复测的结论绑着这次合并的提交。
        job.memo.setdefault(
            "commits", {repo_of(card): _sha(root, waiting, card) for card in step["cards"]}
        )
    if root.status == "cancelled":
        return job, Failed("这件事已经取消了")
    if progress.is_paused(root):
        _untouched(waiting, at, fresh)
        return job, _paused(waiting)
    if "paused" in waiting:
        waiting["human_text"] = waiting.pop("paused")
        if job.do == "ready":
            waiting["memo"] = {}
        for key in (*WAITS, *(["since"] if job.do in ("build", "verify") else [])):
            job.memo.pop(key, None)
        if job.do == "release" and not (job.memo.get("run") or _unsure(job.memo)):
            # 还没触发：停了多久都可能，这期间主干会有别的改动，重新核对一次会带上什么。已经发出去、
            # 不知道收没收到的不清：找到了要按发之前核对的写结果，确实没有、再触发时会重新核对。
            for key in ("checked", "extra", "unsure"):
                job.memo.pop(key, None)
    if user is None or user.status != "active":
        _untouched(waiting, at, fresh)
        return job, _sent(waiting, f"{who}已停用") or Failed(
            f"{who}已停用，平台没法以他的身份{WORDS[job.action]}"
        )
    if waiting.get("state") == "token" and not _unsure(job.memo):
        return job, await _filled(session, job, found)
    return job, None


def _untouched(waiting: dict[str, Any], at: datetime, fresh: set[str]) -> None:
    """刚记下要触发、还没去调就停下了：没有触发过，不能当成断在半路。"""
    if "mcp" in fresh:
        fresh.discard("mcp")
        waiting["memo"].pop("mcp")
    if waiting["memo"].get("sending") == at.isoformat():
        waiting["memo"].pop("sending")


def _sent(waiting: dict[str, Any], why: str) -> Failed | None:
    """因为 `why` 不往下做了，而这次发布已经触发、或不知道触发没触发：不能说成没有发布。"""
    step, memo = waiting["steps"][0], waiting["memo"]
    if step["do"] != "release":
        return None
    if memo.get("run"):
        url = str(memo.get("run_url") or "")
        shown = f"（{url}）" if url else ""
        return Failed(f"{why}，看不到发布结果{shown}", {"url": url, "interrupted": True})
    if _unsure(memo) or memo.get("mcp"):
        return ship_steps.unknown(str(step["card"].get("env") or ""))
    return None


def _paused(waiting: dict[str, Any]) -> Later:
    """整件事暂停了：停在原地，不做新的动作。"""
    waiting.setdefault("paused", waiting.get("human_text"))
    sent = waiting["memo"].get("run_url") if waiting["steps"][0]["do"] == "release" else ""
    return Later(
        PAUSED_POLL,
        "任务暂停了，平台先不往下做"
        + (f"（已经触发的发布会自己跑完：{sent}）" if sent else "")
        + "；在进展卡或任务页上点「继续推进」后接着做",
    )


def _of(step: dict[str, Any]) -> str:
    """一张卡上有几项的，每句话前面写明说的是哪个 PR、哪个仓库；只有一项的不写。"""
    return f"{step['name']}：" if step.get("name") else ""


def _named(step: dict[str, Any], result: Outcome) -> Outcome:
    name = _of(step)
    if not name or isinstance(result, NeedToken):
        return result
    if isinstance(result, Later):
        return replace(result, text=f"{name}{result.text}") if result.text else result
    return replace(result, line=f"{name}{result.line}") if result.line else result


async def _step(job: _Job) -> Outcome:
    if job.do == "ready":
        return await _ready(job)
    if job.do == "merge":
        return await _merge(job)
    if job.do == "build":
        if not job.sha:
            return Done()
        built = await ship_steps.build(job.gh, job.card, job.memo, job.at, sha=job.sha)
        if isinstance(built, Done) and (note := built.detail.get("note")):
            return _unbuilt(job, str(note)) or built
        return built
    if job.do == "verify":
        return await retest.step(job)
    if job.do == "release":
        return await _release(job)
    # 更新的版本排的步骤，退回这个版本以后不知道怎么做：不能当成别的做。
    return Failed(f"平台现在的版本不认识「{job.do}」这一步，没有接着做")


def _unbuilt(job: _Job, note: str) -> Failed | None:
    """主干构建没过、要发的又是最后一个环境：停下，请他看着新卡再定。卡上已经写明了的照发。"""
    card = job.card
    if not card.get("last") or (card.get("broken") or {}).get("sha") == job.sha:
        return None
    return Failed(
        f"{note}，没有发布到 {card['env']}（正式环境）",
        {"reask": "build", "broken": {"sha": job.sha, "note": note}},
    )


def _backoff(job: _Job) -> Later | Failed:
    """GitHub 暂时用不了：过一会儿再试，久了才算做不成。"""
    errors = int(job.waiting.get("errors") or 0) + 1
    job.waiting["errors"] = errors
    if errors < ERRORS_MAX:
        return Later(min(15 * 2 ** (errors - 1), 300))
    why = "GitHub 一直用不了"
    if job.memo.get("unanswered"):
        return Failed(f"{why}，合并请求发出去了、不知道合上没有：到 PR 页面上看一眼")
    return _sent(job.waiting, why) or Failed(f"{why}，没有{WORDS[job.action]}")


async def _save(
    session: AsyncSession, row: WorkTask, job: _Job, result: Outcome, *, base_url: str
) -> bool:
    """写回做到哪了；返回要不要在这次认领里接着走下一步。"""
    waiting = job.waiting
    before = str((row.waiting_on or {}).get("human_text") or "")
    waiting.pop("crashes", None)
    if isinstance(result, NeedToken):
        result = await _ask_token(session, row, job, base_url=base_url)
    elif waiting.get("state") == "token" and "paused" not in waiting:
        memo = job.memo
        if job.gh.wrote or isinstance(result, Done) or memo.get("run") or memo.get("submitted"):
            # 原来的令牌又能用了：不用等他填。
            waiting["state"], waiting["human_text"] = "queued", _doing(job.who, waiting["steps"])
            waiting.pop("token_from", None)
        elif isinstance(result, Later):
            result = replace(result, text="")
    if isinstance(result, Done):
        await _record(session, row, job, result)
        step, waiting["steps"], waiting["memo"] = job.step, job.rest, {}
        if waiting["steps"]:
            waiting["memo"] = waiting["steps"][0].pop("memo", {})
        if result.line:
            waiting["lines"] = [*(waiting.get("lines") or []), result.line]
        if not waiting["steps"]:
            await _finish(session, row, waiting, step, result, base_url=base_url)
            return False
        row.waiting_on = waiting
        return True
    if isinstance(result, Failed):
        step = waiting["steps"][0]
        await _finish(session, row, waiting, step, result, base_url=base_url)
        return False
    waiting["human_text"] = result.text or waiting.get("human_text")
    again = result.seconds <= 0
    if not again:
        waiting["next_at"] = (job.at + timedelta(seconds=result.seconds)).isoformat()
        waiting.pop("claimed_at", None)
    row.waiting_on = waiting
    await ship_wait.blocked_first(session, row, base_url)
    if waiting["human_text"] != before:
        await _say(session, row, base_url=base_url)
    return again


async def _crashed(factory: Factory, row_id: int, at: datetime, *, base_url: str) -> None:
    """代码出错：从落库的地方过一会儿再来，连着几次都不行才算做不成。"""
    async with factory() as session:
        row = await _claimed(session, row_id, at, lock=True)
        if row is None:
            return
        waiting = _state(row.waiting_on)
        waiting["crashes"] = int(waiting.get("crashes") or 0) + 1
        if waiting["crashes"] >= CRASHES_MAX:
            why, step = "平台处理时一直出错", waiting["steps"][0]
            failed = _sent(waiting, why) or Failed(f"{why}，没有做完：请管理员看日志")
            await _finish(session, row, waiting, step, failed, base_url=base_url)
        else:
            waiting["next_at"] = (at + CRASH_WAIT).isoformat()
            waiting.pop("claimed_at", None)
            row.waiting_on = waiting
        await session.commit()


async def _say(session: AsyncSession, row: WorkTask, *, base_url: str) -> None:
    """做到哪一步变了：他手上那张卡和群里的进展卡跟着改（原地更新，不提醒人）。"""
    from coreman.core.work_tasks import cards

    waiting = dict(row.waiting_on or {})
    waiting["said"] = int(waiting.get("said") or 0) + 1
    row.waiting_on = waiting
    if waiting.get("ask_id") and base_url:
        await cards.close_ask(
            session,
            row,
            str(waiting["ask_id"]),
            str(waiting["human_text"]),
            base_url,
            step=f"ship{waiting['said']}",
        )
    await progress.refresh(session, row, base_url=base_url)


# ---- 平台去做：每一步 ----------------------------------------------------------------------


async def _ready(job: _Job) -> Outcome:
    """几个 PR 一起合并之前，等到每个都能合并。看不了的交给 MCP 系统去合并时自己核对。"""
    merges = [step for step in job.rest if step["do"] == "merge"]
    asked = [step["card"] for step in merges]
    for card, name in zip(asked, merge_review.names(asked), strict=True):
        if (back := await _taken_back(job, card)) and not await _merged_already(job, card, {}):
            return Failed(f"都没有合并：{name} {back}", {"confirm": "declined"})
    agreed_at = parse_time(job.waiting.get("queued_at")) or job.at

    async def own(card: dict[str, Any], memo: dict[str, Any]) -> ship_steps.Result:
        return await ship_steps.merge(
            job.gh, card, memo, job.at, who=job.who, agreed_at=agreed_at, check=True
        )

    async def look(card: dict[str, Any], memo: dict[str, Any]) -> ship_steps.Result:
        return await ship_steps.look(job.gh, card, memo, job.at)

    tool = bool(job.cfg.tool("merge"))
    for check in [*([own] if job.gh.armed else []), *([look] if tool else [])]:
        try:
            result = await ship_steps.ready([step["card"] for step in merges], job.memo, check)
        except Refused as exc:
            log.info("work_task_ship_refused", do="ready", status=exc.status)
            continue
        if isinstance(result, Done):
            for step in merges:
                step["memo"] = job.memo[merge_review.pr_key(str(step["card"]["pr_url"]))]
        return result
    return Done() if tool else _no_token(job)


async def _taken_back(job: _Job, card: dict[str, Any]) -> str:
    """他同意之后有人要求修改、他收回了批准：写给人看的一句，没有返回空。"""
    from coreman.core.work_tasks import early_approval  # 它引用本模块

    at = parse_time((job.waiting.get("agreed") or {}).get("at")) or job.at
    async with job.factory() as session:
        return await early_approval.taken_back(session, card, job.user_id, at)


async def _merged_already(job: _Job, card: dict[str, Any], memo: dict[str, Any]) -> Done | None:
    """要停下时先看一眼：有人已经在 GitHub 上合并了的，照合并了接着走。"""
    try:
        found = await ship_steps.look(job.gh, card, dict(memo), job.at)
    except Refused:
        return None
    return found if isinstance(found, Done) and found.line else None


async def _merge(job: _Job) -> Outcome:
    if not job.memo.get("submitted") and (back := await _taken_back(job, job.card)):
        if done := await _merged_already(job, job.card, job.memo):
            return done
        # 和在发布服务那边拒绝了一样：这次同意不再用，改好后发卡请他重新点。
        return Failed(f"没有合并：{back}", {"confirm": "declined"})
    if job.gh.armed:
        try:
            return await ship_steps.merge(
                job.gh,
                job.card,
                job.memo,
                job.at,
                who=job.who,
                agreed_at=parse_time(job.waiting.get("queued_at")) or job.at,
            )
        except Refused as exc:
            log.info("work_task_ship_refused", do="merge", status=exc.status)
    return await _mcp_merge(job) if job.cfg.tool("merge") else _no_token(job)


async def _release(job: _Job) -> Outcome:
    result = await _release_step(job)
    if isinstance(result, Done):
        # 触发之前核对过的：多带了哪些、主干构建没过，都写进结果。
        line, detail = ship_scope.told(job.memo)
        if job.memo.get("checked") and (note := _build_line(job)):
            line, detail = f"{line}；{note}", {**detail, "broken": note}
        result = replace(result, line=result.line + line, detail={**result.detail, **detail})
    if isinstance(result, Done) and "replaces" in job.card:
        # 看不到发上去的是哪个版本的、交给员工用他的令牌去发的，也按写明的那个算：不能再当成这次的
        # 改动还在那里。
        seen = {"verified": False, "tag": job.card["tag"], **result.detail}
        result = replace(result, detail=seen)
    if isinstance(result, Done) and result.detail.get("verified"):
        path, version = ship_steps.repo_path(job.card), str(result.detail["sha"])
        if job.last and await ship_steps.contains(job.gh, path, job.last, version):
            # 触发之前又合并了别的，也一起发上去了：记它包含的最后一次合并。
            result = replace(result, detail={**result.detail, "merge_sha": job.last})
        for url in job.others:
            if pr := await ship_steps.read(job.gh, url):
                job.seen[url] = pr
    return result


async def _release_step(job: _Job) -> Outcome:
    card, memo, env = job.card, job.memo, str(job.card.get("env") or "")
    if memo.get("run"):
        try:
            if "wanted" not in memo:
                memo["wanted"] = await ship_steps.wanted(job.gh, card, job.sha)
            return await ship_steps.track(
                job.gh,
                card,
                memo,
                job.at,
                who=job.who,
                retry_on=job.cfg.patterns(),
                note=_build_line(job),
            )
        except Refused:
            # 他的令牌和平台的只读令牌都看不到运行：只能说触发了。
            shown = memo.get("sent") or memo.get("run_url") or memo["run"]
            return Done(
                f"平台已以{job.who}的身份触发发布（{env}）：{shown}",
                {"url": str(memo.get("run_url") or ""), "tool": memo.get("sent") or ""},
            )
    if again := await ship_steps.rerun(job.gh, card, memo, job.at):
        return again
    if "replaces" in card and not (_unsure(memo) or memo.get("mcp")):
        if moved := await ship_steps.swapped(job.gh, card, job.sha):
            return moved
    if card.get("workflow") and job.gh.armed and not memo.get("mcp"):
        try:
            return await ship_steps.dispatch(
                job.gh, card, memo, job.at, sha=job.sha, check=lambda: _check(job)
            )
        except Refused as exc:
            log.info("work_task_ship_refused", do="release", status=exc.status)
    if _unsure(memo):
        # 用他的令牌触发过、不知道成没成，现在他的令牌用不了：不能换一条路再发一次。
        return ship_steps.unknown(env)
    if job.cfg.tool("release"):
        if not memo.get("mcp") and (stopped := await _check(job)):
            return stopped
        if ship_steps.runs_migrations(card):
            # 发布服务接不了登记的参数，只有平台自己触发才带得上：不能当成执行过了。
            return (
                NeedToken()
                if job.may_fill
                else Failed(
                    f"这次要执行表结构改动，发布服务带不了执行用的参数，没有发布到 {env}："
                    "请有 GitHub 令牌的放行人点，或先由人执行好、去掉登记的执行参数再重新问"
                )
            )
        return await _mcp_release(job)
    # 没登记发布步骤的仓库，他的令牌也发不了。
    return _no_token(job) if card.get("workflow") else Failed("平台没配发布，没有发布")


def _unsure(memo: dict[str, Any]) -> bool:
    """用他的令牌触发了发布、或正要触发时断了：不知道 GitHub 收没收到。"""
    return bool(memo.get("tried") or memo.get("sending"))


def _build_line(job: _Job) -> str:
    """主干构建没过、照样发的：写明哪一项。"""
    return str(job.step.get("note") or (job.card.get("broken") or {}).get("note") or "")


async def _going(job: _Job) -> dict[str, Any]:
    """现在发会一起上线哪些 PR，和发卡前查的同一个样子、同样的先后（见 `release_plans`）。"""
    plan: dict[str, Any] = {}
    if job.cfg.system and job.cfg.plan_tool:
        async with job.factory() as session:
            user = await session.get(User, job.user_id)
            tool, word = job.cfg.plan_tool, "查发布范围"
            got = await _token(
                session, job.cfg, tool, user, job.who, word, job.bot_id, job.issuance
            )
            await session.commit()
        plan = await _asked_plan(job.cfg, got, job.card)
    if not ship_scope.listed(plan) and job.card.get("workflow"):
        plan = plan_of(await ship_steps.going_live(ship_steps._quiet(job.gh), job.card))
    return plan


async def _check(job: _Job) -> Failed | Later | None:
    """触发之前再看一次会带上什么，和卡上给他看过的比（见 `ship_scope`）。要停下的返回原因；照发的
    把多带的记在 `memo`，写进结果。只差别的任务正在做的复测的，等它的结论，不作废这次同意。按写明的
    版本换掉线上的不看：换的就是那一个。"""
    card, memo = job.card, job.memo
    if memo.get("checked") or "replaces" in card:
        return None
    from coreman.core.work_tasks import holds, watch  # 它们引用的模块引用本模块

    if watch.to_live(card):
        async with job.factory() as session:
            wait = await holds.stop(session, repo_of(card), job.waiting.get("sent") or [])
            await session.commit()
        if wait:
            return Failed(f"没有发布到 {card['env']}（正式环境）：{wait}", {"hold": wait})
    env, last, repo = str(card.get("env") or ""), bool(card.get("last")), repo_of(card)
    plan, shown = await _going(job), card.get("seen") or {}
    mine = ship_scope.numbers(repo, [str(url) for url in job.waiting.get("prs") or []])
    if not mine and not shown:
        mine = job.mine
    prs, others = ship_scope.beyond(plan, shown, mine, {job.sha} if job.sha else set())
    schema = card.get("schema") or {"unknown": True}
    written = {int(pr["number"]) for pr in schema.get("prs") or []}
    # 会执行表结构改动的，前面的环境也只能执行他看过的那几个。
    strict = last or ship_steps.runs_migrations(card)
    # 发卡时没能核对有没有表结构改动的，连他看过的那些一起看。
    look = {int(pr["number"]) for pr in prs}
    if strict and schema.get("unknown"):
        look |= {*mine, *(int(number) for number in shown.get("prs") or [])}
    found = await ship_scope.migrating(card, look - written, ship_steps._reader(job.gh))
    tables = {number for number, files in found.items() if files}
    refused: dict[int, str] = {}
    if last:
        async with job.factory() as session:
            refused = await ship_scope.refused(session, repo, env, prs, tables)
    if strict:
        rest = sorted(tables - set(refused))
        refused |= {number: ship_scope.UNSEEN_TABLES for number in rest}
    if refused:
        named = [f"{card['repo']}#{number}（{why}）" for number, why in refused.items()]
        if all(ship_scope.retesting(why) for why in refused.values()):
            since = parse_time(memo.setdefault("others_at", job.at.isoformat())) or job.at
            if job.at - since < retest.LIMIT:
                return Later(
                    OTHERS_POLL,
                    f"这次会一起上线 {'、'.join(named)}：它复测通过后平台接着上线到 {env}",
                )
        where = f"{env}（正式环境）：这次会一起上线" if last else f"{env}：这次会一起发布"
        return Failed(
            f"没有发布到 {where}、要他先看过的有 {'、'.join(named)}",
            {
                "reask": "scope",
                "prs": [pr for pr in prs if pr["number"] in refused],
                "tables": sorted(tables),
                "why": {str(number): why for number, why in refused.items()},
            },
        )
    if last:
        # 发的是前面环境验过的那个版本：没有等构建那一步，在这里看。
        if card.get("tag") and job.sha and not card.get("rollback"):
            path = ship_steps.repo_path(card)
            get = ship_steps._quiet(job.gh)
            note = await ship_steps.broken(get, path, job.sha, latest=False)
            if note and (stopped := _unbuilt(job, note)):
                return stopped
    memo["checked"] = True
    memo["extra"] = [
        one + ("（带表结构改动）" if number in tables else "")
        for one, number in zip(
            ship_scope.named(card, prs, others),
            [*(pr["number"] for pr in prs), *(0 for _ in others)],
            strict=True,
        )
    ]
    memo["unsure"] = not ship_scope.whole(plan)
    return None


def _denied(why: str) -> bool:
    """发布服务说他在它那里没有权限。"""
    return DENIED.search(why) is not None and NOT_RUN.search(why) is None


def _no_token(job: _Job, why: str = "") -> NeedToken | Failed:
    """他没有能用的 GitHub 令牌，MCP 系统也没替他做（原因是 `why`）：研发请他填一份；内部系统的
    放行人不请他填，写明怎么办交回。"""
    if job.may_fill:
        return NeedToken()
    word = WORDS[job.action]
    if not why:
        return Failed(f"平台没配{word}，没有{word}")
    if PERSONAL_TOKEN in why:
        return Failed(
            f"发布服务没接这个仓库，{job.who}也没有 GitHub 令牌，没有{word}："
            "请平台管理员把仓库接进发布服务，或在「仓库放行」里加一位研发",
            {"tool": why},
        )
    denied = {"tool": why, "denied": job.who} if _denied(why) else {}
    return Failed(f"没有{word}：{clip(why, 500)}", denied)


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


def _proof(job: _Job, action: str, token: str, said: dict[str, Any] | None) -> dict[str, str]:
    """他本人在卡片上点过同意的证明（见 `ship_proof`）。不是在卡片上点的、说不准同意了什么的、
    没配密钥的不带，发布服务照旧请他到那边确认。"""
    agreed = job.waiting.get("agreed") or {}
    at = parse_time(agreed.get("at"))
    if not job.cfg.key or said is None or at is None or agreed.get("channel") not in ON_CARD:
        return {}
    said = {"task": agreed["code"], "at": int(at.timestamp()), "action": action, **said}
    return {ship_proof.HEADER: ship_proof.sign(job.cfg.key, token, said)}


async def _call(
    job: _Job, action: str, values: dict[str, str], said: dict[str, Any] | None
) -> mcp_client.ToolResult | str:
    """以他的身份调一次 MCP 系统的合并、发布工具；没调成也按工具说没做成返回。
    平台签不出他在那边的身份时返回原因。`said`：他同意的是什么，写进带去的证明。"""
    tool = job.cfg.tool(action)
    async with job.factory() as session:
        user = await session.get(User, job.user_id)
        got = await _token(
            session, job.cfg, tool, user, job.who, WORDS[action], job.bot_id, job.issuance
        )
        await session.commit()
    if isinstance(got, str):
        log.info("work_task_ship_no_mcp", do=action, reason=got)
        return got
    try:
        args = render(job.cfg.args(action), values)
        async with mcp_client.make_http(got[0], timeout=CALL_TIMEOUT) as http:
            proof = _proof(job, action, got[1], said)
            return await mcp_client.call_tool(got[0], got[1], tool, args, http=http, headers=proof)
    except mcp_client.McpError as exc:
        return mcp_client.ToolResult(False, exc.reason, unsure=exc.unsure)


def _unconfirmed(job: _Job, result: mcp_client.ToolResult) -> Later | Failed | None:
    """工具要他本人到它那边再确认一次。还没执行（`executed` 是 false）的过一会儿用同样的参数再调，
    他确认了才会执行；他拒绝了、一直没确认的做不成，结果里带 `confirm`：要他重新点同意。
    和确认无关的返回 None。"""
    word = WORDS[job.action]
    if not result.ok and (said := DECLINED.search(result.text)):
        return Failed(
            f"{job.who}在发布服务那边拒绝了，没有{word}"
            + (f"：{clip(said[1], 200)}" if said[1] else ""),
            {"tool": result.text, "confirm": "declined"},
        )
    if not result.ok or result.data.get("executed") is not False:
        job.memo.pop("confirm_at", None)
        return None
    since = parse_time(job.memo.setdefault("confirm_at", job.at.isoformat())) or job.at
    if job.at - since >= CONFIRM_WAIT:
        return Failed(f"{job.who}一直没到发布服务那边确认，没有{word}", {"confirm": "missed"})
    return Later(
        CONFIRM_POLL,
        f"等{job.who}确认：发布服务要本人在它那边再确认一次，确认后平台接着{word}",
    )


async def _held(job: _Job) -> Later | Failed | None:
    """经 MCP 系统合并之前先看一眼 PR：有冲突、检查没跑完的先不合。平台没有能读它的令牌时返回
    None，由工具自己核对。"""
    try:
        result = await ship_steps.look(job.gh, job.card, job.memo, job.at)
    except Refused:
        return None
    return None if isinstance(result, Done) else result


async def _mcp_merge(job: _Job) -> Outcome:
    """他没有能用的 GitHub 令牌：经 MCP 系统合并。合并前再读一次 PR，已合并就当成功。"""
    card = job.card
    pr_url = str(card.get("pr_url") or "")
    match = merge_review.PR_URL.match(pr_url)
    if match is None:
        return Failed("合并卡上的 PR 链接不对，没有合并")
    owner, repo, number = match.groups()
    pr = await merge_review.read(pr_url)
    if pr is not None and pr.merged:
        return Done(
            "PR 已经合并了" + (f"（提交 {pr.merge_commit[:7]}）" if pr.merge_commit else ""),
            {"commit": pr.merge_commit, "already_merged": True, "merged_at": pr.merged_at},
        )
    if pr is not None and pr.state == "closed":
        return Failed("PR 已经关掉了，没有合并")
    submitted = parse_time(job.memo.get("submitted"))
    if submitted is not None:
        if job.at - submitted < QUEUED_WAIT:
            return Later(10)
        if pr is None and job.memo.get("unanswered"):
            return Failed("合并请求发出去了、不知道合上没有，一直读不到 PR：到 PR 页面上看一眼")
        if pr is None:
            return Done(f"平台已以{job.who}的身份合并，一直读不到 PR：不知道合并后是哪个提交")
        return Failed("合并请求提交了好一会儿，PR 还没合并：到 PR 页面上看一眼")
    if moved := await merge_review.check_head(card, pr=pr):
        return Failed(f"没有合并：{moved}", {"needs_review": True})
    if held := await _held(job):
        return held
    head = (pr.head if pr is not None else "") or str(card.get("head") or "")
    said = None
    # 读不到 PR、卡上没记是哪个提交的，说不准他同意的是不是现在这个：不带证明。
    if pr is not None and any(card.get(key) for key in ("head", "report_commit", "light")):
        said = {"repo": f"{owner}/{repo}", "number": int(number), "head": head, "base": pr.base}
    result = await _call(
        job, "merge", {"owner": owner, "repo": repo, "number": number, "head": head}, said
    )
    if isinstance(result, str):
        return _no_token(job, result)
    if result.unsure:
        # 可能已经合上了：等一会儿看 PR，不说没合并。
        job.memo.update(submitted=job.at.isoformat(), unanswered=True)
        return Later(10, "合并请求没等到答复，先看 PR 合上没有")
    if waiting := _unconfirmed(job, result):
        return waiting
    if not result.ok:
        if PERSONAL_TOKEN in result.text or _denied(result.text):
            return _no_token(job, result.text)
        # 刚好又有检查开始跑：等它跑完再合并。
        if isinstance(held := await _held(job), Later):
            return held
        return Failed(f"合并没成功：{result.text or '工具没说原因'}", {"tool": result.text})
    after = await merge_review.read(pr_url)
    if after is None and pr is not None:
        # 合并前读得到、现在读不到：等一会儿再读，核对线上版本要知道合并后是哪个提交。
        job.memo["submitted"] = job.at.isoformat()
        return Later(10, "合并请求已提交，等 GitHub 合并")
    if after is not None and not after.merged:
        # 工具接下了但 PR 还没合并（例如在排队）。
        if job.rest:
            job.memo["submitted"] = job.at.isoformat()
            return Later(10, "合并请求已提交，等 GitHub 合并")
        return Done(
            f"合并请求已提交，PR 还没合并：{result.text or '—'}",
            {"tool": result.text, "pending": True},
        )
    commit = after.merge_commit if after is not None else ""
    return Done(
        f"平台已以{job.who}的身份合并"
        + (f"（提交 {commit[:7]}）" if commit else f"：{clip(result.text, 200)}"),
        {"tool": result.text, "commit": commit},
    )


async def _mcp_release(job: _Job) -> Outcome:
    """经 MCP 系统触发发布。触发之前先落库：断了再来时说结果不明，不重复发布。"""
    card, memo, env = job.card, job.memo, str(job.card.get("env") or "")
    if "mcp" not in job.fresh:
        if memo.get("mcp"):
            return ship_steps.unknown(env)
        memo["mcp"] = "sending"
        job.fresh.add("mcp")
        return Later(0)
    job.fresh.discard("mcp")
    values = {key: str(card.get(key) or "") for key in ("owner", "repo", "env", "tag")}
    said = {
        "repo": f"{values['owner']}/{values['repo']}",
        "env": env,
        "tag": values["tag"],
        "rollback": bool(card.get("rollback")),
    }
    result = await _call(job, "release", values, said)
    if isinstance(result, str):
        return (
            _no_token(job, result) if card.get("workflow") else Failed(f"发布没触发成功：{result}")
        )
    if result.unsure:
        # 可能已经触发了：不再调一次，也不请他填令牌换一条路发。
        return ship_steps.unknown(env, result.text)
    if waiting := _unconfirmed(job, result):
        # 还没触发：下次接着调，不算断在半路；他确认可能要好一会儿，到时重新核对会带上什么。
        memo.pop("mcp")
        memo.pop("checked", None)
        return waiting
    if not result.ok:
        personal = PERSONAL_TOKEN in result.text
        # 没登记发布步骤的仓库，请他填令牌也发不了。
        if (personal or _denied(result.text)) and (card.get("workflow") or not job.may_fill):
            return _no_token(job, result.text)
        return (
            _by_hand(job.who, result.text)
            if personal
            else Failed(f"发布没触发成功：{result.text or '工具没说原因'}", {"tool": result.text})
        )
    text = clip(result.text, 300)
    raw = result.data.get("run")
    run = raw if isinstance(raw, dict) else {"id": result.data.get("run_id")}
    if not run.get("id"):
        return Done(f"平台已以{job.who}的身份触发发布（{env}）：{text}", {"tool": result.text})
    url = str(run.get("url") or "")
    memo.update(run=run["id"], run_url=url, run_at=job.at.isoformat(), sent=text)
    return Later(0, f"平台正在把 {card.get('repo')} 发布到 {env}" + (f"：{url}" if url else ""))


def _by_hand(who: str, reply: str) -> Done:
    """发布服务没接这个仓库、仓库也没登记发布步骤：批准照样算数，交回写明派员工用他的令牌发。"""
    return Done(
        "这个仓库不经平台发布，由研发本人用自己的 GitHub 个人 token 发布。"
        f"批准已记下：请派做这个 PR 的 AI 员工以{who}的身份、用他本人个人凭证里的 "
        "GitHub token 发布（on_behalf_of 填他），不要为这个仓库申请 GitHub 授权，"
        "也不要用别人的凭证",
        {"personal_token": True, "tool": clip(reply, 300)},
    )


# ---- 请他填 GitHub 令牌 --------------------------------------------------------------------


TOKEN_FIELD = {
    "key": github_person.KEY,
    "label": "GitHub 个人令牌（Personal access token）",
    "secret": True,
    "placeholder": "ghp_ 或 github_pat_ 开头",
}
TOKEN_PURPOSE = (
    "你在合并卡、发布卡上点同意后，平台用它以你的 GitHub 身份合并、发布，只用填一次。"
    "在 GitHub 的 Settings → Developer settings → Personal access tokens 生成："
    "classic 勾 repo 和 workflow；fine-grained 选好仓库，"
    "Contents、Pull requests、Actions 给读写，Deployments 给只读。"
    "组织开了 SSO 的，再点 Configure SSO 给这个组织授权。"
)


async def _ask_token(
    session: AsyncSession, row: WorkTask, job: _Job, *, base_url: str
) -> Later | Failed:
    from coreman.core.personal_credentials import service as credentials
    from coreman.core.work_tasks import cards, reach

    waiting, word = job.waiting, WORDS[job.action]
    asked, lost = int(waiting.get("asked") or 0), ""
    # 每次用原来的令牌再试，`token_since` 都会往后挪；等了他多久从这里算。
    waiting.setdefault("token_from", job.at.isoformat())
    if waiting.get("request_id"):
        open_one = await session.get(
            CredentialRequest, uuid.UUID(str(waiting["request_id"])), populate_existing=True
        )
        if open_one is not None and (lost := await _form_lost(session, open_one)):
            # 他没收到：这份作废，换发得到他的员工再发，不算请他填过一次。
            open_one.status, asked = "expired", asked - 1
        elif open_one is not None and open_one.status == "open":
            # 又试了一次还是不行：接着等那份表单，不再发一份。
            waiting.update(
                state="token",
                memo={},
                token_since=job.at.isoformat(),
                token_expired=job.gh.expired,
            )
            return Later(TOKEN_POLL, _token_line(job))
    if asked >= TOKEN_ASKS_MAX:
        return Failed(
            f"{job.who}填的 GitHub 令牌没有权限，没有{word}：换一份有 repo、workflow 权限的",
            {"needs_token": True},
        )
    user = await session.get(User, job.user_id)
    bot = await cards.sender(session, row, to=user.id if user is not None else None)
    pid = await feishu_user_id(session, user.id) if user is not None else None
    stuck = lost and not lost.startswith(reach.NOT_VISIBLE)
    if bot is not None and pid and (stuck or await reach.unreached(session, bot.id, pid)):
        bot = None  # 谁都私聊不到他，或重试完了还是发不出去：马上说清，让他自己去存
    purpose = (
        "你存的令牌没有权限或已经失效：换一份，或在 GitHub 上给它补好权限，平台会自动再试。"
        if job.gh.armed
        else ""
    ) + TOKEN_PURPOSE
    request = (
        await credentials.ask_by_platform(
            session, bot, user, fields=[TOKEN_FIELD], purpose=purpose, base_url=base_url, now=job.at
        )
        if bot is not None and user is not None
        else None
    )
    if request is None:
        return Failed(
            f"{job.who}没有能用的 GitHub 令牌，平台也没法私信他，没有{word}：请他在「我的凭证」里"
            f"存一份 {github_person.KEY}",
            {"needs_token": True},
        )
    waiting["memo"] = {}
    waiting.update(
        state="token",
        asked=asked + 1,
        request_id=str(request.id),
        token_since=job.at.isoformat(),
        token_expired=job.gh.expired,
    )
    return Later(TOKEN_POLL, _token_line(job))


async def _form_lost(session: AsyncSession, request: CredentialRequest) -> str:
    """请他填令牌的表单还开着，但私聊没发出去：为什么（多半是发表单的员工对他不可见）；发出去了、
    还在发的是空。"""
    if request.status != "open" or request.request_outbox_id is None:
        return ""
    item = await session.get(OutboxItem, request.request_outbox_id, populate_existing=True)
    return (item.last_error or "failed") if item is not None and item.status == "failed" else ""


def _token_line(job: _Job) -> str:
    return f"等{job.who}填 GitHub 令牌（表单已私信），填好平台接着{WORDS[job.action]}"


async def _filled(
    session: AsyncSession, job: _Job, found: list[github_person.Token]
) -> Outcome | None:
    """在等他填令牌：填了（表单、或自己在「我的凭证」里存的）返回 None，接着做。"""
    waiting = job.waiting
    since = parse_time(waiting.get("token_since")) or job.at
    request = await session.get(
        CredentialRequest, uuid.UUID(str(waiting["request_id"])), populate_existing=True
    )
    status = request.status if request is not None else ""
    if status == "submitted" or any(token.at > since for token in found):
        waiting["state"] = "queued"
        waiting["human_text"] = _doing(job.who, waiting["steps"])
        waiting.pop("token_from", None)
        return None
    if request is not None and await _form_lost(session, request):
        return NeedToken()
    if status == "open":
        if "probe" in job.fresh:
            return None
        if found and job.at - (parse_time(waiting.get("probed_at")) or since) >= TOKEN_PROBE:
            waiting["probed_at"] = job.at.isoformat()
            job.fresh.add("probe")
            return None
        return Later(TOKEN_POLL)
    return Failed(
        f"{job.who}一直没填 GitHub 令牌，没有{WORDS[job.action]}：请他在「我的凭证」里"
        f"存一份 {github_person.KEY}",
        {"needs_token": True},
    )


# ---- 记结果、交回 --------------------------------------------------------------------------


async def _record(session: AsyncSession, row: WorkTask, job: _Job, result: Done) -> None:
    """做成了一步：记阶段、发布记录和审计，写好交回时接下来做什么。"""
    detail = result.detail
    if job.do in ("ready", "build"):
        if detail.get("note"):
            # 主干构建没过：写在发布这个仓库那一步上。
            for step in job.rest:
                if step["do"] == "release" and _same_repo(step["card"], job.card):
                    step["note"] = detail["note"]
        return
    if job.do == "verify":
        job.waiting["retested"] = True
        add_event(
            session,
            row,
            kind="ship",
            actor_type="system",
            actor_id=None,
            human_text=clip(result.line, 300),
            detail={"action": job.action, "ok": True, "result": result.line, **detail},
        )
        return
    user = await session.get(User, job.user_id)
    root = await delivery.root_of(session, row)
    # GitHub 的通知也会改这一行：锁住重读再改，免得互相覆盖。
    await session.refresh(root, with_for_update=True)
    if job.do == "merge":
        if not detail.get("pending"):
            await _merged(session, root, job, result, user)
    elif "verified" in detail:
        await _released(session, root, job, result)
    await record_audit(
        session,
        action=f"work_task.{job.action}",
        actor_id=job.user_id,
        actor_login=user.login_name if user is not None else None,
        target_type="work_task",
        target_id=str(row.id),
        diff={
            "code": row.code,
            "repo": repo_of(job.card),
            **{
                key: value
                for key, value in (
                    ("pr_url", job.card.get("pr_url")),
                    ("env", job.card.get("env")),
                    ("commit", detail.get("commit")),
                    ("version", detail.get("version")),
                    ("run", detail.get("url")),
                )
                if value
            },
        },
    )
    if job.rest:
        add_event(
            session,
            row,
            kind="ship",
            actor_type="system",
            actor_id=None,
            human_text=clip(result.line, 300),
            detail={"action": job.action, "ok": True, "result": result.line, **detail},
        )


async def _merged(
    session: AsyncSession, root: WorkTask, job: _Job, result: Done, user: User | None
) -> None:
    from coreman.core.work_tasks import group_manage

    commit, url = str(result.detail.get("commit") or ""), str(job.card["pr_url"])
    waiting, at = job.waiting, str(result.detail.get("merged_at") or "")
    waiting["merged"] = delivery.add_merge(waiting.get("merged") or {}, url, commit, at)
    waiting["landed"] = [*(waiting.get("landed") or []), str(job.step.get("name") or "")]
    releases = [step["card"] for step in job.rest if step["do"] == "release"]
    if job.card.get("release") and not releases:
        left_out = {**job.card["release"], **({"exact": True} if job.card.get("exact") else {})}
        waiting["unsent"] = _once([*(waiting.get("unsent") or []), left_out])
    if held := job.card.get("held"):
        waiting["held"] = _once([*(waiting.get("held") or []), held])
    if job.card.get("by_hand"):
        waiting["by_hand"] = list(
            dict.fromkeys([*(waiting.get("by_hand") or []), gate.normalize(url)])
        )
    if following := _unsent(waiting, bool(job.step.get("name"))):
        waiting["next"] = following
    if root.goal_kind != "development":
        return
    delivery.set_merge(root, url, commit, at)
    if held and held["why"] == "with":
        # 之后别的仓库发正式时提醒带上它（见 `waits`）。
        kept = {**((root.delivery or {}).get("held") or {}), repo_of(held): held}
        root.delivery = {**(root.delivery or {}), "held": kept}
    data = root.delivery or {}
    known = any(
        h.get("stage") == "merged" and _same_pr(h, job.card) for h in data.get("history") or []
    )
    if not known:
        delivery.record_system(
            session,
            root,
            "merged",
            url=url,
            note=f"{_of(job.step)}平台合并，提交 {commit[:7]}" if commit else result.line,
        )
    merging = any(step["do"] == "merge" for step in job.rest)
    if releases and not merging and all(card.get("last") for card in releases) and user is not None:
        delivery.record_approval(
            session, root, "release_approved", user, {"note": "和合并一起同意的"}
        )
    await group_manage.sync_name(session, root)


def _deployment(
    card: dict[str, Any], memo: dict[str, Any], conclusion: str, merged: str
) -> dict[str, Any]:
    """发布记录里的一条，和 GitHub 通知来的（见 github_hooks）同一个样子；多记运行编号，
    之后收到同一次运行的通知不再重复记、重复叫人。"""
    return {
        "env": str(card.get("env") or ""),
        "conclusion": conclusion,
        "url": str(memo.get("run_url") or ""),
        "sha": "",
        "repo": repo_of(card),
        "merge_sha": "",
        "for": merged,
        "workflow": str(card.get("workflow") or ""),
        "at": now().isoformat(),
        "run_id": memo.get("run"),
    }


async def _release_failed(
    session: AsyncSession, row: WorkTask, step: dict[str, Any], memo: dict[str, Any], why: str
) -> None:
    """触发过的发布没成：在这件事上记一条。"""
    root = await delivery.root_of(session, row)
    if not memo.get("run") or root.goal_kind != "development":
        return
    await session.refresh(root, with_for_update=True)
    card = step["card"]
    merged = str(memo.get("wanted") or delivery.merge_sha(root, repo_of(card)))
    entry = {
        **_deployment(card, memo, "failure", merged),
        **({"failed": why.split("\n")} if why else {}),
    }
    text = f"{_of(step)}{entry['env']} 环境发布没成功"
    delivery.add_deployment(session, root, entry, text=text)


def _unsent(waiting: dict[str, Any], many: bool) -> str:
    """合并了、这次没接着发布的，之后怎么发，写给调度员。"""
    lines, held = [], waiting.get("held") or []
    if unsent := waiting.get("unsent"):
        said = (
            "他在 GitHub 上批准的，没问过发布：接着"
            if unsent[0].get("exact")
            else ("他选了先不发布：要发布时")
        )
        lines.append(f"{said}用{_release_card(unsent, many)}问，版本不用填")
    if schema := [card for card in held if card["why"] == "schema"]:
        lines.append(
            f"含表结构改动，这次只合并：接着用{_release_card(schema, many)}问发布，版本不用填，"
            "卡上会写明要执行哪几个 PR 的表结构改动"
        )
    if money := [card for card in held if card["why"] == "money"]:
        lines.append(
            f"涉及钱、价格或预约报价，这次只合并：在测试环境验过之后用{_release_card(money, many)}"
            "问上线，版本不用填"
        )
    if early := [card for card in held if card["why"] == "wait"]:
        lines += [f"{card['repo']} 这次只合并：{card['wait']}" for card in early]
        lines.append(f"等到了再用{_release_card(early, many)}问上线，版本不用填")
    if after := [card for card in held if card["why"] == "with"]:
        lines.append(_later(after))
    if by_hand := waiting.get("by_hand"):
        lines.append(f"{'、'.join(by_hand)} {gate.BY_HAND}")
    return "\n".join(lines)


ALSO_SAID = {"schema": "含表结构改动", "money": "涉及钱、价格或预约报价"}


def _later(held: list[dict[str, Any]]) -> str:
    """先只合并了、等别的仓库发正式时一起发的。"""
    names, after = [str(card["repo"]) for card in held], held[0]["after"]
    asks = "；".join(f"release_repo={card['repo_url']}、release_env={card['env']}" for card in held)
    more = [
        f"；{card['repo']} {ALSO_SAID[card['also']]}，先在测试环境验过再一起问"
        for card in held
        if card.get("also")
    ]
    return (
        f"{'、'.join(names)} 先只合并了、还没发布：等 {'、'.join(after)} 发正式时一起发，"
        f"那张正式发布卡的 more 里带上、排在最后（{asks}）{''.join(more)}"
    )


async def waits(
    session: AsyncSession, root: WorkTask, held: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """先只合并、等别的仓库发正式时一起发的，现在还没上线的。`held`：这张卡上刚留下的。"""
    kept = {
        **((root.delivery or {}).get("held") or {}),
        **{repo_of(card): card for card in held or [] if card["why"] == "with"},
    }
    return [
        card
        for repo, card in kept.items()
        if delivery.deployed(root, repo, str(card["env"]), delivery.merge_sha(root, repo)) is None
    ]


def _official(going: list[dict[str, Any]], held: list[dict[str, Any]]) -> str:
    """下一张正式发布卡怎么填：先只合并了的排在最后。"""
    first, *more = [*({**card, "env": card["next_env"]} for card in going), *held]
    asks = "；".join(f"release_repo={card['repo_url']}、release_env={card['env']}" for card in more)
    return (
        f"发布卡（release_env={first['env']}、release_repo={first['repo_url']}、"
        f"more 里依次是 {asks}）"
    )


def _release_card(cards: list[dict[str, Any]], many: bool) -> str:
    """要再问的发布卡怎么填，写给调度员。`many`：这一轮有几个仓库，写明是哪些；同一个环境的放在
    一张卡里。"""
    if not many:
        return f" release_repo、release_env={cards[0]['env']} 的发布卡"
    by_env: dict[str, list[str]] = {}
    for card in cards:
        by_env.setdefault(str(card["env"]), []).append(str(card["repo_url"]))
    asks = [
        f"release_env={env}、release_repo={urls[0]}"
        + (f"、more 里的 release_repo 是 {'、'.join(urls[1:])}" if urls[1:] else "")
        for env, urls in by_env.items()
    ]
    return f"发布卡（{'；另一张 '.join(asks)}）"


def _next(
    sent: list[dict[str, Any]], left: list[str], many: bool, held: list[dict[str, Any]]
) -> str:
    """发布跑完了，接下来做什么，写给调度员。`sent` 是这一轮发完的仓库，`left` 是这件事里还没
    上线的仓库、PR；`held` 是先只合并了、等着一起发正式的（见 `waits`）。"""

    def of(cards: list[dict[str, Any]]) -> str:
        return "、".join(str(card["repo"]) for card in cards) + "：" if many else ""

    back = [card for card in sent if not card["verified"] and "replaces" in card]
    unsure = [card for card in sent if not card["verified"] and "replaces" not in card]
    going = [card for card in sent if card["verified"] and card.get("next_env")]
    there = [card for card in sent if card["verified"] and not card.get("next_env")]
    lines = []
    if back:
        lines.append(
            f"{of(back)}换成写明的版本后，这次的改动不算在那里了：派人核对线上恢复没有，查清原因、"
            "修好后走新的 PR；要把这次的改动再发上去，照常用发布卡问，请他重新点"
        )
    if unsure:
        lines.append(
            f"{of(unsure)}发布流程跑完了，线上版本包不包含这次合并没核对上：派人核对，对上了接着推进"
        )
    if going:
        envs = "、".join(dict.fromkeys(str(card["env"]) for card in going))
        # 接下来发的就是正式环境：先只合并了的一起带上。
        together = bool(held) and all(card.get("final") for card in going)
        last = "、".join(str(card["repo"]) for card in held)
        ask = (
            _official(going, held)
            if together
            else _release_card([{**card, "env": card["next_env"]} for card in going], many)
        )
        lines.append(
            f"{of(going)}线上版本已核对，包含这次合并。派评审员在 {envs} 环境回归这次的改动，"
            f"过了用{ask}问，版本不用填"
            + (f"；{last} 之前先只合并了，这次一起发、排在最后" if together else "")
        )
        if held and not together:
            lines.append(_later(held))
    broken = list(dict.fromkeys(str(card["broken"]) for card in sent if card.get("broken")))
    sure = "版本不用再派人核对，"
    if broken:
        lines.append(f"{'；'.join(broken)}：派人看清是不是这次的改动弄坏的，修好")
        sure = "主干构建看清楚了，"
    if there and not all(card.get("workflow") for card in there):
        lines.append(f"{of(there)}线上版本已核对，包含这次合并：{sure}接着推进")
    elif there and left:
        lines.append(
            f"{of(there)}这次合并已经上线，还有 {'、'.join(left)} 没有：接着推进{delivery.BY_BATCH}"
        )
    elif there:
        lines.append(
            f"{of(there)}线上版本已核对，包含这次合并：{sure}派人在正式环境看一次效果，正常就交付"
        )
    return "\n".join(lines)


async def _released(session: AsyncSession, root: WorkTask, job: _Job, result: Done) -> None:
    """发布跑完了：记发布记录；发到登记的最后一个环境、核对过线上版本、这件事里别的仓库和 PR 也都
    上线了的，直接记已上线。"""
    from coreman.core.work_tasks import group_manage, live_check

    card, detail, env = job.card, result.detail, str(job.card["env"])
    repo, verified = repo_of(card), bool(detail.get("verified"))
    url, version = str(detail.get("url") or ""), str(detail.get("version") or "")
    waiting, memo = job.waiting, job.memo
    development = root.goal_kind == "development"
    # 按写明的版本换、没核对到它包含这次合并：这次的改动不算在那里了。
    back = development and "replaces" in card and not verified
    there = delivery.deployed(root, repo, env, delivery.merge_sha(root, repo))
    # 没有真的发（线上已经包含）、记着的又更新：不用这一条盖掉它。
    if development and (memo.get("run") or there is None or back):
        # 触发之后又合并了别的：发上去、核对过的是触发时的那次合并。
        merged = str(detail.get("merge_sha") or memo.get("wanted") or job.sha)
        delivery.add_deployment(
            session,
            root,
            {
                **_deployment(card, memo, "success", merged),
                "url": url,
                "sha": str(detail.get("sha") or ""),
                "merge_sha": merged if verified else "",
                "tag": str(detail.get("tag") or ""),
            },
            text=(
                result.line
                if back
                else f"{_of(job.step)}{env} 环境发布成功"
                + (f"（版本 {version}）" if version else "")
            ),
        )
    done = {
        **card,
        "verified": verified,
        **({"broken": detail["broken"]} if detail.get("broken") else {}),
        **({"final": True} if await _final(session, repo, card.get("next_env")) else {}),
    }
    waiting["sent"] = [*(waiting.get("sent") or []), done]
    if stopped(root, card):
        kept = {k: v for k, v in (root.delivery or {})["stopped"].items() if k != repo}
        root.delivery = {**(root.delivery or {}), "stopped": kept}
    # 有人在 GitHub 上手工合并了的先记下：没赶上这次发布的，还差它没上线。
    live_check.note_by_hand(session, root, job.seen)
    still = [one for one, pr in job.seen.items() if pr.state == "open"]
    waiting["still_open"] = [*(waiting.get("still_open") or []), *still]
    rest = await left(session, root, set())
    if verified and not card.get("next_env") and repo in rest and card.get("workflow"):
        # 这次没带上的是后来合并的：写明是哪个。
        rest[rest.index(repo)] = delivery.last_merged(root, repo)
    unfinished = [*dict.fromkeys(waiting["still_open"]), *rest]
    held = await waits(session, root, waiting.get("held"))
    waiting["next"] = _next(waiting["sent"], unfinished, bool(job.step.get("name")), held)
    live = verified and card.get("workflow") and not card.get("next_env") and not unfinished
    if live and development:
        root.delivery = {**(root.delivery or {}), "release_url": url, "version": version}
        note = f"{_of(job.step)}平台核对过线上版本 {version}"
        delivery.record_system(session, root, "released", url=url, note=note)
        await group_manage.sync_name(session, root)
    if back and not card.get("next_env"):
        # 最后一个环境换掉了：这件事回到「已合并」，交付、按批交付都要等它再上线。
        pr_url = delivery.last_merged(root, repo)
        note = f"{_of(job.step)}{env} 换成 {card['tag']}，这次的改动不算在线上了"
        delivery.record_system(session, root, "merged", url=pr_url, note=note)
        await group_manage.sync_name(session, root)


async def _final(session: AsyncSession, repo: str, env: Any) -> bool:
    """`env` 是不是这个仓库登记的最后一个环境。"""
    found = await session.get(RepoGate, repo) if env else None
    steps = (found.releases or []) if found is not None else []
    return bool(steps) and steps[-1]["env"] == env


def own_prs(root: WorkTask, repo: str) -> set[int]:
    """这件事在这个仓库合并过的 PR 的编号。"""
    return {
        int(number)
        for name, _, number in (key.rpartition("#") for key in delivery.merged_prs(root))
        if name == repo
    }


async def others(session: AsyncSession, root: WorkTask, live: set[str]) -> list[str]:
    """合并过的都上线了的仓库里（`live` 是刚刚上线的），这件事还没记过合并的 PR：还开着的话，这件事
    就没有都上线。记着关掉了的也算：可能又打开了。别的仓库本来就没完（见 `left`），不用看。"""
    waiting = await left(session, root, live)
    urls = [str(entry["url"]) for entry in delivery.unmerged_prs(root).values()]
    return [url for url in urls if gate.normalize(url) not in waiting]


async def left(session: AsyncSession, root: WorkTask, live: set[str]) -> list[str]:
    """这件事里开过 PR、还没确认上线的仓库；`live` 是刚刚看到已经上线的。"""
    data, gone = root.delivery or {}, delivery.closed(root)
    opened = [
        gate.normalize(str(h.get("url") or ""))
        for h in data.get("history") or []
        if h.get("stage") == "pr_open" and merge_review.pr_key(str(h.get("url") or "")) not in gone
    ]
    unfinished = []
    for name in dict.fromkeys([*opened, *(data.get("merges") or {})]):
        if not name or name in live:
            continue
        found = await session.get(RepoGate, name)
        if found is not None and found.by_hand and name in delivery.applied(root):
            continue
        steps = (found.releases or []) if found is not None else []
        last = str(steps[-1]["env"]) if steps else ""
        if not last or delivery.deployed(root, name, last, delivery.merge_sha(root, name)) is None:
            unfinished.append(name)
    return unfinished


def triggered(raw: dict[str, Any]) -> bool:
    """这件现在这一步是发布，而且已经触发了：平台不跟它也会自己跑完。"""
    waiting = _state(raw)
    memo = waiting["memo"]
    return waiting["steps"][0]["do"] == "release" and bool(memo.get("run") or memo.get("tried"))


def unstoppable(raw: dict[str, Any], at: datetime) -> str:
    """这件合并、发布里已经停不下来的那一步，没有返回空。`raw` 是那件的 waiting_on。"""
    waiting = _state(raw)
    step, memo = waiting["steps"][0], waiting["memo"]
    if triggered(raw):
        url = memo.get("run_url")
        return f"{_of(step)}发到 {step['card'].get('env')} 的发布已经触发，停不下来，会自己跑完" + (
            f"（{url}）" if url else ""
        )
    claimed = parse_time(waiting.get("claimed_at"))
    doing = (claimed is not None and at - claimed < STALE) or bool(
        memo.get("submitted") or memo.get("sending")
    )
    if step["do"] in ("merge", "release") and doing:
        return f"{_of(step)}平台正在{WORDS[_action(step['do'])]}，这一步可能停不下来"
    return ""


async def unsettled(session: AsyncSession, row: WorkTask) -> list[str]:
    """这件事下面还没了结的合并卡、发布卡：没人点的，和点过同意、平台正在做的。"""
    rows = await session.scalars(
        select(WorkTask)
        .where(WorkTask.parent_id == row.id, WorkTask.status.in_(WORK_TASK_OPEN))
        .order_by(WorkTask.id)
    )
    return [c.code for c in rows if progress.shipping(c) or _asks_ship(c.ask or {})]


def _asks_ship(ask: dict[str, Any]) -> bool:
    return bool(ask.get("merge") or ask.get("release"))


async def asked(session: AsyncSession, row: WorkTask) -> bool:
    """这件是不是一张合并卡、发布卡（答过、做完、收掉了的，和沿用上次同意没发卡的都算）。"""
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id == row.id,
            WorkTaskEvent.kind.in_(("asked", "ship")),
            or_(
                WorkTaskEvent.agent_detail.has_key("merge"),
                WorkTaskEvent.agent_detail.has_key("release"),
            ),
        )
        .limit(1)
    )
    return found is not None


async def ended(session: AsyncSession, row: WorkTask) -> bool:
    """这件点过同意，平台去做、已经有了结果（成没成都算）。"""
    found = await session.scalar(
        select(WorkTaskEvent.id)
        .where(
            WorkTaskEvent.work_task_id == row.id,
            WorkTaskEvent.kind == "ship",
            WorkTaskEvent.agent_detail.has_key("ok"),
        )
        .limit(1)
    )
    return row.status == "done" and found is not None


async def tell_dropped(
    session: AsyncSession,
    row: WorkTask,
    waiting: dict[str, Any],
    line: str,
    actor_id: str | None,
    base_url: str,
) -> None:
    """他点过同意、平台还没做完就随整件事取消了（`waiting` 是取消前的 waiting_on）：改掉他点的
    那张卡，再私聊说一声，不然他以为已经合并、上线了。自己取消的不用告诉自己。"""
    from coreman.core.work_tasks import cards, reach

    if not base_url:
        return
    if waiting.get("ask_id"):
        await cards.close_ask(session, row, str(waiting["ask_id"]), line, base_url, step="shipped")
    raw = waiting.get("user_id")
    user = await session.get(User, uuid.UUID(str(raw))) if raw else None
    if user is None or user.status != "active" or str(user.id) == actor_id:
        return
    pid = await feishu_user_id(session, user.id)
    bot = await cards.sender(session, row, to=user.id) if pid else None
    if bot is None:
        return
    await outbox.add(
        session,
        bot_id=bot.id,
        platform="feishu",
        kind="send",
        dedupe_key=f"work-task:{row.id}:dropped:{waiting.get('ask_id') or ''}",
        target={"user_id": pid},
        payload={
            "card": cards.result_card(row, line, base_url),
            **reach.mark([row], user.id, tell=False),
        },
    )


def dropped(row: WorkTask, *, brief: bool = False) -> str:
    """平台做到一半被取消：做到哪了、什么停不下来，写给取消它的调度员。`brief`：只写停不下来的和
    没做的，不带链接（经过里一行放不下全部）。"""
    waiting = _state(row.waiting_on)
    steps, memo = waiting["steps"], waiting["memo"]
    lines = [] if brief else list(waiting.get("lines") or [])
    if steps[0]["do"] == "release" and (memo.get("run") or _unsure(memo) or memo.get("mcp")):
        env, url = steps[0]["card"].get("env"), memo.get("run_url")
        name = f"{steps[0]['name']} " if steps[0].get("name") else ""
        lines.append(
            f"{name}发到 {env} 的发布已经触发，取消不了，会自己跑完"
            + (f"（{url}）" if url and not brief else "")
            + "，平台不再跟"
        )
        steps = steps[1:]
    if steps and steps[0]["do"] == "merge" and memo.get("submitted"):
        # 请求已经交给 GitHub（例如在排队合并）。
        name = f"{steps[0]['name']} " if steps[0].get("name") else ""
        lines.append(f"{name}合并请求已经提交，取消不了，可能还会合上，平台不再跟")
        steps = steps[1:]
    rest = [
        (f"{step['name']} " if step.get("name") else "")
        + ("合并" if step["do"] == "merge" else f"发布到 {step['card'].get('env')}")
        for step in steps
        if step["do"] in ("merge", "release")
    ]
    if rest:
        lines.append(f"没做的不做了：{'、'.join(rest)}")
    return "；".join(lines)


def _after_failure(waiting: dict[str, Any], step: dict[str, Any], detail: dict[str, Any]) -> str:
    """没做成：处理好之后怎么接着推，写给调度员。"""
    fix, many = "处理好上面的原因，", _several(step)
    # 他在发布服务那边拒绝了、没确认，或不知道发没发出去：这次的同意不再沿用（见 `void`）。
    unsure = detail.get("interrupted")
    again = "这次要发卡请他重新点" if detail.get("confirm") or unsure else ""
    if who := detail.get("denied"):
        fix = (
            f"派做这个 PR 的员工以{who}的身份（on_behalf_of 填他）按上面的说明向发布服务申请权限，"
            "不要请他填 GitHub 令牌；批下来后"
        )
    elif unsure:
        fix = (
            "先到 GitHub 的 Actions 页面核对这次发布发没发、成没成：已经发成的不要再发，"
            "确认没发成的，"
        )
    elif detail.get("confirm") == "declined":
        fix = "处理好他拒绝的原因（没写清楚的先问他），"
    elif detail.get("confirm") == "missed":
        fix = "不用改什么，"
    elif many and _action(step["do"]) == "merge":
        fix = "派做没合成的 PR 的员工处理好（有冲突的同步主干、解决冲突，检查没过的修好），"
    if many and _action(step["do"]) == "merge":
        told = (
            f"{fix}再把这张卡照原样问一次（同样的 pr_url、more）："
            + (again or "没改别的就沿用这次的同意，不用他再点")
            + "；已经合并的平台接着发布，不会重复合并"
        )
        if again or who:
            return told
        rest = [s["card"] for s in waiting["steps"] if s["do"] == "merge"]
        if any(card.get("held") for card in rest):
            # 因为同一张卡上别的 PR 才只合并的：拿掉那一个，问的就变成连着上线。
            return (
                f"{told}。几个 PR 互不相干的不用等它：先把没合成的拿掉、其余的单独问，"
                "它处理好了再单独问；"
                "因为同一张卡上别的 PR 才先只合并的，单独问会连上线一起重新请他点一次"
            )
        return (
            f"{told}。几个 PR 互不相干的不用等它：先把没合成的拿掉、其余的照原样问，"
            "同样沿用这次的同意，它处理好了再单独问"
        )
    if step["do"] == "merge":
        if detail.get("conflict"):
            return (
                "派做这个 PR 的员工同步主干、解决冲突，检查过了重新问合并："
                "没改别的就沿用这次的同意，不用他再点"
            )
        if detail.get("checks"):
            return "派做这个 PR 的员工看没过的检查、修好，过了重新问合并"
        return f"{fix}重新问合并：" + (again or "没改代码就沿用这次的同意，不用他再点")
    merged = "PR 已经合并，不用再问合并。" if waiting.get("merged") else ""
    if detail.get("reask") == "build":
        fix = "派人看没过的是哪一项、修好再发；看过不影响这次发布的，"
        again = "新卡会写明主干构建没过，他看着点了同意平台才发"
    elif detail.get("reask") == "verify":
        return merged + _after_retest(waiting, detail[retest.KEY], many)
    elif detail.get("hold"):
        fix = "先等上面写的上线（用 wait_for 的 events 等），"
    elif detail.get("reask"):
        fix, again = _after_scope(detail.get("why") or {}), "新卡会把它们列出来，请他看过重新点"
    cards = [s["card"] for s in waiting["steps"] if s["do"] == "release"]
    if not cards:
        return f"{merged}{fix}再接着推"
    ask = _release_card(cards, many)
    if back := [card for card in cards if "replaces" in card]:
        tags = "、".join(f"{card['repo']} 的 release_tag 照旧写 {card['tag']}" for card in back)
        ask, again = f"{ask}（{tags}）", again or "换掉线上版本的每次都请他重新点"
    return f"{merged}{fix}用{ask}重新问：" + (again or "同一个版本沿用这次的同意，不用他再点")


def _after_scope(why: dict[str, str]) -> str:
    """会带上他没看过的（`why`：哪个 PR 差什么）才停下的：各自要等什么。"""
    tested = [said.split(" ", 1)[0] for said in why.values() if ship_scope.untested(said)]
    parts = [
        f"等 {'、'.join(dict.fromkeys(tested))} 的改动在测试环境复测通过了再问" if tested else "",
        "等那几个 PR 在自己的任务里验收、同意上线后再问" if len(tested) < len(why) else "",
    ]
    return "；".join(part for part in parts if part) + "；要一起上线的，现在就"


def _after_retest(waiting: dict[str, Any], tested: dict[str, Any], many: bool) -> str:
    """上线前的复测没通过、没等到结论：之后怎么办，写给调度员。"""
    cards = [s["card"] for s in waiting["steps"] if s["do"] == "release"]
    ask = _release_card(cards, many)
    if tested.get("live"):
        failed = tested.get("passed") is False
        fix = "派开发员工尽快按上面没过的地方修好、走新的 PR"
        return (
            f"{fix if failed else '派一位员工尽快把这次的改动验一遍'}。放行人已经收到通知；"
            f"要先退回旧版的，用{ask}问，release_tag 写要退回的版本"
        )
    if tested.get("passed") is False:
        return (
            "派开发员工按上面没过的地方修好：修复开一个新 PR，评审、验收过了重新问合并，"
            "平台合并后会再复测。放行人已经收到通知；他看过认为可以先上的，"
            f"用{ask}问，卡上会写明复测没通过，他点了同意平台才发"
        )
    return (
        "放行人已经收到通知。可以换一位员工复测：用 create_task 派它在测试环境把这次的改动验一遍"
        f"（不填 verifies），过了用{ask}问，report_url 带上它的报告；"
        "放行人也可以在这张发布卡上点同意直接上，卡上会写明没有等到复测结论"
    )


async def note_retest(
    session: AsyncSession, root: WorkTask | None, release: dict[str, Any], found: RepoGate | None
) -> None:
    """发布卡：这次合并在上线前的复测没通过、没等到结论的，写明；要先复测的仓库还没有通过记录的
    （只合并的、停在构建上的）也写明。带了测试报告的他自己看报告。"""
    known = stopped(root, release).get("retest") or {}
    sha = str(release.get("merge_sha") or "")
    # 不是开发类的事不记合并提交，按上次停下时的那次算。没等到结论、之后另外测过带着报告来的不写。
    late = known.get("passed") is None and release.get("report_url")
    if known.get("note") and known.get("sha") == (sha or known.get("sha")) and not late:
        release["retest"] = known["note"]
        return
    # 发指定版本、发前一个环境验过的、退回旧版的，都不是把这次合并一步发上去。
    one_step = release.get("last") and not any(k in release for k in ("before", "tag", "replaces"))
    if root is None or not sha or not one_step or release.get("report_url") or not _verifies(found):
        return
    if not await retest.passed(session, root, repo_of(release), sha):
        release["retest"] = "没有这次合并在测试环境复测通过的记录"


def _several(step: dict[str, Any]) -> bool:
    """这一步所在的卡上有几项。"""
    return bool(step.get("name")) or step["do"] == "ready"


def _brief(waiting: dict[str, Any]) -> str:
    """卡上的几项都做完了，写在进展卡上的一句。"""
    landed, sent = waiting.get("landed") or [], waiting.get("sent") or []
    envs = "、".join(dict.fromkeys(str(card["env"]) for card in sent))
    parts = [f"{len(landed)} 个 PR 都已合并"] if landed else []
    if sent:
        parts.append(f"{'、'.join(str(card['repo']) for card in sent)} 已发布到 {envs}")
    return "，".join(parts) or "都做完了"


async def _stopped(
    session: AsyncSession, row: WorkTask, card: dict[str, Any], detail: dict[str, Any]
) -> None:
    """停下来要重新问的：记在这件事上，平台发新卡时读不到 GitHub 也能照着写明。"""
    root = await delivery.root_of(session, row)
    await session.refresh(root, attribute_names=["delivery"], with_for_update=True)
    data, known = root.delivery or {}, dict(stopped(root, card))
    if detail.get("broken"):
        known["broken"] = detail["broken"]
    if tested := detail.get(retest.KEY):
        sha = str((tested.get("commits") or {}).get(repo_of(card)) or "")
        known["retest"] = {"sha": sha, "note": tested["note"], "passed": tested.get("passed")}
    # 前几次停下时写上过的也留着：新卡少列一个，他点了又会因为那一个停下。
    prs = {pr["number"]: pr for pr in [*(known.get("prs") or []), *(detail.get("prs") or [])]}
    tables = {*(known.get("tables") or []), *(detail.get("tables") or [])}
    known |= {"env": str(card.get("env")), "prs": list(prs.values()), "tables": sorted(tables)}
    root.delivery = {**data, "stopped": {**(data.get("stopped") or {}), repo_of(card): known}}


async def _your_turn(session: AsyncSession, row: WorkTask, live: bool) -> str:
    """复测没通过、没等到结论，写给放行人：他可以怎么定。`live`：改动已经随别的发布上线了。"""
    lead = await retest.holder(session, row)
    ask = f"请{lead}（整件事现在由他负责）点「交给 AI 接着做」，" if lead else ""
    want = "要先退回旧版的，" if live else "可以换人复测；你看过认为可以直接上的，"
    return f"{want}{ask}AI 员工会发一张发布卡，点同意就{'换回去' if live else '上线'}。"


async def _finish(
    session: AsyncSession,
    row: WorkTask,
    waiting: dict[str, Any],
    step: dict[str, Any],
    result: Done | Failed,
    *,
    base_url: str,
) -> None:
    """写下结果，卡片改成结果，问题子任务完成并照常交回调度员。"""
    from coreman.core.work_tasks import cards, flow

    ok = isinstance(result, Done)
    lines = list(waiting.get("lines") or [])
    if not ok:
        lines.append(f"{result.line}（平台不会自动重试）")
    many = _several(step)
    line = "；".join(lines) or "已处理"
    short = _brief(waiting) if ok and many else (lines[-1] if lines else line)
    if not ok and waiting.get("landed"):
        short = f"{'、'.join(waiting['landed']) + ' ' if many else ''}已合并，{short}"
    waiting = {"next": AFTER_MERGE, **waiting}
    following = waiting.get("next") if ok else _after_failure(waiting, step, result.detail)
    row.status, row.closed_at, row.waiting_on = "done", now(), None
    row.summary = clip(f"{row.summary}；{short}" if row.summary else short, SUMMARY_MAX)
    add_event(
        session,
        row,
        kind="ship",
        actor_type="system",
        actor_id=None,
        human_text=clip(line, 300),
        detail={
            "action": _action(step["do"]),
            "ok": ok,
            "result": line,
            **result.detail,
            **({"next": following} if following else {}),
        },
    )
    if not ok and result.detail.get("reask"):
        for card in step.get("cards") or [step["card"]]:
            await _stopped(session, row, card, result.detail)
    if not ok and result.detail.get("reask") == "verify":
        # 卡片原地更新不提醒人：放行人以为点完就上线了，另外告诉他一声。
        await ship_wait.tell(
            session,
            row,
            f"{row.code}：{escape_markdown(result.line)}。"
            + await _your_turn(session, row, bool(result.detail[retest.KEY].get("live"))),
            key="retest",
            base_url=base_url,
            to=uuid.UUID(str(waiting["user_id"])),
        )
    if not ok and step["do"] == "release" and not result.detail.get("interrupted"):
        failed = str(result.detail.get("failed") or "")
        await _release_failed(session, row, step, waiting["memo"], failed)
    if waiting.get("ask_id") and base_url:
        shown = "\n".join(lines) if many else line
        await cards.close_ask(session, row, str(waiting["ask_id"]), shown, base_url, step="shipped")
    await flow.settle(
        session,
        row,
        before_ask=None,
        before_status="waiting",
        actor_id=None,
        base_url=base_url,
    )
