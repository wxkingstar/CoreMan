"""管理命令：定时任务的各个修改选项、测试通知与执行记录，公告范围，查看和填写凭证表单。"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.bus import outbox
from coreman.core.crypto import Cipher
from coreman.core.db.models import (
    Announcement,
    Bot,
    CredentialRequest,
    CronJob,
    CronRun,
    OutboxItem,
    User,
    UserIdentity,
    UserReached,
)
from coreman.core.personal_credentials import service, store
from tests.api.conftest import MASTER_KEY
from tests.api.test_admin_cli import add_user, cli  # noqa: F401
from tests.integration.credential_helpers import BODY, cap_for, owner
from tests.integration.test_group_dispatch import another_bot
from tests.integration.worker_helpers import seed_bot

HOOK = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=synthetic-job-secret"


async def _reachable(session: AsyncSession, bot: Bot, user: User) -> None:
    """这位成员绑定了平台身份、和 AI 员工私聊过：通知发得到他。"""
    session.add(
        UserIdentity(user_id=user.id, platform=bot.platform, platform_user_id=f"p-{user.id}")
    )
    session.add(UserReached(bot_id=bot.id, user_id=user.id, platform_chat_id=f"chat-{user.id}"))
    await session.commit()


async def _job(session: AsyncSession, **values: Any) -> tuple[Bot, CronJob]:
    """创建者名下一个每天 9 点跑的任务，已经配好各种通知对象。"""
    bot, _, _ = await seed_bot(session)
    creator = await session.get(User, bot.created_by)
    assert creator is not None
    await _reachable(session, bot, creator)
    defaults: dict[str, Any] = {
        "target_users": [creator.id],
        "target_chats": ["g-old"],
        "notify_emails": ["old@example.test"],
        "next_run_at": datetime(2099, 1, 1, tzinfo=UTC),
    }
    job = CronJob(
        bot_id=bot.id,
        created_by=creator.id,
        name="日报",
        cron_expression="0 9 * * *",
        prompt="汇总昨天的数据",
        **{**defaults, **values},
    )
    session.add(job)
    await session.commit()
    return bot, job


async def _set(cli, session: AsyncSession, job: CronJob, *options: str) -> str:  # type: ignore[no-untyped-def]  # noqa: F811
    code, out, err = await cli("cron", "set", "日报", *options, "--as", "creator")
    assert code == 0, err
    await session.refresh(job)
    return str(out)


async def test_cron_switches_between_once_and_recurring(cli, db_session):  # noqa: F811
    _, job = await _job(db_session)
    await _set(cli, db_session, job, "--at", "2098-01-01T09:00:00+08:00")
    assert (job.schedule_kind, job.run_at) == ("once", datetime(2098, 1, 1, 1, tzinfo=UTC))
    assert job.next_run_at == job.run_at
    code, out, _ = await cli("cron", "show", "日报", "--as", "creator")
    assert code == 0 and "一次 2098-01-01" in out

    await _set(cli, db_session, job, "--cron", "30 8 * * 1", "--timezone", "UTC")
    assert (job.schedule_kind, job.run_at) == ("recurring", None)
    assert (job.cron_expression, job.timezone) == ("30 8 * * 1", "UTC")


async def test_cron_takes_long_texts_from_files_and_clears_with_empty_ones(
    cli,  # noqa: F811
    db_session,
    tmp_path,
):
    _, job = await _job(db_session)
    for name, text in {
        "prompt.md": "读取附件里的模板\n再汇总",
        "system.md": "只用中文回答",
        "check.py": 'def should_trigger(ctx):\n    return {"trigger": True}\n',
        "empty": "",
    }.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    await _set(
        cli, db_session, job,
        "--prompt-file", str(tmp_path / "prompt.md"),
        "--system-prompt-file", str(tmp_path / "system.md"),
        "--precheck-file", str(tmp_path / "check.py"),
        "--precheck-timeout", "45",
        "--expires", "2098-06-01T00:00:00+00:00",
    )  # fmt: skip
    assert (job.prompt, job.system_prompt) == ("读取附件里的模板\n再汇总", "只用中文回答")
    assert job.precheck_script.startswith("def should_trigger")
    assert job.precheck_timeout_seconds == 45
    assert job.expires_at == datetime(2098, 6, 1, tzinfo=UTC)

    empty = str(tmp_path / "empty")
    await _set(cli, db_session, job, "--system-prompt-file", empty, "--precheck-file", empty)
    assert (job.system_prompt, job.precheck_script) == (None, None)
    # 只清给出的那几项。
    assert job.prompt.startswith("读取附件") and job.expires_at is not None
    await _set(cli, db_session, job, "--expires", "")
    assert job.expires_at is None


async def test_cron_recipients_are_replaced_or_cleared(cli, db_session):  # noqa: F811
    bot, job = await _job(db_session)
    alice = await add_user(db_session, "alice")
    await _reachable(db_session, bot, alice)
    await _set(cli, db_session, job, "--to-user", "alice", "--to-chat", "g-1", "--to-chat", "g-2")
    assert (job.target_users, job.target_chats) == ([alice.id], ["g-1", "g-2"])
    assert job.notify_emails == ["old@example.test"]
    # 先清空、再加给出的：已离开的人和旧的群不会再收到。
    await _set(cli, db_session, job, "--clear-targets", "--email", "new@example.test")
    assert (job.target_users, job.target_chats) == ([], [])
    assert job.notify_emails == ["new@example.test"]


async def test_cron_webhook_address_turns_the_switch_on_and_stays_private(cli, db_session):  # noqa: F811
    _, job = await _job(db_session)
    shown = await _set(cli, db_session, job, "--webhook-url", HOOK)
    assert job.notify_webhook is True
    cipher = Cipher(base64.b64decode(MASTER_KEY))
    assert cipher.decrypt(job.notify_webhook_url_enc, "notifications.webhook_url") == HOOK
    code, out, _ = await cli("cron", "show", "日报", "--as", "creator")
    line = next(x for x in out.splitlines() if x.startswith("企微群通知"))
    assert code == 0 and line.endswith("是")
    assert "synthetic-job-secret" not in shown + out
    # 只关开关时地址留着；清掉地址时开关一起关。
    await _set(cli, db_session, job, "--webhook", "off")
    assert job.notify_webhook is False and job.notify_webhook_url_enc is not None
    await _set(cli, db_session, job, "--webhook", "on")
    assert job.notify_webhook is True
    # 同时说了先关着，就只换地址。
    await _set(cli, db_session, job, "--webhook-url", HOOK, "--webhook", "off")
    assert job.notify_webhook is False
    await _set(cli, db_session, job, "--webhook-url", "")
    assert (job.notify_webhook, job.notify_webhook_url_enc) == (False, None)


async def test_test_notification_names_who_cannot_be_reached(cli, db_session):  # noqa: F811
    bot, job = await _job(db_session, target_chats=[], notify_emails=[])
    bob = await add_user(db_session, "bob")
    job.target_users = [bot.created_by, bob.id]
    await db_session.commit()

    code, out, err = await cli("cron", "test-notification", "日报", "--as", "creator")
    # 有人收不到就不能算成功，还要说是谁、为什么。
    assert code == 1 and not err
    assert "已排队 1 条测试通知" in out and "notification-tests" in out
    assert f"user:{bob.id}：recipient_unbound" in out and str(bot.created_by) not in out
    item = (await db_session.scalars(select(OutboxItem))).one()
    assert item.target["recipient_user_id"] == str(bot.created_by)
    assert "日报" in item.payload["markdown"]
    code, out, err = await cli("cron", "notification-tests", "日报", "--as", "creator")
    assert code == 0, err
    row = out.splitlines()[1].split()
    assert row[:4] == [str(item.id), "wecom", "pending", "0"]

    await db_session.refresh(job)
    job.target_users = [bot.created_by]
    await db_session.commit()
    code, out, err = await cli("cron", "test-notification", "日报", "--as", "creator")
    assert code == 0 and "已排队 1 条测试通知" in out, err


async def test_run_records_show_the_outcome_and_how_many_are_left_out(cli, db_session):  # noqa: F811
    bot, job = await _job(db_session)
    sent = await outbox.add(
        db_session,
        bot_id=bot.id,
        platform="wecom",
        kind="send",
        dedupe_key="cron:1:group:g-old:0",
        target={"chat_id": "g-old"},
        payload={"markdown": "日报"},
    )
    assert sent is not None
    sent.status = "sent"

    def run(day: int, **values: Any) -> CronRun:
        started = datetime(2026, 1, day, 1, tzinfo=UTC)
        return CronRun(
            cron_job_id=job.id,
            bot_id=bot.id,
            job_name=job.name,
            prompt=job.prompt,
            started_at=started,
            finished_at=started + timedelta(minutes=3),
            **values,
        )

    db_session.add(
        run(
            5,
            status="success",
            trigger_kind="manual",
            input_tokens=1200,
            output_tokens=34,
            delivery={"outbox_ids": [sent.id]},
        )
    )
    await db_session.flush()
    db_session.add(run(6, status="failed", error_message="数据源连不上"))
    await db_session.commit()

    code, out, err = await cli("cron", "runs", "日报", "--as", "creator")
    assert code == 0, err
    _, newest, oldest = out.splitlines()
    assert "scheduled" in newest and "failed" in newest and "2026-01-06T01:00" in newest
    assert "2026-01-06T01:03" in newest
    assert "数据源连不上" in newest and "0/0" in newest
    assert "manual" in oldest and "success" in oldest and "1200/34" in oldest
    assert "sent" in oldest

    code, out, err = await cli("cron", "runs", "日报", "--limit", "1", "--as", "creator")
    assert code == 0, err
    assert "2026-01-06" in out and "2026-01-05" not in out
    assert "共 2 条，只显示最新 1 条" in out


@pytest.mark.parametrize("before", ["bot", "relay"])
@pytest.mark.parametrize("target", ["bot", "relay", "global"])
async def test_announcement_scope_follows_the_given_target(cli, db_session, before, target):  # noqa: F811
    """改范围时原来的目标要一起清掉：公告只对新目标生效。"""
    bot, relay, _ = await seed_bot(db_session)
    await add_user(db_session, "carol", "ai_committee")
    bot_id, relay_id = bot.id, relay.id
    scopes = {"bot": (bot_id, None), "relay": (None, relay_id), "global": (None, None)}
    row = Announcement(
        scope=before,
        bot_id=scopes[before][0],
        relay_server_id=scopes[before][1],
        content="今晚维护",
        created_by=bot.created_by,
    )
    db_session.add(row)
    await db_session.commit()
    options = {
        "bot": ("--bot", "sales_bot"),
        "relay": ("--relay", "node-1 / claude"),
        "global": ("--global",),
    }[target]
    code, _, err = await cli("announcements", "set", str(row.id)[:8], *options, "--as", "carol")
    assert code == 0, err
    await db_session.refresh(row)
    assert (row.scope, row.bot_id, row.relay_server_id) == (target, *scopes[target])
    # 没提到的内容不变。
    assert row.content == "今晚维护"


async def test_announcement_text_and_window(cli, db_session, tmp_path):  # noqa: F811
    _, relay, _ = await seed_bot(db_session)
    await add_user(db_session, "carol", "ai_committee")
    row = Announcement(scope="relay", relay_server_id=relay.id, content="旧内容")
    db_session.add(row)
    await db_session.commit()
    ref = str(row.id)[:8]
    content = tmp_path / "notice.md"
    content.write_text("今晚 22 点维护\n预计半小时", encoding="utf-8")

    code, _, err = await cli(
        "announcements", "set", ref, "--content-file", str(content),
        "--start", "2098-01-01T09:00:00+08:00", "--as", "carol",
    )  # fmt: skip
    assert code == 0, err
    await db_session.refresh(row)
    assert row.content == "今晚 22 点维护\n预计半小时"
    assert (row.start_at, row.end_at) == (datetime(2098, 1, 1, 1, tzinfo=UTC), None)
    code, out, err = await cli("announcements", "show", ref, "--as", "carol")
    assert code == 0, err
    assert "运行时 node-1 / claude" in out and "未开始" in out
    assert out.endswith("\n今晚 22 点维护\n预计半小时\n")

    code, _, err = await cli("announcements", "set", ref, "--start", "", "--as", "carol")
    assert code == 0, err
    await db_session.refresh(row)
    assert row.start_at is None


async def test_editing_a_stopped_announcement_does_not_bring_it_back(cli, db_session):  # noqa: F811
    """接口按整条公告保存、没给启用状态就当启用：没提到的字段要原样带回去。"""
    bot, _, _ = await seed_bot(db_session)
    await add_user(db_session, "carol", "ai_committee")
    window = (datetime(2098, 1, 1, tzinfo=UTC), datetime(2098, 1, 2, tzinfo=UTC))
    row = Announcement(
        scope="bot",
        bot_id=bot.id,
        content="旧内容",
        is_active=False,
        start_at=window[0],
        end_at=window[1],
    )
    db_session.add(row)
    await db_session.commit()

    code, _, err = await cli(
        "announcements", "set", str(row.id)[:8], "--content", "新内容", "--as", "carol"
    )
    assert code == 0, err
    await db_session.refresh(row)
    assert (row.content, row.is_active) == ("新内容", False)
    assert (row.scope, row.bot_id, row.start_at, row.end_at) == ("bot", bot.id, *window)


async def _form(session: AsyncSession) -> tuple[Bot, User, CredentialRequest, str, Cipher]:
    """AI 员工向 owner 要两项凭证；其中一项他给另一位员工填过。返回那条已有凭证的 id。"""
    bot, user, task, cipher = await owner(session)
    await service.open_request(
        session, cipher, cap_for(bot, user, task), BODY, base_url="https://coreman.example.com"
    )
    saved = await store.create(
        session,
        cipher,
        user_id=user.id,
        env_key="DEMO_PIN",
        label="备用 PIN",
        secret=True,
        value="pin-778899",
    )
    other = await another_bot(session, bot, "ops_bot", "运营")
    await store.bind(session, saved, bot_id=other.id, env_key="DEMO_PIN")
    await session.commit()
    row = (await session.scalars(select(CredentialRequest))).one()
    return bot, user, row, str(saved.id), cipher


async def test_credential_form_is_viewed_and_filled_from_the_command_line(
    cli,  # noqa: F811
    db_session,
    tmp_path,
):
    bot, user, row, saved, cipher = await _form(db_session)
    form = str(row.id)
    code, out, err = await cli("me", "credential-request", form, "--as", "owner")
    assert code == 0, err
    assert bot.name in out and BODY["purpose"] in out and "open" in out
    asked = {line.split()[0]: line for line in out.splitlines() if line.startswith("DEMO_")}
    assert set(asked) == {"DEMO_USERNAME", "DEMO_PIN"}
    # 要填的项与可沿用的凭证（有 id 才能写进 --use），都不显示值。
    assert "账号" in asked["DEMO_USERNAME"] and asked["DEMO_USERNAME"].endswith("否")
    assert saved in asked["DEMO_PIN"] and "备用 PIN" in asked["DEMO_PIN"]
    assert "pin-778899" not in out and "不会发送给 AI 模型" in out

    values = tmp_path / "values.json"
    values.write_text('{"DEMO_USERNAME": "alice-778899"}', encoding="utf-8")
    code, out, err = await cli(
        "me", "credential-submit", form, "--values-file", str(values),
        "--use", f"DEMO_PIN={saved}", "--as", "owner",
    )  # fmt: skip
    assert code == 0, err
    assert "DEMO_PIN" in out and "DEMO_USERNAME" in out and "alice-778899" not in out + err
    await db_session.refresh(row)
    assert row.status == "submitted"
    injected = await store.injected(db_session, cipher, bot_id=bot.id, user_id=user.id)
    assert injected.env == {"DEMO_USERNAME": "alice-778899", "DEMO_PIN": "pin-778899"}


async def test_credential_form_refuses_a_bad_values_file_without_echoing_it(
    cli,  # noqa: F811
    db_session,
    tmp_path,
):
    _, _, row, _, _ = await _form(db_session)
    values = tmp_path / "values.json"
    for text, reason in (
        ('{"DEMO_PIN": pin-445566}', "不是合法 JSON"),
        (json.dumps(["pin-445566"]), "应为 JSON 对象"),
    ):
        values.write_text(text, encoding="utf-8")
        code, out, err = await cli(
            "me", "credential-submit", str(row.id), "--values-file", str(values), "--as", "owner"
        )
        assert code == 1 and reason in err
        # 文件里可能就是密钥：报错不能带出内容。
        assert "445566" not in out + err
    await db_session.refresh(row)
    assert row.status == "open"
