"""用命令行新建 AI 员工：带运行时、团队、提示词；扫码的各种结局；给现有飞书应用扫码补权限。"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, update

from coreman.admin_cli import bot_extras
from coreman.cli import main
from coreman.core.bots import workspace_transfer
from coreman.core.bots.secrets import CREDENTIALS_AAD, ENV_AAD, decrypt_json, encrypt_json
from coreman.core.db.models import Bot, FeishuAppRegistration, Team, WecomBotProvision
from coreman.core.feishu_apps import registration
from tests.api.test_admin_cli import add_user
from tests.api.test_feishu_app_registrations import CIPHER, URL
from tests.api.test_feishu_app_registrations import _fake as fake_feishu
from tests.api.test_wecom_bot_provisions import URL as WECOM_URL
from tests.api.test_wecom_bot_provisions import _bound
from tests.api.test_wecom_bot_provisions import _fake as fake_wecom
from tests.fakes.runtime_node import add_node_relay

MODEL = "claude-sonnet-5-6"


class Clock:
    """命令里的计时与等待：不真睡，把时间往前拨；每次等待时先让用例改好状态（`steps`）。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.waits: list[float] = []
        self.steps: list[Callable[[], Awaitable[None]]] = []
        self.loop = asyncio.get_running_loop()

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        assert len(self.waits) < 100, "一直在等，没有停下来"
        self.now += seconds
        if self.steps:
            # 命令跑在另一个线程的事件循环里，数据库会话属于用例这边的循环。
            step = asyncio.run_coroutine_threadsafe(self.steps.pop(0)(), self.loop)
            await asyncio.wrap_future(step)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Clock:
        monkeypatch.setattr(bot_extras, "asyncio", SimpleNamespace(sleep=self.sleep))
        monkeypatch.setattr(bot_extras, "time", SimpleNamespace(monotonic=lambda: self.now))
        return self


@pytest.fixture
async def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock().install(monkeypatch)


@pytest.fixture
def cli(api_settings, db_engine, capsys):  # type: ignore[no-untyped-def]
    """同 test_admin_cli：在另一个线程里跑命令，返回退出码与输出。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


def _create(key: str, platform: str, *extra: str) -> tuple[str, ...]:
    return (
        "bots", "create", key, "--platform", platform, "--name", "演示助手", "--model", MODEL,
        "--working-dir", f"/data/skills/{key}", *extra, "--as", "ops",
    )  # fmt: skip


async def test_create_with_runtime_team_and_prompt(cli, db_session, monkeypatch, tmp_path):
    await add_user(db_session, "ops", "platform_admin")
    team = Team(slug="sales", name_zh="销售部")
    db_session.add_all([team, Team(slug="other", name_zh="别的团队")])
    await add_node_relay(db_session, name="node-a")
    chosen = await add_node_relay(db_session, name="node-b")
    await db_session.commit()
    prepared: list[tuple[uuid.UUID, dict[str, Any]]] = []

    async def node(relay: Any, cipher: Any, operation: str, payload: Any = None) -> Any:
        if operation == "workspace-init":
            prepared.append((relay.id, payload))
        return {"success": True, "workspace_protocol": 1}

    monkeypatch.setattr(workspace_transfer, "call_agent", node)
    prompt = tmp_path / "prompt.md"
    prompt.write_text("你负责答复库存问题", encoding="utf-8")
    code, out, err = await cli(
        *_create(
            "demo_bot", "feishu", "--cred", "app_id=cli_demo", "--cred", "app_secret=s",
            "--runtime", "node-b", "--team", "销售部", "--prompt-file", str(prompt),
            "--env", "REGION=a=b", "--env", "LEVEL=2", "--disabled",
            "--description", "答复库存", "--welcome", "你好，问我库存", "--timeout", "7200",
            "--effort", "high", "--verbosity", "2", "--rich-cards", "off",
        )
    )  # fmt: skip
    assert code == 0 and "已新建 演示助手（demo_bot）" in out, err
    bot = await db_session.scalar(select(Bot).where(Bot.bot_key == "demo_bot"))
    assert bot is not None
    assert (bot.relay_server_id, bot.team_id) == (chosen.id, team.id)
    assert bot.system_prompt == "你负责答复库存问题" and bot.enabled is False
    assert (bot.description, bot.welcome_message) == ("答复库存", "你好，问我库存")
    assert (bot.sse_timeout_seconds, bot.effort_level) == (7200, "high")
    assert (bot.verbosity_level, bot.rich_cards) == (2, False)
    assert decrypt_json(CIPHER, bot.env_vars_enc, ENV_AAD) == {"REGION": "a=b", "LEVEL": "2"}
    # 分到运行时才会去准备工作目录，员工一建好就能干活。
    [(relay_id, payload)] = prepared
    assert relay_id == chosen.id and payload["working_dir"] == "/data/skills/demo_bot"
    assert bot.workspace_state == "ready"

    # 名字写错时不建，免得建出一个没有运行时或没有团队的员工。
    for wrong in (("--runtime", "node-x"), ("--team", "不存在"), ("--env", "没有等号")):
        code, _, err = await cli(*_create("other_bot", "feishu", "--cred", "app_id=x", *wrong))
        assert code == 1 and wrong[1] in err, wrong
    assert list(await db_session.scalars(select(Bot.bot_key))) == ["demo_bot"]


async def test_create_from_a_finished_feishu_scan(cli, db_session, monkeypatch):
    fake = fake_feishu(monkeypatch)
    await add_user(db_session, "ops", "platform_admin")
    code, out, err = await cli(
        "bots", "feishu-scan-start", "--name", "演示助手", "--description", "答复库存问题",
        "--json", "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    scan_id = json.loads(out)["id"]
    assert (fake.begins[0]["name"], fake.begins[0]["desc"]) == ("演示助手", "答复库存问题")
    fake.results.append(registration.Poll("succeeded", "cli_ready", "app-secret", "ou_x"))
    code, out, _ = await cli("bots", "feishu-scan-status", scan_id, "--as", "ops")
    assert code == 0 and "succeeded" in out and "cli_ready" in out

    # 平台写错：提示清楚，扫好的应用还留着能用。
    code, _, err = await cli(*_create("demo_bot", "wecom", "--registration", scan_id))
    assert code == 1 and "--registration 只用于飞书" in err
    code, _, err = await cli(*_create("demo_bot", "feishu", "--provision", scan_id))
    assert code == 1 and "--provision 只用于企业微信" in err
    assert await db_session.scalar(select(Bot)) is None

    code, out, err = await cli(*_create("demo_bot", "feishu", "--registration", scan_id))
    assert code == 0 and "已新建 演示助手（demo_bot）" in out, err
    bot = await db_session.scalar(select(Bot))
    row = await db_session.get(FeishuAppRegistration, uuid.UUID(scan_id), populate_existing=True)
    assert bot is not None and row is not None
    assert (row.status, row.bot_id) == ("consumed", bot.id)
    assert bot.enabled is True  # 没写 --disabled，建好就能用
    assert decrypt_json(CIPHER, bot.credentials_enc, CREDENTIALS_AAD) == {
        "app_id": "cli_ready",
        "app_secret": "app-secret",
    }
    assert len(fake.begins) == 1  # 用的就是这次扫好的，没有再扫一次


async def test_nobody_scans_in_time_so_the_link_is_cancelled(cli, db_session, monkeypatch, clock):
    fake_feishu(monkeypatch)
    await add_user(db_session, "ops", "platform_admin")
    code, out, err = await cli(*_create("demo_bot", "feishu", "--scan", "--wait", "5"))
    assert code == 1 and URL in out and "等待扫码超时" in err
    # 等够了用户给的时间才放弃。
    assert 5 <= sum(clock.waits) < 10
    row = await db_session.scalar(select(FeishuAppRegistration))
    assert row is not None and row.status == "cancelled" and str(row.id) in err
    assert await db_session.scalar(select(Bot)) is None


async def test_nobody_scans_the_wecom_code_in_time(cli, db_session, monkeypatch, clock):
    fake_wecom(monkeypatch)
    await add_user(db_session, "ops", "platform_admin")
    code, _, err = await cli(*_create("demo_bot", "wecom", "--scan", "--wait", "5"))
    assert code == 1 and "等待扫码超时" in err
    row = await db_session.scalar(select(WecomBotProvision))
    assert row is not None and row.status == "cancelled" and str(row.id) in err
    assert await db_session.scalar(select(Bot)) is None


async def test_refused_scan_stops_with_the_reason(cli, db_session, monkeypatch, clock):
    fake = fake_feishu(monkeypatch)
    await add_user(db_session, "ops", "platform_admin")
    fake.results.append(registration.Poll("denied"))
    code, _, err = await cli(*_create("demo_bot", "feishu", "--scan"))
    assert code == 1 and "扫码没有完成：denied" in err
    assert await db_session.scalar(select(Bot)) is None


async def test_scan_reuses_the_unused_app_unless_told_not_to(cli, db_session, monkeypatch, clock):
    fake = fake_feishu(monkeypatch)
    await add_user(db_session, "ops", "platform_admin")

    async def scanned_before(app_id: str) -> str:
        """之前扫码建好、还没被员工用掉的应用。"""
        code, out, err = await cli(
            "bots", "feishu-scan-start", "--no-reuse", "--json", "--as", "ops"
        )
        assert code == 0, err
        fake.results.append(registration.Poll("succeeded", app_id, "s", ""))
        scan_id: str = json.loads(out)["id"]
        assert (await cli("bots", "feishu-scan-status", scan_id, "--as", "ops"))[0] == 0
        return scan_id

    async def app_of(key: str) -> str:
        bot = await db_session.scalar(select(Bot).where(Bot.bot_key == key))
        assert bot is not None
        return str(decrypt_json(CIPHER, bot.credentials_enc, CREDENTIALS_AAD)["app_id"])

    await scanned_before("cli_left")
    code, out, err = await cli(*_create("first_bot", "feishu", "--scan"))
    assert code == 0 and "复用之前扫码建好、还没用掉的应用 cli_left" in out, err
    assert await app_of("first_bot") == "cli_left" and len(fake.begins) == 1
    assert clock.waits == []

    await scanned_before("cli_spare")
    fake.results.append(registration.Poll("succeeded", "cli_fresh", "s", ""))
    code, out, err = await cli(*_create("second_bot", "feishu", "--scan", "--no-reuse"))
    assert code == 0 and "复用" not in out and URL in out, err
    assert await app_of("second_bot") == "cli_fresh" and len(fake.begins) == 3


async def test_create_a_wecom_bot_by_scanning(cli, db_session, monkeypatch, clock, wecom_verified):
    fake = fake_wecom(monkeypatch)
    await add_user(db_session, "ops", "platform_admin")

    async def due() -> None:
        # 三秒过去了：到了再问一次企业微信的时候。
        await db_session.execute(update(WecomBotProvision).values(next_poll_at=None))
        await db_session.commit()

    async def scanned() -> None:
        fake.results.append(_bound("aib-demo", "bot-secret-value"))
        await due()

    clock.steps = [due, scanned]
    code, out, err = await cli(*_create("demo_bot", "wecom", "--scan"))
    assert code == 0 and "已新建 演示助手（demo_bot）" in out, err
    assert WECOM_URL.format(fake.generated[0]) in out and "bot-secret-value" not in out
    assert len(clock.waits) == 2 and wecom_verified == [("aib-demo", "bot-secret-value")]
    bot = await db_session.scalar(select(Bot))
    row = await db_session.scalar(select(WecomBotProvision))
    assert bot is not None and row is not None
    assert decrypt_json(CIPHER, bot.credentials_enc, CREDENTIALS_AAD) == {
        "bot_id": "aib-demo",
        "secret": "bot-secret-value",
    }
    assert (row.status, row.bot_id) == ("consumed", bot.id)
    # 已经用掉的会话取消不了，照实说，不谎报「已取消」。
    code, out, _ = await cli("bots", "wecom-scan-cancel", str(row.id), "--as", "ops")
    assert code == 0 and "已是 consumed 状态" in out and "已取消" not in out


async def test_wecom_scan_sessions_can_be_started_checked_and_cancelled(
    cli, db_session, monkeypatch
):
    fake = fake_wecom(monkeypatch)
    await add_user(db_session, "ops", "platform_admin")

    async def start(*extra: str) -> dict[str, Any]:
        code, out, err = await cli("bots", "wecom-scan-start", *extra, "--json", "--as", "ops")
        assert code == 0, err
        data: dict[str, Any] = json.loads(out)
        return data

    async def status(scan_id: str) -> str:
        code, out, err = await cli("bots", "wecom-scan-status", scan_id, "--as", "ops")
        assert code == 0, err
        return str(out)

    code, out, err = await cli("bots", "wecom-scan-start", "--as", "ops")
    assert code == 0 and WECOM_URL.format(fake.generated[0]) in out, err
    row = await db_session.scalar(select(WecomBotProvision))
    assert row is not None and "pending" in await status(str(row.id))
    code, out, _ = await cli("bots", "wecom-scan-cancel", str(row.id), "--as", "ops")
    assert code == 0 and f"已取消扫码会话 {row.id}" in out
    assert "cancelled" in await status(str(row.id))

    # 扫好了还没用的：默认接着用它，--no-reuse 才重新扫；建员工时用掉它。
    done = await start()
    fake.results.append(_bound("aib-left"))
    await db_session.execute(update(WecomBotProvision).values(next_poll_at=None))
    await db_session.commit()
    assert "aib-left" in await status(done["id"])
    assert (await start())["id"] == done["id"]
    assert (await start("--no-reuse"))["id"] != done["id"]
    code, out, err = await cli(*_create("demo_bot", "wecom", "--provision", done["id"]))
    assert code == 0 and "已新建" in out, err
    bot = await db_session.scalar(select(Bot))
    assert bot is not None
    assert decrypt_json(CIPHER, bot.credentials_enc, CREDENTIALS_AAD)["bot_id"] == "aib-left"


async def test_scan_adds_permissions_to_the_bots_own_app(cli, db_session, monkeypatch, clock):
    fake = fake_feishu(monkeypatch)
    ops = await add_user(db_session, "ops", "platform_admin")
    bot = Bot(
        bot_key="fs_bot",
        platform="feishu",
        name="飞书助手",
        created_by=ops.id,
        model="m",
        working_dir="/w",
        credentials_enc=encrypt_json(
            CIPHER, {"app_id": "cli_bound", "app_secret": "old"}, CREDENTIALS_AAD
        ),
    )
    db_session.add(bot)
    await db_session.commit()

    async def last() -> FeishuAppRegistration:
        row = await db_session.scalar(
            select(FeishuAppRegistration)
            .order_by(FeishuAppRegistration.created_at.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        assert row is not None
        return row

    fake.results.append(registration.Poll("succeeded", "cli_bound", "rotated", "ou"))
    code, out, err = await cli("bots", "feishu-app-scan", "fs_bot", "--observe", "--as", "ops")
    assert code == 0 and URL in out and "已补齐 飞书助手 的飞书应用权限" in out, err
    # 补的是员工现在用的那个应用，不是另建一个。
    begun = fake.begins[-1]
    assert (begun["app_id"], begun["observe"], begun["visibility"]) == ("cli_bound", True, False)
    row = await last()
    assert (row.purpose, row.bot_id, row.status) == ("update", bot.id, "consumed")
    await db_session.refresh(bot)
    assert decrypt_json(CIPHER, bot.credentials_enc, CREDENTIALS_AAD) == {
        "app_id": "cli_bound",
        "app_secret": "rotated",
    }

    code, _, err = await cli(
        "bots", "feishu-app-scan", "fs_bot", "--visibility", "--wait", "0", "--as", "ops"
    )
    assert code == 1 and "等待扫码超时" in err
    assert (fake.begins[-1]["observe"], fake.begins[-1]["visibility"]) == (False, True)
    assert (await last()).status == "cancelled"
