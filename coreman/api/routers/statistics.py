"""全平台日统计和模型价格，不将未知用量、未知价格伪装成零。"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Integer, cast, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.deps import client_ip, current_user, get_session
from coreman.api.errors import ApiError, forbidden
from coreman.api.security import verify_csrf
from coreman.api.versioning import require_if_match
from coreman.core.audit import record_audit
from coreman.core.db.models import Bot, ChatLog, ModelPrice, User
from coreman.core.pricing import Price, backfill_costs, load_schedule
from coreman.core.relay.models import Backend, backend_of

router = APIRouter(prefix="/api/admin", tags=["statistics"], dependencies=[Depends(verify_csrf)])
TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")


def aggregates() -> list[Any]:
    fields: list[Any] = [
        func.count().label("messages"),
        func.count(func.distinct(ChatLog.user_id)).label("users"),
        func.count(func.distinct(ChatLog.bot_id)).label("bots"),
    ]
    for key in (*TOKENS, "cost_usd"):
        col = getattr(ChatLog, key)
        fields.extend([func.sum(col).label(key), func.count(col).label(f"{key}_measured")])
    return fields


def aggregate_out(row: Any) -> dict[str, Any]:
    data = dict(row)
    for key in (*TOKENS, "cost_usd"):
        value = data[key]
        data[key] = float(value) if key == "cost_usd" and value is not None else value
    return data


@router.get("/statistics")
async def statistics(
    start: date | None = None,
    end: date | None = None,
    # Asia/Tokyo 已从页面和 CLI 去掉，仍接受是为了旧书签、旧脚本里的链接不报 422。
    timezone: Literal[
        "UTC", "Asia/Shanghai", "America/New_York", "America/Los_Angeles", "Asia/Tokyo"
    ] = "Asia/Shanghai",
    actor: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    zone = ZoneInfo(timezone)
    end = end or datetime.now(zone).date()
    start = start or end - timedelta(days=29)
    if start > end or (end - start).days > 365:
        raise ApiError(422, 422, "统计范围须为 1 至 366 天")
    lower = datetime.combine(start, time.min, zone).astimezone(UTC)
    upper = datetime.combine(end + timedelta(days=1), time.min, zone).astimezone(UTC)
    # 统计只有聚合数字、不含正文：登录成员都看全平台，不按机器人或私聊可见范围过滤。
    conditions = [ChatLog.request_at >= lower, ChatLog.request_at < upper]
    # 每条聚合查询有上限；统计不应挤占实时聊天的数据库资源。
    await session.execute(text("SELECT set_config('statement_timeout', '5000', true)"))
    total = (await session.execute(select(*aggregates()).where(*conditions))).mappings().one()
    day = func.date(func.timezone(timezone, ChatLog.request_at))
    daily = (
        (
            await session.execute(
                select(day.label("day"), *aggregates())
                .where(*conditions)
                .group_by(day)
                .order_by(day)
            )
        )
        .mappings()
        .all()
    )
    # 只看一天时按所选时区的小时分组，供页面画小时柱状图。
    hourly: list[Any] = []
    if start == end:
        hour = cast(func.extract("hour", func.timezone(timezone, ChatLog.request_at)), Integer)
        hourly = list(
            (
                await session.execute(
                    select(hour.label("hour"), *aggregates())
                    .where(*conditions)
                    .group_by(hour)
                    .order_by(hour)
                )
            )
            .mappings()
            .all()
        )
    # 两个排行按四类 Token 合计倒序；未计量的记录不计入合计。
    measured = [func.coalesce(func.sum(getattr(ChatLog, key)), 0) for key in TOKENS]
    tokens = measured[0] + measured[1] + measured[2] + measured[3]
    by_bot = (
        (
            await session.execute(
                select(
                    ChatLog.bot_id.label("id"),
                    # 员工删除后名字查不到，用记录里的标识，排行里不留空白名字。
                    func.coalesce(func.max(Bot.name), func.max(ChatLog.bot_key)).label("name"),
                    tokens.label("tokens"),
                    *aggregates(),
                )
                .where(*conditions)
                .outerjoin(Bot, Bot.id == ChatLog.bot_id)
                .group_by(ChatLog.bot_id)
                .order_by(tokens.desc(), func.count().desc(), ChatLog.bot_id)
                .limit(50)
            )
        )
        .mappings()
        .all()
    )
    by_user = (
        (
            await session.execute(
                select(
                    ChatLog.user_id.label("id"),
                    func.coalesce(func.max(User.display_name), func.max(ChatLog.user_name)).label(
                        "name"
                    ),
                    func.max(User.avatar_url).label("avatar_url"),
                    tokens.label("tokens"),
                    *aggregates(),
                )
                .where(*conditions, ChatLog.user_id.is_not(None))
                .outerjoin(User, User.id == ChatLog.user_id)
                .group_by(ChatLog.user_id)
                .order_by(tokens.desc(), func.count().desc(), ChatLog.user_id)
                .limit(50)
            )
        )
        .mappings()
        .all()
    )
    return {
        "code": 0,
        "data": {
            "start": start,
            "end": end,
            "timezone": timezone,
            "total": aggregate_out(total),
            "daily": [aggregate_out(row) for row in daily],
            "hourly": [aggregate_out(row) for row in hourly],
            "by_bot": [aggregate_out(row) for row in by_bot],
            "by_user": [aggregate_out(row) for row in by_user],
            "cost_type": "estimate",
            "ranking_limit": 50,
        },
    }


class PriceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: Backend
    model: str = Field(min_length=1, max_length=100)
    effective_from: date
    input_usd: Decimal = Field(ge=0, le=99999, decimal_places=4)
    output_usd: Decimal = Field(ge=0, le=99999, decimal_places=4)
    cache_read_usd: Decimal = Field(ge=0, le=99999, decimal_places=4)
    cache_write_usd: Decimal = Field(ge=0, le=99999, decimal_places=4)

    @model_validator(mode="after")
    def provider_matches(self) -> PriceIn:
        if self.provider != backend_of(self.model):
            raise ValueError("模型与后端不一致")
        return self


def price_out(row: ModelPrice | Price) -> dict[str, Any]:
    fields = {key: getattr(row, key) for key in PriceIn.model_fields}
    if isinstance(row, ModelPrice):
        return {"version": row.version, "source": "custom", **fields}
    return {"version": 0, "source": row.source, **fields}


@router.get("/model-prices")
async def prices(
    actor: User = Depends(current_user), session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """全部价格：内置官方价与管理员录入的价格，同一模型同一生效日以录入的为准。"""
    schedule = await load_schedule(session)
    custom = {
        (row.provider, row.model, row.effective_from): row
        for row in await session.scalars(select(ModelPrice))
    }
    rows: list[ModelPrice | Price] = [
        custom.get((price.provider, price.model, price.effective_from), price)
        for periods in schedule.values()
        for price in periods
    ]
    rows.sort(key=lambda row: (row.model, -row.effective_from.toordinal()))
    return {"code": 0, "data": [price_out(row) for row in rows]}


@router.put("/model-prices")
async def put_price(
    body: PriceIn,
    request: Request,
    actor: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    if actor.role not in ("ai_committee", "platform_admin"):
        raise forbidden()
    row = await session.get(ModelPrice, (body.provider, body.model, body.effective_from))
    require_if_match(request, row.version if row else 0)
    before = price_out(row) if row else None
    if row is None:
        row = ModelPrice(**body.model_dump())
        session.add(row)
    else:
        for key, value in body.model_dump().items():
            setattr(row, key, value)
    await session.flush()
    await record_audit(
        session,
        action="model_price.save",
        actor_id=actor.id,
        actor_login=actor.login_name,
        target_type="model_price",
        target_id=f"{body.provider}:{body.model}:{body.effective_from}",
        diff={"price": [str(before), str(price_out(row))]},
        ip=client_ip(request),
    )
    # 新价格对还没有成本的历史记录生效；已有成本的记录保持写入时的快照。
    await backfill_costs(session)
    await session.commit()
    return {"code": 0, "data": price_out(row)}
