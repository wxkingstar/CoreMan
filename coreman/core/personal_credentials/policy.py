"""个人凭证的校验规则、加密 AAD 与本轮索取令牌。

索取哪些凭证由 agent 按场景决定，这里只保留技术上必须的约束：键名能当环境变量用、
不覆盖平台保留与控制类变量；值是单行、有长度上限。agent 同时决定值要不要保存
（`save`）：本人以后还要用的账号密钥才保存，交给它写进服务器或配置的一次性交付不保存。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from coreman.core.bots.env_policy import is_blocked_env_key
from coreman.core.bots.secrets import ENV_KEY_RE
from coreman.core.crypto import Cipher
from coreman.core.prompting.env_vars import is_reserved_key

ENV_PREFIX = "COREMAN_CREDENTIAL_"
SKILL_BINDING = re.compile("^SKILL_[0-9A-F]{12}_")
CARD_PREFIX = "credential@"
CAPABILITY_AAD = "personal_credentials.capability.v1"
CAPABILITY_GRACE = 300
REQUEST_TTL = timedelta(hours=1)
# 平台自己请他填的（不是哪一轮对话在等）：留得久一些，不用赶着填。
PLATFORM_REQUEST_TTL = timedelta(days=3)
# 一次性交付的值最长留多久：正常在续接轮结束时就擦掉，这是续接任务迟迟没跑完时的兜底。
HANDOFF_MAX_AGE = timedelta(hours=2)
MAX_FIELDS = 20
MAX_VALUE = 4096
FEISHU_MAX_VALUE = 1000
MIN_REDACT = 6
# 表单上「选已有凭证」最多列出几条；飞书卡片下拉框也按这个数截断。
MAX_CHOICES = 50
# 飞书卡片里每个字段的「选已有凭证」下拉框名：前缀小写，不会和变量名（大写开头）撞上。
PICK_PREFIX = "pick__"
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class CredentialError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def value_aad(credential_id: uuid.UUID | str, user_id: uuid.UUID | str) -> str:
    """密文绑定（凭证, 本人）：同一份值可以给多个 AI 员工用，但挪到别的凭证或别人名下解不开。"""
    return f"personal_credential_items.value_enc:{credential_id}:{user_id}"


def sealed_aad(request_id: uuid.UUID | str) -> str:
    return f"credential_requests.sealed:{request_id}"


def handoff_aad(request_id: uuid.UUID | str) -> str:
    return f"credential_requests.handoff:{request_id}"


def same_scope(key: str, original: str) -> bool:
    """技能专属绑定不能再以普通变量名或其他技能的名字交付。"""
    return key == original or not (SKILL_BINDING.match(key) or SKILL_BINDING.match(original))


def key_problem(key: str) -> str | None:
    if not ENV_KEY_RE.fullmatch(key):
        return "变量名只能用大写字母、数字和下划线，以字母开头，最长 64 位"
    if key.startswith("COREMAN_"):
        return "COREMAN_ 开头的变量由平台保留"
    if is_reserved_key(key):
        return "这是平台按发言者生成的保留变量"
    if is_blocked_env_key(key):
        return "这个变量会改变运行时行为，不允许设置"
    return None


class FieldSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(max_length=64)
    label: str = Field(min_length=1, max_length=50)
    secret: bool = True
    placeholder: str = Field(default="", max_length=100)


DeliverScalar = str | int | float | bool


class DeliverSpec(BaseModel):
    """直接投递：用户提交的值不进环境变量，由平台填进 `body[field]`，以本人身份调用业务系统的
    这个操作。`field` 必须是该操作在目录里声明的 `x-agent.secret_fields` 之一。"""

    model_config = ConfigDict(extra="forbid")
    system: str = Field(min_length=1, max_length=50)
    operation_id: str = Field(min_length=1, max_length=100)
    path_params: dict[str, DeliverScalar] | None = None
    query: dict[str, DeliverScalar | list[DeliverScalar]] | None = None
    # 其余非密字段；不得包含 `field`。
    body: dict[str, Any] | None = None
    field: str = Field(min_length=1, max_length=100)


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fields: list[FieldSpec] = Field(min_length=1, max_length=MAX_FIELDS)
    purpose: str = Field(min_length=1, max_length=300)
    # 不填按一次性：判断漏了最多让用户再填一次，不会把服务器密钥当个人凭证长期留着。
    save: bool = False
    deliver: DeliverSpec | None = None


def parse_request(body: Any) -> RequestBody:
    try:
        parsed = RequestBody.model_validate(body)
    except ValidationError as exc:
        names = sorted({".".join(str(p) for p in err["loc"]) or "body" for err in exc.errors()})
        raise CredentialError("invalid_fields", "参数无效：" + "、".join(names)) from None
    problems = [f"{f.key}：{p}" for f in parsed.fields if (p := key_problem(f.key))]
    keys = [f.key for f in parsed.fields]
    if len(set(keys)) != len(keys):
        problems.append("同一请求里的变量名不能重复")
    if parsed.deliver is not None:
        problems += deliver_problems(parsed)
    if problems:
        raise CredentialError("invalid_fields", "；".join(problems))
    return parsed


# 浏览器取密票据的编号：只当路径的一段用，形状收紧。
BROWSER_SECRET_ID = r"^bsec_[A-Za-z0-9_-]{8,128}$"
# 浏览器取到的密钥换成表单字段的样子存进请求行，沿用直接投递的键名、审计与卡片文案。
BROWSER_SECRET_KEY = "BROWSER_SECRET"


class BrowserSecretSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    browser_secret: str = Field(pattern=BROWSER_SECRET_ID)


class BrowserRequestBody(BaseModel):
    """值来自 agent 在本人浏览器里取到的密钥（票据），不用表单：本人在确认卡上点确认后，平台
    以本人身份兑换票据并直接投递。只能投递（`deliver` 必填），不保存。"""

    model_config = ConfigDict(extra="forbid")
    source: BrowserSecretSource
    purpose: str = Field(min_length=1, max_length=300)
    deliver: DeliverSpec


def is_browser_request(body: Any) -> bool:
    return isinstance(body, dict) and "source" in body


def parse_browser_request(body: Any) -> BrowserRequestBody:
    assert isinstance(body, dict)
    mixed = sorted(k for k in ("fields", "save") if k in body)
    if mixed:
        raise CredentialError(
            "invalid_fields",
            f"source 与 {'、'.join(mixed)} 不能同时使用：浏览器取到的密钥不经表单，"
            "只能经 deliver 直接投递，不保存",
        )
    try:
        parsed = BrowserRequestBody.model_validate(body)
    except ValidationError as exc:
        names = sorted({".".join(str(p) for p in err["loc"]) or "body" for err in exc.errors()})
        raise CredentialError("invalid_fields", "参数无效：" + "、".join(names)) from None
    spec = parsed.deliver
    if spec.body is not None and spec.field in spec.body:
        raise CredentialError(
            "invalid_fields", f"deliver.body 不能包含 {spec.field}：密钥来自浏览器取到的内容"
        )
    return parsed


def deliver_problems(parsed: RequestBody) -> list[str]:
    """直接投递的形状约束：只收一个密文字段、不保存、密钥不能已经写在 body 里。"""
    spec = parsed.deliver
    assert spec is not None
    problems: list[str] = []
    if len(parsed.fields) != 1 or not parsed.fields[0].secret:
        problems.append("deliver 只能收一个 secret 为 true 的字段")
    if parsed.save:
        problems.append("deliver 的值直接交给业务系统，不保存：save 必须为 false")
    if spec.body is not None and spec.field in spec.body:
        problems.append(f"deliver.body 不能包含 {spec.field}：密钥由用户在表单里填写")
    return problems


def clean_values(
    fields: list[dict[str, Any]], values: Any, *, limit: int = MAX_VALUE
) -> dict[str, str]:
    """按请求的字段取值：每个都必填、去首尾空白、单行、长度 1–limit；多出来的键忽略。"""
    if not isinstance(values, dict):
        raise CredentialError("invalid_values", "提交内容格式不对")
    out: dict[str, str] = {}
    for field in fields:
        key = str(field["key"])
        label = str(field.get("label") or key)
        raw = values.get(key)
        value = raw.strip() if isinstance(raw, str) else ""
        if not value:
            raise CredentialError("invalid_values", f"「{label}」不能为空")
        if len(value) > limit:
            raise CredentialError("invalid_values", f"「{label}」超过 {limit} 个字符")
        if _CONTROL.search(value):
            raise CredentialError("invalid_values", f"「{label}」不能包含换行或控制字符")
        out[key] = value
    return out


def card_task_id(request_id: uuid.UUID | str) -> str:
    return f"{CARD_PREFIX}{request_id}"


def parse_card_task_id(task_id: str) -> uuid.UUID | None:
    if not task_id.startswith(CARD_PREFIX):
        return None
    try:
        return uuid.UUID(task_id[len(CARD_PREFIX) :])
    except ValueError:
        return None


@dataclass(frozen=True)
class Capability:
    """本轮令牌指向的一切：哪一轮、哪个员工、谁的凭证、表单发回哪里。"""

    task_id: int
    bot_id: uuid.UUID
    user_id: uuid.UUID
    origin_kind: str
    chat_id: str
    chat_type: str
    session_key: str | None
    # 本轮用的 relay 会话（定时任务没有）：续接前凭它确认对话没有被重置或切走。
    relay_session_id: uuid.UUID | None
    event_id: int | None
    cron_job_id: uuid.UUID | None


def issue_capability(cipher: Cipher, cap: Capability, *, ttl_seconds: int) -> str:
    claims = {
        "task": cap.task_id,
        "bot": str(cap.bot_id),
        "user": str(cap.user_id),
        "origin": cap.origin_kind,
        "chat": cap.chat_id,
        "chat_type": cap.chat_type,
        "session_key": cap.session_key,
        "relay": str(cap.relay_session_id) if cap.relay_session_id else None,
        "event": cap.event_id,
        "cron": str(cap.cron_job_id) if cap.cron_job_id else None,
        "exp": time.time() + ttl_seconds,
    }
    return cipher.encrypt(json.dumps(claims), CAPABILITY_AAD)


def read_capability(cipher: Cipher, token: str) -> Capability:
    data = json.loads(cipher.decrypt(token, CAPABILITY_AAD))
    if not isinstance(data, dict) or float(data["exp"]) <= time.time():
        raise ValueError("expired_capability")
    return Capability(
        task_id=int(data["task"]),
        bot_id=uuid.UUID(data["bot"]),
        user_id=uuid.UUID(data["user"]),
        origin_kind=str(data["origin"]),
        chat_id=str(data["chat"]),
        chat_type=str(data["chat_type"]),
        session_key=data.get("session_key"),
        relay_session_id=uuid.UUID(data["relay"]) if data.get("relay") else None,
        event_id=int(data["event"]) if data.get("event") is not None else None,
        cron_job_id=uuid.UUID(data["cron"]) if data.get("cron") else None,
    )
