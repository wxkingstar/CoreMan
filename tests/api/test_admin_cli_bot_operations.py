"""AI 员工的日常管理命令：部署记忆、导出大文件、换运行时并等结果、告警来源、飞书菜单与指令、
环境检查没跑完要报失败。"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text

from coreman.admin_cli import remote
from coreman.admin_cli.client import ACTOR_ENV
from coreman.api.routers import bot_memories, bot_workspace
from coreman.api.routers import feishu_apps as feishu_routes
from coreman.api.routers import health_report as health_report_routes
from coreman.cli import main
from coreman.core.bots import workspace_transfer
from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.bus import tasks
from coreman.core.db.models import Bot, BotAlertSource, Memory, Task, User, UserIdentity
from coreman.core.feishu_apps import management, manifest
from coreman.core.knowledge import memory_transfer
from coreman.core.knowledge.memory import content_hash
from coreman.core.relay import agent_client
from coreman.core.relay.sse import FinishEvent, TextDelta, ToolUseStart
from coreman.core.timeutils import utcnow
from tests.api.test_admin_cli import add_user
from tests.api.test_admin_cli_bot_scans import Clock
from tests.api.test_feishu_app_management import CIPHER, Feishu
from tests.fakes.runtime_node import add_node_relay
from tests.integration.worker_helpers import seed_bot

MODEL = "claude-sonnet-5-6"


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    """同 test_admin_cli：在另一个线程里跑命令，返回退出码与输出。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


async def test_deploying_memory_writes_the_platform_copy_to_the_node(cli, db_session, monkeypatch):
    bot, relay, _ = await seed_bot(db_session)
    now = utcnow() - timedelta(minutes=5)
    db_session.add_all(
        [
            Memory(
                bot_id=bot.id,
                file_name=name,
                content=content,
                content_hash=content_hash(content),
                file_mtime=now,
                deleted_at=deleted,
            )
            for name, content, deleted in (
                ("gone.md", "", now),
                ("meeting.md", "周一开会", None),
            )
        ]
    )
    await db_session.commit()
    calls: list[tuple[uuid.UUID, str, Any]] = []

    async def node(target: Any, cipher: Any, operation: str, payload: Any = None) -> Any:
        calls.append((target.id, operation, payload))
        if operation == "ping":
            return {"success": True, "memory_protocol": 2}
        # 回收也回一样的个数：发错操作时光看输出发现不了，平台上改好的却会被节点上的盖掉。
        return {"success": True, "protocol_version": 2, "count": 2}

    monkeypatch.setattr(bot_memories, "call_agent", node)
    code, out, err = await cli("bots", "memory-deploy", "sales_bot", "--yes", "--as", "creator")
    assert code == 0 and "已部署 销售 的记忆：2 个文件" in out, err
    target, operation, payload = calls[-1]
    assert (target, operation) == (relay.id, "deploy-memory")
    sent = [(m["file_name"], m["content"], m["deleted"]) for m in payload["memories"]]
    assert sent == [("gone.md", "", True), ("meeting.md", "周一开会", False)]
    assert {m["working_dir"] for m in payload["memories"]} == {bot.working_dir}


async def test_exporting_a_large_workspace_file_keeps_every_byte(cli, db_session, monkeypatch):
    bot, _, _ = await seed_bot(db_session)
    bot.workspace_state = "ready"
    await db_session.commit()
    # 每行都不一样，少一段、重一段都看得出来；一次最多读 256 KB，要分两次。
    content = b"".join(b"%07d,row\n" % n for n in range(30000))
    hashes = {"first": "a" * 64, "rest": "a" * 64}
    reads: list[int] = []

    async def node(relay: Any, cipher: Any, operation: str, payload: Any = None) -> Any:
        if operation == "ping":
            return {"success": True, "workspace_protocol": 1}
        assert operation == "workspace-read"
        offset = payload["offset"]
        reads.append(offset)
        data = content[offset : offset + payload["length"]]
        return {
            "data": base64.b64encode(data).decode(),
            "content": None,
            "size": len(content),
            "hash": hashes["rest" if offset else "first"],
            "editable": False,
            "eof": offset + len(data) >= len(content),
        }

    monkeypatch.setattr(bot_workspace, "call_agent", node)
    command = ("bots", "workspace-cat", "sales_bot", "export.csv", "--as", "creator")
    code, out, err = await cli(*command)
    assert code == 0 and out.encode() == content, err
    assert reads == [0, 262144]

    # 读到一半员工改了文件：不交出一份前后不一致的内容。
    hashes["rest"] = "b" * 64
    code, out, err = await cli(*command)
    assert code == 1 and "读取过程中文件被修改，请重试" in err and out == ""


async def test_moving_right_away_binds_the_bot_to_the_target(cli, db_session, monkeypatch):
    bot, source, _ = await seed_bot(db_session, model=MODEL)
    target = await add_node_relay(db_session, name="node-2")
    await db_session.commit()
    calls: list[tuple[uuid.UUID, str]] = []

    async def node(relay: Any, cipher: Any, operation: str, payload: Any = None) -> Any:
        calls.append((relay.id, operation))
        if operation == "ping":
            return {
                "success": True,
                "workspace_protocol": 1,
                "memory_protocol": 2,
                "memory_read": True,
            }
        if operation == "workspace-info":
            return {"success": True, "exists": False, "empty": True, "owned": False}
        if operation == "workspace-export":
            return {"success": True, "manifest": [], "excluded": []}
        if operation == "read-memory":
            return {"success": True, "memories": []}
        if operation == "deploy-memory":
            return {"success": True, "protocol_version": 2, "count": 0}
        return {"success": True}

    for module in (workspace_transfer, memory_transfer, agent_client):
        monkeypatch.setattr(module, "call_agent", node)
    code, out, err = await cli(
        "bots", "switch-relay", "sales_bot", "node-2", "--dir", "/data/skills/moved", "--yes",
        "--as", "creator",
    )  # fmt: skip
    assert code == 0 and "已把 销售 切换到" in out and MODEL in out, err
    await db_session.refresh(bot)
    assert (bot.relay_server_id, bot.working_dir) == (target.id, "/data/skills/moved")
    assert bot.workspace_state == "ready"
    # 文件是从原来那台取的；命令返回时已经换完，没有留下后台作业。
    assert (source.id, "workspace-export") in calls
    assert await db_session.scalar(select(Task).where(Task.kind == "relay_switch")) is None


async def test_queued_move_keeps_every_option(cli, db_session):
    """原运行时离线时的换法：用目标上已有的目录和平台的记忆快照，排队后照样带着。"""
    bot, _, _ = await seed_bot(db_session, model=MODEL)
    target = await add_node_relay(db_session, name="node-2")
    await db_session.commit()
    code, out, err = await cli(
        "bots", "switch-relay", "sales_bot", "node-2", "--mode", "existing", "--dir",
        "/data/skills/moved", "--allow-stored-memory", "--background", "--yes", "--as", "creator",
    )  # fmt: skip
    assert code == 0 and "已排队切换作业" in out, err
    job = await db_session.scalar(select(Task).where(Task.kind == "relay_switch"))
    assert job is not None and job.bot_id == bot.id
    wanted = {
        "target_relay_server_id": str(target.id),
        "model": MODEL,
        "workspace_mode": "existing",
        "target_directory": "/data/skills/moved",
        "allow_stored_memory": True,
    }
    assert {key: job.payload[key] for key in wanted} == wanted


async def _switch_job(session: Any, bot: Bot) -> Task:
    task = await tasks.enqueue(session, tasks.NewTask(bot_id=bot.id, kind="relay_switch"))
    assert task is not None
    await session.commit()
    return task


async def test_switch_job_exit_code_says_whether_it_really_switched(cli, db_session):
    bot, _, _ = await seed_bot(db_session, model=MODEL)
    job = await _switch_job(db_session, bot)
    for status, result, error, expected, shown in (
        ("succeeded", {"ok": True, "message": "已切换"}, None, 0, "已切换"),
        # 作业跑完了但被规则挡下：员工还在原来那台上。
        ("succeeded", {"ok": False, "message": "目标运行时离线"}, None, 1, "目标运行时离线"),
        ("failed", None, "执行进程中断", 1, "执行进程中断"),
    ):
        job.status, job.result, job.error_message = status, result, error
        await db_session.commit()
        code, out, err = await cli(
            "bots", "switch-job", "sales_bot", str(job.id), "--as", "creator"
        )
        assert code == expected and shown in out, (shown, out, err)


async def test_waiting_for_a_switch_job_returns_when_it_ends(cli, db_session, monkeypatch):
    bot, _, _ = await seed_bot(db_session, model=MODEL)
    job = await _switch_job(db_session, bot)
    clock = Clock().install(monkeypatch)

    def becomes(status: str, result: dict[str, Any] | None = None) -> Any:
        async def step() -> None:
            job.status, job.result = status, result
            await db_session.commit()

        return step

    watch = ("bots", "switch-job", "sales_bot", str(job.id), "--as", "creator", "--wait")
    refused = {"ok": False, "message": "目标运行时离线"}
    clock.steps = [becomes("claimed"), becomes("running"), becomes("succeeded", refused)]
    code, out, err = await cli(*watch, "600")
    assert code == 1 and "目标运行时离线" in out, err
    assert clock.steps == [] and len(clock.waits) == 3

    clock.waits.clear()
    await becomes("queued")()
    clock.steps = [becomes("succeeded", {"ok": True, "message": "已切换"})]
    code, out, err = await cli(*watch, "600")
    assert code == 0 and "已切换" in out and len(clock.waits) == 1, err

    # 到了给的时间还没结束：不再等下去，照实显示还在排队。
    clock.waits.clear()
    await becomes("queued")()
    code, out, err = await cli(*watch, "20")
    assert "queued" in out and 20 <= sum(clock.waits) < 30, err


async def test_alert_sources_are_registered_changed_and_removed(cli, db_session):
    bot, _, _ = await seed_bot(db_session)
    bot.platform = "feishu"
    await db_session.commit()
    await add_user(db_session, "ops", "platform_admin")
    await add_user(db_session, "bob")
    service = (await add_user(db_session, "svc-demo", display_name="服务账号")).id
    second = (await add_user(db_session, "svc-next", display_name="备用账号")).id

    async def rows() -> list[BotAlertSource]:
        db_session.expire_all()
        return list(await db_session.scalars(select(BotAlertSource)))

    code, out, _ = await cli("bots", "alert-source-list", "sales_bot", "--as", "ops")
    assert code == 0 and "还没有告警来源" in out
    add = (
        "bots", "alert-source-add", "sales_bot", "--chat", "oc_ops", "--sender-union-id",
        "on_alert", "--service-user", "svc-demo", "--dedupe-seconds", "300", "--as",
    )  # fmt: skip
    # 登记后服务用户会以自己的身份办事：普通成员不能登记。
    code, _, err = await cli(*add, "bob")
    assert code == 1 and "仅平台管理员" in err and await rows() == []
    code, out, err = await cli(*add, "ops")
    assert code == 0, err
    [row] = await rows()
    source_id = str(row.id)
    assert source_id in out
    assert (row.chat_id, row.sender_union_id, row.dedupe_seconds, row.enabled) == (
        "oc_ops",
        "on_alert",
        300,
        True,
    )
    assert row.service_user_id == service
    code, out, _ = await cli("bots", "alert-source-list", "sales_bot", "--as", "ops")
    assert code == 0
    for shown in (source_id, "oc_ops", "on_alert", str(service), "300", "是"):
        assert shown in out, shown

    async def change(*options: str) -> tuple[bool, int, uuid.UUID]:
        code, _, err = await cli(
            "bots", "alert-source-set", "sales_bot", source_id, *options, "--as", "ops"
        )
        assert code == 0, err
        [row] = await rows()
        return row.enabled, row.dedupe_seconds, row.service_user_id

    # 每次只改给出的那一项：开着时、停着时改别的，都不影响开关。
    assert await change("--dedupe-seconds", "0") == (True, 0, service)
    assert await change("--disable") == (False, 0, service)
    assert await change("--service-user", "svc-next") == (False, 0, second)
    assert await change("--enable") == (True, 0, second)
    code, _, err = await cli("bots", "alert-source-set", "sales_bot", source_id, "--as", "ops")
    assert code == 1 and "没有要修改的字段" in err

    remove = ("bots", "alert-source-remove", "sales_bot", source_id, "--as")
    code, _, err = await cli(*remove, "bob")
    assert code == 1 and len(await rows()) == 1
    code, out, err = await cli(*remove, "ops")
    assert code == 0 and "已删除告警来源" in out and await rows() == [], err


async def test_feishu_menu_welcome_text_and_built_in_commands(
    cli, db_session, monkeypatch, tmp_path
):
    feishu = Feishu()
    monkeypatch.setattr(feishu_routes, "client_for", feishu.client)
    app = feishu.routes[("GET", management.V6_APP)][1]["data"]["app"]  # type: ignore[index]
    app["primary_language"] = "ja_jp"  # type: ignore[index]
    existing = {"command_id": "7", "command": "new", "description": {"default_value": "自己写的"}}
    feishu.routes[("GET", management.SLASH)] = (200, {"code": 0, "data": {"items": [existing]}})
    ops = await add_user(db_session, "ops", "platform_admin")
    db_session.add(
        Bot(
            bot_key="fs_bot",
            platform="feishu",
            name="飞书助手",
            created_by=ops.id,
            model="m",
            working_dir="/w",
            credentials_enc=encrypt_json(
                CIPHER, {"app_id": "cli_bound", "app_secret": "s"}, CREDENTIALS_AAD
            ),
        )
    )
    await db_session.commit()

    def sent(method: str, path: str) -> list[dict[str, Any]]:
        return [
            json.loads(c.content)
            for c in feishu.calls
            if c.method == method and c.url.path.endswith(path)
        ]

    menus = tmp_path / "menus.json"
    command = ("bots", "feishu-app-bot", "fs_bot", "--menus-file", str(menus))
    menus.write_text("[{", encoding="utf-8")
    code, _, err = await cli(*command, "--as", "ops")
    assert code == 1 and "不是合法 JSON" in err and sent("PATCH", "/ability") == []
    menu = {"menu_id": "docs", "name": "使用说明", "kind": "link", "pc_url": "https://example.com"}
    menus.write_text(json.dumps([menu]), encoding="utf-8")
    code, _, err = await cli(
        *command, "--get-started", "直接问我库存", "--menu-strategy", "2", "--as", "ops"
    )
    assert code == 0, err
    [body] = sent("PATCH", "/ability")
    # 给了菜单就要一并开启，否则设了也不显示；文字按应用自己的主语言写。
    assert body["bot"]["bot_menu_enable"] is True
    assert body["bot"]["bot_menu_display_strategy"] == 2
    [node] = body["bot"]["bot_menus"]
    assert (node["menu_id"], node["i18n_name"]) == ("docs", {"ja_jp": "使用说明"})
    assert node["redirect_link"]["pc_url"] == "https://example.com"
    welcome = [{"i18n_key": "ja_jp", "get_started_desc": "直接问我库存"}]
    assert body["bot"]["i18ns"] == welcome

    # 只改欢迎语：不碰已经设好的菜单。
    feishu.calls.clear()
    code, _, err = await cli(
        "bots", "feishu-app-bot", "fs_bot", "--get-started", "你好", "--language", "zh_cn",
        "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    [body] = sent("PATCH", "/ability")
    assert body["bot"]["i18ns"] == [{"i18n_key": "zh_cn", "get_started_desc": "你好"}]
    assert "bot_menu_enable" not in body["bot"] and "bot_menus" not in body["bot"]

    # 补内置指令：只加缺的，员工自己写的同名指令不动。
    code, out, err = await cli("bots", "feishu-command-defaults", "fs_bot", "--as", "ops")
    missing = [name for name, _, _ in manifest.DEFAULT_SLASH_COMMANDS if name != "new"]
    assert code == 0 and "、".join(f"/{name}" for name in missing) in out, err
    assert "/new" not in out
    assert [item["command"] for item in sent("POST", management.SLASH)] == missing
    assert not [c for c in feishu.calls if c.method in ("PUT", "DELETE")]


class _Driver:
    """代替运行时上的 AI：先吐出给定的内容，再按需要断掉。"""

    def __init__(self, *events: Any, broken: bool = False) -> None:
        self.events = events
        self.broken = broken

    async def chat_stream(self, request: Any, **kwargs: Any) -> Any:
        for event in self.events:
            yield event
        if self.broken:
            raise ConnectionError("runtime went away")

    async def aclose(self) -> None:
        pass


async def test_health_report_that_breaks_off_is_a_failure(cli, db_session, monkeypatch):
    bot, _, _ = await seed_bot(db_session)
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    creator.source = "sync"
    db_session.add(UserIdentity(user_id=creator.id, platform="wecom", platform_user_id="c1"))
    await db_session.commit()
    report = ("bots", "health-report", "sales_bot", "--as", "creator")
    tool = ToolUseStart("Bash", "t1")

    driver = _Driver(TextDelta("工作目录正常。"), broken=True)
    monkeypatch.setattr(health_report_routes, "make_client", lambda _: driver)
    code, out, err = await cli(*report)
    # 已经查到的先给看，但要说清楚没跑完，退出码不能是成功。
    assert code == 1 and "工作目录正常" in out
    assert "上方内容仅为部分结果" in err

    driver = _Driver(
        TextDelta("工作目录正常，"), tool, TextDelta("技能齐全。"), FinishEvent("stop")
    )
    code, out, err = await cli(*report)
    assert code == 0 and "工作目录正常，技能齐全。" in out and "[调用工具 Bash]" in err
    code, out, _ = await cli(*report, "--json")
    assert code == 0
    assert json.loads(out) == {"text": "工作目录正常，技能齐全。", "tools": ["Bash"]}

    # 别人正在检查同一位员工：说清楚原因，请他稍后再试。
    await db_session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"health-report:{bot.id}"},
    )
    code, out, err = await cli(*report)
    await db_session.rollback()
    assert code == 1 and "已有运行环境检查正在进行" in err


async def test_health_report_cut_off_on_the_way_is_a_failure(monkeypatch, tmp_path, capsys):
    """远程执行时中间的代理提前收了流：没有结束标记，就不能当成检查通过。"""
    monkeypatch.setenv(remote.CONFIG_ENV, str(tmp_path / "cfg"))
    monkeypatch.delenv(ACTOR_ENV, raising=False)
    remote.save(
        remote.Credentials(
            server="https://coreman.example.com",
            client_id="c1",
            access_token="at",
            refresh_token="rt",
            expires_at=time.time() + 3600,
        )
    )
    bot = {"id": str(uuid.uuid4()), "bot_key": "demo_bot", "name": "演示助手"}
    frames = [
        health_report_routes.event("start", {"report_id": "r1"}),
        health_report_routes.event("text", {"text": "工作目录正常。"}),
    ]

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/admin/bots":
            return httpx.Response(200, json={"code": 0, "data": {"items": [bot], "total": 1}})
        if request.url.path == f"/api/admin/bots/{bot['id']}":
            return httpx.Response(200, json={"code": 0, "data": bot})
        assert request.url.path == f"/api/admin/bots/{bot['id']}/health-report"
        return httpx.Response(200, text="".join(frames))

    def http(server: str, **kw: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url=server, transport=httpx.MockTransport(handle), **kw)

    monkeypatch.setattr(remote, "_http", http)
    command = ["bots", "health-report", "demo_bot"]
    assert await asyncio.to_thread(main, command) == 1
    out, err = capsys.readouterr()
    assert "工作目录正常。" in out and "只是部分结果" in err
    assert await asyncio.to_thread(main, [*command, "--json"]) == 1
    assert capsys.readouterr().out == ""

    frames.append(health_report_routes.event("done", {"report_id": "r1"}))
    assert await asyncio.to_thread(main, command) == 0
