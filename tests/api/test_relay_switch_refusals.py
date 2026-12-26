"""换运行时的规则里当场就该拒绝的：目标上没有能用的模型；没人在场时员工或他的创建人已停用。"""

import uuid

import pytest
from sqlalchemy import update

from coreman.core.bots.switch_relay import SwitchError, validate_switch
from coreman.core.db.models import Bot, ModelCatalog, RelayServer, User
from tests.api.test_bots_extra import _setup


async def test_switch_to_a_runtime_without_any_usable_model_is_refused(client, db_session):
    created, ids, _ = await _setup(client, db_session)
    await db_session.execute(
        update(ModelCatalog).where(ModelCatalog.provider == "codex").values(retired=True)
    )
    await db_session.commit()
    response = await client.post(
        f"/api/admin/bots/{created['id']}/switch-relay",
        json={"relay_server_id": ids["codex01"]},
        headers={"If-Match": f'"{created["version"]}"'},
    )
    assert response.status_code == 422, response.text
    assert response.json()["message"] == "目标运行时没有可用模型"
    bot = await db_session.get(Bot, uuid.UUID(created["id"]))
    assert (str(bot.relay_server_id), bot.model) == (ids["claude01"], created["model"])


@pytest.mark.parametrize("gone", ["employee", "creator"])
async def test_nobody_is_moved_automatically_once_disabled(client, db_session, gone):
    """排队等自动切换期间员工停用了、或创建人离职了：不再替他换。有人在场时照旧能换。"""
    created, ids, _ = await _setup(client, db_session)
    bot = await db_session.get(Bot, uuid.UUID(created["id"]))
    creator = await db_session.get(User, bot.created_by)
    target = await db_session.get(RelayServer, uuid.UUID(ids["codex01"]))

    async def ask(*, unattended: bool) -> str:
        return await validate_switch(
            db_session,
            bot=bot,
            target=target,
            model=None,
            actor=creator,
            member_ids=set(),
            unattended=unattended,
        )

    picked = await ask(unattended=True)
    assert picked.startswith("codex/")
    if gone == "employee":
        bot.enabled = False
    else:
        creator.status = "disabled"
    await db_session.commit()
    with pytest.raises(SwitchError) as refused:
        await ask(unattended=True)
    assert refused.value.status == 403 and "不自动切换" in refused.value.message
    assert await ask(unattended=False) == picked
