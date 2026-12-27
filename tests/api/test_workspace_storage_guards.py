"""员工工作目录的平台侧把关：只认分给本实例的目录、对象存储出错时能重试、旧副本由平台管理员处理。"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import select

from coreman.core import workspace_archives as archives
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    AuditLog,
    StoredObject,
    User,
    WorkspaceArchive,
    WorkspaceCopy,
    WorkspaceUsage,
)
from coreman.core.timeutils import utcnow
from tests.api.conftest import login_as, login_existing
from tests.api.test_workspace_archives import NODE as ARCHIVES
from tests.api.test_workspace_archives import TOKEN, configure, prepare
from tests.api.test_workspace_files import NODE as FILES
from tests.api.test_workspace_files import setup, store
from tests.api.test_workspace_usage import REPORT, measured
from tests.fakes.runtime_node import add_node_relay
from tests.integration.assistant_helpers import into_assistant, seed_standard
from tests.integration.worker_helpers import MASTER

OTHER_TOKEN = "synthetic-other-instance-token-0123"


def refused(code: str = "ServiceUnavailable") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "demo"}}, "Demo")


def failing_once(monkeypatch: pytest.MonkeyPatch, fake, name: str, error: Exception) -> None:
    """对象存储的这个操作下一次报错，之后恢复正常。"""
    original = getattr(fake, name)
    left = [error]

    def call(**args):
        if left:
            raise left.pop()
        return original(**args)

    monkeypatch.setattr(fake, name, call)


async def other_instance(db_session) -> tuple[dict[str, str], dict[str, str]]:
    """另一位成员自己的节点：令牌有效，但员工没分给它。"""
    token = Cipher(MASTER).encrypt(OTHER_TOKEN, "relay_servers.agent_token_enc")
    relay = await add_node_relay(db_session, name="other", agent_token_enc=token)
    await db_session.commit()
    return {"server_id": str(relay.id)}, {"Authorization": f"Bearer {OTHER_TOKEN}"}


async def rows(db_session, model) -> list:
    found = await db_session.scalars(select(model).execution_options(populate_existing=True))
    return list(found)


# ---- 只认分给本实例的目录 ----


async def test_another_instance_cannot_reach_an_employees_files(
    client, app, db_session, monkeypatch
):
    _, fake, bot, call, finish = await setup(client, app, db_session, monkeypatch)
    identity, _ = await store(call, finish, "reports/r.csv", keep="180d")
    server, headers = await other_instance(db_session)
    body = {**server, "working_dir": bot.working_dir}
    content = {"kind": "file", "size": 4, "sha256": "b" * 64}
    asked = {
        "list": {},
        "show": {"path": "reports/r.csv"},
        "keep": {"path": "reports/r.csv", "keep": "30d"},
        "remove": {"path": "reports/r.csv"},
        "begin": {"path": "reports/r.csv", **content},
    }
    before = (await call("show", path="reports/r.csv")).json()["data"]

    for action, extra in asked.items():
        response = await client.post(f"{FILES}/{action}", json={**body, **extra}, headers=headers)
        assert response.status_code == 409, action
        assert identity not in response.text
    moved = await client.post(
        f"{ARCHIVES}/begin",
        json={**body, "path": "outputs/poster", "kind": "tar"},
        headers=headers,
    )
    assert moved.status_code == 409

    # 文件和保留期都没动，也没有新开上传。
    after = (await call("show", path="reports/r.csv")).json()["data"]
    assert (after["id"], after["expires_at"]) == (identity, before["expires_at"])
    assert fake.started == 1 and len(await rows(db_session, WorkspaceArchive)) == 1


async def test_another_instance_cannot_report_an_employees_usage(client, db_session):
    bot, relay, headers = await prepare(db_session)
    mine = {"server_id": str(relay.id), "workspaces": [measured(bot.working_dir, files=5)]}
    assert (await client.post(REPORT, json=mine, headers=headers)).status_code == 200
    server, other = await other_instance(db_session)

    forged = {**server, "workspaces": [measured(bot.working_dir, files=1)]}
    response = await client.post(REPORT, json=forged, headers=other)

    assert response.status_code == 200 and response.json()["data"] == {"stored": 0}
    (row,) = await rows(db_session, WorkspaceUsage)
    assert (row.relay_server_id, row.usage["files"]) == (relay.id, 5)


@pytest.mark.parametrize("why", ["shared", "assistant"])
async def test_shared_or_private_directory_is_not_taken_as_an_employees(
    client, app, db_session, monkeypatch, why
):
    """两位员工登记了同一个目录时分不清是谁的；个人助理的目录不归这里管。"""
    configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    # 登记在同一个目录上的另一位员工。
    directory = bot.working_dir
    other = await seed_standard(db_session)
    other.relay_server_id, other.working_dir = relay.id, directory
    if why == "assistant":
        await into_assistant(db_session, other, await db_session.get(User, other.created_by))
        bot.working_dir = "/data/skills/elsewhere"
    await db_session.commit()
    server = {"server_id": str(relay.id)}

    listed = await client.post(
        f"{FILES}/list", json={**server, "working_dir": directory}, headers=headers
    )
    begun = await client.post(
        f"{ARCHIVES}/begin",
        json={**server, "working_dir": directory, "path": "outputs/poster", "kind": "tar"},
        headers=headers,
    )
    report = {**server, "workspaces": [measured(directory)]}
    reported = await client.post(REPORT, json=report, headers=headers)

    assert (listed.status_code, begun.status_code) == (409, 409)
    assert reported.status_code == 200 and reported.json()["data"] == {"stored": 0}
    assert await rows(db_session, WorkspaceArchive) == []
    assert await rows(db_session, WorkspaceUsage) == []


# ---- 对象存储出错 ----


async def test_upload_can_be_retried_after_the_storage_was_down(
    client, app, db_session, monkeypatch
):
    _, fake, _ = configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    server = {"server_id": str(relay.id)}
    begin = {**server, "working_dir": bot.working_dir, "kind": "file", "path": "jobs/a.mp4"}
    finish = {**server, "parts": [{"number": 1, "etag": "x" * 4}], "size": 4, "sha256": "1" * 64}

    # 开不了上传：不留半条记录，稍后再来照常开。
    failing_once(monkeypatch, fake, "create_multipart_upload", refused())
    down = await client.post(f"{ARCHIVES}/begin", json=begin, headers=headers)
    assert down.status_code == 502 and "对象存储暂时不可用" in down.text
    assert await rows(db_session, WorkspaceArchive) == []
    assert await rows(db_session, StoredObject) == []
    begun = await client.post(f"{ARCHIVES}/begin", json=begin, headers=headers)
    assert begun.status_code == 200, begun.text
    url = f"{ARCHIVES}/{begun.json()['data']['id']}"

    # 合并失败：上传原样留着，节点再交一次就成。
    failing_once(monkeypatch, fake, "complete_multipart_upload", refused())
    down = await client.post(f"{url}/complete", json=finish, headers=headers)
    assert down.status_code == 502 and "对象存储暂时不可用" in down.text
    (row,) = await rows(db_session, WorkspaceArchive)
    assert (row.state, row.upload_id) == ("uploading", "upload-1")
    done = await client.post(f"{url}/complete", json=finish, headers=headers)
    assert done.status_code == 200, done.text

    # 已经完成的不再给分片地址；拿另一份内容来冒充重发也不算完成。
    late = await client.post(f"{url}/part", json={**server, "number": 2}, headers=headers)
    assert late.status_code == 409 and "已经完成" in late.text
    swapped = {**finish, "sha256": "2" * 64}
    assert (await client.post(f"{url}/complete", json=swapped, headers=headers)).status_code == 422


async def test_abort_can_be_retried_after_the_storage_was_down(
    client, app, db_session, monkeypatch
):
    _, fake, _ = configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    server = {"server_id": str(relay.id)}
    begin = {**server, "working_dir": bot.working_dir, "kind": "file", "path": "jobs/a.mp4"}

    async def begun() -> str:
        response = await client.post(f"{ARCHIVES}/begin", json=begin, headers=headers)
        return f"{ARCHIVES}/{response.json()['data']['id']}"

    url = await begun()
    failing_once(monkeypatch, fake, "abort_multipart_upload", refused())
    down = await client.post(f"{url}/abort", json=server, headers=headers)
    assert down.status_code == 502 and "对象存储暂时不可用" in down.text
    assert [row.state for row in await rows(db_session, WorkspaceArchive)] == ["uploading"]
    again = await client.post(f"{url}/abort", json=server, headers=headers)
    assert again.json()["data"] == {"result": "aborted"}
    assert await rows(db_session, StoredObject) == []

    # 存储上已经没有这次上传了：不算出错，照样作废。
    url = await begun()
    failing_once(monkeypatch, fake, "abort_multipart_upload", refused("NoSuchUpload"))
    gone = await client.post(f"{url}/abort", json=server, headers=headers)
    assert gone.status_code == 200 and gone.json()["data"] == {"result": "aborted"}
    assert await rows(db_session, WorkspaceArchive) == []


async def test_voided_upload_that_cannot_be_deleted_is_left_for_the_sweep(
    client, app, db_session, monkeypatch
):
    cfg, fake, _ = configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    server = {"server_id": str(relay.id)}
    begin = {**server, "working_dir": bot.working_dir, "kind": "file", "path": "jobs/a.mp4"}
    begun = await client.post(f"{ARCHIVES}/begin", json=begin, headers=headers)
    url = f"{ARCHIVES}/{begun.json()['data']['id']}"
    # 分片号重复：不拿去合并，直接作废；这时存储又删不掉。
    part = {"number": 1, "etag": "x" * 4}
    body = {**server, "parts": [part, part], "size": 8, "sha256": "1" * 64}
    failing_once(monkeypatch, fake, "abort_multipart_upload", refused())
    rejected = await client.post(f"{url}/complete", json=body, headers=headers)
    assert rejected.status_code == 422 and "这份转存作废" in rejected.text
    assert fake.objects == {}
    assert [row.state for row in await rows(db_session, WorkspaceArchive)] == ["uploading"]

    assert await archives.sweep(db_session, cfg, utcnow() + timedelta(days=1, minutes=1)) == 1
    await db_session.commit()
    assert await rows(db_session, WorkspaceArchive) == []


async def test_voiding_a_finished_upload_deletes_the_version_it_wrote(
    client, app, db_session, monkeypatch
):
    _, fake, bot, call, finish = await setup(client, app, db_session, monkeypatch)
    identity, _ = await store(call, finish, "a.txt")
    removed = []
    monkeypatch.setattr(fake, "delete_object", lambda **args: removed.append(args))

    response = await client.post(
        f"{ARCHIVES}/{identity}/abort",
        json={"server_id": str(bot.relay_server_id)},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )

    # 开了版本控制的桶里不带版本号只是加个删除标记，内容还在计费。
    assert response.json()["data"] == {"result": "aborted"}
    (args,) = removed
    assert args["Key"].endswith(uuid.UUID(identity).hex) and args["VersionId"] == "v1"
    assert await rows(db_session, WorkspaceArchive) == []


async def test_storing_a_file_can_be_retried_after_the_storage_was_down(
    client, app, db_session, monkeypatch
):
    _, fake, _, call, finish = await setup(client, app, db_session, monkeypatch)
    body = {"path": "v.mp4", "kind": "file", "size": 4, "sha256": "a" * 64}
    failing_once(monkeypatch, fake, "create_multipart_upload", refused())
    down = await call("begin", **body)
    assert down.status_code == 502 and "对象存储暂时不可用" in down.text
    assert await rows(db_session, WorkspaceArchive) == []

    begun = (await call("begin", **body)).json()["data"]
    # 接着传时要先问存储传到了哪一片：问不到就稍后再来，那次上传还在。
    fake.list_parts = lambda **_: {"Parts": [], "IsTruncated": False}
    failing_once(monkeypatch, fake, "list_parts", refused())
    assert (await call("begin", **body)).status_code == 502
    resumed = (await call("begin", **body)).json()["data"]
    assert resumed["id"] == begun["id"]
    assert (await finish(begun["id"], 4, "a" * 64)).status_code == 200


async def test_sweep_goes_on_after_one_upload_cannot_be_aborted(
    client, app, db_session, monkeypatch
):
    cfg, fake, _ = configure(app, monkeypatch)
    bot, relay, headers = await prepare(db_session)
    ids = []
    for number in (1, 2):
        body = {
            "server_id": str(relay.id),
            "working_dir": bot.working_dir,
            "kind": "file",
            "path": f"jobs/{number}.mp4",
        }
        begun = await client.post(f"{ARCHIVES}/begin", json=body, headers=headers)
        ids.append(uuid.UUID(begun.json()["data"]["id"]))
        row = await db_session.get(WorkspaceArchive, ids[-1])
        # 先建的反而记得更晚：清的先后看创建时间，不看存放顺序。
        row.created_at = utcnow() - timedelta(days=number)
    await db_session.commit()
    now = utcnow() + timedelta(hours=1)

    # 最早的那条删不掉：后面的照样清，它留到下一轮。
    failing_once(monkeypatch, fake, "abort_multipart_upload", refused())
    assert await archives.sweep(db_session, cfg, now) == 1
    await db_session.commit()
    assert fake.aborted == ["upload-1"]
    assert [row.id for row in await rows(db_session, WorkspaceArchive)] == [ids[1]]
    assert [row.id for row in await rows(db_session, StoredObject)] == [ids[1]]
    assert await archives.sweep(db_session, cfg, now) == 1
    await db_session.commit()
    assert fake.aborted == ["upload-1", "upload-2"]
    assert await rows(db_session, StoredObject) == []


# ---- 旧副本的确认与撤登记 ----


async def left_behind(db_session) -> tuple[WorkspaceCopy, User]:
    """一份等管理员确认的旧副本，和这位员工的创建者。"""
    bot, relay, _ = await prepare(db_session)
    row = WorkspaceCopy(
        bot_id=bot.id,
        relay_server_id=relay.id,
        working_dir="/data/skills/left-behind",
        stage="found",
        source="node",
    )
    db_session.add(row)
    await db_session.commit()
    creator = await db_session.get(User, bot.created_by)
    assert creator is not None
    return row, creator


async def copy_audits(db_session) -> list[AuditLog]:
    found = await db_session.scalars(
        select(AuditLog).where(AuditLog.action.like("workspace_copy.%"))
    )
    return list(found)


@pytest.mark.parametrize("who", ["member", "team_lead", "creator"])
async def test_old_copies_are_handled_by_platform_managers_only(client, db_session, who):
    row, creator = await left_behind(db_session)
    if who == "creator":
        # 员工自己的管理员看得到这份登记，也不能替平台决定。
        await login_existing(client, db_session, creator)
    else:
        await login_as(client, db_session, role=who)
    url = f"/api/admin/workspace-copies/{row.id}"

    assert (await client.post(f"{url}/confirm", json={})).status_code == 403
    assert (await client.delete(url)).status_code == 403

    (kept,) = await rows(db_session, WorkspaceCopy)
    assert (kept.stage, kept.left_at, kept.next_attempt_at) == ("found", None, None)
    assert await copy_audits(db_session) == []


async def test_ai_committee_can_confirm_an_old_copy(client, db_session):
    row, _ = await left_behind(db_session)
    await login_as(client, db_session, role="ai_committee")

    response = await client.post(f"/api/admin/workspace-copies/{row.id}/confirm", json={})

    assert response.status_code == 200, response.text
    (kept,) = await rows(db_session, WorkspaceCopy)
    assert kept.stage == response.json()["data"]["stage"] != "found"
    assert kept.left_at is not None


async def test_dropping_a_registration_is_audited(client, db_session):
    row, _ = await left_behind(db_session)
    bot_id = str(row.bot_id)
    actor = await login_as(client, db_session, role="ai_committee")

    response = await client.delete(f"/api/admin/workspace-copies/{row.id}")

    assert response.status_code == 200, response.text
    assert await rows(db_session, WorkspaceCopy) == []
    (audit,) = await copy_audits(db_session)
    assert (audit.action, audit.actor_id, audit.actor_login) == (
        "workspace_copy.drop",
        actor.id,
        actor.login_name,
    )
    assert (audit.target_type, audit.target_id) == ("bot", bot_id)
    # 撤的是哪份目录、当时到了哪一步，都要查得到。
    assert audit.diff == {"working_dir": "/data/skills/left-behind", "stage": "found"}
    assert audit.ip is not None
