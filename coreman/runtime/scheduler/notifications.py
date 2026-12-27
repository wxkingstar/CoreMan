"""通知消费者在事务中持行锁；进程退出自动回滚领取，后续实例可重试。"""

import asyncio

import aiosmtplib
import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from coreman.core.bus import outbox
from coreman.core.crypto import Cipher
from coreman.core.db.models import OutboxItem
from coreman.core.logging import failure_fields, get_logger
from coreman.core.notifications import NotificationError, NotificationSkipped, send_notification
from coreman.core.platforms.feishu import FeishuError
from coreman.core.platforms.wecom import WeComError

log = get_logger(__name__)
# 预料之中的发送失败；别的异常一样按失败重试，另记一条带调用栈的日志。
_EXPECTED = (
    NotificationError,
    aiosmtplib.SMTPException,
    OSError,
    WeComError,
    httpx.HTTPError,
    TimeoutError,
    ValueError,
    KeyError,
)


def _given_up(item: OutboxItem, status: str, error: str) -> None:
    """放弃一条通知时留一条日志：否则只有出站箱里的 last_error 知道它没发出去。"""
    if status == "failed":
        log.warning("notify_failed", outbox_id=item.id, platform=item.platform, error=error)


async def deliver_one(factory: async_sessionmaker[AsyncSession], cipher: Cipher) -> bool:
    async with factory() as session:
        async with session.begin():
            item = (
                await session.execute(
                    select(OutboxItem)
                    .where(
                        OutboxItem.kind == "notify",
                        OutboxItem.status == "pending",
                        OutboxItem.not_before <= func.now(),
                    )
                    .order_by(OutboxItem.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if item is None:
                return False
            item_id = item.id  # 保存点回滚会让 item 过期，之后不能直接读它
            try:
                # 保存点：发送途中库里出错也只退回这一条的改动，下面还能把失败记下来。
                async with session.begin_nested():
                    async with asyncio.timeout(25):
                        await send_notification(session, item, cipher)
            except FeishuError as exc:
                if exc.rate_limited:
                    status = await outbox.rate_limited(session, item, str(exc), exc.retry_after)
                elif exc.code in {230013, -2}:
                    await outbox.fail(session, item_id, str(exc))
                    status = "failed"
                else:
                    status = await outbox.mark_failed(session, item_id, str(exc))
                _given_up(item, status, str(exc))
            except NotificationSkipped as exc:
                await outbox.mark_skipped(session, item_id, str(exc))
            except Exception as exc:  # noqa: BLE001 一条通知出问题不能堵住后面的通知
                if not isinstance(exc, _EXPECTED):
                    log.warning("notify_unexpected_error", outbox_id=item_id, **failure_fields(exc))
                # 平台 errmsg/HTTP URL 可能包含凭证或业务内容，持久化只保留类别及错误码。
                error = str(exc) if isinstance(exc, NotificationError) else type(exc).__name__
                if isinstance(exc, httpx.HTTPStatusError):
                    error += f" (HTTP {exc.response.status_code})"
                if isinstance(exc, WeComError):
                    error += f" ({exc.errcode})"
                if isinstance(exc, (NotificationError, WeComError)) and exc.rate_limited:
                    status = await outbox.rate_limited(session, item, error, None)
                else:
                    status = await outbox.mark_failed(session, item_id, error)
                _given_up(item, status, error)
            else:
                await outbox.mark_sent(session, item_id)
            return True
