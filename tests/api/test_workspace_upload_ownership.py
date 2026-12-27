"""员工文件的上传：开了之后只有分到这位员工的那台实例能接着传、合并、作废。"""

from sqlalchemy import select

from coreman.core.db.models import WorkspaceArchive
from tests.api.test_workspace_archives import NODE as ARCHIVES
from tests.api.test_workspace_files import setup, store
from tests.api.test_workspace_storage_guards import other_instance


async def test_another_instance_cannot_continue_finish_or_void_an_upload(
    client, app, db_session, monkeypatch
):
    _, fake, _, call, finish = await setup(client, app, db_session, monkeypatch)
    removed: list[dict] = []
    monkeypatch.setattr(fake, "delete_object", lambda **args: removed.append(args))
    monkeypatch.setattr(fake, "abort_multipart_upload", lambda **args: removed.append(args))
    stored, _ = await store(call, finish, "reports/done.csv")
    begun = await call("begin", path="reports/new.csv", kind="file", size=4, sha256="b" * 64)
    going = begun.json()["data"]["id"]
    server, headers = await other_instance(db_session)
    content = {"parts": [{"number": 1, "etag": "xxxx"}], "size": 4, "sha256": "b" * 64}

    async def other(identity, action, **body):
        return await client.post(
            f"{ARCHIVES}/{identity}/{action}", json={**server, **body}, headers=headers
        )

    assert (await other(going, "part", number=1)).status_code == 410
    assert (await other(going, "complete", **content)).status_code == 410
    # 作废对不认识的上传一律回「早没了」，但什么都不能动。
    for identity in (going, stored):
        assert (await other(identity, "abort")).json()["data"] == {"result": "gone"}

    assert removed == []
    states = await db_session.execute(
        select(WorkspaceArchive.id, WorkspaceArchive.state).execution_options(
            populate_existing=True
        )
    )
    assert {str(identity): state for identity, state in states} == {
        stored: "ready",
        going: "uploading",
    }
    # 自己的实例照常传完。
    assert (await finish(going, 4, "b" * 64)).status_code == 200
