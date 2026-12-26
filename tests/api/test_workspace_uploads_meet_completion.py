"""节点报完成、正在合并分片时，别处也在动这一份：以合并的结果为准，文件不丢。"""

from __future__ import annotations

import uuid
from datetime import timedelta

from coreman.core import workspace_archives as archives
from coreman.core import workspace_files as files
from coreman.core.db.models import StoredObject, WorkspaceArchive
from coreman.core.timeutils import utcnow
from tests.api.test_workspace_archives import configure, prepare
from tests.integration.first_writer import meanwhile, uncommitted

SAME = {"path": "v.mp4", "kind": "file", "size": 4, "sha256": "a" * 64, "keep": "30d"}


async def _uploading(app, session, monkeypatch):
    """一份正在传的文件。"""
    cfg, fake, _ = configure(app, monkeypatch)
    bot, _relay, _headers = await prepare(session)
    begun = await files.begin(session, cfg, bot_id=bot.id, now=utcnow(), **SAME)
    await session.commit()
    fake.list_parts = lambda **_: {"Parts": [], "IsTruncated": False}
    return cfg, fake, bot, uuid.UUID(begun["id"])


async def _merge(first, cfg, identity) -> None:
    """合并分片并登记。"""
    archive = await first.get(WorkspaceArchive, identity)
    stored = await first.get(StoredObject, identity)
    await archives.complete(
        first, cfg, archive, stored, parts=[(1, "xxxx")], size=4, sha256="a" * 64, now=utcnow()
    )


async def test_sweeping_leaves_an_upload_that_is_just_completing(
    app, db_engine, db_session, monkeypatch
):
    """传了一整天才传完的那份，清扫恰好也轮到它：跳过，不等它，更不删已经合并的文件。"""
    cfg, fake, _bot, identity = await _uploading(app, db_session, monkeypatch)
    late = utcnow() + archives.UPLOAD_WINDOW + timedelta(minutes=1)
    async with uncommitted(db_engine) as first:
        # 完成请求先锁住这一份，再去对象存储合并：清扫就在合并途中到。
        await first.get(WorkspaceArchive, identity, with_for_update=True)
        aborted, waited = await meanwhile(
            db_engine,
            first,
            lambda s: archives.sweep(s, cfg, late),
            finish=lambda s: _merge(s, cfg, identity),
        )
    assert (aborted, waited) == (0, False)
    assert fake.aborted == [] and fake.deleted == [] and len(fake.objects) == 1
    kept = await db_session.get(WorkspaceArchive, identity, populate_existing=True)
    assert kept is not None and kept.state == "ready"


async def test_storing_again_while_the_first_completes_is_told_it_is_there(
    app, db_engine, db_session, monkeypatch
):
    """同一份内容再存一次：等前一次登记好，答复「已经有了」，不叫节点接着传已合并的那次。"""
    cfg, fake, bot, identity = await _uploading(app, db_session, monkeypatch)
    async with uncommitted(db_engine) as first:
        await first.get(WorkspaceArchive, identity, with_for_update=True)
        again, _waited = await meanwhile(
            db_engine,
            first,
            lambda s: files.begin(s, cfg, bot_id=bot.id, now=utcnow(), **SAME),
            finish=lambda s: _merge(s, cfg, identity),
        )
    assert (again["id"], again["state"]) == (str(identity), "ready")
    assert fake.started == 1
