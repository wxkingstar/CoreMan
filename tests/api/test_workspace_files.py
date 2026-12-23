"""员工主动存文件（平台侧）：开始与断点续传、同名新版本、保留期、列表、删除、归属。"""

import uuid
from datetime import timedelta

from sqlalchemy import select

from coreman.core.db.models import StoredObject, WorkspaceArchive
from coreman.core.s3_store import S3ObjectStore
from coreman.core.timeutils import utcnow
from tests.api.test_workspace_archives import NODE as PARTS
from tests.api.test_workspace_archives import configure, prepare

NODE = "/api/infra/workspace-files"


async def setup(client, app, db_session, monkeypatch):
    cfg, fake, _ = configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    base = {"server_id": str(relay.id), "working_dir": bot.working_dir}

    async def call(action, **body):
        return await client.post(f"{NODE}/{action}", json={**base, **body}, headers=headers)

    async def finish(identity, size, sha):
        # 假存储把分片 etag 的长度当大小。
        body = {
            "server_id": str(relay.id),
            "parts": [{"number": 1, "etag": "x" * size}],
            "size": size,
            "sha256": sha,
        }
        return await client.post(f"{PARTS}/{identity}/complete", json=body, headers=headers)

    return cfg, fake, bot, call, finish


async def store(call, finish, path, size=4, sha="a" * 64, keep="30d"):
    begun = await call("begin", path=path, kind="file", size=size, sha256=sha, keep=keep)
    assert begun.status_code == 200, begun.text
    identity = begun.json()["data"]["id"]
    done = await finish(identity, size, sha)
    assert done.status_code == 200, done.text
    return identity, done.json()["data"]


async def test_store_show_list_and_new_version(client, app, db_session, monkeypatch):
    _, _, bot, call, finish = await setup(client, app, db_session, monkeypatch)
    first, _ = await store(call, finish, "posters/a.png")
    second, _ = await store(call, finish, "posters/a.png", sha="b" * 64)
    await store(call, finish, "reports/r.csv")
    assert first != second
    shown = (await call("show", path="posters/a.png")).json()["data"]
    assert shown["id"] == second and shown["sha256"] == "b" * 64
    items = (await call("list", prefix="posters/")).json()["data"]["items"]
    assert [i["id"] for i in items] == [second, first]
    assert len((await call("list")).json()["data"]["items"]) == 3
    # 通配符按字面匹配。
    assert (await call("list", prefix="%")).json()["data"]["items"] == []
    # 管理台的转存列表只列节点转存的旧交付物。
    from coreman.core import workspace_archives as archives

    assert await archives.listing(db_session, app.state.settings, bot.id, utcnow()) == []


async def test_begin_resumes_and_skips_stored_content(client, app, db_session, monkeypatch):
    _, fake, _, call, finish = await setup(client, app, db_session, monkeypatch)
    pages = {
        0: {"Parts": [{"PartNumber": 1, "ETag": "e1", "Size": 5}], "IsTruncated": True},
        1: {"Parts": [{"PartNumber": 3, "ETag": "e3", "Size": 5}], "IsTruncated": False},
    }
    fake.list_parts = lambda **args: pages[args["PartNumberMarker"]]
    body = {"path": "v.mp4", "kind": "file", "size": 4, "sha256": "a" * 64}
    first = (await call("begin", **body)).json()["data"]
    assert first["state"] == "uploading" and first["parts"] == []
    again = (await call("begin", **body)).json()["data"]
    assert again["id"] == first["id"] and [p["number"] for p in again["parts"]] == [1, 3]
    # 内容变了就是另一次上传。
    other = (await call("begin", **{**body, "sha256": "c" * 64})).json()["data"]
    assert other["id"] != first["id"] and other["parts"] == []
    # 太久没传完的不接（清扫随时会中止它）。
    row = await db_session.get(WorkspaceArchive, uuid.UUID(first["id"]))
    row.created_at = utcnow() - timedelta(hours=23, minutes=30)
    await db_session.commit()
    fresh = (await call("begin", **body)).json()["data"]
    assert fresh["id"] != first["id"]
    assert (await finish(fresh["id"], 4, "a" * 64)).status_code == 200
    stored = (await call("begin", **body)).json()["data"]
    assert stored["state"] == "ready" and stored["id"] == fresh["id"]


async def test_keep_is_applied_extended_and_link_is_short(client, app, db_session, monkeypatch):
    cfg, _, _, call, finish = await setup(client, app, db_session, monkeypatch)
    identity, _ = await store(call, finish, "brand/logo.svg", keep="180d")
    row = await db_session.get(StoredObject, uuid.UUID(identity))
    assert row.expires_at > utcnow() + timedelta(days=179)
    # 再存同样的内容不会把保留期改短，要短得明说。
    body = {"path": "brand/logo.svg", "kind": "file", "size": 4, "sha256": "a" * 64}
    await call("begin", **body)
    await db_session.refresh(row)
    assert row.expires_at > utcnow() + timedelta(days=179)
    data = (await call("keep", path="brand/logo.svg", keep="forever")).json()["data"]
    assert data["keep"] == "forever"
    await db_session.refresh(row)
    assert row.expires_at > utcnow() + timedelta(days=36000)
    expires = int(data["url"].split("expires=")[1].split("&")[0])
    assert expires <= (utcnow() + timedelta(days=30, minutes=1)).timestamp()
    assert await S3ObjectStore(cfg).cleanup(db_session, utcnow() + timedelta(days=400)) == 0


async def test_remove_and_missing(client, app, db_session, monkeypatch):
    cfg, _, _, call, finish = await setup(client, app, db_session, monkeypatch)
    await store(call, finish, "a.txt")
    await store(call, finish, "a.txt", sha="b" * 64)
    assert (await call("remove", path="a.txt")).json()["data"]["removed"] == 2
    for action, extra in (("show", {}), ("remove", {}), ("keep", {"keep": "30d"})):
        assert (await call(action, path="a.txt", **extra)).status_code == 404
    assert await S3ObjectStore(cfg).cleanup(db_session, utcnow() + timedelta(seconds=1)) == 2
    await db_session.commit()
    assert await db_session.scalar(select(WorkspaceArchive)) is None


async def test_rejects_bad_names_and_foreign_directory(client, app, db_session, monkeypatch):
    _, _, _, call, finish = await setup(client, app, db_session, monkeypatch)
    body = {"kind": "file", "size": 4, "sha256": "a" * 64}
    for path in ("/a", "../a", "a/../b", "a//b", "a\\b", "a\nb", "./a", "a/", "."):
        assert (await call("begin", path=path, **body)).status_code == 422, path
    result = await call("begin", path="a", working_dir="/elsewhere", **body)
    assert result.status_code == 409


async def test_rules_follow_the_node_and_skip_assistants(client, app, db_session, monkeypatch):
    from coreman.api.routers.runtime_protocol import Capability
    from coreman.core.db.models import RelayServer, RuntimeNode
    from coreman.core.workspace_files import offered

    configure(app, monkeypatch)
    bot, relay, _ = await prepare(db_session)
    relay = await db_session.get(RelayServer, relay.id)
    node = await db_session.get(RuntimeNode, relay.runtime_node_id)

    async def ask(declared):
        node.capabilities = {"claude": Capability(workspace_files_v1=declared).model_dump()}
        await db_session.flush()
        return await offered(db_session, bot, relay, "claude")

    assert await ask(False) is False
    assert await ask(True) is True
    assert await offered(db_session, bot, None, "claude") is False
    monkeypatch.setattr("coreman.core.workspace_files.is_assistant", lambda _bot: True)
    assert await ask(True) is False
