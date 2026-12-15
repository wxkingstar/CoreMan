from __future__ import annotations

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from coreman.core.assistants.session import SealedSession

# 建连超时：库不可达（防火墙丢包、主机宕机）时尽快失败，而不是挂在 TCP 握手上；asyncpg 默认 60 秒。
CONNECT_TIMEOUT_SECONDS = 10.0
# 单条语句的客户端上限：兜住半开连接上永远等不到回包的查询（pool_pre_ping 只在借出时探一次）。
# 业务语句都是短事务，5 分钟只拦「挂死」，不拦正常的慢查询；到点 asyncpg 会向服务端发取消。
# 迁移（alembic env.py 自建引擎）、LISTEN 与 scheduler 咨询锁（裸 asyncpg 连接）、飞书子进程
# 都不经过这里；确实要跑更久的调用方（运维 CLI）传 command_timeout=None 关掉。
COMMAND_TIMEOUT_SECONDS = 300.0
# 每个进程的连接池：常驻 5 条，忙时再借 5 条。worker 按并发数另算（见 worker 的 pool_limits）。
POOL_SIZE = 5
MAX_OVERFLOW = 5


def make_engine(
    url: str,
    *,
    connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
    command_timeout: float | None = COMMAND_TIMEOUT_SECONDS,
    pool_size: int = POOL_SIZE,
    max_overflow: int = MAX_OVERFLOW,
) -> AsyncEngine:
    """有池引擎。

    Args:
        url: postgresql+asyncpg 连接串
        connect_timeout: 建立单条连接的超时秒数
        command_timeout: 单条语句的超时秒数；None 表示不限（仅限明确要跑长语句的调用方）
        pool_size: 池里常驻的连接数
        max_overflow: 常驻连接都借出时最多再开几条，还回即关
    """
    # hide_parameters：SQL 参数里会有 system_prompt、密文等内容，不能随异常消息进日志。
    return create_async_engine(
        url,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        hide_parameters=True,
        connect_args={"timeout": connect_timeout, "command_timeout": command_timeout},
    )


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    # SealedSession：个人助理的内容列读出时自动还原，见 core/assistants/sealed.py。
    return async_sessionmaker(engine, class_=SealedSession, expire_on_commit=False)
