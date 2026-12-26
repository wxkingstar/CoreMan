"""节点的真实代码对着平台的真实接口：转存交付物、`coreman-files`、会话状态各走一遍完整的来回。

两边的请求与回答都不手写：节点发出去的请求原样进平台应用，只有对象存储是内存里的替身。平台的
开始、完成、提交这些接口不收多余的字段：任何一边改了字段名、多带一个字段，这里就会断。
"""

import asyncio
import io
import json
import os
import re
import tarfile
import time
import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
import requests
from sqlalchemy import select

from coreman.core import session_states as states
from coreman.core.db.models import SessionState, StoredObject, WorkspaceArchive
from coreman.core.s3_store import S3ObjectStore
from coreman.core.timeutils import utcnow
from runtime_daemon import archive, files, scratch, session_state
from runtime_daemon.daemon import RuntimeAgent
from runtime_daemon.state_mirror import MirrorQueue
from tests.api.test_runtime_nodes import enrollment
from tests.api.test_workspace_archives import configure
from tests.integration.worker_helpers import seed_bot
from tests.unit.runtime_daemon_support import make_daemon

PLATFORM = "testserver"
STORAGE = "storage.example.com"
DAY = 86400


class Storage:
    """内存里的对象存储：平台用 S3 客户端的那几个调用，节点用预签名地址直接读写内容。"""

    def __init__(self):
        self.uploads: dict[str, dict[int, bytes]] = {}
        self.objects: dict[str, bytes] = {}
        self.puts: list[str] = []
        self.refuse_part: int | None = None

    def create_multipart_upload(self, Key, **_):  # noqa: N803 按 S3 客户端的参数名
        upload = uuid.uuid4().hex
        self.uploads[upload] = {}
        return {"UploadId": upload}

    def generate_presigned_url(self, operation, Params, ExpiresIn):  # noqa: N803
        query = urlencode({k: v for k, v in Params.items() if k not in ("Bucket", "Key")})
        return f"https://{STORAGE}/{operation}/{Params['Key']}?{query}"

    def list_parts(self, UploadId, **_):  # noqa: N803
        found = sorted(self.uploads[UploadId].items())
        parts = [{"PartNumber": n, "ETag": f'"etag-{n}"', "Size": len(c)} for n, c in found]
        return {"Parts": parts, "IsTruncated": False}

    def complete_multipart_upload(self, Key, UploadId, MultipartUpload, **_):  # noqa: N803
        stored = self.uploads.pop(UploadId)
        parts = MultipartUpload["Parts"]
        assert all(p["ETag"] == f'"etag-{p["PartNumber"]}"' for p in parts)
        self.objects[Key] = b"".join(stored[p["PartNumber"]] for p in parts)
        return {}

    def head_object(self, Key, **_):  # noqa: N803
        return {"ContentLength": len(self.objects[Key])}

    def abort_multipart_upload(self, UploadId, **_):  # noqa: N803
        self.uploads.pop(UploadId, None)

    def delete_object(self, Key, **_):  # noqa: N803
        self.objects.pop(Key, None)

    def serve(self, request):
        """预签名地址收到的请求，返回（状态码, 响应头, 内容）。"""
        url = urlsplit(request.url)
        operation, key = url.path.lstrip("/").split("/", 1)
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        if operation == "get_object":
            assert request.method == "GET"
            start = int(request.headers.get("Range", "bytes=0-")[6:-1])
            return (206 if start else 200), {}, self.objects[key][start:]
        # 预签名的上传地址不收分块编码，必须带长度。
        body = read(request.body)
        assert request.method == "PUT" and "Transfer-Encoding" not in request.headers
        assert int(request.headers["Content-Length"]) == len(body)
        if operation == "put_object":
            self.objects[key] = body
            self.puts.append(key)
            return 200, {}, b""
        number = int(query["PartNumber"])
        if number == self.refuse_part:
            return 503, {}, b""
        self.uploads[query["UploadId"]][number] = body
        self.puts.append(f"{key}/{number}")
        return 200, {"ETag": f'"etag-{number}"'}, b""


def read(body) -> bytes:
    if body is None or isinstance(body, bytes):
        return body or b""
    data = bytearray()
    while chunk := body.read(65536):
        data += chunk
    return bytes(data)


class Network(requests.adapters.BaseAdapter):
    """节点（在线程里跑同步代码）发出去的 HTTP：平台的交给测试里的应用，存储的交给替身。"""

    def __init__(self, app, storage):
        super().__init__()
        self.loop = asyncio.get_running_loop()
        self.app, self.storage = app, storage

    async def platform(self, request):
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport) as client:
            return await client.request(
                request.method, request.url, headers=request.headers, content=read(request.body)
            )

    def send(self, request, **_):
        host = urlsplit(request.url).hostname
        if host == STORAGE:
            status, headers, content = self.storage.serve(request)
        else:
            assert host == PLATFORM, request.url
            job = asyncio.run_coroutine_threadsafe(self.platform(request), self.loop)
            reply = job.result(30)
            status, headers, content = reply.status_code, reply.headers, reply.content
        response = requests.Response()
        response.status_code, response.url, response.request = status, request.url, request
        response.headers.update(headers)
        response.raw = io.BytesIO(content)
        return response

    def close(self):
        pass


@pytest.fixture
async def storage(app, monkeypatch):
    configure(app, monkeypatch)
    store = Storage()
    monkeypatch.setattr(S3ObjectStore, "client", lambda _self: store)
    network = Network(app, store)
    monkeypatch.setattr(requests.Session, "get_adapter", lambda _self, url: network)
    return store


class Node:
    """一台用安装链接登记过的节点：平台给的实例编号，节点自己从节点令牌推出来的实例令牌。"""

    def __init__(self, tmp_path, name, root, node_token, relay_id):
        self.relay_id = uuid.UUID(relay_id)
        directory = tmp_path / name
        directory.mkdir()
        daemon = make_daemon(
            directory,
            api_url=f"http://{PLATFORM}",
            workspace_root=str(root),
            node_token=node_token,
            backends={"claude": {"relay_id": relay_id}},
        )
        self.config = daemon.config_path
        self.agent = RuntimeAgent(daemon, "claude", relay_id)
        self.queue = MirrorQueue({"claude": self.agent}, data_dir=self.agent.data_dir)


@pytest.fixture
async def register(client, db_session, tmp_path):
    root = tmp_path / "workspaces"
    root.mkdir()

    async def add(name):
        _, body, _ = await enrollment(client, db_session)
        again = await client.post("/api/runtime/enroll", json=body)
        relay_id = again.json()["data"]["backends"]["claude"]["relay_id"]
        return Node(tmp_path, name, root, body["node_token"], relay_id)

    return add


@pytest.fixture
async def employee(db_session, register, storage):
    """分配给节点 a 的一位员工：（员工, 节点, 工作目录）。"""
    node = await register("a")
    bot, _, _ = await seed_bot(db_session)
    folder = node.agent.root / "demo-bot"
    folder.mkdir()
    bot.relay_server_id, bot.working_dir = node.relay_id, str(folder)
    await db_session.commit()
    return bot, node, folder


def deliverable(folder, name):
    """八天没动过的一份交付物。"""
    entry = folder / "outputs" / name
    entry.mkdir(parents=True)
    (entry / "poster.png").write_bytes(os.urandom(1024 * 1024 + 5))
    stamp = time.time() - 8 * DAY
    for path in (entry / "poster.png", entry):
        os.utime(path, (stamp, stamp))
    return entry


async def test_old_deliverable_moves_to_storage_and_comes_back_by_its_link(
    db_session, storage, employee, monkeypatch
):
    bot, node, folder = employee
    monkeypatch.setattr(archive, "PART_SIZE", 400 * 1024)
    entry = deliverable(folder, "poster-a")
    content = (entry / "poster.png").read_bytes()

    await asyncio.to_thread(node.agent.archive_deliverables)

    assert not entry.exists()
    row, stored = (
        await db_session.execute(
            select(WorkspaceArchive, StoredObject).join(
                StoredObject, StoredObject.id == WorkspaceArchive.id
            )
        )
    ).one()
    assert (row.bot_id, row.path, row.kind) == (bot.id, "outputs/poster-a", "tar")
    assert (row.state, row.purpose) == ("ready", "archive")
    [packed] = storage.objects.values()
    assert stored.size == len(packed) and len(storage.puts) == 3
    # 说明文件里的链接不用登录就能把原来的内容取回来。
    note = (folder / "outputs/poster-a.archived.md").read_text()
    link = re.search(r"- 下载：(\S+)", note).group(1)
    got = await asyncio.to_thread(requests.get, link)
    assert got.status_code == 200
    with tarfile.open(fileobj=io.BytesIO(got.content)) as opened:
        assert opened.extractfile("poster-a/poster.png").read() == content


async def test_deliverable_that_may_not_be_removed_is_withdrawn_from_the_platform(
    db_session, storage, employee
):
    """传完时工作目录正忙：本地留着，平台那份连登记带内容一起撤掉。"""
    _, node, folder = employee
    entry = deliverable(folder, "poster-a")
    with node.agent.lock:
        await asyncio.to_thread(node.agent.archive_deliverables)
    assert entry.exists() and storage.puts
    assert not list((folder / "outputs").glob("*.archived.md"))
    assert await db_session.scalar(select(WorkspaceArchive)) is None
    assert storage.objects == {} and storage.uploads == {}


@pytest.fixture
def command(employee, monkeypatch, capsys):
    """在员工的一轮里执行 `coreman-files`，返回（退出码, 输出, 报错）。"""
    bot, node, folder = employee
    env = scratch.turn_env(node.agent.data_dir, folder.resolve(), bot.working_dir, "claude")
    for key in (scratch.WORKSPACE_ENV, scratch.PROVIDER_ENV):
        monkeypatch.setenv(key, env[key])
    monkeypatch.setattr(files.time, "sleep", lambda _seconds: None)

    async def run(*args):
        code = await asyncio.to_thread(files.main, ["--config", str(node.config), *args])
        printed = capsys.readouterr()
        return code, printed.out, printed.err

    return run


async def test_stored_file_resumes_and_comes_back_unchanged(
    db_session, storage, employee, command, monkeypatch
):
    bot, _, folder = employee
    monkeypatch.setattr(files, "PART_SIZE", 4)
    source = folder / "week.csv"
    source.write_bytes(b"0123456789")
    put = ("put", str(source), "--name", "reports/week.csv", "--keep", "180d")
    storage.refuse_part = 3
    code, _, error = await command(*put)
    assert code == 1 and "run the same command again" in error
    storage.refuse_part = None
    before = len(storage.puts)
    code, out, error = await command(*put)
    # 平台认得已经传到的两片，只补第三片。
    assert code == 0, error
    assert "resuming: 2 of 3 parts" in out and len(storage.puts) == before + 1
    row, stored = (
        await db_session.execute(
            select(WorkspaceArchive, StoredObject).join(
                StoredObject, StoredObject.id == WorkspaceArchive.id
            )
        )
    ).one()
    assert (row.bot_id, row.path, row.state) == (bot.id, "reports/week.csv", "ready")
    assert stored.storage_metadata["keep"] == "180d"
    assert list(storage.objects.values()) == [b"0123456789"]
    code, out, _ = await command(*put)
    assert code == 0 and "already stored: reports/week.csv" in out

    target = folder / "back.csv"
    code, out, error = await command("get", "reports/week.csv", "--to", str(target))
    assert (code, out) == (0, f"{target}\n"), error
    assert target.read_bytes() == b"0123456789"


async def test_stored_files_can_be_listed_linked_kept_and_removed(
    db_session, storage, employee, command
):
    _, _, folder = employee
    for content in (b"old", b"0123456789"):
        (folder / "week.csv").write_bytes(content)
        code, _, error = await command(
            "put", str(folder / "week.csv"), "--name", "reports/week.csv"
        )
        assert code == 0, error
    (folder / "posters").mkdir()
    (folder / "posters" / "a.txt").write_text("a")
    assert (await command("put", str(folder / "posters")))[0] == 0

    async def stored(name):
        rows = await db_session.scalars(
            select(StoredObject)
            .join(WorkspaceArchive, WorkspaceArchive.id == StoredObject.id)
            .where(WorkspaceArchive.path == name, StoredObject.expires_at > utcnow())
            .order_by(WorkspaceArchive.archived_at.desc())
            .execution_options(populate_existing=True)
        )
        return list(rows)

    # 同名的旧版本不列；目录带斜杠；到期日就是平台上的到期日。
    until = (await stored("reports/week.csv"))[0].expires_at.date().isoformat()
    code, out, error = await command("list")
    listed = out.splitlines()
    assert code == 0 and len(listed) == 2, error
    assert listed[0].endswith("  posters/")
    assert listed[1].endswith(f"  until {until}       10 B  reports/week.csv")
    assert (await command("list", "reports/"))[1].splitlines() == listed[1:]
    assert await command("list", "videos/") == (0, "no stored files\n", "")

    # 链接不用登录就能下，给的是最新一份。
    code, out, error = await command("link", "reports/week.csv")
    assert code == 0, error
    got = await asyncio.to_thread(requests.get, out.strip())
    assert got.status_code == 200 and got.content == b"0123456789"

    code, out, error = await command("keep", "reports/week.csv", "180d")
    assert code == 0, error
    newest = (await stored("reports/week.csv"))[0]
    assert newest.storage_metadata["keep"] == "180d"
    assert newest.expires_at > utcnow() + timedelta(days=179)
    assert out == f"reports/week.csv: kept until {newest.expires_at.date().isoformat()}\n"

    assert await command("rm", "reports/week.csv") == (0, "deleted: reports/week.csv\n", "")
    assert await stored("reports/week.csv") == []
    code, _, error = await command("get", "reports/week.csv")
    assert code == 1 and "no stored file with this name" in error
    assert (await command("list"))[1].splitlines() == listed[:1]


async def test_session_state_follows_the_conversation_to_another_node(
    db_session, storage, employee, register
):
    bot, first, _ = employee
    second = await register("b")
    sid = str(uuid.uuid4())

    async def turn(node, text):
        """在 node 上聊一轮，返回开轮时 CLI 看到的会话记录。"""
        spec = await states.open_turn(
            db_session,
            bot_id=bot.id,
            backend="claude",
            relay_session_id=uuid.UUID(sid),
            relay_id=node.relay_id,
            ttl_hours=72,
            now=utcnow(),
        )
        await db_session.commit()
        # 参数随开轮请求以 JSON 到节点。
        request = json.loads(json.dumps({"ttl_hours": 72, "store": spec}))
        opened = node.queue.admit("claude", bot.working_dir, sid, request)
        await asyncio.to_thread(node.queue.prepare, opened)
        native = node.agent.claude_project_dir(bot.working_dir) / f"{sid}.jsonl"
        seen = native.read_text() if native.exists() else ""
        native.parent.mkdir(parents=True, exist_ok=True)
        with native.open("a") as handle:
            handle.write(text)
        node.queue.finish(opened)
        assert await asyncio.to_thread(node.queue.wait_idle, bot.working_dir, 30)
        return seen

    async def row():
        return await db_session.scalar(
            select(SessionState).execution_options(populate_existing=True)
        )

    assert await turn(first, '{"n":1}\n') == ""
    kept = await row()
    assert (kept.turn, kept.stored_turn, kept.generation) == (1, 1, 1)
    assert kept.writer == str(first.relay_id)
    assert await turn(first, '{"n":2}\n') == '{"n":1}\n'
    # 第二轮只存新增的那几个字节，接在第一轮后面。
    assert sorted(storage.objects.values()) == [b'{"n":1}\n', b'{"n":2}\n']
    assert len((await row()).blobs) == 2
    assert await asyncio.to_thread(session_state.current, first.agent, bot.working_dir, [sid]) == [
        sid
    ]

    # 换到另一台节点：开轮前先取回来，接着写，再换回去也接得上。
    assert await turn(second, '{"n":3}\n') == '{"n":1}\n{"n":2}\n'
    kept = await row()
    assert (kept.stored_turn, kept.writer) == (3, str(second.relay_id))
    assert await turn(first, '{"n":4}\n') == '{"n":1}\n{"n":2}\n{"n":3}\n'
