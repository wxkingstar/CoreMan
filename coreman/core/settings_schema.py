"""settings 表中管理台可改的键与校验。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    Field,
    StrictInt,
    StringConstraints,
    field_validator,
    model_validator,
)

from coreman.core.db.models import ModelCatalog
from coreman.core.prompting.defaults import PROMPT_DEFAULTS_BY_KEY
from coreman.core.relay.models import default_model

# 提示词段落的键，顺序即管理台设置页的展示顺序，也是 worker 读取的顺序。
PROMPT_SETTING_KEYS: tuple[str, ...] = tuple(PROMPT_DEFAULTS_BY_KEY)

SETTING_DEFAULTS: dict[str, Any] = {
    "bootstrap_admin_enabled": True,
    # 登录页的飞书、企业微信登录：关掉后不再显示、也不能走登录流程（应用的其他能力不受影响），
    # 例如只保留统一登录（OIDC）。
    "feishu_login_enabled": True,
    "wecom_login_enabled": True,
    # 首次上手引导完成（或跳过）的时间，ISO 8601；None 表示还没完成。
    "onboarding_completed_at": None,
    # 4 档（详细）即模型默认，不加篇幅说明。
    "default_verbosity_level": 4,
    "default_effort_level": None,
    "session_ttl_hours": 72,
    # 全局「单会话上下文上限」（Token）：平台按驱动上报的 x_context_tokens 统一感知，达到上限后
    # 在安全边界（本轮正常结束、无运行中后台任务）自动换新会话；None 表示不限制。
    "max_context_tokens": None,
    "jwt_issuer": "coreman",
    # 全局并发闸门：worker 同时在跑的任务上限，其中 fast 车道独占的名额。
    "max_concurrent_tasks": 30,
    "fast_lane_slots": 2,
    "card_icon_url": "",
    # 扫码创建企业微信机器人依赖未公开接口：出问题时关掉，新建企微员工只允许手动填写凭证。
    "wecom_qr_provisioning_enabled": True,
    # 飞书群聊旁听：判断概率高于阈值才插话；群里安静这么久才判断，一直有人说话时最长等这么久；
    # 最近一条人类消息之后机器人消息连续这么多条就停止主动插话（防机器人之间无限接话）。
    "group_observe_threshold": 0.3,
    "group_observe_quiet_seconds": 15,
    "group_observe_max_wait_seconds": 60,
    "group_observe_bot_streak_limit": 3,
    # 排队的消息最早一条等了这么多分钟，开工前先发卡片确认；0 表示不确认。
    "busy_confirm_minutes": 10,
    # 每个运行时节点同时跑的个人助理轮次上限；超出的排队（节点领取时执行）。
    "assistant_node_concurrency": 2,
    # 每位个人助理每天（所有者时区的自然日）的轮次预算；所有者的设置里另有数时以那个为准。
    # 用完后不紧急的事项留到次日交回。
    "assistant_daily_turn_budget": 2000,
    # 谁能开通个人助理：all 全员；listed 只有名单里的人与部门（含下级部门）。
    "assistant_eligibility": {"mode": "all", "department_ids": [], "user_ids": []},
    # 开通个人助理时可选的 AI，按顺序挑第一个助理池里有可用节点的。
    "assistant_backends": ["claude", "codex"],
    "assistant_web_domains": [],
    # 成员本机 Agent 的写操作发到 Tower 后，这么多分钟没被批准或拒绝就撤回 Tower 的单、改发飞书
    # 确认卡（卡片的有效期从改发时算起）。
    "member_write_tower_wait_minutes": 360,
    # 任务平台发卡片用的飞书员工（编号）：任务和哪位 AI 员工都无关时（网页上人派给人）用它发。
    "work_task_notifier_bot_id": "",
    # 调度员建的任务群：每次写群公告，平台在末尾补上这一行（空 = 不补）。可写 [文字](链接)。
    # 用来放给成员的使用说明；不再需要时清空，之后重写的公告就不带了。
    "work_task_group_announcement_footer": "",
    # 运行时账号额度用完时自动换运行时：off 不做，沿用切换卡；observe 只算出会换到哪并记下来，
    # 不动手；on 自动切换。上线先用 observe 对照记录，再打开。
    "auto_switch_mode": "observe",
    # 调度员派活时选模型档位：off 不提供；observe 只记下选了哪档、会用哪个模型；on 按档位用模型。
    "work_task_tier_mode": "observe",
    # 会话状态镜像：节点每轮结束把会话的原生文件留一份在员工工作目录里，换到看得见同一份目录的
    # 实例后原生续聊。要先在一对节点上人工验证过（见 docs/features/runtime-auto-switch.md）再开。
    "session_state_mirror": "off",
    # 换运行时的增量同步：目标节点留着上次的副本当基准，只传有变化的文件；管理台发起的切换分两遍
    # （第一遍员工照常工作）。要先在一对节点上人工验证过（见
    # docs/features/runtime-auto-switch.md）再开。
    "workspace_delta_sync": "off",
    # 换运行时时环境跟着走：两端节点的系统、架构、路径、解释器都相同的依赖目录（node_modules、
    # 虚拟环境）随增量同步原样带走，没带过去的在员工下一轮开头告诉它重装。带走只发生在增量同步
    # 里，要一起打开 workspace_delta_sync；要先在一对节点上人工验证过（见
    # docs/features/runtime-auto-switch.md）再开。
    "workspace_env_carry": "off",
    # 员工换走之后留在原节点上的旧副本：on 按期限瘦身（7 天）、删除（30 天），off 只登记不动手
    # （见 docs/features/workspace-cleanup.md）。
    "workspace_copy_cleanup": "on",
    # 提示词段落：默认值由 CoreMan 提供，管理台可逐段覆盖。
    **PROMPT_DEFAULTS_BY_KEY,
}
# 派生键：读取时由其它表算出，不落 settings 表、不可写入。库里遗留的同名行一律忽略。
DERIVED_SETTING_KEYS = ("default_model",)
# 平台默认模型按这个 provider 顺序取第一个有默认值的。
DEFAULT_MODEL_PROVIDERS = ("claude", "codex", "opencode", "antigravity")
# 任何登录用户都能读的键：新建机器人表单要用它们做默认值（default_model 为派生键），
# 并决定新建企微员工时是扫码还是手动填写凭证。
PUBLIC_DEFAULT_KEYS = (
    "default_model",
    "default_verbosity_level",
    "default_effort_level",
    "wecom_qr_provisioning_enabled",
)


_UUID = Annotated[
    str,
    StringConstraints(
        pattern=r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$",
        to_lower=True,
    ),
]


class AssistantEligibility(BaseModel):
    """个人助理的开通范围。编号存成字符串（settings 表是 JSONB）。"""

    mode: Literal["all", "listed"]
    department_ids: list[_UUID] = Field(default_factory=list, max_length=500)
    user_ids: list[_UUID] = Field(default_factory=list, max_length=5000)


MIN_CONTEXT_TOKENS = 16000
MAX_CONTEXT_TOKENS = 2_000_000


def normalized_context_limit(value: Any) -> int | None:
    """把设置里读出的单会话上下文上限归一化：None、非整数或不大于 0 都表示不限制。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and value.is_integer() and value > 0:
        return int(value)
    return None


def platform_default_model(catalog: Sequence[ModelCatalog]) -> str | None:
    """平台默认模型：按 claude → codex 取该 provider 的默认（未退役），目录为空时为 None。

    默认值只在模型目录维护一处（is_default / retired），这里不再有部署相关的硬编码模型名。
    """
    for provider in DEFAULT_MODEL_PROVIDERS:
        model = default_model(provider, catalog)
        if model is not None:
            return model
    return None


class SettingsPatch(BaseModel):
    bootstrap_admin_enabled: bool | None = None
    feishu_login_enabled: bool | None = None
    wecom_login_enabled: bool | None = None
    default_verbosity_level: int | None = Field(default=None, ge=1, le=4)
    default_effort_level: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    session_ttl_hours: int | None = Field(default=None, ge=1, le=720)
    max_context_tokens: StrictInt | None = Field(
        default=None, ge=MIN_CONTEXT_TOKENS, le=MAX_CONTEXT_TOKENS
    )
    jwt_issuer: str | None = Field(default=None, pattern=r"^[a-z0-9._-]{1,50}$")
    max_concurrent_tasks: int | None = Field(default=None, ge=1, le=500)
    fast_lane_slots: int | None = Field(default=None, ge=0, le=50)
    # 卡片来源图标：空串 = 不放图标（企微 source.icon_url 省略）；只认 http(s) 绝对地址。
    card_icon_url: str | None = Field(default=None, max_length=512, pattern=r"^(https?://\S+)?$")
    wecom_qr_provisioning_enabled: bool | None = None
    group_observe_threshold: float | None = Field(default=None, gt=0, lt=1)
    group_observe_quiet_seconds: int | None = Field(default=None, ge=1, le=600)
    group_observe_max_wait_seconds: int | None = Field(default=None, ge=1, le=3600)
    group_observe_bot_streak_limit: int | None = Field(default=None, ge=1, le=100)
    busy_confirm_minutes: int | None = Field(default=None, ge=0, le=1440)
    # 至多 3 天：Tower 的单最长 7 天，提交时按「等待 + 1 小时」定到期。
    member_write_tower_wait_minutes: int | None = Field(default=None, ge=1, le=4320)
    assistant_node_concurrency: int | None = Field(default=None, ge=1, le=32)
    assistant_daily_turn_budget: int | None = Field(default=None, ge=10, le=20000)
    assistant_web_domains: list[str] | None = Field(default=None, max_length=200)

    @field_validator("assistant_web_domains")
    @classmethod
    def web_domains(cls, values: list[str] | None) -> list[str] | None:
        from coreman.core.assistants.web_access import hostname

        return None if values is None else list(dict.fromkeys(hostname(v) for v in values))

    assistant_eligibility: AssistantEligibility | None = None
    assistant_backends: list[Literal["claude", "codex"]] | None = Field(
        default=None, min_length=1, max_length=2
    )
    # 空串 = 不指定（只用和任务有关的 AI 员工发卡片）。
    work_task_notifier_bot_id: _UUID | Literal[""] | None = None
    work_task_group_announcement_footer: str | None = Field(default=None, max_length=500)
    auto_switch_mode: Literal["off", "observe", "on"] | None = None
    work_task_tier_mode: Literal["off", "observe", "on"] | None = None
    session_state_mirror: Literal["off", "on"] | None = None
    workspace_delta_sync: Literal["off", "on"] | None = None
    workspace_env_carry: Literal["off", "on"] | None = None
    workspace_copy_cleanup: Literal["off", "on"] | None = None
    # 提示词段落：min_length=1 挡住「存成空串」——空串不会被 _check_not_null 当成置空，
    # 却会让安全策略/运行模式整段消失。20000 字符够放最长的 codex 输出契约还有余量。
    # 组织背景出厂就是空的，存成空串即「不加这一段」，所以不设 min_length。
    prompt_org_context: str | None = Field(default=None, max_length=20000)
    prompt_security_policy: str | None = Field(default=None, min_length=1, max_length=20000)
    prompt_codex_contract: str | None = Field(default=None, min_length=1, max_length=20000)
    prompt_runtime_mode: str | None = Field(default=None, min_length=1, max_length=20000)
    prompt_cron_mode: str | None = Field(default=None, min_length=1, max_length=20000)
    prompt_runtime_tail: str | None = Field(default=None, min_length=1, max_length=20000)
    prompt_verbosity_1: str | None = Field(default=None, min_length=1, max_length=20000)
    prompt_verbosity_2: str | None = Field(default=None, min_length=1, max_length=20000)
    prompt_verbosity_3: str | None = Field(default=None, min_length=1, max_length=20000)

    @model_validator(mode="before")
    @classmethod
    def _reject_derived(cls, data: Any) -> Any:
        """未知键照旧忽略（兼容旧前端多带的字段），但派生键必须明确拒绝：
        静默吞掉会让管理员以为默认模型改成功了。"""
        if isinstance(data, dict):
            derived = [k for k in DERIVED_SETTING_KEYS if k in data]
            if derived:
                raise ValueError(
                    "、".join(derived)
                    + " 由模型目录派生，不能在设置中修改，请到模型目录调整默认模型"
                )
        return data

    def changes(self) -> dict[str, Any]:
        """只取请求体里真正出现过的字段：None 是合法取值（default_effort_level 可以清空），
        不能用「值为 None」来判断「没传」。"""
        return self.model_dump(include=self.model_fields_set)
