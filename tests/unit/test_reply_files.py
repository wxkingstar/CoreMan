"""回复里的本地文件：认链接、换算路径、经节点读回、上传飞书、排出站文件消息。"""

import base64
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from coreman.core.platforms.feishu import FeishuClient
from coreman.runtime.worker.chat import reply_files
from coreman.runtime.worker.chat.reply_files import ReplyFiles, file_links, relative_path


def test_file_links_skip_images_urls_anchors_and_duplicates() -> None:
    text = (
        "报表 [销售日报.xlsx](out/report.xlsx)，图 ![趋势](out/a.png)，"
        "[官网](https://example.com/a.pdf)、[锚点](#a.b)、[再一次](out/report.xlsx)、"
        "[目录](out/data)、[绝对](file:///srv/ws/bot/x%20y.csv)"
    )
    links = file_links(text)
    assert [(link.label, link.path) for link in links] == [
        ("销售日报.xlsx", "out/report.xlsx"),
        ("绝对", "/srv/ws/bot/x y.csv"),
    ]
    assert text[links[0].start : links[0].end] == "[销售日报.xlsx](out/report.xlsx)"
    many = " ".join(f"[f{i}](f{i}.txt)" for i in range(9))
    assert len(file_links(many)) == reply_files.MAX_FILES


@pytest.mark.parametrize(
    ("target", "working_dir", "expected"),
    [
        ("out/a.csv", "bot1", "out/a.csv"),
        ("./out/a.csv", "/srv/ws/bot1", "out/a.csv"),
        ("/srv/ws/bot1/out/a.csv", "/srv/ws/bot1", "out/a.csv"),
        ("/srv/ws/bot10/a.csv", "/srv/ws/bot1", None),
        # Mac 节点：配置写 /users/...，模型给的是 /Users/...（含 worktree 里的隐藏目录、中文名）
        (
            "/Users/alice/workspace/app/.coreman-worktrees/s-1/.mockups/PR-A_任务页效果图.png",
            "/users/alice/workspace/app/.coreman-worktrees/s-1",
            ".mockups/PR-A_任务页效果图.png",
        ),
        ("/Users/alice/workspace/app2/a.png", "/users/alice/workspace/app", None),
        ("/home/x/coreman/bot1/.worktrees/s1/a.csv", "bot1", ".worktrees/s1/a.csv"),
        ("/etc/passwd.txt", "bot1", None),
        ("../a.csv", "bot1", None),
        ("out/../../a.csv", "bot1", None),
    ],
)
def test_relative_path(target: str, working_dir: str, expected: str | None) -> None:
    assert relative_path(target, working_dir) == expected


def _feishu(handler) -> FeishuClient:
    def route(request: httpx.Request) -> httpx.Response:
        if "access_token" in request.url.path:
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "synthetic", "expire": 7200}
            )
        return handler(request)

    http = httpx.AsyncClient(
        base_url="https://open.feishu.cn", transport=httpx.MockTransport(route)
    )
    return FeishuClient("cli", "secret", http=http)


async def test_attach_reads_uploads_queues_and_rewrites(monkeypatch) -> None:
    content = b"a,b\n" * 100_000  # 400KB：按节点报的块大小分几次读
    agent_calls: list[tuple[str, dict[str, Any]]] = []

    async def call_agent(relay, cipher, op, payload=None):
        agent_calls.append((op, payload or {}))
        if op == "ping":
            return {"workspace_protocol": 1, "workspace_chunk": 150_000}
        path = payload["path"]
        if path == "big.zip":
            return {"data": "", "size": reply_files.MAX_BYTES + 1, "eof": False}
        if path == "missing.txt":
            raise reply_files.AgentError("文件类型或大小不支持")
        part = content[payload["offset"] : payload["offset"] + payload["length"]]
        return {
            "data": base64.b64encode(part).decode(),
            "size": len(content),
            "eof": payload["offset"] + len(part) >= len(content),
        }

    queued: list[dict[str, Any]] = []

    async def add(session, **kw):
        queued.append(kw)

    uploads: list[bytes] = []

    def upload(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/open-apis/im/v1/files"
        uploads.append(request.content)
        return httpx.Response(200, json={"code": 0, "data": {"file_key": "file_v3_abc"}})

    monkeypatch.setattr(reply_files, "call_agent", call_agent)
    monkeypatch.setattr(reply_files.outbox, "add", add)
    bot: Any = SimpleNamespace(
        id=uuid.uuid4(), platform="feishu", working_dir="/srv/ws/bot1", credentials_enc=""
    )
    files = ReplyFiles(bot, SimpleNamespace(), None)  # type: ignore[arg-type]
    files._client = _feishu(upload)
    text = "做好了：[日报](out/report.csv)\n[包](big.zip) [缺](missing.txt) [外面](/etc/x.txt)"
    out = await files.attach(None, text, task_id=7, chat_id="oc1", reply_to="om_q")  # type: ignore[arg-type]
    assert out == (
        "做好了：📎 **report.csv**（已作为文件发送，见下方）\n"
        "📎 big.zip（超过 30MB，飞书发不了，可以让我压缩或拆分） "
        "📎 missing.txt（文件发送失败） 📎 x.txt（不在工作目录里，发不出来）"
    )
    reads = [p for op, p in agent_calls if op == "workspace-read" and p["path"] == "out/report.csv"]
    assert [p["offset"] for p in reads] == [0, 150_000, 300_000]
    assert all(p["working_dir"] == "/srv/ws/bot1" and p["bot_id"] == str(bot.id) for p in reads)
    assert len(uploads) == 1 and content in uploads[0] and b'name="file_type"' in uploads[0]
    assert b"\r\n\r\nxls\r\n" in uploads[0]  # csv 按表格类型上传
    [item] = queued
    assert item["kind"] == "send" and item["dedupe_key"] == "7:file:0"
    assert item["target"] == {"chat_id": "oc1", "message_id": "om_q"}
    assert item["payload"]["_file"] == {
        "file_key": "file_v3_abc",
        "name": "report.csv",
        "size": len(content),
        "media": None,
    }


def test_only_ordinary_feishu_bots() -> None:
    feishu: Any = SimpleNamespace(platform="feishu", kind="bot")
    wecom: Any = SimpleNamespace(platform="wecom", kind="bot")
    assistant: Any = SimpleNamespace(platform="feishu", kind="assistant")
    assert ReplyFiles.applies(feishu)
    assert not ReplyFiles.applies(wecom) and not ReplyFiles.applies(assistant)


def _box(kind: bytes, body: bytes) -> bytes:
    return (8 + len(body)).to_bytes(4, "big") + kind + body


def test_media_durations() -> None:
    from coreman.runtime.worker.chat.reply_files import mp4_duration_ms, opus_duration_ms

    mvhd = bytes(12) + (1000).to_bytes(4, "big") + (12_345).to_bytes(4, "big") + bytes(80)
    mp4 = _box(b"ftyp", b"isom" + bytes(4)) + _box(b"moov", _box(b"mvhd", mvhd))
    assert mp4_duration_ms(mp4) == 12_345
    assert mp4_duration_ms(b"not an mp4") is None
    head = b"OggS" + bytes(24) + b"OpusHead" + b"\x01\x02" + (312).to_bytes(2, "little") + bytes(8)
    tail = b"OggS" + b"\x00\x04" + (48_000 * 3 + 312).to_bytes(8, "little") + bytes(16)
    assert opus_duration_ms(head + tail) == 3000
    assert opus_duration_ms(b"OggS" + bytes(20)) is None


def test_media_card_is_not_forwardable() -> None:
    from coreman.runtime.gateway_feishu.cards import media_card

    video = media_card("video", "file_v3_x", "demo.mp4")
    assert video["config"]["enable_forward"] is False
    assert video["body"]["elements"][1]["tag"] == "video"
    audio = media_card("audio", "file_v3_y", "a.opus")
    assert audio["body"]["elements"][1]["tag"] == "audio"


async def test_dev_mode_reads_session_worktree_first(monkeypatch) -> None:
    """开发模式的会话在自己的 worktree 里跑：相对路径先按 worktree 读，读不到再按工作目录。"""
    reads: list[tuple[str, str]] = []
    worktree = "/srv/ws/bot1/.coreman-worktrees/s-1"
    files_at = {(worktree, "mockups/a.png"), ("/srv/ws/bot1/", "old.png")}

    async def call_agent(relay, cipher, op, payload=None):
        if op == "ping":
            return {"workspace_protocol": 1}
        reads.append((payload["working_dir"], payload["path"]))
        if (payload["working_dir"], payload["path"]) not in files_at:
            raise reply_files.AgentError("Agent 未完成操作", code="operation_failed", detail="x")
        return {"data": base64.b64encode(b"png").decode(), "size": 3, "eof": True}

    queued: list[dict[str, Any]] = []

    async def add(session, **kw):
        queued.append(kw)

    def upload(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "data": {"file_key": "file_v3_abc"}})

    monkeypatch.setattr(reply_files, "call_agent", call_agent)
    monkeypatch.setattr(reply_files.outbox, "add", add)
    bot: Any = SimpleNamespace(
        id=uuid.uuid4(), platform="feishu", working_dir="/srv/ws/bot1/", credentials_enc=""
    )
    files = ReplyFiles(bot, SimpleNamespace(), None, session_id="s-1")  # type: ignore[arg-type]
    files._client = _feishu(upload)
    text = f"[图](mockups/a.png) [绝对]({worktree}/mockups/a.png) [旧](old.png) [无](none.png)"
    out = await files.attach(None, text, task_id=7, chat_id="oc1", reply_to=None)  # type: ignore[arg-type]
    assert out.count("已作为文件发送") == 3 and "📎 none.png（文件发送失败）" in out
    assert reads == [
        (worktree, "mockups/a.png"),
        (worktree, "mockups/a.png"),
        (worktree, "old.png"),
        ("/srv/ws/bot1/", "old.png"),
        (worktree, "none.png"),
        ("/srv/ws/bot1/", "none.png"),
    ]
    assert len(queued) == 3


def test_worktree_only_with_valid_session() -> None:
    bot: Any = SimpleNamespace(working_dir="/srv/ws/bot1")
    assert ReplyFiles(bot, None, None).worktree is None  # type: ignore[arg-type]
    assert ReplyFiles(bot, None, None, session_id="../x").worktree is None  # type: ignore[arg-type]
    files = ReplyFiles(bot, None, None, session_id="abc-1")  # type: ignore[arg-type]
    assert files.worktree == "/srv/ws/bot1/.coreman-worktrees/abc-1"


def test_node_reads_dev_worktree_as_working_dir(tmp_path) -> None:
    """节点契约：开发模式会话 worktree 当作工作目录传，老节点的 workspace-read 就读得到；
    按员工工作目录读 `.coreman-worktrees/...` 则一律拒绝（这就是原来第一次总发送失败的原因）。"""
    import subprocess

    from runtime_daemon import worktree
    from runtime_daemon.agent import Agent, OperationError

    root = tmp_path / "workspaces"
    repo = root / "bot1"
    repo.mkdir(parents=True)
    for args in (
        ["init", "-q", "-b", "main"],
        ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "i"],
    ):
        subprocess.run(["git", *args], cwd=repo, check=True)
    agent = Agent(
        root=root,
        home=tmp_path / "home",
        api_url="https://example.com",
        token="synthetic-test-token-123456789",
        relay_id="test",
    )
    agent.dispatch({"type": "workspace-init", "working_dir": "bot1", "bot_id": "b1"})
    tree = worktree.ensure(repo, "s-1")
    (tree / "mockups").mkdir()
    (tree / "mockups" / "a.png").write_bytes(b"\x89PNG")

    files = ReplyFiles(SimpleNamespace(working_dir="bot1"), None, None, session_id="s-1")  # type: ignore[arg-type]
    [(working_dir, rel), _] = files._sources("mockups/a.png")
    ok = agent.dispatch(
        {"type": "workspace-read", "working_dir": working_dir, "bot_id": "b1", "path": rel}
    )
    assert ok["success"] is True and base64.b64decode(ok["data"]) == b"\x89PNG"
    with pytest.raises(OperationError, match="不允许访问"):
        agent.dispatch(
            {
                "type": "workspace-read",
                "working_dir": "bot1",
                "bot_id": "b1",
                "path": ".coreman-worktrees/s-1/mockups/a.png",
            }
        )


async def test_absolute_link_from_subdirectory_reaches_worktree(monkeypatch) -> None:
    """cd 进子目录后给的绝对路径（大小写和配置不同）按 worktree 读到；失败时每次尝试都记下。"""
    worktree = "/users/alice/workspace/app/.coreman-worktrees/s-1"
    reads: list[tuple[str, str]] = []

    async def call_agent(relay, cipher, op, payload=None):
        if op == "ping":
            return {"workspace_protocol": 1}
        reads.append((payload["working_dir"], payload["path"]))
        if payload["path"] != ".mockups/PR-A_任务页效果图.png":
            raise reply_files.AgentError(
                "Agent 未完成操作", code="operation_failed", detail="文件类型或大小不支持"
            )
        return {"data": base64.b64encode(b"png").decode(), "size": 3, "eof": True}

    async def add(session, **kw):
        pass

    logged: list[dict[str, Any]] = []
    monkeypatch.setattr(reply_files, "call_agent", call_agent)
    monkeypatch.setattr(reply_files.outbox, "add", add)
    monkeypatch.setattr(reply_files.log, "warning", lambda event, **kw: logged.append(kw))
    bot: Any = SimpleNamespace(
        id=uuid.uuid4(),
        platform="feishu",
        working_dir="/users/alice/workspace/app",
        credentials_enc="",
    )
    files = ReplyFiles(bot, SimpleNamespace(), None, session_id="s-1")  # type: ignore[arg-type]
    files._client = _feishu(
        lambda request: httpx.Response(200, json={"code": 0, "data": {"file_key": "file_v3_a"}})
    )
    abs_dir = "/Users/alice/workspace/app/.coreman-worktrees/s-1/.mockups"
    text = f"[A]({abs_dir}/PR-A_任务页效果图.png) [旧](PR-B.png)"
    out = await files.attach(None, text, task_id=1, chat_id="oc1", reply_to=None)  # type: ignore[arg-type]
    assert (
        out == "📎 **PR-A_任务页效果图.png**（已作为文件发送，见下方） 📎 PR-B.png（文件发送失败）"
    )
    assert reads[0] == (worktree, ".mockups/PR-A_任务页效果图.png")
    assert logged[0]["attempts"] == [
        "worktree: 文件类型或大小不支持",
        "working_dir: 文件类型或大小不支持",
    ]


def test_prompt_asks_for_absolute_paths() -> None:
    from coreman.core.prompting.rich_cards import REPLY_FILES_PROMPT

    assert "absolute path" in REPLY_FILES_PROMPT and "relative to your" not in REPLY_FILES_PROMPT


def test_touched_records_file_tools_only() -> None:
    paths: list[str] = []
    reply_files.touched(paths, "Read", "/w/.mockups/a.png")
    reply_files.touched(paths, "Bash", "/w/run.sh")
    reply_files.touched(paths, "Write", "relative.txt")
    reply_files.touched(paths, "Write", "/w/b.png")
    reply_files.touched(paths, "Read", "/w/.mockups/a.png")  # 再读一次挪到最后
    assert paths == ["/w/b.png", "/w/.mockups/a.png"]


async def test_relative_link_after_cd_uses_touched_file(monkeypatch) -> None:
    """12-03 实测：模型 cd 进 .mockups/ 截图、Read 过绝对路径，链接只写了文件名。"""
    worktree = "/users/alice/workspace/app/.coreman-worktrees/s-1"
    name = "发图测试-线索列表.png"
    reads: list[tuple[str, str]] = []

    async def call_agent(relay, cipher, op, payload=None):
        if op == "ping":
            return {"workspace_protocol": 1}
        reads.append((payload["working_dir"], payload["path"]))
        if (payload["working_dir"], payload["path"]) != (worktree, f".mockups/{name}"):
            raise reply_files.AgentError(
                "Agent 未完成操作", code="operation_failed", detail="文件类型或大小不支持"
            )
        return {"data": base64.b64encode(b"png").decode(), "size": 3, "eof": True}

    async def add(session, **kw):
        pass

    monkeypatch.setattr(reply_files, "call_agent", call_agent)
    monkeypatch.setattr(reply_files.outbox, "add", add)
    bot: Any = SimpleNamespace(
        id=uuid.uuid4(),
        platform="feishu",
        working_dir="/users/alice/workspace/app",
        credentials_enc="",
    )
    touched: list[str] = []
    abs_dir = "/Users/alice/workspace/app/.coreman-worktrees/s-1/.mockups"
    reply_files.touched(touched, "Write", f"{abs_dir}/leads.html")
    reply_files.touched(touched, "Read", f"{abs_dir}/{name}")
    files = ReplyFiles(bot, SimpleNamespace(), None, session_id="s-1", touched=touched)  # type: ignore[arg-type]
    files._client = _feishu(
        lambda request: httpx.Response(200, json={"code": 0, "data": {"file_key": "file_v3_a"}})
    )
    out = await files.attach(None, f"[图]({name})", task_id=1, chat_id="oc1", reply_to=None)  # type: ignore[arg-type]
    assert out == f"📎 **{name}**（已作为文件发送，见下方）"
    assert reads == [(worktree, f".mockups/{name}")]


async def _reply(monkeypatch, text: str, *, session_id: str) -> tuple[str, list[str]]:
    """节点上什么文件都读得到：返回改写后的回复和发出去的文件名。"""
    sent: list[str] = []

    async def call_agent(relay, cipher, op, payload=None):
        if op == "ping":
            return {"workspace_protocol": 1}
        return {"data": base64.b64encode(b"x").decode(), "size": 1, "eof": True}

    async def add(session, **kw):
        sent.append(kw["payload"]["_file"]["name"])

    monkeypatch.setattr(reply_files, "call_agent", call_agent)
    monkeypatch.setattr(reply_files.outbox, "add", add)
    bot: Any = SimpleNamespace(
        id=uuid.uuid4(), platform="feishu", working_dir="/srv/ws/bot1", credentials_enc=""
    )
    files = ReplyFiles(bot, SimpleNamespace(), None, session_id=session_id)  # type: ignore[arg-type]
    files._client = _feishu(
        lambda request: httpx.Response(200, json={"code": 0, "data": {"file_key": "file_v3_a"}})
    )
    out = await files.attach(None, text, task_id=1, chat_id="oc1", reply_to=None)  # type: ignore[arg-type]
    return out, sent


async def test_dev_mode_mentions_code_without_sending(monkeypatch) -> None:
    """开发模式讲改动时链接的代码文件只留文件名，也不占发文件的名额；报告照发。"""
    root = "file:///srv/ws/bot1/.coreman-worktrees/s-1"
    code = "、".join(f"[m{i}.py]({root}/m{i}.py)" for i in range(6))
    text = (
        f"新增 [080_rules.sql]({root}/db/080_rules.sql)，改了 {code}，"
        f"[规则加载]({root}/a/rules.py#L10-L20)、[`x.yaml`](conf/x.yaml)，"
        f"报告 [对比.xlsx]({root}/out/对比.xlsx)，[PR](https://example.com/a.py)"
    )
    out, sent = await _reply(monkeypatch, text, session_id="s-1")
    names = "、".join(f"`m{i}.py`" for i in range(6))
    assert out == (
        f"新增 `080_rules.sql`，改了 {names}，规则加载（`rules.py`）、`x.yaml`，"
        "报告 📎 **对比.xlsx**（已作为文件发送，见下方），[PR](https://example.com/a.py)"
    )
    assert sent == ["对比.xlsx"]


async def test_only_code_mentions_send_nothing(monkeypatch) -> None:
    out, sent = await _reply(monkeypatch, "代码在 [a.py](a.py)", session_id="s-1")
    assert (out, sent) == ("代码在 `a.py`", [])


async def test_other_bots_still_send_scripts(monkeypatch) -> None:
    """不是开发模式的员工没有 PR 可看，脚本可能就是交付物，照发。"""
    out, sent = await _reply(monkeypatch, "脚本 [run.sh](out/run.sh)", session_id="")
    assert sent == ["run.sh"] and "已作为文件发送" in out


async def test_leftover_local_links_become_names(monkeypatch) -> None:
    """没发出去的本地链接（重复、带行号、超过个数）不留点不开的路径；网址和站内路径不动。"""
    many = " ".join(f"[f{i}.txt](f{i}.txt)" for i in range(6))
    text = f"{many} [f0.txt](f0.txt) [b.py:3](/srv/ws/bot1/b.py:3) [目录](file:///srv/x) [页](/m/a)"
    out, sent = await _reply(monkeypatch, text, session_id="")
    assert sent == [f"f{i}.txt" for i in range(5)]
    assert out.endswith("`f5.txt` `f0.txt` `b.py:3` 目录（`x`） [页](/m/a)")


def test_prompt_separates_mentions_from_deliverables() -> None:
    from coreman.core.prompting.rich_cards import REPLY_FILES_PROMPT

    assert "never link a file you only mention" in REPLY_FILES_PROMPT
    assert "zip it and link the zip" in REPLY_FILES_PROMPT
