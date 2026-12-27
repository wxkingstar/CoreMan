"""节点上的助理轮次直接对着真的平台接口跑：转录存得上、取得回，技能包下得到。

两边各自的用例都有自己写的地址；这里节点用自己的代码发请求，平台用自己的路由收，任何一边改了
地址、请求头或状态说法都会在这里对不上。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest
from sqlalchemy import select

from coreman.core.assistants import extensions, keys, sealed, transcripts
from coreman.core.chat import sessions
from coreman.core.crypto import Cipher
from coreman.core.db.models import AssistantSettings, AssistantTranscript, Skill, SkillSource
from runtime_daemon import transcripts as node_transcripts
from tests.api.test_assistant_extensions import clone, publish
from tests.api.test_runtime_nodes import enrollment
from tests.integration.assistant_helpers import MASTER_KEY, seed_assistant
from tests.unit.test_assistant_turns import Frames, Platform, fake_sandbox, make, request

EMPTY = {"version": 1, "skills": []}


@pytest.fixture(autouse=True)
def _master() -> Iterator[None]:
    sealed.use_master(Cipher(MASTER_KEY))
    keys.forget()
    sealed.forget()
    yield
    sealed.use_master(None)
    keys.forget()
    sealed.forget()


class Chat:
    """一位助理与它所在的节点：平台照常派轮，节点照常跑（只有沙箱里的驱动是替身）。"""

    def __init__(self, db_session, turns, bot, node_id, tmp_path) -> None:
        self.db, self.turns, self.bot = db_session, turns, bot
        self.node_id, self.tmp_path = node_id, tmp_path

    async def plan(self) -> transcripts.Plan:
        info = await sessions.get_or_create(
            self.db,
            bot_id=self.bot.id,
            session_key="oc_1",
            backend="claude",
            ttl_hours=72,
            speaker_user_id=None,
        )
        _, plan = await transcripts.prepare(
            self.db,
            bot=self.bot,
            node_id=self.node_id,
            info=info,
            session_key="oc_1",
            backend="claude",
            speaker_user_id=None,
        )
        await self.db.commit()
        return plan

    async def run(self, plan: transcripts.Plan, packet: dict | None = None) -> Frames:
        frames = Frames()
        body = request(self.tmp_path, transcript=plan.body(), assistant_extensions=packet or EMPTY)
        await self.turns.run("call-1", "claude", body, frames)
        return frames

    async def stored(self) -> tuple[uuid.UUID | None, int]:
        """库里这个会话的转录：还没了结的交接编号、大小。"""
        columns = (AssistantTranscript.pending_transfer, AssistantTranscript.size)
        return tuple((await self.db.execute(select(*columns))).one())


@pytest.fixture
async def chat(client, app, db_session, tmp_path):
    _, body, headers = await enrollment(client, db_session)
    bot, owner = await seed_assistant(db_session)
    db_session.add(AssistantSettings(bot_id=bot.id))
    await keys.ensure_key(db_session, sealed.master(), owner.id)
    await db_session.commit()
    turns = make(tmp_path, Platform())
    # 与守护进程一样：只带节点编号与令牌，不带管理台的登录。
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver", headers=headers
    ) as turns.daemon.http:
        yield Chat(db_session, turns, bot, uuid.UUID(body["node_id"]), tmp_path)


async def test_the_next_turn_continues_from_the_previous_transcript(chat, monkeypatch):
    seen: list = []
    fake_sandbox(chat.turns, monkeypatch, seen=seen)
    first = await chat.plan()
    assert first.restore is False
    frames = await chat.run(first)
    assert frames.events[0][2]["status_code"] == 200
    pending, size = await chat.stored()
    assert pending is None and size > 0
    # 下一条消息：平台让节点续，节点取回来的就是上一轮写下的那份。
    second = await chat.plan()
    assert second.restore is True
    await chat.run(second)
    assert [restored for _, restored in seen] == [False, b'{"turn":"new"}\n']
    assert (await chat.stored())[0] is None


async def test_a_refused_turn_keeps_the_previous_transcript(chat, monkeypatch):
    fake_sandbox(chat.turns, monkeypatch)
    await chat.run(await chat.plan())
    _, size = await chat.stored()
    chat.turns.ready["claude"] = False
    frames = await chat.run(await chat.plan())
    assert frames.events[0][2]["status_code"] == 503
    # 这一轮没跑：交接已了结，上一份原样留着，下一轮照样能续。
    assert await chat.stored() == (None, size)
    assert (await chat.plan()).restore is True


@pytest.mark.parametrize("status", ["empty", "too_large"])
async def test_a_turn_without_a_usable_transcript_is_settled(chat, monkeypatch, status):
    if status == "too_large":
        monkeypatch.setattr(node_transcripts, "MAX_BYTES", 8)
    else:
        monkeypatch.setattr(node_transcripts, "pack", lambda *_a: None)
    fake_sandbox(chat.turns, monkeypatch)
    plan = await chat.plan()
    frames = await chat.run(plan)
    assert frames.body().endswith(b"data: [DONE]\n\n")
    assert await chat.stored() == (None, 0)
    # 平台收下了，节点上不再留这一轮的目录。
    assert not any(chat.turns.turns_dir.iterdir())


async def test_published_skills_reach_the_turn(chat, client, db_session, monkeypatch):
    source = SkillSource(key="approved", label="global", git_url="https://example.com/approved.git")
    db_session.add(source)
    await db_session.flush()
    skill = Skill(name="demo", enabled=True, source_id=source.id)
    db_session.add(skill)
    await db_session.commit()
    monkeypatch.setattr(extensions, "clone_repository", clone)
    await publish(client, {"skill_id": str(skill.id), "revision": skill.revision})

    fake_sandbox(chat.turns, monkeypatch)
    launch = chat.turns._launch
    found: list[str] = []

    def spy(layout, *args):
        found.append((layout.root / "skills/demo/SKILL.md").read_text())
        return launch(layout, *args)

    monkeypatch.setattr(chat.turns, "_launch", spy)
    plan = await chat.plan()
    packet, _ = await extensions.prepare(
        db_session,
        bot_id=chat.bot.id,
        transfer=plan.transfer,
        task_id=42,
        unattended=False,
        withheld=False,
        personal=False,
    )
    await db_session.commit()
    assert [item["name"] for item in packet["skills"]] == ["demo"]
    frames = await chat.run(plan, packet)
    assert frames.events[0][2]["status_code"] == 200
    # 起驱动的时候技能已经在本轮目录里。
    assert len(found) == 1 and found[0].endswith("Usage")
