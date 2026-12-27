"""员工存进对象存储的文件：同一实例上的员工之间互不相干、同时存同一份只传一次、下载链接到期失效。"""

import asyncio
import threading
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select, text

from coreman.api.routers import workspace_archives as download_route
from coreman.core import workspace_archives as archives
from coreman.core.db.models import Bot, User, WorkspaceArchive
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_existing
from tests.api.test_workspace_archives import NODE as ARCHIVES
from tests.api.test_workspace_archives import configure, prepare
from tests.api.test_workspace_files import NODE as FILES


class Employee:
    """一位员工在节点上用 `coreman-files`、节点替他转存交付物：都拿实例令牌，靠工作目录分人。"""

    def __init__(self, client, bot, relay, headers):
        self.client, self.bot, self.headers = client, bot, headers
        self.server = {"server_id": str(relay.id)}
        self.where = {**self.server, "working_dir": bot.working_dir}

    async def files(self, action, **body):
        return await self.client.post(
            f"{FILES}/{action}", json={**self.where, **body}, headers=self.headers
        )

    async def finish(self, identity, sha="a" * 64):
        # 假存储把分片 etag 的长度当大小。
        body = {"parts": [{"number": 1, "etag": "xxxx"}], "size": 4, "sha256": sha}
        done = await self.client.post(
            f"{ARCHIVES}/{identity}/complete", json={**self.server, **body}, headers=self.headers
        )
        assert done.status_code == 200, done.text
        return done.json()["data"]["url"]

    async def store(self, path, sha, keep="30d"):
        """存一份，返回（编号，下载链接）。"""
        body = {"path": path, "kind": "file", "size": 4, "sha256": sha, "keep": keep}
        begun = await self.files("begin", **body)
        assert begun.status_code == 200, begun.text
        assert begun.json()["data"]["state"] == "uploading"
        identity = begun.json()["data"]["id"]
        return identity, await self.finish(identity, sha)

    async def deliver(self, path):
        begun = await self.client.post(
            f"{ARCHIVES}/begin",
            json={**self.where, "path": path, "kind": "file"},
            headers=self.headers,
        )
        assert begun.status_code == 200, begun.text
        identity = begun.json()["data"]["id"]
        await self.finish(identity)
        return identity


@pytest.fixture
async def pair(client, app, db_session, monkeypatch):
    """同一实例上的两位员工。"""
    configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    other = Bot(
        bot_key="second_bot",
        platform="wecom",
        name="同事",
        created_by=bot.created_by,
        relay_server_id=relay.id,
        model=bot.model,
        working_dir="/data/skills/second_bot",
        credentials_enc=bot.credentials_enc,
    )
    db_session.add(other)
    await db_session.commit()
    return [Employee(client, one, relay, headers) for one in (bot, other)]


async def _follow(client, url):
    parts = urlsplit(url)
    return await client.get(parts.path, params={k: v[0] for k, v in parse_qs(parts.query).items()})


async def test_colleagues_on_one_runtime_never_touch_each_others_files(client, pair):
    first, second = pair
    mine, _ = await first.store("reports/week.csv", "a" * 64)
    theirs, their_link = await second.store("reports/week.csv", "b" * 64)

    for employee, identity, sha in ((first, mine, "a"), (second, theirs, "b")):
        items = (await employee.files("list")).json()["data"]["items"]
        assert [item["id"] for item in items] == [identity]
        shown = (await employee.files("show", path="reports/week.csv")).json()["data"]
        assert (shown["id"], shown["sha256"]) == (identity, sha * 64)

    # 第一位改保留期、删文件：同名的那份是别人的，保留期与内容都不动。
    kept = (await first.files("keep", path="reports/week.csv", keep="forever")).json()["data"]
    assert kept["id"] == mine
    removed = await first.files("remove", path="reports/week.csv")
    assert removed.json()["data"]["removed"] == 1
    assert (await first.files("show", path="reports/week.csv")).status_code == 404
    left = (await second.files("show", path="reports/week.csv")).json()["data"]
    assert (left["id"], left["keep"]) == (theirs, "30d")
    assert (await _follow(client, their_link)).status_code == 302


async def test_same_content_stored_by_a_colleague_is_not_handed_over(pair):
    """同名同内容、别人已经存过：各存各的，不能拿别人那份的编号和链接当自己的。"""
    first, second = pair
    theirs, _ = await first.store("brand/logo.svg", "a" * 64)
    mine, _ = await second.store("brand/logo.svg", "a" * 64)
    assert mine != theirs
    await first.files("remove", path="brand/logo.svg")
    assert (await second.files("show", path="brand/logo.svg")).json()["data"]["id"] == mine


async def test_console_lists_only_the_deliverables_of_that_employee(client, db_session, pair):
    first, second = pair
    mine, theirs = await first.deliver("outputs/a.pdf"), await second.deliver("outputs/b.pdf")
    # 两位员工归同一个人管：能看两份列表，但每份里只有那一位的。
    await login_existing(client, db_session, await db_session.get(User, first.bot.created_by))
    for employee, identity in ((first, mine), (second, theirs)):
        listed = await client.get(f"/api/admin/bots/{employee.bot.id}/workspace/archives")
        assert listed.status_code == 200, listed.text
        assert [item["id"] for item in listed.json()["data"]["items"]] == [identity]


async def test_link_stops_working_after_thirty_days_even_if_the_file_is_kept(
    client, pair, monkeypatch
):
    """发到群里的链接谁拿到都能下：文件一直留着，链接也只管三十天。"""
    employee, _ = pair
    identity, link = await employee.store("brand/logo.svg", "a" * 64, keep="forever")

    async def after(delay):
        monkeypatch.setattr(download_route, "utcnow", lambda: utcnow() + delay)
        return await _follow(client, link)

    assert (await after(timedelta(days=29, hours=23))).status_code == 302
    expired = await after(timedelta(days=30, minutes=1))
    assert expired.status_code == 403, expired.text
    assert expired.json()["message"] == "下载链接无效或已过期"
    # 文件还在：再要一条链接照样能下。
    renewed = (await employee.files("show", path="brand/logo.svg")).json()["data"]
    assert renewed["id"] == identity
    monkeypatch.setattr(download_route, "utcnow", utcnow)
    assert (await _follow(client, renewed["url"])).status_code == 302


async def test_link_signed_for_a_past_moment_is_refused(client, app, pair):
    employee, _ = pair
    identity, _ = await employee.store("a.txt", "a" * 64)
    cfg, now = app.state.settings, utcnow()
    past = archives.link(cfg, identity, now - timedelta(seconds=2))
    assert (await _follow(client, past)).status_code == 403
    ahead = archives.link(cfg, identity, now + timedelta(minutes=5))
    assert (await _follow(client, ahead)).status_code == 302


async def test_storing_the_same_file_twice_at_once_uploads_it_once(
    client, app, db_session, monkeypatch
):
    """他的两个会话同时存同一个文件：后一个等前一个登记好，接着传同一份。"""
    _, fake, _ = configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    employee = Employee(client, bot, relay, headers)
    fake.list_parts = lambda **_: {"Parts": [], "IsTruncated": False}
    release = threading.Event()
    create = fake.create_multipart_upload

    def held(**args):
        started = create(**args)
        assert release.wait(20)
        return started

    fake.create_multipart_upload = held
    body = {"path": "v.mp4", "kind": "file", "size": 4, "sha256": "a" * 64}

    async def until(condition):
        for _ in range(500):
            if await condition():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("没等到")

    async def first_started():
        return fake.started == 1

    async def second_settled():
        # 正常是后一个在等前一个的锁；没有锁时它会自己也去建一次上传，同样不用再等。
        waiting = await db_session.scalar(
            text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
            )
        )
        await db_session.rollback()
        return waiting or fake.started > 1

    jobs = [asyncio.ensure_future(employee.files("begin", **body))]
    try:
        await until(first_started)
        jobs.append(asyncio.ensure_future(employee.files("begin", **body)))
        await until(second_settled)
    finally:
        release.set()
    answers = [response.json()["data"] for response in await asyncio.gather(*jobs)]
    assert [answer["state"] for answer in answers] == ["uploading", "uploading"]
    assert answers[0]["id"] == answers[1]["id"]
    assert fake.started == 1
    assert await db_session.scalar(select(func.count()).select_from(WorkspaceArchive)) == 1
