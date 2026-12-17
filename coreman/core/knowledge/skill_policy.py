"""技能输入校验与预设选择；不执行仓库内容。"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from coreman.core.auth.token_providers import RESERVED_SYSTEM_KEYS
from coreman.core.bots.env_policy import is_blocked_env_key
from coreman.core.db.models import Skill
from coreman.core.prompting.env_vars import is_reserved_key
from coreman.core.relay.safe_transport import validate_host

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
ENV_KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


class McpSso(BaseModel):
    """由管理台配置的远程 MCP。签发方固定为部署配置中的 sso。"""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(max_length=2048)
    audience: str = Field(min_length=1, max_length=2048)

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_guide(cls, value: Any) -> Any:
        # 兼容旧安装快照和滚动更新期间尚未刷新的管理页面。
        if isinstance(value, dict) and "git_guide" in value:
            return {k: v for k, v in value.items() if k != "git_guide"}
        return value

    @field_validator("url")
    @classmethod
    def endpoint(cls, value: str) -> str:
        url = urlsplit(value)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.query
            or url.fragment
            or "\\" in value
            or any(c.isspace() or not c.isprintable() for c in value)
        ):
            raise ValueError("SSO MCP 需要不带凭据、查询参数和片段的 HTTPS 地址")
        _ = url.port
        validate_host(url.hostname)
        return value

    @field_validator("audience")
    @classmethod
    def valid_audience(cls, value: str) -> str:
        if value.lower() in RESERVED_SYSTEM_KEYS or any(c.isspace() for c in value):
            raise ValueError("令牌受众不能是平台保留标识或含空白字符")
        return value


def name(value: str) -> str:
    if not NAME.fullmatch(value):
        raise ValueError("名称仅允许字母、数字、下划线和连字符，最多 100 字符")
    return value


def git_url(value: str | None) -> str | None:
    if value is None:
        return None
    if len(value) > 1000 or any(c in value for c in ("\n", "\r", "\x00")):
        raise ValueError("Git 地址无效")
    if value.startswith("git@"):
        match = re.fullmatch(r"git@([A-Za-z0-9.-]+):([A-Za-z0-9_./-]+)\.git", value)
        if match is None or ".." in match.group(2).split("/"):
            raise ValueError("SSH Git 地址无效")
        validate_host(match.group(1))
    else:
        parts = urlsplit(value)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
            or parts.port not in (None, 443)
            or parts.path in ("", "/")
        ):
            raise ValueError("Git 来源须使用 HTTPS 或 git@host:path.git，不能含凭证")
        validate_host(parts.hostname)
    return value


def mcp_config(value: dict[str, Any]) -> dict[str, Any]:
    """单个 MCP 服务的配置；管理台编辑与仓库同步共用同一套检查。"""
    if len(json.dumps(value).encode()) > 65536:
        raise ValueError("MCP 配置过大")
    kind = value.get("type", "stdio")
    if kind == "stdio":
        if not isinstance(value.get("command"), str) or not value["command"]:
            raise ValueError("MCP stdio 配置缺少 command")
        args = value.get("args", [])
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError("MCP args 必须是字符串列表")
    elif kind in ("http", "sse"):
        url = urlsplit(str(value.get("url", "")))
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("MCP 远程地址须使用无用户信息的 HTTPS URL")
        validate_host(url.hostname)
    else:
        raise ValueError("MCP 类型无效")
    env = value.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
        raise ValueError("MCP env 必须是字符串字典")
    env_vars(env)
    return value


def mcp_needs_oauth(config: dict[str, Any]) -> bool:
    """仓库同步时的推断：不带请求头的远程服务按 OAuth 登录处理（如 Figma 官方 MCP）。"""
    return config.get("type") in ("http", "sse") and not config.get("headers")


def mcp_server_name(skill: Skill, bot_id: uuid.UUID) -> str:
    """写进 .mcp.json 的服务名。需要 OAuth 的按 AI 员工取名：CLI 的令牌按服务名存放。"""
    return f"{skill.name[:90]}-{bot_id.hex[:8]}" if skill.mcp_oauth else skill.name


def env_vars(values: dict[str, str]) -> dict[str, str]:
    if len(values) > 100:
        raise ValueError("环境变量超过 100 项")
    for key, value in values.items():
        if not ENV_KEY.fullmatch(key) or is_reserved_key(key):
            raise ValueError("环境变量名无效，或试图覆盖运行时身份与授权")
        if is_blocked_env_key(key):
            raise ValueError(f"环境变量会改变运行时的模型端点、代码加载或凭据，不允许配置：{key}")
        if len(value) > 16000 or "\x00" in value:
            raise ValueError("环境变量值无效或过长")
    return values


def selected_groups(skill: Skill, selected: list[str], data_source: str | None) -> list[str]:
    if len(selected) != len(set(selected)) or not set(selected) <= set(skill.selectable_env_groups):
        raise ValueError("选择了目录之外或重复的环境组")
    source = data_source or skill.default_data_source
    if source is not None and source not in (skill.data_sources or {}):
        raise ValueError("选择的数据源不存在")
    if source not in (None, "mysql", "doris"):
        raise ValueError("当前仅支持 MySQL/Doris 数据源")
    keys = list(skill.env_groups)
    for group in selected:
        actual = (
            f"{group}_doris" if source == "doris" and group in skill.doris_enabled_groups else group
        )
        keys.append(actual)
    return list(dict.fromkeys(keys))


def user_inputs(skill: Skill, values: dict[str, str]) -> dict[str, str]:
    env_vars(values)
    if not set(values) <= set(skill.user_env_vars):
        raise ValueError("包含技能目录未声明的用户配置")
    missing = [
        key
        for key, options in skill.user_env_vars.items()
        if options.get("required") and not values.get(key)
    ]
    if missing:
        raise ValueError("缺少技能要求的用户配置")
    return values
