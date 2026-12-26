"""任务做完、取消、换阶段时平台顺手改群名、撤置顶：飞书报错不能拖累任务本身。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from coreman.core.db.models import WorkTask
from coreman.core.platforms.feishu import FeishuError
from coreman.core.work_tasks import group_create, service
from tests.api.conftest import login_existing
from tests.integration.test_work_task_group_manage import GROUP, GroupFeishu, _group, _use

READ_NAME = ("GET", GROUP)
RENAME = ("PUT", GROUP)
UNPIN = ("POST", f"{GROUP}/top_notice/delete_top_notice")
PR = "https://git.example.com/o/r/pull/1"


class Down(GroupFeishu):
    """指定的接口报错，例如群已经解散、机器人被移出群。"""

    def __init__(self, *down: tuple[str, str]) -> None:
        super().__init__()
        self.down = down

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        body = await super().call(method, path, **kwargs)
        if (method, path) in self.down:
            raise FeishuError(232009, "chat dissolved")
        return body

    @property
    def asked(self) -> list[tuple[str, str]]:
        return [(c["method"], c["path"]) for c in self.calls]


async def _act(client: httpx.AsyncClient, code: str, action: str, **body: Any) -> dict[str, Any]:
    response = await client.post(f"/api/admin/work-tasks/{code}/{action}", json=body)
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


async def _stored(db_session, row: WorkTask) -> WorkTask:
    found = await db_session.get(WorkTask, row.id, populate_existing=True)
    assert found is not None
    return found


async def _waiting_for_alice(client, db_session, monkeypatch, fake):
    """任务群里的事交付了，等提出人 alice 在页面上点通过。"""
    lead, cipher, alice, _, _, turn, _, row = await _group(db_session, monkeypatch)
    row.reviewer_user_id = alice.id
    service.to_review(row, "退货新流程已上线")
    await db_session.commit()
    monkeypatch.setattr(group_create, "make_client", fake)
    await login_existing(client, db_session, alice)
    return lead, cipher, turn, row


@pytest.mark.parametrize(
    ("down", "asked"),
    [
        # 每一处出错都不影响后面的：群名改不了，置顶照样撤。
        ((READ_NAME,), [READ_NAME, UNPIN]),
        ((RENAME,), [READ_NAME, RENAME, UNPIN]),
        ((UNPIN,), [READ_NAME, RENAME, UNPIN]),
        ((READ_NAME, RENAME, UNPIN), [READ_NAME, UNPIN]),
    ],
)
async def test_a_task_is_done_even_when_its_group_cannot_be_touched(
    client, db_session, monkeypatch: pytest.MonkeyPatch, down, asked
):
    fake = Down(*down)
    *_, row = await _waiting_for_alice(client, db_session, monkeypatch, fake)
    shown = await _act(client, row.code, "answer", ask_id=row.ask["id"], option="pass")
    assert shown["status"] == "done"
    row = await _stored(db_session, row)
    assert row.status == "done" and row.closed_at is not None
    assert fake.asked == asked


async def test_a_task_is_cancelled_even_when_its_group_is_gone(
    client, db_session, monkeypatch: pytest.MonkeyPatch
):
    fake = Down(READ_NAME)
    _, _, alice, _, _, _, _, row = await _group(db_session, monkeypatch)
    monkeypatch.setattr(group_create, "make_client", fake)
    await login_existing(client, db_session, alice)
    shown = await _act(client, row.code, "cancel", text="不做了")
    assert shown["status"] == "cancelled"
    assert (await _stored(db_session, row)).status == "cancelled"
    # 取消的只改群名，置顶留着。
    assert fake.asked == [READ_NAME]


async def test_a_task_is_done_after_the_dispatchers_app_was_removed(
    client, db_session, monkeypatch: pytest.MonkeyPatch
):
    fake = Down()
    lead, _, _, row = await _waiting_for_alice(client, db_session, monkeypatch, fake)
    lead.credentials_enc = ""
    await db_session.commit()
    shown = await _act(client, row.code, "answer", ask_id=row.ask["id"], option="pass")
    assert shown["status"] == "done"
    assert (await _stored(db_session, row)).status == "done"
    assert fake.calls == []


@pytest.mark.parametrize("down", [READ_NAME, RENAME])
async def test_the_stage_moves_on_even_when_the_group_cannot_be_renamed(
    db_session, monkeypatch: pytest.MonkeyPatch, down
):
    lead, cipher, _, _, _, turn, _, row = await _group(db_session, monkeypatch)
    fake = Down(down)
    monkeypatch.setattr(group_create, "make_client", fake)
    args = {"stage": "pr_open", "url": PR}
    result = await _use(db_session, row, lead, cipher, turn, "record_stage", args)
    assert result["ok"], result
    row = await _stored(db_session, row)
    assert row.delivery["stage"] == "pr_open" and down in fake.asked
