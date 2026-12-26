"""只在服务器上跑的运维命令（`python -m coreman.cli …`）：不加 --apply 只看不动，失败要退出非零。

都经命令入口跑，库、事务和参数传递都是真的，只有飞书、企业微信、GitHub、Git 和模型是假的。
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable, Coroutine, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.cli import main
from coreman.core.assistants import keys
from coreman.core.bots import rules_backup
from coreman.core.bots.secrets import CREDENTIALS_AAD, encrypt_json
from coreman.core.config import reset_settings_cache
from coreman.core.contacts import runner as contact_runner
from coreman.core.contacts.types import Directory
from coreman.core.crypto import Cipher, key_id_of
from coreman.core.db.models import (
    AssistantKey,
    Bot,
    ContactSyncRun,
    KnowledgeRun,
    Setting,
    Skill,
    SkillSource,
    User,
    UserIdentity,
)
from coreman.core.db.models.cloud_proxy import CloudPendingApproval
from coreman.core.db.session import make_session_factory
from coreman.core.feishu_cards import preview
from coreman.core.feishu_cards.samples import SAMPLES
from coreman.core.kb import runner as kb_runner
from coreman.core.wecom_personal import gateway
from tests.api.test_catalog_sync import make_catalog
from tests.api.test_tower_callback import pending_chat, resumes
from tests.integration import test_kb_runner, test_rules_backup
from tests.integration.assistant_helpers import seed_assistant
from tests.integration.test_contact_sync_schedule import _app, _directory
from tests.integration.test_kb_runner import Model, model, node  # noqa: F401
from tests.integration.test_rules_backup import FakeGitHub, agent  # noqa: F401
from tests.integration.worker_helpers import MASTER

pytestmark = pytest.mark.usefixtures("runtime_settings", "db_engine")

Cli = Callable[..., Coroutine[Any, Any, tuple[int, str, str]]]


@pytest.fixture
def cli(capsys: pytest.CaptureFixture[str]) -> Cli:
    """命令入口自己开事件循环，放到线程里跑；返回退出码、标准输出和标准错误。"""

    async def run(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        code = await asyncio.to_thread(main, list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return run


@pytest.fixture
def setenv(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    def apply(**values: str) -> None:
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        reset_settings_cache()

    return apply


@pytest.fixture
def web() -> Iterator[respx.MockRouter]:
    """没登记的外部地址一律报错，不会真的发出去。"""
    with respx.mock(assert_all_called=False) as router:
        yield router


async def setting(session: AsyncSession, key: str) -> Any:
    row = await session.get(Setting, key, populate_existing=True)
    return row.value if row else None


# ---- skills sync ----

CATALOG_URL = "https://git.example.com/demo/tools.git"
# 假 git：clone 时把准备好的目录复制过去；没准备就像真的那样报错退出。
FAKE_GIT = """#!/bin/sh
for target; do :; done
if [ -z "$DEMO_REPO" ]; then echo "fatal: The requested URL returned error: 403" >&2; exit 128; fi
cp -R "$DEMO_REPO" "$target"
"""


@pytest.fixture
def git(tmp_path: Path, setenv: Callable[..., None]) -> Callable[[Path | None], None]:
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "git").write_text(FAKE_GIT, encoding="utf-8")
    (folder / "git").chmod(0o755)

    def serve(repo: Path | None) -> None:
        setenv(PATH=f"{folder}:/usr/bin:/bin", DEMO_REPO=str(repo or ""))

    return serve


async def test_skills_sync_saves_what_it_reports(
    cli: Cli, git: Callable[[Path | None], None], db_session: AsyncSession, tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    make_catalog(repo)

    async def names() -> list[str]:
        return list(await db_session.scalars(select(Skill.name)))

    command = ("skills", "sync", CATALOG_URL, "--source", "tools")
    git(repo)
    code, out, err = await cli(*command)
    assert code == 1 and "来源未登记" in err and out == ""

    db_session.add(SkillSource(key="tools", label="Tools", git_url=CATALOG_URL))
    await db_session.commit()
    # 仓库读不到：说明原因，不是一屏堆栈。
    git(None)
    code, out, err = await cli(*command)
    assert code == 1 and "403" in err and "Traceback" not in err and out == ""
    assert await names() == []

    git(repo)
    code, out, err = await cli(*command)
    assert code == 0, err
    assert json.loads(out) == {"created": 1, "updated": 0, "unchanged": 0, "skipped": 0}
    assert await names() == ["query"]


# ---- wecom-bots audit ----


async def test_wecom_audit_names_exactly_the_bots_with_data_access(
    cli: Cli, db_session: AsyncSession, web: respx.MockRouter
) -> None:
    owner = User(login_name="owner", display_name="Owner")
    db_session.add(owner)
    await db_session.flush()

    def add(name: str, credentials: dict[str, str], **values: Any) -> None:
        fields = {"platform": "wecom", **values}
        db_session.add(
            Bot(
                bot_key=name,
                name=name,
                created_by=owner.id,
                model="m",
                working_dir=f"/d/{name}",
                credentials_enc=encrypt_json(Cipher(MASTER), credentials, CREDENTIALS_AAD),
                **fields,
            )
        )

    # 「没授权」有三个错误码：授权失效、从没授权、授权过期。
    no_access = {"c-no-access-1": 850001, "c-no-access-2": 850002, "c-no-access-3": 850003}
    # 名字决定检查顺序：前面每一种失败都不能耽误后面的。
    add("a-missing", {"bot_id": "a-missing"})
    for name in ("b-refused", *no_access, "d-unknown", "e-access"):
        add(name, {"bot_id": name, "secret": "s"})
    # 停用的机器人凭证照样有效，也要查。
    add("f-disabled", {"bot_id": "f-disabled", "secret": "s"}, enabled=False)
    add("g-feishu", {"app_id": "cli_demo", "app_secret": "s"}, platform="feishu")
    await db_session.commit()

    def token(request: httpx.Request) -> httpx.Response:
        bot_id = json.loads(request.content)["bot_id"]
        if bot_id == "b-refused":
            return httpx.Response(200, json={"errcode": 40001, "errmsg": "bad"})
        return httpx.Response(200, json={"errcode": 0, "token": bot_id})

    def answer(result: Any = None, *, error: int = 0) -> httpx.Response:
        inner = {"error": {"code": error, "message": "no"}} if error else {"result": result}
        return httpx.Response(200, json={"errcode": 0, "results_json": json.dumps(inner)})

    def bot_of(request: httpx.Request) -> str:
        return request.headers["Authorization"].removeprefix("Bearer ")

    def whoami(request: httpx.Request) -> httpx.Response:
        bot = f"机器人身份：\n名字：x\nID：{bot_of(request)}"
        text = f"{bot}\n授权真人用户身份：\n名字：张三\nID：u1"
        return answer(json.dumps({"extra_identity_context": text}))

    def search(request: httpx.Request) -> httpx.Response:
        # 别的业务错误说明不了有没有权限。
        errors = {**no_access, "d-unknown": 45009}
        return answer("{}", error=errors.get(bot_of(request), 0))

    web.post(gateway.AUTH_URL).mock(side_effect=token)
    web.post(f"{gateway.BASE_URL}/identity/whoami").mock(side_effect=whoami)
    web.post(f"{gateway.BASE_URL}/contact/users/search").mock(side_effect=search)

    code, out, err = await cli("wecom-bots", "audit")

    assert code == 0, err
    rows = json.loads(out)
    findings = [(r["bot"], r.get("data_access"), r.get("error")) for r in rows]
    assert findings == [
        ("a-missing", None, "missing_credentials"),
        ("b-refused", None, "credentials_rejected"),
        *((name, False, None) for name in no_access),
        ("d-unknown", None, "wecom_error"),
        ("e-access", True, None),
        ("f-disabled", True, None),
    ]
    assert rows[-2]["represents"] == "张三" and rows[-1]["enabled"] is False
    summary = err.strip().splitlines()[-1]
    assert "2 个机器人" in summary and "e-access" in summary and "f-disabled" in summary
    assert not any(name in summary for name in ("a-missing", "b-refused", "c-no", "d-unknown"))


# ---- rules-backup ----


async def test_rules_backup_pushes_only_with_apply(
    cli: Cli,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    web: respx.MockRouter,
    setenv: Callable[..., None],
    agent: Any,  # noqa: F811
) -> None:
    await test_rules_backup.seed(db_engine)
    github = FakeGitHub({})
    route = web.route(host="api.github.com").mock(side_effect=github.handler)
    for missing in (
        {"RULES_BACKUP_REPO": "acme/rules"},
        {"RULES_BACKUP_REPO": "", "RULES_BACKUP_TOKEN": "secret-token"},
    ):
        setenv(**missing)
        code, _, err = await cli("rules-backup", "--apply")
        assert code == 1 and "RULES_BACKUP_REPO" in err and "RULES_BACKUP_TOKEN" in err
    assert not route.called

    setenv(RULES_BACKUP_REPO="acme/rules", RULES_BACKUP_TOKEN="secret-token")
    code, out, err = await cli("rules-backup")
    assert code == 0, err
    planned = json.loads(out)
    # 只看：列出会改哪些，仓库里什么都没多，也不算跑过一轮。
    assert planned["changed_files"] > 0 and planned["bots"]["alpha"]["status"] == "updated"
    assert planned["commit"] is None and github.trees == [] and github.commits == []
    assert await setting(db_session, rules_backup.STATE_KEY) is None

    code, out, err = await cli("rules-backup", "--apply")
    assert code == 0, err
    report = json.loads(out)
    assert report["commit"] == "c1" and len(github.commits) == 1
    # 记下这一轮，当天的自动备份才不会再来一次。
    assert await setting(db_session, rules_backup.STATE_KEY) == report

    route.mock(return_value=httpx.Response(401, json={}))
    code, out, err = await cli("rules-backup", "--apply")
    assert code == 1 and "HTTP 401" in err and out == ""
    assert await setting(db_session, rules_backup.STATE_KEY) == report


# ---- tower reconcile ----


async def test_tower_reconcile_applies_missed_decisions(
    cli: Cli, db_session: AsyncSession, web: respx.MockRouter, setenv: Callable[..., None]
) -> None:
    await pending_chat(db_session)
    # 只配了一半也不去请求。
    for url, key in (("https://tower.example.com", ""), ("", "sender-key")):
        setenv(TOWER_URL=url, TOWER_SENDER_KEY=key)
        code, _, err = await cli("tower", "reconcile")
        assert code == 1 and "TOWER_URL" in err and "TOWER_SENDER_KEY" in err
    setenv(TOWER_URL="https://tower.example.com", TOWER_SENDER_KEY="sender-key")
    missed = {
        "approval_id": "apv-1",
        "external_id": "cm-1-aa",
        "status": "approved",
        "decided_at": "2026-10-16T10:00:00Z",
    }
    route = web.get("https://tower.example.com/v1/approvals").respond(500, json={})
    # 服务端报错：原因说清楚，决定留到下次再补。
    code, out, err = await cli("tower", "reconcile")
    assert code == 1 and "HTTP 500" in err and out == ""

    route.mock(return_value=httpx.Response(200, json={"items": [missed], "next_cursor": "c1"}))
    code, out, err = await cli("tower", "reconcile")
    assert code == 0, err
    assert json.loads(out) == {"pages": 1, "seen": 1, "matched": 1, "failed": 0}
    assert route.calls.last.request.headers["X-API-Key"] == "sender-key"
    row = await db_session.get(CloudPendingApproval, "cm-1-aa", populate_existing=True)
    assert row is not None and row.status == "approved"
    # 等批准的那件事接着做了。
    assert len(await resumes(db_session)) == 1


# ---- knowledge run ----


async def test_knowledge_run_previews_unless_applied(
    cli: Cli,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    model: Model,  # noqa: F811
) -> None:
    await test_kb_runner.seed(db_engine)

    async def runs() -> list[tuple[str, int]]:
        rows = await db_session.execute(select(KnowledgeRun.mode, KnowledgeRun.batches))
        return [(mode, batches) for mode, batches in rows.all()]

    code, out, err = await cli("knowledge", "run", "--limit", "2")
    assert code == 0, err
    planned = json.loads(out)
    assert planned["preview"] is True and planned["sources"]
    assert planned["mode"] == "daily" and planned["batch_limit"] == 2
    code, out, err = await cli("knowledge", "run", "--cold-start")
    assert code == 0 and json.loads(out)["mode"] == "cold_start", err
    # 只列会读什么：不叫模型、不留运行记录，也不清空进度。
    assert model.calls == [] and await runs() == []
    assert await setting(db_session, kb_runner.COLD_KEY) is None

    code, out, err = await cli("knowledge", "run", "--limit", "2", "--apply")
    assert code == 0, err
    report = json.loads(out)
    assert report["status"] == "ok" and "preview" not in report
    assert model.calls and await runs() == [("daily", 2)]


# ---- feishu-cards preview ----

FEISHU = "https://open.feishu.cn/open-apis"


@pytest.fixture
async def feishu(
    db_session: AsyncSession, web: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    """一个能发卡片的飞书员工、一位接收人，加上记请求的假飞书。"""

    async def no_wait(_seconds: float) -> None:
        return None

    # 每发一张会停一下照顾飞书限频，测试不用等。
    monkeypatch.setattr(preview, "asyncio", SimpleNamespace(sleep=no_wait))
    owner = User(login_name="alice", display_name="Alice")
    db_session.add(owner)
    await db_session.flush()
    secret = encrypt_json(
        Cipher(MASTER), {"app_id": "cli_demo", "app_secret": "s"}, CREDENTIALS_AAD
    )
    db_session.add_all(
        [
            UserIdentity(user_id=owner.id, platform="feishu", platform_user_id="fs_alice"),
            Bot(
                bot_key="demo_bot",
                name="demo-bot",
                platform="feishu",
                created_by=owner.id,
                model="m",
                working_dir="/d",
                credentials_enc=secret,
            ),
        ]
    )
    await db_session.commit()
    web.post(f"{FEISHU}/auth/v3/tenant_access_token/internal").respond(
        json={"code": 0, "tenant_access_token": "t", "expire": 7200}
    )
    cards = web.post(f"{FEISHU}/cardkit/v1/cards").respond(
        json={"code": 0, "data": {"card_id": "card_1"}}
    )
    messages = web.post(f"{FEISHU}/im/v1/messages").respond(json={"code": 0, "data": {}})
    return SimpleNamespace(cards=cards, messages=messages, owner_id=owner.id, secret=secret)


async def test_feishu_preview_sends_only_with_apply(
    cli: Cli, feishu: SimpleNamespace, tmp_path: Path
) -> None:
    cards, messages = feishu.cards, feishu.messages
    reply = tmp_path / "reply.md"
    reply.write_text("一段**回复**", encoding="utf-8")
    command = ("feishu-cards", "preview", "--to", "alice")

    code, _, err = await cli(*command, "--sample", "nope", "--apply")
    assert code == 2 and "nope" in err and all(name in err for name in SAMPLES)
    assert not cards.called

    code, out, err = await cli(*command, "--file", str(reply))
    assert code == 0, err
    assert "没有发送" in out
    assert "一段**回复**" in json.loads(cards.calls.last.request.content)["data"]
    assert cards.call_count == 1 and not messages.called

    code, _, err = await cli(*command, "--file", str(reply), "--apply")
    assert code == 0, err
    assert messages.call_count == 1
    assert json.loads(messages.calls.last.request.content)["receive_id"] == "fs_alice"

    messages.respond(json={"code": 230013, "msg": "not in scope"})
    code, out, _ = await cli(*command, "--file", str(reply), "--apply")
    assert code == 1 and "not in scope" in out
    code, _, err = await cli("feishu-cards", "preview", "--to", "nobody", "--apply")
    assert code == 1 and "--to" in err


async def test_feishu_preview_uses_the_chosen_sample_and_bot(
    cli: Cli,
    db_session: AsyncSession,
    web: respx.MockRouter,
    feishu: SimpleNamespace,
    tmp_path: Path,
) -> None:
    web.post(f"{FEISHU}/im/v1/images").respond(json={"code": 0, "data": {"image_key": "img_1"}})
    command = ("feishu-cards", "preview", "--to", "alice")

    def shown(out: str) -> list[str]:
        return [name for name in SAMPLES if f"[{name}]" in out]

    code, out, err = await cli(*command)
    assert code == 0, err
    assert shown(out) == list(SAMPLES)
    chosen = list(SAMPLES)[1]
    code, out, err = await cli(*command, "--sample", chosen)
    assert code == 0, err
    assert shown(out) == [chosen]

    # 内容里点到的人换成他的飞书编号，和线上回复一样。
    people = tmp_path / "people.md"
    people.write_text('```card:people\n{"users": ["alice"]}\n```\n', encoding="utf-8")
    code, _, err = await cli(*command, "--file", str(people))
    assert code == 0, err
    card = json.loads(json.loads(feishu.cards.calls.last.request.content)["data"])
    assert '"id": "fs_alice"' in json.dumps(card)

    db_session.add(
        Bot(
            bot_key="other_bot",
            name="other-bot",
            platform="feishu",
            created_by=feishu.owner_id,
            model="m",
            working_dir="/d/other",
            credentials_enc=feishu.secret,
        )
    )
    await db_session.commit()
    # 有两个飞书员工时不替人挑。
    code, _, err = await cli(*command, "--sample", chosen, "--apply")
    assert code == 1 and "demo_bot" in err and "other_bot" in err
    code, out, err = await cli(*command, "--sample", chosen, "--bot", "other_bot")
    assert code == 0, err
    assert "other-bot" in out and "demo-bot" not in out
    assert not feishu.messages.called


async def test_feishu_preview_streams_like_production(
    cli: Cli, web: respx.MockRouter, feishu: SimpleNamespace, tmp_path: Path
) -> None:
    card = f"{FEISHU}/cardkit/v1/cards/card_1"
    web.put(url__startswith=f"{card}/elements/").respond(json={"code": 0, "data": {}})
    web.post(f"{card}/batch_update").respond(json={"code": 0, "data": {}})
    settings = web.patch(f"{card}/settings").respond(json={"code": 0, "data": {}})
    final = web.put(card).respond(json={"code": 0, "data": {}})
    reply = tmp_path / "reply.md"
    reply.write_text("一段**回复**", encoding="utf-8")

    code, _, err = await cli(
        *("feishu-cards", "preview", "--to", "alice", "--file", str(reply), "--stream", "--apply")
    )
    assert code == 0, err
    # 只发一条消息：先开着流式发出去，写完关掉流式，再整卡换成最终的样子。
    assert feishu.messages.call_count == 1 and settings.call_count == 1
    first = json.loads(json.loads(feishu.cards.calls.last.request.content)["data"])
    assert first["config"]["streaming_mode"] is True
    closed = json.loads(json.loads(settings.calls.last.request.content)["settings"])
    assert closed["config"]["streaming_mode"] is False
    assert "一段**回复**" in json.loads(final.calls.last.request.content)["card"]["data"]


# ---- contact-sync ----


async def test_contact_sync_prints_only_the_result_and_fails_loudly(
    cli: Cli,
    db_engine: AsyncEngine,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    setenv: Callable[..., None],
) -> None:
    directory = _directory("feishu", "demo-user")

    async def fetch(_client: object) -> Directory:
        return directory

    monkeypatch.setattr(contact_runner, "fetch_feishu_directory", fetch)
    setenv(LOG_LEVEL="INFO")
    app = await _app(make_session_factory(db_engine), "directory", "feishu")

    code, out, err = await cli("contact-sync")
    assert code == 0, err
    # 标准输出整段就是结果，脚本可以直接解析；日志都在标准错误。
    assert json.loads(out)["status"] == "success"
    assert '"event"' in err

    directory = Directory("feishu", [], [])
    code, out, _ = await cli("contact-sync")
    assert code == 1 and json.loads(out)["status"] == "aborted"

    db_session.add(
        ContactSyncRun(platform_app_id=app.id, status="running", started_at=datetime.now(UTC))
    )
    await db_session.commit()
    code, out, err = await cli("contact-sync")
    assert code == 1 and out == "" and "同步" in err and "Traceback" not in err
    assert await db_session.scalar(select(func.count()).select_from(ContactSyncRun)) == 3


# ---- assistant-keys rewrap ----


@pytest.fixture
def _no_cached_keys() -> Iterator[None]:
    keys.forget()
    yield
    keys.forget()


@pytest.mark.usefixtures("_no_cached_keys")
async def test_key_rewrap_only_counts_unless_applied(
    cli: Cli, db_session: AsyncSession, setenv: Callable[..., None]
) -> None:
    old = b"\x05" * 32
    _, owner = await seed_assistant(db_session)
    await keys.ensure_key(db_session, Cipher(old, key_id="k0"), owner.id)
    await db_session.commit()
    setenv(MASTER_KEYS_PREVIOUS="k0:" + base64.b64encode(old).decode())

    async def wrapped_by() -> str | None:
        stmt = select(AssistantKey.dek_enc).execution_options(populate_existing=True)
        return key_id_of(await db_session.scalar(stmt) or "")

    code, out, err = await cli("assistant-keys", "rewrap")
    assert code == 0, err
    assert json.loads(out) == {"current": 0, "stale": 1} and await wrapped_by() == "k0"
    code, out, err = await cli("assistant-keys", "rewrap", "--apply")
    assert code == 0, err
    assert json.loads(out) == {"current": 0, "rewrapped": 1} and await wrapped_by() == "k1"
