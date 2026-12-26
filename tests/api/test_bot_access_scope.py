"""管一位员工，就只碰得到这一位：别的员工、别人的个人助理照旧进不去。"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import Bot, BotAllowedUser, BotMember, CronJob, Task, UserIdentity
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as
from tests.integration.assistant_helpers import seed_assistant, seed_standard
from tests.integration.worker_helpers import seed_bot

BOTS = "/api/admin/bots"
CRON = "/api/admin/cron-jobs"


def _calls(bot_id: uuid.UUID, job_id: int, user_id: uuid.UUID) -> list[tuple[str, str, Any]]:
    base = f"{BOTS}/{bot_id}"
    job = {"bot_id": str(bot_id), "name": "日报", "prompt": "写日报", "enabled": False}
    return [
        ("GET", f"{base}/workspace/git/status", None),
        ("GET", f"{base}/workspace/git/diff?path=AGENTS.md", None),
        ("POST", f"{base}/workspace/initialize", None),
        ("GET", f"{base}/switch-jobs/{job_id}", None),
        ("POST", f"{base}/switch-jobs/{job_id}/cancel", None),
        ("PUT", f"{base}/allowed-users", {"user_ids": [str(user_id)]}),
        (
            "POST",
            f"{base}/workspace/switch-preview",
            {"relay_server_id": "00000000-0000-0000-0000-000000000000"},
        ),
        ("GET", f"{CRON}/notification-chats?bot_id={bot_id}", None),
        ("POST", CRON, job | {"cron_expression": "0 9 * * *"}),
    ]


async def test_collaborator_of_one_employee_cannot_manage_another(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    others, _, _ = await seed_bot(db_session)
    mine = await seed_standard(db_session)
    helper = await login_as(client, db_session)
    db_session.add(BotMember(bot_id=mine.id, user_id=helper.id))
    # 两边平台的身份都绑了：被拒只能是因为不管那位员工。
    db_session.add_all(
        UserIdentity(user_id=helper.id, platform=platform, platform_user_id="helper")
        for platform in (others.platform, mine.platform)
    )
    jobs = [Task(kind="relay_switch", bot_id=bot.id, payload={}) for bot in (others, mine)]
    db_session.add_all(jobs)
    await db_session.commit()

    for method, path, body in _calls(others.id, jobs[0].id, helper.id):
        refused = await client.request(method, path, json=body)
        assert refused.status_code == 403, f"{method} {path} {refused.text}"
    await db_session.refresh(jobs[0])
    assert jobs[0].status == "queued"
    assert await db_session.scalar(select(BotAllowedUser.user_id)) is None
    assert await db_session.scalar(select(CronJob.id)) is None

    # 同样的请求换成自己管的员工就过得了权限这一关（没配运行时的会停在后面的检查上）。
    for method, path, body in _calls(mine.id, jobs[1].id, helper.id):
        passed = await client.request(method, path, json=body)
        assert passed.status_code in (200, 201, 409, 422), f"{method} {path} {passed.text}"
    await db_session.refresh(jobs[1])
    assert jobs[1].status == "cancelled"
    assert await db_session.scalar(select(BotAllowedUser.bot_id)) == mine.id
    assert await db_session.scalar(select(CronJob.bot_id)) == mine.id


@pytest.mark.parametrize("role", ["member", "ai_committee", "platform_admin"])
async def test_setting_allowed_users_does_not_reveal_someone_elses_assistant(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    assistant, _ = await seed_assistant(db_session)
    await login_as(client, db_session, role=role)
    answers = []
    for bot_id in (assistant.id, uuid.uuid4()):
        response = await client.put(f"{BOTS}/{bot_id}/allowed-users", json={"user_ids": []})
        answers.append((response.status_code, response.json()["message"]))
    assert answers[0] == answers[1] and answers[0][0] == 404


async def test_active_tasks_are_only_that_employees(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    first, second = await seed_standard(db_session), await seed_standard(db_session)

    def running(bot: Bot) -> Task:
        return Task(kind="chat", bot_id=bot.id, payload={}, status="running", started_at=utcnow())

    tasks = [running(first), running(second)]
    db_session.add_all(tasks)
    await db_session.commit()
    await login_as(client, db_session)
    for bot, task in zip((first, second), tasks, strict=True):
        shown = (await client.get(f"{BOTS}/{bot.id}/active-tasks")).json()["data"]
        assert [row["id"] for row in shown] == [task.id]
