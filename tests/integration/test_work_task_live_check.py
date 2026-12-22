"""发卡前核对：PR 已经合并、要发的环境已包含这次的改动，就不发合并卡、发布卡。"""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import func, select

from coreman.core.db.models import WorkTask
from coreman.core.systems_catalog import mcp_client
from coreman.core.work_tasks import github_hooks, merge_review
from tests.integration.test_work_task_patrol import _use
from tests.integration.test_work_task_ship import MERGE_CARD, _setup

MERGED = "c" * 40
RELEASE = {"release_repo": "https://github.com/o/r", "release_env": "prod"}


async def _questions(db_session, row) -> int:
    return int(
        await db_session.scalar(
            select(func.count())
            .select_from(WorkTask)
            .where(WorkTask.parent_id == row.id, WorkTask.brief.like("[问题]%"))
        )
        or 0
    )


def _stages(row) -> list[str]:
    return [h["stage"] for h in row.delivery["history"]]


async def _ask(db_session, row, lead, turn, person, args: dict[str, Any]) -> dict[str, Any]:
    return await _use(
        db_session,
        row,
        lead,
        turn,
        "ask_human",
        {"question": "同意吗？", "context": "看过再定", "to_user_id": str(person.id), **args},
    )


async def _merged_already(db_session, monkeypatch):
    lead, bob, alice, turn, row, gateway = await _setup(
        db_session, monkeypatch, mcp_client.ToolResult(True, "merged")
    )

    async def read(url, *, http=None):
        return merge_review.PullRequest("t", "a" * 40, "closed", True, merge_commit=MERGED)

    monkeypatch.setattr(merge_review, "read", read)
    return lead, bob, turn, row


async def test_merged_pr_gets_no_merge_card(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, bob, turn, row = await _merged_already(db_session, monkeypatch)
    out = await _ask(db_session, row, lead, turn, bob, MERGE_CARD)
    assert out["skipped"] == "merged", out
    assert await _questions(db_session, row) == 0
    assert _stages(row)[-1] == "merged"
    assert row.delivery["merge_sha"] == MERGED


async def test_release_already_live_gets_no_release_card(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, turn, row = await _merged_already(db_session, monkeypatch)
    # 平台收到过 prod 发布成功的通知（只记包含这次合并提交的发布）。
    row.delivery = {
        **row.delivery,
        "merge_sha": MERGED,
        "deployments": [
            {
                "env": "prod",
                "conclusion": "success",
                "url": "https://example.com/run/1",
                "sha": "d" * 40,
                "repo": "o/r",
                "merge_sha": MERGED,
            }
        ],
    }
    await db_session.commit()
    out = await _ask(db_session, row, lead, turn, bob, RELEASE)
    assert out["skipped"] == "released", out
    assert await _questions(db_session, row) == 0
    assert _stages(row)[-2:] == ["merged", "released"]
    assert row.delivery["version"] == "d" * 12
    assert row.delivery["release_url"] == "https://example.com/run/1"


def _github(monkeypatch, *, contains: bool) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(
        github_hooks,
        "config",
        lambda: github_hooks.Config(
            token="t", deploy={"*": {"prod": "release*", "sand": "deploy*"}}
        ),
    )

    async def get(client, token, path):
        calls.append(path)
        return {
            "workflow_runs": [
                {
                    "name": "deploy-sand",
                    "head_sha": "e" * 40,
                    "html_url": "https://example.com/run/3",
                },
                {
                    "name": "release-prod",
                    "head_sha": "f" * 40,
                    "html_url": "https://example.com/run/2",
                },
            ]
        }

    async def contained(client, token, repo, base, head):
        calls.append(f"{base[:1]}...{head[:1]}")
        return contains

    monkeypatch.setattr(github_hooks, "_get", get)
    monkeypatch.setattr(github_hooks, "_contains", contained)
    return calls


async def test_latest_release_on_github_contains_the_merge(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, turn, row = await _merged_already(db_session, monkeypatch)
    calls = _github(monkeypatch, contains=True)
    out = await _ask(db_session, row, lead, turn, bob, RELEASE)
    assert out["skipped"] == "released", out
    # 只看 prod 最近一次成功的发布，合并提交从 PR 读。
    assert calls[-1] == "c...f"
    assert row.delivery["version"] == "f" * 12


async def test_release_card_goes_out_when_live_does_not_contain_it(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, turn, row = await _merged_already(db_session, monkeypatch)
    _github(monkeypatch, contains=False)
    out = await _ask(db_session, row, lead, turn, bob, RELEASE)
    assert out.get("code"), out
    assert await _questions(db_session, row) == 1
    assert "released" not in _stages(row)


async def test_manual_release_without_a_version_does_not_count_as_live(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, turn, row = await _merged_already(db_session, monkeypatch)
    calls = _github(monkeypatch, contains=True)

    async def get(client, token, path):
        calls.append(path)
        return {
            "workflow_runs": [
                {
                    "name": "release-prod",
                    "event": "workflow_dispatch",
                    "display_title": "release-prod",
                    "head_sha": MERGED,
                    "html_url": "https://example.com/run/2",
                }
            ]
        }

    monkeypatch.setattr(github_hooks, "_get", get)
    out = await _ask(db_session, row, lead, turn, bob, RELEASE)
    assert out.get("code"), out
    assert not any("..." in c for c in calls)


async def test_manual_release_with_a_release_record_counts_as_live(
    db_session, monkeypatch: pytest.MonkeyPatch
):
    lead, bob, turn, row = await _merged_already(db_session, monkeypatch)
    calls = _github(monkeypatch, contains=True)
    run = {
        "id": 42,
        "run_attempt": 1,
        "name": "release-prod",
        "event": "workflow_dispatch",
        "display_title": "release-prod",
        "conclusion": "success",
        "head_sha": MERGED,
        "html_url": "https://example.com/run/42",
    }
    record = {
        "id": 9,
        "sha": "d" * 40,
        "task": "release",
        "environment": "prod",
        "creator": {"login": "github-actions[bot]"},
        "payload": {"run_id": 42, "run_attempt": 1},
    }

    async def get(client, token, path):
        if "/actions/runs" in path:
            return {"workflow_runs": [run]}
        return [{"state": "success"}] if "/statuses" in path else [record]

    monkeypatch.setattr(github_hooks, "_get", get)
    out = await _ask(db_session, row, lead, turn, bob, RELEASE)
    assert out["skipped"] == "released", out
    assert calls == ["c...d"]
    assert row.delivery["version"] == "d" * 12
    assert row.delivery["release_url"] == "https://example.com/run/42"
    # 只记平台看到已上线，不补「批准发布」。
    assert "release_approved" not in _stages(row)
    assert "release_approved_by" not in row.delivery


async def test_release_of_another_repo_is_not_checked(db_session, monkeypatch: pytest.MonkeyPatch):
    lead, bob, turn, row = await _merged_already(db_session, monkeypatch)
    calls = _github(monkeypatch, contains=True)
    out = await _ask(
        db_session, row, lead, turn, bob, {**RELEASE, "release_repo": "https://github.com/o/other"}
    )
    assert out.get("code"), out
    assert calls == []


@pytest.mark.parametrize(
    "entry",
    [
        # 同一件事前一个 PR 在别的仓库（买家网站）的正式发布：T-424 把它当成运营后台已上线。
        {"url": "https://github.com/o/web/actions/runs/1", "sha": "d" * 40},
        # 旧记录：手动触发的发布把触发时的提交（正好是合并提交）记成了发布版本。
        {"url": "https://github.com/o/r/actions/runs/1", "sha": MERGED},
        {"repo": "o/web", "merge_sha": MERGED, "url": "https://example.com/run/1", "sha": "d" * 40},
        # 同仓库，但发布的是前一次合并。
        {"repo": "o/r", "merge_sha": "b" * 40, "url": "https://example.com/run/1", "sha": "d" * 40},
    ],
)
async def test_recorded_release_of_another_merge_does_not_skip_the_card(
    db_session, monkeypatch: pytest.MonkeyPatch, entry
):
    lead, bob, turn, row = await _merged_already(db_session, monkeypatch)
    _github(monkeypatch, contains=False)
    row.delivery = {
        **row.delivery,
        "merge_sha": MERGED,
        "deployments": [{"env": "prod", "conclusion": "success", **entry}],
    }
    await db_session.commit()
    out = await _ask(db_session, row, lead, turn, bob, RELEASE)
    assert out.get("code"), out
    assert await _questions(db_session, row) == 1
    assert "released" not in _stages(row)
