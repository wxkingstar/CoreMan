"""只给节点用的接口：外部系统的签名再正确、接口组全开着，也进不来。"""

import time

import pytest

from coreman.api.infra_auth import INFRA_SCOPES
from coreman.core.auth.signatures import sign_request
from tests.api.route_access_helpers import CLIENT_SECRET, add_client, build_world, registry

pytestmark = pytest.mark.usefixtures("assistant_master")
# 从接口权限登记表里取：新增的只给节点的接口自动算进来。
NODE_ONLY = [entry for entry in registry() if entry.needs == ("relay",)]


async def test_external_systems_cannot_use_what_is_only_for_nodes(
    client, app, db_session, tmp_path
):
    app.state.settings = app.state.settings.model_copy(
        update={"object_storage_root": str(tmp_path / "objects")}
    )
    world = await build_world(app, db_session)
    await add_client(app, db_session, "partner", sorted(INFRA_SCOPES))
    await db_session.commit()

    async def signed(entry):
        method, path, options = world.build(entry)
        params = {**options.get("params", {}), **options.get("json", {})}
        now = str(int(time.time()))
        options["headers"] = {
            "X-App-Key": "partner",
            "X-Timestamp": now,
            "X-Signature": sign_request(method, path, params, now, "partner", CLIENT_SECRET),
        }
        return await client.request(method, path, **options)

    # 同一套签名在两边都收的接口上认得出来，下面被拒才是因为接口只给节点。
    [both] = [entry for entry in registry() if entry.route == "POST /api/infra/relay/health"]
    assert (await signed(both)).status_code == 200

    assert NODE_ONLY
    for entry in NODE_ONLY:
        response = await signed(entry)
        assert response.status_code == 401, f"{entry.route}：{response.status_code} {response.text}"
