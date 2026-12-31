"""任务平台：人和 AI 员工之间的「一件事」，以及分两条线（给人看 / 给 Agent 看）的时间线。

见 docs/superpowers/specs/2026-11-25-company-task-platform.md。队列表 `tasks` 是 worker 的
工作单，这里是对人可见的「一件事」，编号 `T-<序号>` 全部署共用一个序列。执行人可以是人
（`assignee_user_id`），也可以是 AI 员工（`assignee_bot_id`），同一时刻只有一个。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from coreman.core.db.base import Base

# shadow：调度试运行记下的「会这样分派」，不交接、不发群消息，默认列表里不显示。
WORK_TASK_STATUSES = (
    "shadow",
    "todo",
    "in_progress",
    "waiting",
    "review",
    "done",
    "cancelled",
)
WORK_TASK_OPEN = ("todo", "in_progress", "waiting", "review")
WORK_TASK_ACTORS = ("human", "bot", "system")
WORK_TASK_SOURCES = ("dispatch", "web", "agent", "api", "collaboration", "chat", "system")
WORK_TASK_PRIORITIES = ("normal", "high", "urgent")
# 目标类型：operation 把一件事做完即结束；development 改动上线才算结束。调度员牵头时判定。
WORK_TASK_GOAL_KINDS = ("operation", "development")
# waiting：这一轮派出子任务或问了人，任务在等结果。
WORK_TASK_RUN_STATUSES = ("running", "done", "confirm", "failed", "cancelled", "waiting")


class WorkTask(Base):
    __tablename__ = "work_tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('shadow','todo','in_progress','waiting','review','done','cancelled')",
            name="status",
        ),
        CheckConstraint(
            "source IN ('dispatch','web','agent','api','collaboration','chat','system')",
            name="source",
        ),
        CheckConstraint("priority IN ('normal','high','urgent')", name="priority"),
        CheckConstraint("start_mode IN ('auto','manual')", name="start_mode"),
        CheckConstraint(
            "goal_kind IS NULL OR goal_kind IN ('operation','development')", name="goal_kind"
        ),
        CheckConstraint("assignee_bot_id IS NULL OR assignee_user_id IS NULL", name="one_assignee"),
        CheckConstraint("tier IN ('fast','standard','deep')", name="tier"),
        CheckConstraint("run_tier IN ('fast','standard','deep')", name="run_tier"),
        UniqueConstraint("code", name="uq_work_tasks_code"),
        Index("work_tasks_chat_idx", "chat_id", "created_at"),
        Index("work_tasks_created_idx", "created_at"),
        Index("work_tasks_assignee_user_idx", "assignee_user_id", "status"),
        Index("work_tasks_assignee_bot_idx", "assignee_bot_id", "status"),
        Index("work_tasks_reviewer_idx", "reviewer_user_id"),
        Index("work_tasks_principal_idx", "principal_user_id"),
        Index("work_tasks_requester_idx", "requester_user_id"),
        Index("work_tasks_parent_idx", "parent_id"),
        Index(
            "work_tasks_origin_ref_idx",
            "origin_ref",
            unique=True,
            postgresql_where=text("origin_ref IS NOT NULL"),
        ),
        Index("work_tasks_due_idx", "due_at", postgresql_where=text("due_at IS NOT NULL")),
        Index(
            "work_tasks_client_request_idx",
            "client_key",
            "client_request_id",
            unique=True,
            postgresql_where=text("client_key IS NOT NULL"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    code: Mapped[str] = mapped_column(
        Text, server_default=text("('T-'::text || nextval('work_task_code_seq'::regclass))")
    )
    title: Mapped[str] = mapped_column(Text)
    # 给人看的一句话：分派时写要做什么，完成时改成结果。
    summary: Mapped[str] = mapped_column(Text, server_default=text("''"))
    status: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text, server_default=text("'dispatch'"))
    # 来源群（网页上建的任务没有群；人派给 AI 员工开工后是代表人和它的私聊）。
    platform: Mapped[str | None] = mapped_column(Text)
    chat_id: Mapped[str | None] = mapped_column(Text)
    origin_event_id: Mapped[int | None] = mapped_column(BigInteger)
    requester_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    requester_name: Mapped[str] = mapped_column(Text, server_default=text("''"))
    # 发起人是 AI 员工时（拆出的子任务）。
    requester_bot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="SET NULL")
    )
    # 代表人：AI 员工以谁的身份做事（业务令牌、白名单、个人工具都按这个人）。整条任务链沿用。
    principal_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    assignee_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    reviewer_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    # 交付后要不要人验收（AI 员工执行、人发起的任务默认要）。
    review_required: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    assignee_bot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="SET NULL")
    )
    dispatcher_bot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="SET NULL")
    )
    # 在哪位 AI 员工的私聊里建的（source=chat）：完成、取消的通知由它发，回到原来那个私聊。
    origin_bot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="SET NULL")
    )
    decision_id: Mapped[int | None] = mapped_column(BigInteger)
    parent_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("work_tasks.id", ondelete="SET NULL")
    )
    root_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("work_tasks.id", ondelete="SET NULL")
    )
    depth: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    related_codes: Mapped[list[str]] = mapped_column(ARRAY(Text()), server_default=text("'{}'"))
    # 给执行员工的要求（Agent 层）：背景、验收标准、注意事项。
    brief: Mapped[str] = mapped_column(Text, server_default=text("''"))
    # 完成时的任务记要（Agent 层），后续相关任务的背景。
    digest: Mapped[str] = mapped_column(Text, server_default=text("''"))
    # 有子任务的任务交付时的完整汇报（Agent 层，人展开看）。
    report: Mapped[str] = mapped_column(Text, server_default=text("''"))
    # 产出物（人话线）：[{title, url}]。
    artifacts: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    # 要不要在群里跟进：简单的事照样记下，但群里不出编号、调度员不发言，执行员工直接回复。
    tracked: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    # 在等什么（人话线）：{kind: human|queue|quota|task|external, user_id?, human_text}。
    waiting_on: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 当前待选择事项：网页和飞书卡片上同一份，任一处先回答即生效。见 core/work_tasks/asks.py。
    ask: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    priority: Mapped[str] = mapped_column(Text, server_default=text("'normal'"))
    goal_kind: Mapped[str | None] = mapped_column(Text)
    # 开发类：走到哪一步、PR / 发布链接、线上版本号、拍板人与经过（work_tasks.delivery）。
    delivery: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 任务群的负责人：{requirement: {id, name}, tech: {id, name}}（建群时定，牵头的调度员可改）。
    owners: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # 代表人锁定：别人补充、叫开工都不换人（开发类任务群固定以技术负责人的身份做）。
    principal_pinned: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # auto：发起时就有人在等结果，交出去就开工；manual：人派给 AI 员工的，等人叫它或定时领取。
    start_mode: Mapped[str] = mapped_column(Text, server_default=text("'auto'"))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 镜像的账本记录（`api:<编号>`、`bot_help:<编号>`、`human_help:<编号>`）：只读，在原处处理。
    origin_ref: Mapped[str | None] = mapped_column(Text)
    # 业务系统用签名接口建的（source=system）：哪个调用方、它给的幂等编号。
    client_key: Mapped[str | None] = mapped_column(Text)
    client_request_id: Mapped[str | None] = mapped_column(Text)
    # 调度员派活时选的模型档位与理由；空表示照员工自己的配置（见 core/work_tasks/tiers.py）。
    tier: Mapped[str | None] = mapped_column(Text)
    tier_reason: Mapped[str | None] = mapped_column(Text)
    # 锁定值：第一次按档位开轮时写入，之后各轮沿用。`run_tier` 是锁定模型时用的档位。
    run_tier: Mapped[str | None] = mapped_column(Text)
    run_provider: Mapped[str | None] = mapped_column(Text)
    run_model: Mapped[str | None] = mapped_column(Text)
    run_effort: Mapped[str | None] = mapped_column(Text)
    due_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    overdue_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkTaskEvent(Base):
    """时间线上的一条：`human_text` 给人看（一行），`agent_detail` 给 Agent 看（展开）。"""

    __tablename__ = "work_task_events"
    __table_args__ = (
        CheckConstraint("actor_type IN ('human','bot','system')", name="actor_type"),
        Index("work_task_events_task_idx", "work_task_id", "created_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    work_task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("work_tasks.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(Text)
    actor_type: Mapped[str] = mapped_column(Text)
    actor_id: Mapped[str | None] = mapped_column(Text)
    human_text: Mapped[str] = mapped_column(Text, server_default=text("''"))
    agent_detail: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    chat_task_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class WorkTaskRun(Base):
    """AI 员工跑的一轮：挂在任务下面，不顶替任务状态。人话线只显示「运行中」，细节在这里。"""

    __tablename__ = "work_task_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running','done','confirm','failed','cancelled','waiting')",
            name="status",
        ),
        CheckConstraint("tier IN ('fast','standard','deep')", name="tier"),
        UniqueConstraint("chat_task_id", name="uq_work_task_runs_chat_task_id"),
        Index("work_task_runs_task_idx", "work_task_id", "started_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    work_task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("work_tasks.id", ondelete="CASCADE")
    )
    bot_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("bots.id", ondelete="SET NULL")
    )
    principal_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    chat_task_id: Mapped[int] = mapped_column(BigInteger)
    session_key: Mapped[str] = mapped_column(Text)
    # dispatch / chat（人在对话里叫它）/ cron（定时领取）/ rerun（验收退回、补充）/ api
    trigger: Mapped[str] = mapped_column(Text)
    triggered_by: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'running'"))
    outcome: Mapped[str] = mapped_column(Text, server_default=text("''"))
    # 这一轮实际用的模型与思考强度；`tier` 起的几列只有带档位的任务才有，`planned_*` 是按档位
    # 应该用的（只记录时与实际不同），`model_note` 是与档位不一致的原因。
    model: Mapped[str | None] = mapped_column(Text)
    effort: Mapped[str | None] = mapped_column(Text)
    tier: Mapped[str | None] = mapped_column(Text)
    planned_model: Mapped[str | None] = mapped_column(Text)
    planned_effort: Mapped[str | None] = mapped_column(Text)
    model_note: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class WorkTaskWatcher(Base):
    __tablename__ = "work_task_watchers"
    work_task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("work_tasks.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class WorkTaskAttachment(Base):
    """挂在顶层任务上的文件：群里发给这件事的、任务页上传的。内容在对象存储里。"""

    __tablename__ = "work_task_attachments"
    __table_args__ = (
        CheckConstraint("source IN ('feishu','web')", name="source"),
        UniqueConstraint("work_task_id", "sha256", name="uq_work_task_attachments_task_sha256"),
        Index("work_task_attachments_task_idx", "work_task_id", "id"),
        Index("work_task_attachments_object_idx", "object_id"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    work_task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("work_tasks.id", ondelete="CASCADE")
    )
    object_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("stored_objects.id", ondelete="CASCADE")
    )
    filename: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(Text)
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    # 群里的文件：哪条消息、哪个资源（同一条消息的同一个文件只收一次）。
    message_id: Mapped[str | None] = mapped_column(Text)
    file_key: Mapped[str | None] = mapped_column(Text)
    added_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    added_by_name: Mapped[str] = mapped_column(Text, server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class WorkTaskMessage(Base):
    """一件事依据的群消息（发起、补充、发来的文件）：平台回头查有没有被撤回、改过。"""

    __tablename__ = "work_task_messages"
    __table_args__ = (
        CheckConstraint("state IN ('alive','recalled','resent','asked','settled')", name="state"),
        UniqueConstraint("work_task_id", "message_id", name="uq_work_task_messages_task_message"),
        Index("work_task_messages_state_idx", "state", "checked_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    work_task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("work_tasks.id", ondelete="CASCADE")
    )
    # 收到这条消息的机器人：回头查时用它的身份读（它在这个群里）。
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    event_id: Mapped[int | None] = mapped_column(BigInteger)
    chat_id: Mapped[str] = mapped_column(Text)
    message_id: Mapped[str] = mapped_column(Text)
    sender_pid: Mapped[str | None] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text, server_default=text("''"))
    state: Mapped[str] = mapped_column(Text, server_default=text("'alive'"))
    # 上一次看到它还在的时间：撤回后算「重发」只认晚于它的新消息。
    alive_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recalled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class GithubWebhookEvent(Base):
    """收到的 GitHub webhook 事件：接口验签后只存一份裁剪过的载荷，调度器按顺序处理。

    `delivery_id` 是 GitHub 的 X-GitHub-Delivery，重投同一条只存一次。处理完记 `processed_at`
    和 `outcome`（做了什么、为什么忽略），保留 30 天。
    """

    __tablename__ = "github_webhook_events"
    __table_args__ = (
        UniqueConstraint("delivery_id", name="uq_github_webhook_events_delivery"),
        Index(
            "github_webhook_events_pending_idx",
            "id",
            postgresql_where=text("processed_at IS NULL"),
        ),
        Index("github_webhook_events_head_idx", "repo", "head_sha"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    delivery_id: Mapped[str] = mapped_column(Text)
    event: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text, server_default=text("''"))
    # owner/name，小写。
    repo: Mapped[str] = mapped_column(Text, server_default=text("''"))
    head_sha: Mapped[str] = mapped_column(Text, server_default=text("''"))
    pr_numbers: Mapped[list[int]] = mapped_column(ARRAY(Integer()), server_default=text("'{}'"))
    sender: Mapped[str] = mapped_column(Text, server_default=text("''"))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[str] = mapped_column(Text, server_default=text("''"))


class WorkTaskSignal(Base):
    """任务平台自己记的账，只看不用：谁在什么时候、因为什么被叫起来（wake），巡检问判断模型的每一次
    （judge），哪件事没人管（stuck）。见 work_tasks.signals、judging、nobody。

    不建外键：写这一行时不去碰任务那一行，免得和它的行锁互相等。保留 30 天。
    """

    __tablename__ = "work_task_signals"
    __table_args__ = (
        CheckConstraint("kind IN ('wake','judge','stuck')", name="kind"),
        CheckConstraint(
            "route IN ('direct','platform','model','held','shadow')",
            name="route",
        ),
        Index("work_task_signals_task_idx", "work_task_id", "handled_at"),
        Index("work_task_signals_time_idx", "handled_at"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    work_task_id: Mapped[int] = mapped_column(BigInteger)
    kind: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    # 事情什么时候发生的，和平台什么时候处理的。排出的那一轮什么时候真正开始，看 work_task_runs。
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    handled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    chat_task_id: Mapped[int | None] = mapped_column(BigInteger)
    # direct 直接叫 / platform 平台自己接着做 / model 判断模型说叫 / held 判断模型说不叫 /
    # shadow 新问法，只记录。没人管的不走哪条路。
    route: Mapped[str | None] = mapped_column(Text)
    probability: Mapped[float | None] = mapped_column(Float)
    model: Mapped[str | None] = mapped_column(Text)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    note: Mapped[str] = mapped_column(Text, server_default=text("''"))


REPO_GATE_KINDS = ("external", "internal")


class RepoGate(Base):
    """仓库放行登记：这个仓库的合并、上线由谁点同意。

    `kind`：external 面向外部用户（研发放行），internal 内部系统（系统负责人放行）。
    `approvers` 是有序名单，任何一位点同意都算数；顺序只决定默认先问谁、没人答时提醒谁。
    没登记的仓库照旧由调度员填问谁。
    `releases` 是按先后登记的发布步骤 `[{env, workflow, inputs, migrate_inputs?,
    verify?}]`：发到哪个环境跑
    哪个 workflow 文件、带什么输入。登记了的，放行人点同意后平台自己发（见 work_tasks.ship）；最后
    一个就是正式环境。`migrate_inputs` 是带表结构改动时才加上的输入，没登记的平台不执行表结构改动。
    只有一个环境的，合并后默认先派 AI 在测试环境复测、通过了才上线；`verify` 写 false 的不复测。
    `watch_live`：上线后要不要盯正式环境的日志和数据再收尾（见 work_tasks.watch）。
    `by_hand`：没有发布流程，合并后由有权限的人手工生效（例如集群配置）：不发发布卡，核对生效后直接记
    已上线；和 `releases` 不能同时登记。
    """

    __tablename__ = "repo_gates"
    __table_args__ = (
        CheckConstraint("kind IN ('external', 'internal')", name="ck_repo_gates_kind"),
    )
    # owner/name，小写。
    repo: Mapped[str] = mapped_column(Text, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    approvers: Mapped[list[uuid.UUID]] = mapped_column(ARRAY(Uuid()), server_default=text("'{}'"))
    releases: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, server_default=text("'[]'::jsonb")
    )
    watch_live: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    by_hand: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    note: Mapped[str] = mapped_column(Text, server_default=text("''"))
    updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class ReleaseHold(Base):
    """`repo` 的正式发布要先等 `needs_pr` 发到 `needs_env`（见 work_tasks.holds）。

    所有任务都拦，直到 `cleared_at` 写上：平台核对到它上线了，或登记的那件任务解除。`task_code` 是
    登记的顶层任务。
    """

    __tablename__ = "release_holds"
    __table_args__ = (
        Index(
            "release_holds_active_idx",
            "repo",
            "needs_pr",
            unique=True,
            postgresql_where=text("cleared_at IS NULL"),
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # owner/name，小写。
    repo: Mapped[str] = mapped_column(Text)
    needs_pr: Mapped[str] = mapped_column(Text)
    needs_env: Mapped[str] = mapped_column(Text)
    why: Mapped[str] = mapped_column(Text)
    task_code: Mapped[str] = mapped_column(Text)
    bot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid())
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleared_why: Mapped[str] = mapped_column(Text, server_default=text("''"))


WORK_FEISHU_GRANT_STATUSES = ("asked", "authorizing", "active", "declined", "expired", "failed")
WORK_FEISHU_GRANT_LIVE = ("asked", "authorizing", "active")


class WorkTaskFeishuGrant(Base):
    """一个人同意 AI 员工在一件事里以他的身份操作飞书文档（见 work_tasks.feishu_access）。

    `root_id` 是顶层任务：整件事里这位员工以他的身份做的每一轮都能用，事情结束就失效。
    `open_id`、`platform_user_id`、`tenant_key` 取自他点「同意」那次核验过的点击事件，
    是这个员工的飞书应用下他的身份。`work_task_id` 是发起请求、在等的那件（可能是子任务）。
    """

    __tablename__ = "work_task_feishu_grants"
    __table_args__ = (
        CheckConstraint(
            "status IN ('asked', 'authorizing', 'active', 'declined', 'expired', 'failed')",
            name="ck_work_task_feishu_grants_status",
        ),
        Index(
            "work_task_feishu_grants_live_idx",
            "root_id",
            "bot_id",
            "user_id",
            postgresql_where=text("status IN ('asked', 'authorizing', 'active')"),
        ),
        Index(
            "work_task_feishu_grants_pending_idx",
            "status",
            "expires_at",
            postgresql_where=text("status IN ('asked', 'authorizing')"),
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    root_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("work_tasks.id", ondelete="CASCADE")
    )
    work_task_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("work_tasks.id", ondelete="CASCADE")
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bots.id", ondelete="CASCADE"))
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"))
    chat_id: Mapped[str] = mapped_column(Text)
    purpose: Mapped[str] = mapped_column(Text, server_default=text("''"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'asked'"))
    reason: Mapped[str] = mapped_column(Text, server_default=text("''"))
    open_id: Mapped[str | None] = mapped_column(Text)
    platform_user_id: Mapped[str | None] = mapped_column(Text)
    tenant_key: Mapped[str | None] = mapped_column(Text)
    # 点「同意」的那次卡片回调（队列里的 card_action）：发起飞书授权、查授权结果时用它当来源。
    click_task_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("tasks.id", ondelete="SET NULL")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
