"""本人在「我的提醒」页删除定时任务：向同事发起的求助一并撤回。"""

from datetime import UTC, datetime

from sqlalchemy import select

from coreman.core.chat import human_collaboration as human
from coreman.core.db.models import BotHumanPartner, InboundEvent, OutboxItem, UserReached
from coreman.core.db.session import make_session_factory
from coreman.runtime.scheduler.cron import run_tick
from tests.api.conftest import login_existing
from tests.api.test_feishu_personal import setup as feishu_setup
from tests.api.test_personal_schedule_api import colleague, spoke_in_group
from tests.api.test_personal_schedules import claim, personal_job


async def test_deleting_on_my_page_withdraws_the_question_without_telling_recipients(
    client, app, db_session, db_engine
):
    """同事已答复、续跑在排队时，本人在「我的提醒」页删掉任务：求助随之撤回，群里不再收到消息。"""
    bot, user, _ = await feishu_setup(db_session, app)
    await spoke_in_group(db_session, bot, "human")
    helper = await colleague(db_session, bot, name="库存专家")
    db_session.add(BotHumanPartner(source_bot_id=bot.id, user_id=helper.id, responsibility="库存"))
    db_session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id="oc_private"))
    job = personal_job(bot, user, target_chats=["oc_team"])
    db_session.add(job)
    await db_session.commit()
    await run_tick(make_session_factory(db_engine), job.next_run_at)
    task = await claim(db_session)
    ask = await human.request_help(
        db_session,
        task=task,
        source=None,
        actor=user.id,
        target_key=f"human:{helper.id}",
        question="昨天的盘点差异是什么原因？",
        cipher=None,
    )
    await human.send_ask(db_session, ask)
    ask.request_message_id = "om_ask"
    reply = InboundEvent(
        bot_id=bot.id,
        platform="feishu",
        platform_msg_id="m-reply",
        kind="message",
        chat_type="single",
        chat_id="p2p-helper",
        sender_platform_user_id="helper",
        payload={"parts": []},
        reply_context={},
    )
    db_session.add(reply)
    await db_session.flush()
    # 任务还在执行别的一轮，续跑排队等它结束。
    await human.record_reply(db_session, ask, event=reply, text="漏扫 3 箱")
    await db_session.commit()
    assert ask.status == "answered"

    await login_existing(client, db_session, user)
    assert (await client.delete(f"/api/self-reminders/{job.id}")).status_code == 200
    await db_session.refresh(ask)
    assert (ask.status, ask.error) == ("cancelled", "定时任务已删除")
    async with app.state.session_factory() as session:
        await human.tick(session, datetime.now(UTC), app.state.cipher)
        await session.commit()
    pushed = await db_session.scalars(
        select(OutboxItem.target).where(OutboxItem.dedupe_key.like(f"cron:hc-{ask.id}%"))
    )
    assert pushed.all() == []
