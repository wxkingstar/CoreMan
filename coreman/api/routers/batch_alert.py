"""大批量写入提醒的设置：只给平台管理员；地址和请求头的值加密，不进入返回值和审计。"""

from __future__ import annotations

import json
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, get_session
from coreman.api.errors import ApiError
from coreman.api.permissions import require_roles
from coreman.api.security import verify_csrf
from coreman.api.versioning import require_if_match
from coreman.core.audit import record_audit
from coreman.core.crypto import Cipher
from coreman.core.db.models import Setting, User
from coreman.core.systems_catalog import batch_alert
from coreman.core.timeutils import utcnow

router = APIRouter(
    prefix="/api/admin/batch-alert",
    tags=["system-batches"],
    dependencies=[Depends(verify_csrf)],
)
ADMIN = require_roles("platform_admin")
# 「发送测试」把对方的响应原样给管理员看，最多这么多字。
RESPONSE_SHOWN = 1000


class HeaderIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(max_length=100)
    # 不传表示沿用已保存的值。
    value: str | None = Field(default=None, max_length=4096)

    @model_validator(mode="after")
    def usable(self) -> HeaderIn:
        batch_alert.validate_header(self.name, self.value)
        return self


class BatchAlertIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    threshold: int = Field(default=batch_alert.DEFAULT_THRESHOLD, ge=1, le=50000)
    timezone: str = Field(default=batch_alert.DEFAULT_TIMEZONE, max_length=64)
    # 不传表示沿用已保存的地址。
    url: str | None = Field(default=None, max_length=2048)
    headers: list[HeaderIn] = Field(default_factory=list, max_length=20)
    template: str = Field(default=batch_alert.DEFAULT_TEMPLATE, max_length=20000)

    @field_validator("timezone")
    @classmethod
    def timezone_known(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError, OSError) as exc:
            raise ValueError("时区不存在") from exc
        return value

    @field_validator("url")
    @classmethod
    def url_usable(cls, value: str | None) -> str | None:
        return None if value is None else batch_alert.validate_url(value)

    @field_validator("headers")
    @classmethod
    def names_unique(cls, value: list[HeaderIn]) -> list[HeaderIn]:
        if len({item.name.lower() for item in value}) != len(value):
            raise ValueError("请求头名称重复")
        return value

    @field_validator("template")
    @classmethod
    def template_usable(cls, value: str) -> str:
        return batch_alert.validate_template(value)


def _out(cipher: Cipher, row: Setting | None) -> dict[str, Any]:
    value = row.value if row else {}
    url, headers = batch_alert.unseal(cipher, value)
    return {
        "version": int(value.get("version", 0)),
        "enabled": bool(value.get("enabled")),
        "threshold": value.get("threshold", batch_alert.DEFAULT_THRESHOLD),
        "timezone": value.get("timezone", batch_alert.DEFAULT_TIMEZONE),
        # 地址里可能带密钥，只给主机名。
        "url_host": batch_alert.origin(url)[0] if url else "",
        "header_names": list(headers),
        "template": value.get("template", batch_alert.DEFAULT_TEMPLATE),
        "variables": list(batch_alert.VARIABLES),
    }


def _merged(cipher: Cipher, body: BatchAlertIn, old: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """填了的用填的，没填的沿用已保存的；换了主机时不把旧的请求头带给新地址。"""
    old_url, old_headers = batch_alert.unseal(cipher, old)
    url = body.url if body.url is not None else old_url
    kept = [item.name for item in body.headers if item.value is None]
    if kept and old_url and batch_alert.origin(url) != batch_alert.origin(old_url):
        raise ApiError(422, 422, "更换 Webhook 主机时请重新填写请求头的值")
    if missing := [name for name in kept if name not in old_headers]:
        raise ApiError(422, 422, f"请填写请求头的值：{'、'.join(missing)}")
    return url, {
        item.name: old_headers[item.name] if item.value is None else item.value
        for item in body.headers
    }


@router.get("")
async def get_settings(
    request: Request,
    _: User = Depends(ADMIN),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    row = await session.get(Setting, batch_alert.SETTING)
    return {"code": 0, "data": _out(request.app.state.cipher, row)}


@router.put("")
async def put_settings(
    body: BatchAlertIn,
    request: Request,
    actor: User = Depends(ADMIN),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    cipher = request.app.state.cipher
    # 包括第一次建行也串行，避免并发保存丢掉请求头。
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('settings:batch_alert'))"))
    row = await session.get(Setting, batch_alert.SETTING, populate_existing=True)
    old = row.value if row else {}
    require_if_match(request, int(old.get("version", 0)))
    url, headers = _merged(cipher, body, old)
    if body.enabled and not url:
        raise ApiError(422, 422, "启用前请填写 Webhook 地址")
    values = {
        "enabled": body.enabled,
        "threshold": body.threshold,
        "timezone": body.timezone,
        "template": body.template,
        "url_enc": cipher.encrypt(url, batch_alert.URL_AAD) if url else "",
        "headers_enc": cipher.encrypt(json.dumps(headers), batch_alert.HEADERS_AAD),
        "version": int(old.get("version", 0)) + 1,
    }
    if row is None:
        row = Setting(key=batch_alert.SETTING, value=values, updated_by=actor.id)
        session.add(row)
    else:
        row.value = values
        row.updated_by = actor.id
    await record_audit(
        session,
        actor_id=actor.id,
        actor_login=actor.login_name,
        action="batch_alert.configure",
        target_type="settings",
        target_id=batch_alert.SETTING,
        diff={
            "enabled": body.enabled,
            "threshold": body.threshold,
            "url_changed": body.url is not None,
            "headers_changed": [item.name for item in body.headers if item.value is not None],
            "version": values["version"],
        },
        ip=client_ip(request),
    )
    await session.commit()
    return {"code": 0, "data": _out(cipher, row)}


@router.post("/test")
async def send_test(
    body: BatchAlertIn,
    request: Request,
    actor: User = Depends(ADMIN),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """用表单里的内容（不用先保存）发一条示例提醒，把对方的响应给管理员看。"""
    row = await session.get(Setting, batch_alert.SETTING)
    url, headers = _merged(request.app.state.cipher, body, row.value if row else {})
    if not url:
        raise ApiError(422, 422, "请填写 Webhook 地址")
    await record_audit(
        session,
        actor_id=actor.id,
        actor_login=actor.login_name,
        action="batch_alert.test",
        target_type="settings",
        target_id=batch_alert.SETTING,
        diff={"url_host": batch_alert.origin(url)[0]},
        ip=client_ip(request),
    )
    # 先提交：等对方响应时不占着数据库事务。
    await session.commit()
    values = batch_alert.sample(body.threshold, body.timezone, utcnow())
    try:
        status, answer = await batch_alert.post(
            url, headers, batch_alert.render(body.template, values)
        )
    except (httpx.HTTPError, OSError) as exc:
        # 异常原文可能带完整地址，只给类别。
        data = {"ok": False, "reason": f"没有连上（{type(exc).__name__}）", "response": ""}
        return {"code": 0, "data": data}
    reason = batch_alert.refusal(status, answer)
    return {
        "code": 0,
        "data": {
            "ok": reason is None,
            "reason": reason or f"HTTP {status}",
            "response": answer[:RESPONSE_SHOWN],
        },
    }
