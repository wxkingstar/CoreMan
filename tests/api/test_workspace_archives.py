"""交付物转存（平台侧）：节点开始/分片/完成/作废、签名下载、管理台列表、清扫与到期清理。"""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from pydantic import SecretStr
from sqlalchemy import select

from coreman.core import workspace_archives as archives
from coreman.core.db.models import StoredObject, WorkspaceArchive
from coreman.core.s3_store import S3ObjectStore
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as, login_existing
from tests.fakes.runtime_node import attach_node
from tests.integration.worker_helpers import seed_bot

TOKEN = "archive-agent-token-synthetic-long"
NODE = "/api/infra/workspace-archives"


class FakeS3:
    def __init__(self):
        self.uploads = {}
        self.objects = {}
        self.aborted = []
        self.deleted = []
        self.presigned = []
        self.started = 0

    def create_multipart_upload(self, **args):
        self.started += 1
        upload = f"upload-{self.started}"
        self.uploads[upload] = args["Key"]
        return {"UploadId": upload}

    def generate_presigned_url(self, operation, Params, ExpiresIn):
        self.presigned.append((operation, Params, ExpiresIn))
        return f"https://public.example.com/{operation}/{Params['Key']}"

    def complete_multipart_upload(self, **args):
        assert self.uploads.pop(args["UploadId"]) == args["Key"]
        self.objects[args["Key"]] = sum(len(p["ETag"]) for p in args["MultipartUpload"]["Parts"])
        return {"VersionId": "v1"}

    def head_object(self, **args):
        return {"ContentLength": self.objects[args["Key"]]}

    def abort_multipart_upload(self, **args):
        self.aborted.append(args["UploadId"])
        self.uploads.pop(args["UploadId"], None)

    def delete_object(self, **args):
        self.deleted.append(args["Key"])
        self.objects.pop(args["Key"], None)

    def delete_objects(self, **args):
        for item in args["Delete"]["Objects"]:
            self.objects.pop(item["Key"], None)
        return {"Deleted": args["Delete"]["Objects"]}

    def list_objects_v2(self, **args):
        return {"Contents": []}

    def close(self):
        pass


def configure(app, monkeypatch, public=True):
    cfg = app.state.settings.model_copy(
        update={
            "s3_bucket": "test-bucket",
            "s3_access_key": SecretStr("synthetic-access-key"),
            "s3_secret_key": SecretStr("synthetic-secret-key"),
            "s3_endpoint": "https://internal.example.com",
            "s3_public_endpoint": "https://public.example.com" if public else None,
        }
    )
    app.state.settings = cfg
    fake = FakeS3()
    clients = []

    def client(self):
        clients.append(self.cfg.s3_endpoint)
        return fake

    monkeypatch.setattr(S3ObjectStore, "client", client)
    return cfg, fake, clients


async def prepare(db_session):
    bot, relay, cipher = await seed_bot(db_session)
    relay.agent_token_enc = cipher.encrypt(TOKEN, "relay_servers.agent_token_enc")
    await attach_node(db_session, relay)
    await db_session.commit()
    return bot, relay, {"Authorization": f"Bearer {TOKEN}"}


async def test_disabled_without_s3_and_rejects_non_node_callers(client, db_session):
    bot, relay, headers = await prepare(db_session)
    body = {
        "server_id": str(relay.id),
        "working_dir": bot.working_dir,
        "path": "outputs/a",
        "kind": "tar",
    }
    assert (await client.post(NODE + "/begin", json=body, headers=headers)).status_code == 404
    assert (await client.post(NODE + "/begin", json=body)).status_code == 401


async def test_upload_flow_download_and_listing(client, app, db_session, monkeypatch):
    cfg, fake, clients = configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    server = {"server_id": str(relay.id)}
    bad = {**server, "working_dir": bot.working_dir, "kind": "tar"}
    for path in ("tmp/a", "outputs", "outputs/a/b", "../outputs/a", "outputs/.."):
        result = await client.post(NODE + "/begin", json={**bad, "path": path}, headers=headers)
        assert result.status_code == 422, path
    result = await client.post(
        NODE + "/begin",
        json={**bad, "working_dir": "/elsewhere", "path": "outputs/a"},
        headers=headers,
    )
    assert result.status_code == 409

    result = await client.post(
        NODE + "/begin", json={**bad, "path": "outputs/poster"}, headers=headers
    )
    assert result.status_code == 200, result.text
    identity = result.json()["data"]["id"]
    stored = await db_session.get(StoredObject, __import__("uuid").UUID(identity))
    assert stored.filename == "poster.tar" and stored.expires_at < utcnow() + timedelta(days=3)

    result = await client.post(
        f"{NODE}/{identity}/part", json={**server, "number": 1}, headers=headers
    )
    assert result.json()["data"]["url"].startswith("https://public.example.com/upload_part/")
    # 预签名用外网 endpoint，平台自己的调用走内网。
    assert clients[0] == "https://internal.example.com"
    assert clients[-1] == "https://public.example.com"

    parts = [{"number": 1, "etag": "e" * 10}, {"number": 2, "etag": "f" * 5}]
    body = {**server, "parts": parts, "size": 16, "sha256": "0" * 64}
    result = await client.post(f"{NODE}/{identity}/complete", json=body, headers=headers)
    assert result.status_code == 422  # 大小对不上：对象删掉
    assert fake.deleted
    result = await client.post(
        f"{NODE}/{identity}/complete", json={**body, "size": 15}, headers=headers
    )
    assert result.status_code == 410  # 完成失败的那份已经不能再用

    result = await client.post(
        NODE + "/begin", json={**bad, "path": "outputs/poster"}, headers=headers
    )
    identity = result.json()["data"]["id"]
    result = await client.post(
        f"{NODE}/{identity}/complete", json={**body, "size": 15}, headers=headers
    )
    assert result.status_code == 200, result.text
    data = result.json()["data"]
    # 节点重发同样的完成请求：照样成功。
    again = await client.post(
        f"{NODE}/{identity}/complete", json={**body, "size": 15}, headers=headers
    )
    assert again.status_code == 200
    link = urlsplit(data["url"])
    assert link.path == f"/api/workspace-archives/{identity}"
    query = {k: v[0] for k, v in parse_qs(link.query).items()}

    result = await client.get(link.path, params=query)
    assert result.status_code == 302
    assert result.headers["location"].startswith("https://public.example.com/get_object/")
    operation, params, seconds = fake.presigned[-1]
    assert "poster.tar" in params["ResponseContentDisposition"] and seconds == 600
    tampered = {**query, "expires": str(int(query["expires"]) + 1)}
    assert (await client.get(link.path, params=tampered)).status_code == 403

    # 管理台：员工管理员看得到，别人看不到。
    other = await login_as(client, db_session, role="platform_admin")
    assert other is not None
    listing = f"/api/admin/bots/{bot.id}/workspace/archives"
    assert (await client.get(listing)).status_code == 403
    from coreman.core.db.models import User

    creator = await db_session.get(User, bot.created_by)
    await login_existing(client, db_session, creator)
    items = (await client.get(listing)).json()["data"]["items"]
    assert [(i["path"], i["kind"], i["size"]) for i in items] == [("outputs/poster", "tar", 15)]


async def test_abort_sweep_and_expiry(client, app, db_session, monkeypatch):
    cfg, fake, _ = configure(app, monkeypatch, public=False)
    bot, relay, headers = await prepare(db_session)
    server = {"server_id": str(relay.id)}
    begin = {**server, "working_dir": bot.working_dir, "kind": "file", "path": "jobs/a.mp4"}
    identity = (await client.post(NODE + "/begin", json=begin, headers=headers)).json()["data"][
        "id"
    ]
    result = await client.post(f"{NODE}/{identity}/abort", json=server, headers=headers)
    assert result.json()["data"]["result"] == "aborted" and fake.aborted == ["upload-1"]
    assert await db_session.scalar(select(WorkspaceArchive)) is None
    result = await client.post(f"{NODE}/{identity}/abort", json=server, headers=headers)
    assert result.json()["data"]["result"] == "gone"

    # 一天没完成的上传被清扫中止。
    identity = (await client.post(NODE + "/begin", json=begin, headers=headers)).json()["data"][
        "id"
    ]
    now = utcnow()
    assert await archives.sweep(db_session, cfg, now) == 0
    assert await archives.sweep(db_session, cfg, now + timedelta(days=1, minutes=1)) == 1
    await db_session.commit()
    assert fake.aborted[-1] == "upload-2"
    assert await db_session.scalar(select(StoredObject)) is None

    # 完成的保留 30 天，到期由对象清理连同转存记录一起删掉。
    identity = (await client.post(NODE + "/begin", json=begin, headers=headers)).json()["data"][
        "id"
    ]
    body = {**server, "parts": [{"number": 1, "etag": "x" * 4}], "size": 4, "sha256": "1" * 64}
    assert (
        await client.post(f"{NODE}/{identity}/complete", json=body, headers=headers)
    ).status_code == 200
    db_session.expire_all()
    stored = await db_session.scalar(select(StoredObject))
    assert stored.expires_at > utcnow() + timedelta(days=29)
    store = S3ObjectStore(cfg)
    assert await store.cleanup(db_session, utcnow() + timedelta(days=29)) == 0
    assert await store.cleanup(db_session, utcnow() + timedelta(days=31)) == 1
    await db_session.commit()
    assert await db_session.scalar(select(WorkspaceArchive)) is None


async def test_other_relay_cannot_touch_archive(client, app, db_session, monkeypatch):
    configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    begin = {
        "server_id": str(relay.id),
        "working_dir": bot.working_dir,
        "kind": "tar",
        "path": "deliverables/x",
    }
    identity = (await client.post(NODE + "/begin", json=begin, headers=headers)).json()["data"][
        "id"
    ]
    from coreman.core.db.models import RelayServer

    other = RelayServer(name="other", model_provider="claude")
    other.agent_token_enc = relay.agent_token_enc
    db_session.add(other)
    await db_session.commit()
    await attach_node(db_session, other)
    await db_session.commit()
    result = await client.post(
        f"{NODE}/{identity}/part", json={"server_id": str(other.id), "number": 1}, headers=headers
    )
    assert result.status_code == 410
