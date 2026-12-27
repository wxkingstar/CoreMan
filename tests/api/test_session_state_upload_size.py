"""会话状态提交时核对大小：对象存储里实际的、开传时登记的、节点提交的三者一致才算存好。"""

import pytest

from coreman.core import workspace_archives as archives
from tests.api.test_session_states import setup


@pytest.mark.parametrize(
    ("actual", "declared"),
    [(4, 10), (12, 10), (10, 6)],
    ids=["cut_short", "longer", "declared_otherwise"],
)
async def test_an_upload_of_the_wrong_size_does_not_count_as_stored(
    client, app, db_session, monkeypatch, actual, declared
):
    """收下残缺的，换机器后就接不上之前的对话；不收，平台才知道这一轮还没存上。"""
    _, _, _, open_turn, call, store, row = await setup(client, app, db_session, monkeypatch)
    assert (await store(await open_turn(), full=True)).status_code == 200
    spec = await open_turn()
    slot = (await call(spec, "upload", size=10)).json()["data"]
    bucket = archives.stores(app.state.settings)[0].client()
    key = slot["url"].rsplit("put_object/", 1)[1]
    bucket.objects[key] = actual
    assert (await store(spec, declared, blob=slot["id"])).status_code == 409

    # 上一轮存好的原样还在，这一轮没算进去。
    kept = (await call(spec, "fetch")).json()["data"]
    assert kept["generation"] == 1 and slot["id"] not in {b["id"] for b in kept["blobs"]}
    assert (await row()).stored_turn == spec["turn"] - 1
    # 同一个对象补传完整后照样能提交。
    bucket.objects[key] = 10
    assert (await store(spec, 10, blob=slot["id"])).status_code == 200
    assert (await row()).stored_turn == spec["turn"]


async def test_a_turn_whose_upload_was_refused_is_reported_as_not_stored(
    client, app, db_session, monkeypatch
):
    _, _, _, open_turn, call, store, _ = await setup(client, app, db_session, monkeypatch)
    spec = await open_turn()
    slot = (await call(spec, "upload", size=10)).json()["data"]
    bucket = archives.stores(app.state.settings)[0].client()
    bucket.objects[slot["url"].rsplit("put_object/", 1)[1]] = 4
    assert (await store(spec, 10, full=True, blob=slot["id"])).status_code == 409
    assert (await open_turn())["latest"] is False
