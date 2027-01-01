"""进程配置：只读 .env / 环境变量中的基础设施项。业务配置在 settings 表。"""

from __future__ import annotations

import base64
import re
import shlex
from functools import lru_cache
from typing import Literal

from pydantic import Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from coreman.core.auth.external_key import ExternalKey, load_external_key
from coreman.core.auth.provider_config import HTTPTokenProviderConfig
from coreman.core.cloud_proxy.risk_policy import CloudProxyPolicy
from coreman.core.crypto import DEFAULT_KEY_ID, KID_RE, Cipher

# 引导管理员直接拿到 platform_admin。.env.example 的占位值只由 `deploy/coreman up` 替换，
# 直接 `docker compose up` 或自建编排时仍可能原样生效，这里在进程启动时拒绝。
BOOTSTRAP_PASSWORD_MIN_LENGTH = 12
TEMPLATE_PASSWORDS = frozenset({"change-me", "changeme"})
CLOUD_PROXY_PRODUCTS = ("alidns", "domain", "mse", "slb")


def _parse_previous_keys(raw: str, *, current: str) -> dict[str, bytes]:
    """`kid:base64,kid:base64` → `{kid: key}`；报错信息不带密钥内容。"""
    keys: dict[str, bytes] = {}
    for entry in (part.strip() for part in raw.split(",")):
        if not entry:
            continue
        kid, sep, value = entry.partition(":")
        if not sep or not KID_RE.match(kid):
            raise ValueError("MASTER_KEYS_PREVIOUS 的每一项都必须是 kid:base64 密钥")
        if kid == current:
            raise ValueError(f"MASTER_KEYS_PREVIOUS 中的 {kid} 与 MASTER_KEY_ID 重复")
        if kid in keys:
            raise ValueError(f"MASTER_KEYS_PREVIOUS 中的 {kid} 重复")
        try:
            decoded = base64.b64decode(value, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"MASTER_KEYS_PREVIOUS 中 {kid} 的密钥不是 base64") from exc
        if len(decoded) != 32:
            raise ValueError(f"MASTER_KEYS_PREVIOUS 中 {kid} 的密钥解码后必须是 32 字节")
        keys[kid] = decoded
    return keys


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    # 含密钥的普通 str 字段一律 repr=False：Settings 对象被写进日志或异常信息时
    # （比如误传给 create_async_engine，ArgumentError 会带上它的 repr）不带出明文。
    database_url: str = Field(alias="DATABASE_URL", repr=False)
    public_base_url: str = Field(alias="PUBLIC_BASE_URL")
    master_key: str = Field(alias="MASTER_KEY", repr=False)
    # 主密钥的标识，写进新密文（enc:v2:<kid>:...）。所有进程必须配同一个值。
    master_key_id: str = Field(default=DEFAULT_KEY_ID, alias="MASTER_KEY_ID")
    # 轮换期间保留的历史密钥，`kid:base64` 逗号分隔，只用于解密旧行。
    master_keys_previous: str = Field(default="", alias="MASTER_KEYS_PREVIOUS", repr=False)
    session_secret: str = Field(alias="SESSION_SECRET", min_length=16, repr=False)
    bootstrap_admin_username: str | None = Field(default=None, alias="BOOTSTRAP_ADMIN_USERNAME")
    bootstrap_admin_password: str | None = Field(
        default=None, alias="BOOTSTRAP_ADMIN_PASSWORD", repr=False
    )
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    object_storage: Literal["local", "s3"] = Field(default="local", alias="OBJECT_STORAGE")
    object_storage_root: str = Field(default="/data/storage", alias="OBJECT_STORAGE_ROOT")
    s3_endpoint: str | None = Field(default=None, alias="S3_ENDPOINT")
    s3_region: str = Field(default="us-east-1", alias="S3_REGION")
    s3_bucket: str | None = Field(default=None, alias="S3_BUCKET")
    s3_prefix: str = Field(default="coreman-objects", alias="S3_PREFIX")
    s3_access_key: SecretStr | None = Field(default=None, alias="S3_ACCESS_KEY")
    s3_secret_key: SecretStr | None = Field(default=None, alias="S3_SECRET_KEY")
    s3_session_token: SecretStr | None = Field(default=None, alias="S3_SESSION_TOKEN")
    # path：桶名在路径里（默认，兼容已有部署）；virtual：桶名在域名里，阿里云 OSS 等只认这种。
    s3_addressing: Literal["virtual", "path"] = Field(default="path", alias="S3_ADDRESSING")
    # 交给节点和浏览器的预签名地址用的 endpoint（平台自己走内网 endpoint 时，外面连不上它）；
    # 不配就用 S3_ENDPOINT。见 docs/features/workspace-cleanup.md。
    s3_public_endpoint: str | None = Field(default=None, alias="S3_PUBLIC_ENDPOINT")
    # 个人助理等待审批期间的附件：独立的临时桶（S3 兼容）。桶必须私有，并配不超过 7 天的自动清理。
    assistant_tmp_s3_endpoint: str | None = Field(default=None, alias="ASSISTANT_TMP_S3_ENDPOINT")
    assistant_tmp_s3_region: str = Field(default="us-east-1", alias="ASSISTANT_TMP_S3_REGION")
    assistant_tmp_s3_bucket: str | None = Field(default=None, alias="ASSISTANT_TMP_S3_BUCKET")
    assistant_tmp_s3_prefix: str = Field(
        default="assistant-approvals", alias="ASSISTANT_TMP_S3_PREFIX"
    )
    assistant_tmp_s3_access_key: SecretStr | None = Field(
        default=None, alias="ASSISTANT_TMP_S3_ACCESS_KEY"
    )
    assistant_tmp_s3_secret_key: SecretStr | None = Field(
        default=None, alias="ASSISTANT_TMP_S3_SECRET_KEY"
    )
    assistant_tmp_s3_addressing: Literal["virtual", "path"] = Field(
        default="virtual", alias="ASSISTANT_TMP_S3_ADDRESSING"
    )
    runtime_bundle_dir: str = Field(default="runtime_daemon/dist", alias="RUNTIME_BUNDLE_DIR")
    web_dist_dir: str = Field(default="/app/web/dist", alias="WEB_DIST_DIR")
    coreman_env: Literal["dev", "prod"] = Field(default="prod", alias="COREMAN_ENV")
    service_name: str = Field(default="api", alias="COREMAN_SERVICE")
    instance_name: str = Field(default="", alias="COREMAN_INSTANCE_NAME")
    image_tag: str = Field(default="dev", alias="COREMAN_IMAGE_TAG")
    deployment: Literal["standard", "quickstart"] = Field(
        default="standard", alias="COREMAN_DEPLOYMENT"
    )
    # 可选：沿用已有签发方的密钥签业务系统令牌，让已信任该签发方的系统不改动即可验签。
    bot_jwt_private_key: SecretStr | None = Field(default=None, alias="BOT_JWT_PRIVATE_KEY")
    bot_jwt_public_key: str | None = Field(default=None, alias="BOT_JWT_PUBLIC_KEY")
    bot_jwt_kid: str | None = Field(default=None, alias="BOT_JWT_KID")
    bot_jwt_issuer: str | None = Field(default=None, alias="BOT_JWT_ISSUER")
    # Deployment-owned credentials; system records only reference a provider name.
    business_token_providers: dict[str, HTTPTokenProviderConfig] = Field(
        default_factory=dict, alias="BUSINESS_TOKEN_PROVIDERS", repr=False
    )
    # 匿名只读的操作目录 MCP（/api/systems/mcp）：列出所有已启用系统的目录，调用方用自己的令牌直连
    # 业务系统。目录不按权限过滤，只在入口限定内网访问的部署里开启。
    systems_catalog_public: bool = Field(default=False, alias="SYSTEMS_CATALOG_PUBLIC")
    # 可选：通用 OIDC 登录（标准授权码 + PKCE + nonce，按 id_token 的 email 对应已同步的成员）。
    # 三项都配了，登录页才出现这个入口；回调地址是 PUBLIC_BASE_URL + /api/auth/oidc/callback。
    oidc_issuer: str | None = Field(default=None, alias="OIDC_ISSUER")
    oidc_client_id: str | None = Field(default=None, alias="OIDC_CLIENT_ID")
    oidc_client_secret: SecretStr | None = Field(default=None, alias="OIDC_CLIENT_SECRET")
    oidc_display_name: str = Field(default="SSO", alias="OIDC_DISPLAY_NAME")
    oidc_scopes: str = Field(default="openid profile email", alias="OIDC_SCOPES")

    # 云签名代理：Tower 审批与阿里云凭据只留在服务端；任一缺失时代理路由返回 503。
    tower_url: str | None = Field(default=None, alias="TOWER_URL")
    tower_callback_secret: SecretStr | None = Field(default=None, alias="TOWER_CALLBACK_SECRET")
    tower_sender_key: SecretStr | None = Field(default=None, alias="TOWER_SENDER_KEY")
    # 产品 → 该产品在 Tower 的 target key，JSON 对象
    tower_target_keys: dict[str, SecretStr] = Field(
        default_factory=dict, alias="TOWER_TARGET_KEYS", repr=False
    )
    # 给人看的审批系统名称与网页入口（如「Example Tower」「https://tower.example.com」）：
    # 个人助理的开通卡片与欢迎语里用它们代替笼统的「审批系统」。都可不配。
    tower_display_name: str | None = Field(default=None, alias="TOWER_DISPLAY_NAME")
    tower_web_url: str | None = Field(default=None, alias="TOWER_WEB_URL")
    aliyun_proxy_access_key_id: SecretStr | None = Field(
        default=None, alias="ALIYUN_PROXY_ACCESS_KEY_ID"
    )
    aliyun_proxy_access_key_secret: SecretStr | None = Field(
        default=None, alias="ALIYUN_PROXY_ACCESS_KEY_SECRET"
    )
    # 风险判定的部署参数（JSON，见 docs/tower-approval.md）；可选，缺的部分对应的写操作按高风险
    cloud_proxy_policy: CloudProxyPolicy | None = Field(default=None, alias="CLOUD_PROXY_POLICY")
    # 飞书群聊旁听的判断服务：平台进程直接调用，不经运行时节点。没配密钥时不能开启旁听。
    decision_provider: Literal["openai"] = Field(default="openai", alias="DECISION_PROVIDER")
    decision_model: str = Field(default="gpt-6-luna", alias="DECISION_MODEL")
    openai_api_key: SecretStr | None = Field(default=None, alias="OPENAI_API_KEY")
    # 飞书语音消息转文字（同一个 OPENAI_API_KEY）。
    transcribe_model: str = Field(default="gpt-4o-transcribe", alias="TRANSCRIBE_MODEL")
    # 跨底座换运行时的接续摘要（core/chat/handoff.py）：一个通用的 chat completions 接口，地址写到
    # `/v1` 这一级（平台请求 `<地址>/chat/completions`）。三项都填才启用；任一为空时不调用任何
    # 外部接口，换过去的新会话照旧带最近的对话原文。启用后，换到另一种底座的会话在新底座上
    # 第一轮开轮之前，它的对话正文与工具轨迹会发给这个接口。只有 worker 进程用到。
    handoff_summary_base_url: str = Field(default="", alias="HANDOFF_SUMMARY_BASE_URL")
    handoff_summary_model: str = Field(default="", alias="HANDOFF_SUMMARY_MODEL")
    handoff_summary_api_key: SecretStr | None = Field(default=None, alias="HANDOFF_SUMMARY_API_KEY")
    # 飞书链接预览（core/feishu_link_preview）：注册了管理台网址规则的那个飞书应用，与它在开发者
    # 后台「事件与回调」里的 Verification Token、Encrypt Key（没开加密可不填）。缺一项就不展开。
    feishu_preview_app_id: str | None = Field(default=None, alias="FEISHU_PREVIEW_APP_ID")
    feishu_preview_verification_token: SecretStr | None = Field(
        default=None, alias="FEISHU_PREVIEW_VERIFICATION_TOKEN"
    )
    feishu_preview_encrypt_key: SecretStr | None = Field(
        default=None, alias="FEISHU_PREVIEW_ENCRYPT_KEY"
    )
    # scheduler 对每个带通讯录同步能力的平台应用做全量同步的间隔（小时）；0 关闭定时同步
    contact_sync_interval_hours: float = Field(
        default=24.0, ge=0, alias="CONTACT_SYNC_INTERVAL_HOURS"
    )

    # 员工规则文档（AGENTS.md、CLAUDE.md、docs/）每日备份到这个 GitHub 仓库（owner/name），
    # 令牌只需该仓库的 Contents 读写权限。任一缺失时不备份。
    rules_backup_repo: str | None = Field(default=None, alias="RULES_BACKUP_REPO")
    rules_backup_token: SecretStr | None = Field(default=None, alias="RULES_BACKUP_TOKEN")
    # 开发类任务的 PR 由平台盯着（合并了自动记阶段）：只要读 Pull requests 的令牌；没配不查。
    work_task_github_token: SecretStr | None = Field(default=None, alias="WORK_TASK_GITHUB_TOKEN")
    # 或者给一条按仓库现取短期令牌的命令（见 work_tasks/github_token.py）；配了先用它。
    work_task_github_credential_helper: str = Field(
        default="", alias="WORK_TASK_GITHUB_CREDENTIAL_HELPER"
    )
    # 合并卡、发布卡上点了同意，由平台以点的人的身份合并、发布（见 work_tasks/ship.py）：先用他自己
    # 存的 GitHub 令牌（个人凭证 GITHUB_PERSONAL_TOKEN）；他没有时，经这个已登记的 MCP 系统
    # （token_delivery=mcp，令牌按点的人签发）调它的工具。参数模板是 JSON，占位符
    # {owner} {repo} {number} {head} {env} {tag}；整值是 {number} 时填成整数，填完是空串的键不传。
    # 工具答复里 `executed` 是 false 表示还没执行、在等他本人确认：平台过一会儿用同样的参数再调。
    work_task_ship_system: str = Field(default="", alias="WORK_TASK_SHIP_SYSTEM")
    # 和那个系统共用的随机密钥（至少 32 个字符，scheduler 用）：本人在卡片上点过的同意签了名随
    # 请求带去，它核对一致就不用再请本人确认一遍（见 work_tasks/ship_proof.py）。没配不带。
    work_task_ship_key: SecretStr | None = Field(default=None, alias="WORK_TASK_SHIP_KEY")
    work_task_merge_tool: str = Field(default="", alias="WORK_TASK_MERGE_TOOL")
    work_task_merge_args: str = Field(
        default='{"repo": "{repo}", "number": "{number}"}', alias="WORK_TASK_MERGE_ARGS"
    )
    work_task_release_tool: str = Field(default="", alias="WORK_TASK_RELEASE_TOOL")
    work_task_release_args: str = Field(
        default='{"repo": "{repo}", "env": "{env}", "tag": "{tag}"}',
        alias="WORK_TASK_RELEASE_ARGS",
    )
    # 发布卡发出前，经同一个系统的这个只读工具查这次会一起上线哪些 PR，列在卡上（没配不查）。
    work_task_release_plan_tool: str = Field(default="", alias="WORK_TASK_RELEASE_PLAN_TOOL")
    work_task_release_plan_args: str = Field(
        default='{"repo": "{repo}", "env": "{env}", "tag": "{tag}"}',
        alias="WORK_TASK_RELEASE_PLAN_ARGS",
    )
    # 平台发布没成功时，原因（失败的 job、步骤和报错）对得上这些正则的隔一段时间再发一次，最长
    # 一天，例如在等别人先确认。JSON 数组；其余失败交回调度员。
    work_task_release_retry_on: list[str] = Field(
        default_factory=list, alias="WORK_TASK_RELEASE_RETRY_ON"
    )
    # GitHub webhook（POST /api/github/webhook）的签名密钥：配了才收事件（CI 结果叫醒等它的任务、
    # PR 合并立即记阶段、批准合并、发布结果）；没配时接口关闭，照旧靠上面的令牌轮询。
    github_webhook_secret: SecretStr | None = Field(default=None, alias="GITHUB_WEBHOOK_SECRET")
    # 审批结果回调（POST /api/integrations/approvals/callback）的签名密钥：配了才收；审批系统在
    # 申请有结果时调用，等这张申请的任务立刻复查。没配时接口关闭，只靠定时复查。
    approval_callback_secret: SecretStr | None = Field(
        default=None, alias="APPROVAL_CALLBACK_SECRET"
    )
    # 哪些 workflow 是发布：仓库（owner/name，"*" 为所有仓库）→ {环境名: workflow 名的通配}，
    # JSON 对象，如 {"*": {"test": "deploy-test*", "prod": "release*"}}；仓库自己的优先于 "*"。
    github_deploy_workflows: dict[str, dict[str, str]] = Field(
        default_factory=dict, alias="GITHUB_DEPLOY_WORKFLOWS"
    )

    @property
    def cloud_proxy_ready(self) -> bool:
        def present(value: SecretStr | str | None) -> bool:
            if isinstance(value, SecretStr):
                value = value.get_secret_value()
            return bool(value)

        return (
            present(self.tower_url)
            and present(self.tower_callback_secret)
            and present(self.tower_sender_key)
            and present(self.aliyun_proxy_access_key_id)
            and present(self.aliyun_proxy_access_key_secret)
            and all(present(self.tower_target_keys.get(p)) for p in CLOUD_PROXY_PRODUCTS)
        )

    @property
    def decision_ready(self) -> bool:
        return bool(self.openai_api_key and self.openai_api_key.get_secret_value())

    @field_validator("work_task_github_credential_helper")
    @classmethod
    def _splittable(cls, value: str) -> str:
        shlex.split(value)  # 引号没配对的在启动时就报出来
        return value

    @field_validator("business_token_providers")
    @classmethod
    def _provider_names(
        cls, value: dict[str, HTTPTokenProviderConfig]
    ) -> dict[str, HTTPTokenProviderConfig]:
        if len(value) > 100 or any(
            name == "builtin" or not re.fullmatch(r"[a-z][a-z0-9_-]{0,49}", name) for name in value
        ):
            raise ValueError("invalid business token provider names (builtin is reserved)")
        return value

    _external_jwt_key: ExternalKey | None = PrivateAttr(default=None)
    _previous_master_keys: dict[str, bytes] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def _load_external_jwt_key(self) -> Settings:
        # 进程启动时就解析，配错（缺 kid、公私钥不配对、非 P-256）直接起不来，而不是到签发时才失败。
        if self.bot_jwt_private_key is None or not self.bot_jwt_private_key.get_secret_value():
            if self.bot_jwt_public_key or self.bot_jwt_kid or self.bot_jwt_issuer:
                raise ValueError("BOT_JWT_* 已配置但缺少 BOT_JWT_PRIVATE_KEY")
            return self
        self._external_jwt_key = load_external_key(
            self.bot_jwt_private_key.get_secret_value(),
            public_pem=self.bot_jwt_public_key,
            kid=self.bot_jwt_kid,
            issuer=self.bot_jwt_issuer,
        )
        return self

    @property
    def oidc_enabled(self) -> bool:
        return bool(self.oidc_issuer and self.oidc_client_id and self.oidc_client_secret)

    @property
    def external_jwt_key(self) -> ExternalKey | None:
        return self._external_jwt_key

    @model_validator(mode="after")
    def _check_storage_credentials(self) -> Settings:
        # pydantic 在每次加载配置时自动调用（代码里没有显式调用方，但不是死代码）。
        # S3ObjectStore 只在首次读写附件时才构造，这里让缺凭据的 S3 配置在进程启动时就失败。
        if self.object_storage == "s3" and not (
            self.s3_bucket and self.s3_access_key and self.s3_secret_key
        ):
            raise ValueError("S3 storage requires S3_BUCKET, S3_ACCESS_KEY and S3_SECRET_KEY")
        return self

    @model_validator(mode="after")
    def _check_assistant_tmp_storage(self) -> Settings:
        # 只配了一半（例如有桶名没有凭据）时在启动阶段就失败，而不是到助理提交带文件的操作时才发现。
        parts = (
            self.assistant_tmp_s3_bucket,
            self.assistant_tmp_s3_access_key,
            self.assistant_tmp_s3_secret_key,
        )
        if any(parts) and not all(parts):
            raise ValueError(
                "ASSISTANT_TMP_S3_BUCKET, ASSISTANT_TMP_S3_ACCESS_KEY and"
                " ASSISTANT_TMP_S3_SECRET_KEY must be set together"
            )
        return self

    @model_validator(mode="after")
    def _check_bootstrap_password(self) -> Settings:
        # 口令留空等同关闭引导登录（auth 路由要求用户名与口令都非空），不拦。
        password = self.bootstrap_admin_password
        if not self.bootstrap_admin_username or not password:
            return self
        if password.strip().lower() in TEMPLATE_PASSWORDS:
            raise ValueError(
                "BOOTSTRAP_ADMIN_PASSWORD 仍是示例占位值，请改为独立强口令"
                "（deploy/coreman up 会自动生成）"
            )
        if len(password) < BOOTSTRAP_PASSWORD_MIN_LENGTH:
            raise ValueError(
                f"BOOTSTRAP_ADMIN_PASSWORD 至少需要 {BOOTSTRAP_PASSWORD_MIN_LENGTH} 个字符"
            )
        return self

    @field_validator("public_base_url")
    @classmethod
    def _strip_slash(cls, v: str) -> str:
        return v.rstrip("/")

    @field_validator("handoff_summary_base_url")
    @classmethod
    def _check_handoff_url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if v and not re.fullmatch(r"https?://\S+", v):
            raise ValueError("HANDOFF_SUMMARY_BASE_URL 必须是 http(s) 地址")
        return v

    @field_validator("master_key")
    @classmethod
    def _check_master_key(cls, v: str) -> str:
        try:
            raw = base64.b64decode(v, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("MASTER_KEY 必须是 base64") from exc
        if len(raw) != 32:
            raise ValueError("MASTER_KEY 解码后必须是 32 字节")
        return v

    @field_validator("master_key_id")
    @classmethod
    def _check_master_key_id(cls, v: str) -> str:
        if not KID_RE.match(v):
            raise ValueError("MASTER_KEY_ID 只能是 1-64 位字母、数字或 ._-")
        return v

    @model_validator(mode="after")
    def _check_previous_master_keys(self) -> Settings:
        # 进程启动时就解析：格式写错要立刻起不来，而不是等到读某一行旧密文时才失败。
        self._previous_master_keys = _parse_previous_keys(
            self.master_keys_previous, current=self.master_key_id
        )
        return self

    @property
    def master_key_bytes(self) -> bytes:
        return base64.b64decode(self.master_key)

    @property
    def previous_master_keys(self) -> dict[str, bytes]:
        return dict(self._previous_master_keys)

    def build_cipher(self) -> Cipher:
        """所有进程都从这里造 Cipher，主密钥、标识与历史密钥不会各配各的。"""
        return Cipher(
            self.master_key_bytes,
            key_id=self.master_key_id,
            previous=self.previous_master_keys,
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # 字段由环境变量提供


def reset_settings_cache() -> None:
    get_settings.cache_clear()
