"""拿安装链接登记节点：口令要对、没撤销；用过的链接只应答当初登记的那台机器。"""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, update

from coreman.core.db.models import RuntimeInstallLink, RuntimeNode
from coreman.core.runtime_nodes.transport import now
from tests.api.test_runtime_node_access import enroll_body, install_link
from tests.api.test_runtime_nodes import enrollment

ENROLL = "/api/runtime/enroll"


@pytest.mark.parametrize("problem", ["wrong_secret", "revoked"])
async def test_a_wrong_or_revoked_install_link_registers_nothing(client, db_session, problem):
    """链接编号在管理台看得到，光有编号不够；撤销的链接连安装脚本也不再给。"""
    link_id, token = await install_link(client, db_session)
    if problem == "revoked":
        gone = await client.delete(f"/api/admin/runtime-nodes/install-links/{link_id}")
        assert gone.status_code == 200, gone.text
        used = token
    else:
        used = f"{link_id}.{'x' * 43}"
    script = await client.get(f"/api/runtime/install/{used}/install.sh")
    refused = await client.post(ENROLL, json=enroll_body(used))
    assert (script.status_code, refused.status_code) == (401, 401), refused.text
    assert await db_session.scalar(select(func.count()).select_from(RuntimeNode)) == 0
    link = await db_session.get(RuntimeInstallLink, link_id, populate_existing=True)
    assert link.used_at is None
    if problem == "wrong_secret":
        # 没有把链接占掉：拿对口令的机器照常登记。
        accepted = await client.post(ENROLL, json=enroll_body(token))
        assert accepted.status_code == 200, accepted.text


async def test_a_used_link_only_answers_its_own_node(client, db_session):
    """注册的回执丢了可以原样重试；换令牌、换成别的节点、节点已停用，都不再应答。"""
    _, mine, _ = await enrollment(client, db_session)
    _, other, _ = await enrollment(client, db_session)
    nodes = select(RuntimeNode.id, RuntimeNode.token_hash).order_by(RuntimeNode.id)
    before = (await db_session.execute(nodes)).all()
    for body in (
        {**mine, "node_token": "x" * 43},
        # 另一台已登记的节点，令牌也是它自己的，只是链接不是发给它的。
        {**mine, "node_id": other["node_id"], "node_token": other["node_token"]},
    ):
        refused = await client.post(ENROLL, json=body)
        assert refused.status_code == 409, refused.text
        assert "backends" not in refused.text
    again = await client.post(ENROLL, json=mine)
    assert again.status_code == 200 and again.json()["data"]["node_id"] == mine["node_id"]
    await db_session.execute(
        update(RuntimeNode)
        .where(RuntimeNode.id == uuid.UUID(mine["node_id"]))
        .values(is_active=False)
    )
    await db_session.commit()
    disabled = await client.post(ENROLL, json=mine)
    assert disabled.status_code == 409, disabled.text
    assert (await db_session.execute(nodes)).all() == before


async def test_a_fresh_link_cannot_replace_a_registered_node(client, db_session):
    """节点编号人人看得到：再开一条新链接，也不能拿别人的编号把那台节点换成自己的。"""
    _, mine, headers = await enrollment(client, db_session)
    link_id, token = await install_link(client, db_session)
    taken = {**enroll_body(token), "node_id": mine["node_id"], "node_token": "y" * 43}
    refused = await client.post(ENROLL, json=taken)
    assert refused.status_code == 409, refused.text
    link = await db_session.get(RuntimeInstallLink, link_id, populate_existing=True)
    assert (link.used_at, link.node_id) == (None, None)
    # 原来的节点拿自己的令牌照常工作。
    polled = await client.post("/api/runtime/poll", headers=headers, json={})
    assert polled.status_code == 200, polled.text


@pytest.mark.parametrize("ended", ["used", "expired"])
async def test_a_finished_link_no_longer_hands_out_the_package(
    client, db_session, app, tmp_path, ended
):
    app.state.settings.runtime_bundle_dir = str(tmp_path)
    link_id, token = await install_link(client, db_session)
    package = f"/api/runtime/install/{token}/linux/amd64/bundle"
    # 链接有效：走到找安装包这一步，只是这里没有放包。
    assert (await client.get(package)).status_code == 503
    if ended == "used":
        accepted = await client.post(ENROLL, json=enroll_body(token))
        assert accepted.status_code == 200, accepted.text
    else:
        link = await db_session.get(RuntimeInstallLink, link_id)
        link.expires_at = now() - timedelta(seconds=1)
        await db_session.commit()
    assert (await client.get(package)).status_code == 410
