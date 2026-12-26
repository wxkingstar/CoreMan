"""群里点「确认」执行飞书写入时进程中途断掉：再点一次也不会重复执行。"""

import httpx
import pytest
import respx
from sqlalchemy import select

from coreman.core.db.models import InteractionState
from coreman.core.db.session import make_session_factory
from coreman.runtime.worker.card_actions import CardActionHandler
from tests.api.test_feishu_group_write import (
    delete_route,
    pending_delete,
    press,
    run_click,
)
from tests.integration.worker_helpers import build_ctx


async def test_a_write_cut_off_midway_is_not_run_again(client, app, db_session, db_engine):
    bot, _, task, state = await pending_delete(client, app, db_session)
    # 出错回滚会让会话里的对象过期，编号先取出来。
    state_id = state.id
    seen = []

    async def cut_off(request):
        # 飞书已经收下请求，进程在这时断掉；别的进程此刻看到的状态必须已经是「已提交」。
        async with make_session_factory(db_engine)() as other:
            seen.append(
                await other.scalar(
                    select(InteractionState.status).where(InteractionState.id == state_id)
                )
            )
        raise RuntimeError("worker gone")

    first = await press(db_session, bot, task, state_id)
    with respx.mock as mock:
        route = delete_route(mock)
        route.mock(side_effect=cut_off)
        with pytest.raises(RuntimeError, match="worker gone"):
            await CardActionHandler().run(build_ctx(db_engine, first))
        route.mock(return_value=httpx.Response(200, json={"code": 0, "data": {}}))
        again = await press(db_session, bot, task, state_id)
        assert await run_click(db_session, db_engine, again) == "expired"
        assert route.call_count == 1
    assert seen == ["submitted"]
