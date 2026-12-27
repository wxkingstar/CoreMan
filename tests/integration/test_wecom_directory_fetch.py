"""企业微信通讯录同步真的去抓目录：从根部门取，连同所有子部门的成员。

别的同步用例都换掉了抓取这一步；这里只替换企业微信的服务端，按它的参数含义返回成员。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from coreman.core.contacts import runner
from coreman.core.crypto import Cipher
from coreman.core.db.models import ContactSyncRun, Department, PlatformApp, User, UserIdentity
from coreman.core.db.session import make_session_factory
from coreman.core.platforms import wecom
from coreman.core.platforms.wecom import WeComClient

KEY = b"\x07" * 32
# 三级部门：只取根部门，或只取到第二级，都会漏人。
DEPARTMENTS = [
    {"id": 1, "name": "公司", "parentid": 0, "order": 3},
    {"id": 2, "name": "技术", "parentid": 1, "order": 2},
    {"id": 3, "name": "前端", "parentid": 2, "order": 1},
]


class WeComServer:
    """user/list 的两个参数按官方含义处理：只返回指定部门的人，fetch_child=1 才递归子部门。"""

    def __init__(self) -> None:
        self.members = {"boss": 1, "lead": 2, "dev": 3, "intern": 3}

    def handle(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        body: dict[str, Any]
        if request.url.path == "/cgi-bin/gettoken":
            assert params["corpid"] == "ww1" and params["corpsecret"] == "sync-secret"
            body = {"access_token": "token", "expires_in": 7200}
        elif request.url.path == "/cgi-bin/department/list":
            body = {"department": DEPARTMENTS}
        elif request.url.path == "/cgi-bin/user/list":
            scope = {int(params["department_id"])}
            if params.get("fetch_child") == "1":
                for dept in DEPARTMENTS:  # 上级排在前面，一遍就能收全
                    if dept["parentid"] in scope:
                        scope.add(int(str(dept["id"])))
            body = {
                "userlist": [
                    {"userid": name, "name": name, "department": [dept], "status": 1}
                    for name, dept in self.members.items()
                    if dept in scope
                ]
            }
        else:
            return httpx.Response(404)
        return httpx.Response(200, json={"errcode": 0, "errmsg": "ok", **body})


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[WeComServer]:
    fake = WeComServer()

    def connect(corp_id: str, secret: str) -> WeComClient:
        return WeComClient(
            corp_id,
            secret,
            http=httpx.AsyncClient(
                base_url="https://qyapi.weixin.qq.com", transport=httpx.MockTransport(fake.handle)
            ),
        )

    monkeypatch.setattr(runner, "WeComClient", connect)
    wecom.clear_token_cache()
    yield fake
    wecom.clear_token_cache()


async def _sync(factory: async_sessionmaker[Any], app: PlatformApp) -> ContactSyncRun:
    run = await runner.start_run(factory, app.id, None)
    return await runner.execute_run(factory, Cipher(KEY), run.id)


async def _statuses(factory: async_sessionmaker[Any]) -> dict[str, str]:
    async with factory() as session:
        rows = await session.execute(
            select(UserIdentity.platform_user_id, User.status).join(
                User, User.id == UserIdentity.user_id
            )
        )
        return dict(rows.tuples().all())


async def test_sync_covers_members_of_every_sub_department(
    db_engine: AsyncEngine, server: WeComServer
) -> None:
    factory = make_session_factory(db_engine)
    async with factory() as session:
        app = PlatformApp(
            platform="wecom",
            name="sync",
            capabilities=["contact_sync"],
            corp_id="ww1",
            secret_enc=Cipher(KEY).encrypt("sync-secret", "platform_apps.secret_enc"),
        )
        session.add(app)
        await session.commit()

    done = await _sync(factory, app)
    assert (done.status, done.error) == ("success", None)
    assert await _statuses(factory) == dict.fromkeys(server.members, "active")
    async with factory() as session:
        names = set(await session.scalars(select(Department.name)))
    assert names == {"公司", "技术", "前端"}

    # 再同步一次：真正离开的人停用，子部门里还在的人不受影响。
    del server.members["intern"]
    done = await _sync(factory, app)
    assert done.status == "success" and done.stats["disabled"] == 1
    assert await _statuses(factory) == {
        "boss": "active",
        "lead": "active",
        "dev": "active",
        "intern": "disabled",
    }
