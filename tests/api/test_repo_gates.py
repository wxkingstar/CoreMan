"""仓库放行登记（repo_gates）的管理接口：权限、仓库名归一、校验、放行人顺序、删除。"""

from __future__ import annotations

import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AuditLog, RepoGate, User
from tests.api.conftest import login_as

GATES = "/api/admin/repo-gates"


async def add_user(session: AsyncSession, name: str, status: str = "active") -> User:
    user = User(login_name=name, display_name=name, email=f"{name}@example.test", status=status)
    session.add(user)
    await session.commit()
    return user


async def test_only_committee_and_admins_may_read_and_write(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await add_user(db_session, "alice")
    body = {"kind": "external", "approvers": [str(alice.id)], "note": ""}
    for role in ("member", "team_lead"):
        await login_as(client, db_session, role=role)
        assert (await client.get(GATES)).status_code == 403
        assert (await client.put(f"{GATES}/example-org/web-app", json=body)).status_code == 403
        assert (await client.delete(f"{GATES}/example-org/web-app")).status_code == 403
    for role in ("ai_committee", "platform_admin"):
        await login_as(client, db_session, role=role)
        saved = await client.put(f"{GATES}/example-org/web-app", json=body)
        assert saved.status_code == 200, saved.text
        assert (await client.get(GATES)).status_code == 200
    assert len(list(await db_session.scalars(select(RepoGate)))) == 1


async def test_upsert_normalises_repo_and_keeps_approver_order(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await add_user(db_session, "alice")
    bob = await add_user(db_session, "bob")
    gone = await add_user(db_session, "carol", status="disabled")
    actor = await login_as(client, db_session, role="ai_committee")

    # 链接、大小写、.git 都归到同一个 <组织>/<仓库>；重复的放行人去掉，保留先后。
    created = await client.put(
        f"{GATES}/https://github.com/Example-Org/Web-App.git",
        json={
            "kind": "external",
            "approvers": [str(bob.id), str(gone.id), str(bob.id), str(alice.id)],
            "note": "主站",
        },
    )
    assert created.status_code == 200, created.text
    data = created.json()["data"]
    assert data["repo"] == "example-org/web-app"
    assert data["kind"] == "external" and data["note"] == "主站"
    assert data["approvers"] == [
        {"id": str(bob.id), "name": "bob", "active": True},
        {"id": str(gone.id), "name": "carol", "active": False},
        {"id": str(alice.id), "name": "alice", "active": True},
    ]
    assert data["updated_by"] == str(actor.id) and data["updated_at"]

    # 同一个仓库再存一次是修改：PR 链接也认，顺序按新的来。
    updated = await client.put(
        f"{GATES}/Example-Org/web-app/pull/12",
        json={"kind": "internal", "approvers": [str(alice.id), str(bob.id)]},
    )
    assert updated.status_code == 200, updated.text
    listed = (await client.get(GATES)).json()["data"]
    assert [row["repo"] for row in listed] == ["example-org/web-app"]
    assert listed[0]["kind"] == "internal" and listed[0]["note"] == ""
    assert [u["name"] for u in listed[0]["approvers"]] == ["alice", "bob"]

    row = (await db_session.scalars(select(RepoGate))).one()
    await db_session.refresh(row)
    assert row.approvers == [alice.id, bob.id] and row.updated_by == actor.id
    actions = [
        log.action
        for log in await db_session.scalars(
            select(AuditLog).where(AuditLog.target_type == "repo_gate").order_by(AuditLog.id)
        )
    ]
    assert actions == ["repo_gate.create", "repo_gate.update"]


async def test_upsert_validation(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    alice = await add_user(db_session, "alice")
    await login_as(client, db_session, role="platform_admin")
    ok = {"kind": "external", "approvers": [str(alice.id)], "note": ""}
    path = f"{GATES}/example-org/web-app"

    assert (await client.put(f"{GATES}/not-a-repo", json=ok)).status_code == 422
    assert (await client.put(path, json={**ok, "kind": "public"})).status_code == 422
    assert (await client.put(path, json={**ok, "approvers": []})).status_code == 422
    assert (await client.put(path, json={**ok, "approvers": ["nobody"]})).status_code == 422
    missing = await client.put(path, json={**ok, "approvers": [str(alice.id), str(uuid.uuid4())]})
    assert missing.status_code == 422 and "不存在" in missing.json()["message"]
    assert (await client.put(path, json={**ok, "note": "备" * 201})).status_code == 422
    assert (await client.put(path, json={**ok, "note": "备" * 200})).status_code == 200
    assert len(list(await db_session.scalars(select(RepoGate)))) == 1


async def test_watch_live_is_kept_when_left_out_and_never_on_the_default(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await add_user(db_session, "alice")
    await login_as(client, db_session, role="platform_admin")
    body = {"kind": "external", "approvers": [str(alice.id)], "note": ""}
    path = f"{GATES}/example-org/web-app"

    assert (await client.put(path, json=body)).json()["data"]["watch_live"] is False
    on = await client.put(path, json={**body, "watch_live": True})
    assert on.json()["data"]["watch_live"] is True
    # 旧版命令行整条覆盖时不带它：保持原来的。
    assert (await client.put(path, json=body)).json()["data"]["watch_live"] is True
    off = await client.put(path, json={**body, "watch_live": False})
    assert off.json()["data"]["watch_live"] is False

    refused = await client.put(f"{GATES}/*", json={**body, "watch_live": True})
    assert refused.status_code == 422 and "线上验收" in refused.json()["message"]


async def test_applied_by_hand_excludes_release_steps(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await add_user(db_session, "alice")
    await login_as(client, db_session, role="platform_admin")
    body = {"kind": "external", "approvers": [str(alice.id)], "note": ""}
    path = f"{GATES}/example-org/cluster-config"
    steps = [{"env": "prod", "workflow": "release.yml"}]

    assert (await client.put(path, json=body)).json()["data"]["by_hand"] is False
    assert (await client.put(path, json={**body, "by_hand": True})).json()["data"]["by_hand"]
    # 不带它的保持原来的；这时登记发布步骤要先关掉它。
    assert (await client.put(path, json=body)).json()["data"]["by_hand"] is True
    refused = await client.put(path, json={**body, "releases": steps})
    assert refused.status_code == 422 and "手工生效" in refused.json()["message"]
    off = await client.put(path, json={**body, "releases": steps, "by_hand": False})
    assert off.status_code == 200 and off.json()["data"]["by_hand"] is False
    # 反过来也一样：原来登记着发布步骤的不能直接打开。
    assert (await client.put(path, json={**body, "by_hand": True})).status_code == 422
    assert (await client.put(f"{GATES}/*", json={**body, "by_hand": True})).status_code == 422


async def test_delete(client: httpx.AsyncClient, db_session: AsyncSession) -> None:
    alice = await add_user(db_session, "alice")
    await login_as(client, db_session, role="ai_committee")
    body = {"kind": "internal", "approvers": [str(alice.id)], "note": ""}
    assert (await client.put(f"{GATES}/example-org/admin-console", json=body)).status_code == 200

    assert (await client.delete(f"{GATES}/not-a-repo")).status_code == 422
    assert (await client.delete(f"{GATES}/example-org/other")).status_code == 404
    # 删除时仓库名同样归一。
    assert (await client.delete(f"{GATES}/Example-Org/Admin-Console")).status_code == 200
    assert (await client.get(GATES)).json()["data"] == []
    assert (await client.delete(f"{GATES}/example-org/admin-console")).status_code == 404
    log = (
        await db_session.scalars(select(AuditLog).where(AuditLog.action == "repo_gate.delete"))
    ).one()
    assert log.target_id == "example-org/admin-console"


async def test_default_entry_is_registered_as_a_star(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await add_user(db_session, "alice")
    await login_as(client, db_session, role="platform_admin")
    body = {"kind": "external", "approvers": [str(alice.id)], "note": "没登记的仓库"}
    saved = await client.put(f"{GATES}/*", json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["repo"] == "*"
    assert (await client.delete(f"{GATES}/*")).status_code == 200


async def test_release_steps_are_kept_until_given_again(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await add_user(db_session, "alice")
    await login_as(client, db_session, role="platform_admin")
    path = f"{GATES}/example-org/web-app"
    body = {"kind": "external", "approvers": [str(alice.id)], "note": ""}
    steps = [
        {"env": "sand", "workflow": "promote.yml", "inputs": {"tag": "{tag}"}},
        # 带表结构改动时才加上的输入；没填的不写进登记。
        {
            "env": "prod",
            "workflow": "prod.yml",
            "inputs": {},
            "migrate_inputs": {"migrate": "true"},
        },
    ]
    sent = [{**steps[0], "migrate_inputs": {}}, steps[1]]
    saved = await client.put(path, json={**body, "releases": sent})
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["releases"] == steps
    # 没给发布步骤的是旧版命令行或只改放行人：原来登记的留着。
    assert (await client.put(path, json=body)).json()["data"]["releases"] == steps
    assert (await client.get(GATES)).json()["data"][0]["releases"] == steps
    assert (await client.put(path, json={**body, "releases": []})).json()["data"]["releases"] == []
    changed = [
        log.diff.get("releases")
        for log in await db_session.scalars(
            select(AuditLog).where(AuditLog.target_type == "repo_gate").order_by(AuditLog.id)
        )
    ]
    assert changed[0] and changed[1] is None and changed[2]
    # 复测默认开着，不写；关掉的写明。
    off = [{**steps[0], "verify": False}]
    reply = await client.put(path, json={**body, "releases": off})
    assert reply.json()["data"]["releases"] == off
    on = {**body, "releases": [{**sent[0], "verify": True}, steps[1]]}
    assert (await client.put(path, json=on)).json()["data"]["releases"] == steps


async def test_release_steps_validation(
    client: httpx.AsyncClient, db_session: AsyncSession
) -> None:
    alice = await add_user(db_session, "alice")
    await login_as(client, db_session, role="platform_admin")
    body = {"kind": "external", "approvers": [str(alice.id)], "note": ""}
    step = {"env": "sand", "workflow": "promote.yml", "inputs": {}}
    for bad in (
        {**step, "env": "sand box"},
        {**step, "workflow": "promote"},
        {**step, "workflow": "../promote.yml"},
        {**step, "inputs": {"a b": "1"}},
        {**step, "migrate_inputs": {"migrate:x": "1"}},
        {**step, "branch": "main"},
    ):
        reply = await client.put(f"{GATES}/example-org/web-app", json={**body, "releases": [bad]})
        assert reply.status_code == 422, bad
    twice = await client.put(f"{GATES}/example-org/web-app", json={**body, "releases": [step] * 2})
    assert twice.status_code == 422
    # 默认那一条管的是没登记的仓库，各自怎么发不知道，不能登记。
    star = await client.put(f"{GATES}/*", json={**body, "releases": [step]})
    assert star.status_code == 422 and "发布步骤" in star.json()["message"]
