"""运维命令：python -m coreman.cli contact-sync [--app NAME]（对应 coreman contact-sync）。

另有 `wecom-bots audit`：只读检查每个企业微信 AI 员工机器人是否带着创建者本人的企业微信数据
权限（扫码创建时点了「确认授权」就会带上）。

`feishu-cards preview`：把样例或指定文件编译成飞书富卡片，用某个 AI 员工发给指定成员做
真机视觉回归；默认只校验不发送。

`tower reconcile`：回调丢失时翻 Tower 状态接口补上审批决定，见 core.cloud_proxy.reconcile。

`rules-backup [--apply]`：立即备份一轮员工规则文档（scheduler 每天自动跑），
见 core.bots.rules_backup。

`knowledge status | set | run [--cold-start] [--apply] | chats | exclude | include | purge`：
调度员知识库的设置、状态、立即运行、群黑名单与清除条目
（scheduler 每天自动跑），见 core.kb。

`assistant-keys rewrap [--apply]`：轮换 MASTER_KEY 之后，把个人助理的数据密钥改由新主密钥包裹，
见 core.assistants.keys。

`bots`、`skills`、`approvals`、`systems`、`teams`、`users`、`api`：管理后台常用操作的命令行版本，
以 --as 指定的成员身份经同一套管理 API 执行，见 coreman.admin_cli。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid

from sqlalchemy import select

from coreman import admin_cli
from coreman.api.errors import ApiError
from coreman.core.assistants import access_log
from coreman.core.assistants import keys as assistant_keys
from coreman.core.config import get_settings
from coreman.core.contacts import runner
from coreman.core.db.models import PlatformApp
from coreman.core.db.session import make_engine, make_session_factory
from coreman.core.logging import configure_logging


async def _contact_sync(app_name: str | None) -> int:
    """找到唯一一个具备通讯录同步能力的平台应用（企业微信或飞书）并同步；多条候选时要求 --app 指定。

    Args:
        app_name: --app 指定的平台应用名称，None 表示不限定

    Returns:
        进程退出码：同步成功为 0，候选数不为 1 或同步失败为 1
    """
    settings = get_settings()
    # 日志走 stderr：stdout 只留给下面那行结果 JSON，便于 `| jq` 直接消费
    configure_logging(
        service="cli", instance="contact-sync", level=settings.log_level, stream=sys.stderr
    )
    # 整个通讯录归并在一笔事务里、先排队等跨平台咨询锁：运维命令不套单语句超时。
    engine = make_engine(settings.database_url, command_timeout=None)
    factory = make_session_factory(engine)
    try:
        async with factory() as session:
            stmt = select(PlatformApp).where(
                PlatformApp.enabled.is_(True),
                PlatformApp.capabilities.any("contact_sync"),  # type: ignore[arg-type]
            )
            if app_name:
                stmt = stmt.where(PlatformApp.name == app_name)
            apps = (await session.execute(stmt)).scalars().all()
        if len(apps) != 1:
            names = "、".join(f"{a.name}（{a.platform}）" for a in apps)
            print(
                f"匹配到 {len(apps)} 个具备通讯录同步能力的平台应用，请用 --app 指定名称"
                + (f"：{names}" if names else ""),
                file=sys.stderr,
            )
            return 1
        try:
            run = await runner.start_run(factory, apps[0].id, None)
            done = await runner.execute_run(factory, settings.build_cipher(), run.id)
        except ApiError as exc:
            print(exc.message, file=sys.stderr)
            return 1
        result = {
            "run_id": done.id,
            "status": done.status,
            "stats": done.stats,
            "error": done.error,
        }
        print(json.dumps(result, ensure_ascii=False))
        return 0 if done.status == "success" else 1
    finally:
        await engine.dispose()


async def _skills_sync(url: str, source: str) -> int:
    from coreman.core.knowledge.catalog_sync import fetch_catalog, sync_catalog

    settings = get_settings()
    try:
        entries = await asyncio.to_thread(fetch_catalog, url)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    engine = make_engine(settings.database_url)
    try:
        async with make_session_factory(engine)() as session:
            result = await sync_catalog(
                session,
                source_key=source,
                url=url,
                entries=entries,
                cipher=settings.build_cipher(),
            )
            await session.commit()
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        await engine.dispose()


async def _wecom_bots_audit() -> int:
    """逐个企业微信 AI 员工机器人：换令牌、查授权人、试一次只读调用，看凭证是否带数据权限。

    AI 员工机器人代表的是扫码创建它的人；带着数据权限时，拿到它凭证的人就能以那个人的身份读写
    企业微信。个人工具用的是成员各自绑定的授权机器人，AI 员工机器人不需要这些权限。
    """
    from coreman.core.db.models import Bot
    from coreman.core.wecom_personal import gateway, policy

    settings = get_settings()
    configure_logging(
        service="cli", instance="wecom-bots-audit", level=settings.log_level, stream=sys.stderr
    )
    engine = make_engine(settings.database_url)
    cipher = settings.build_cipher()
    rows = []
    try:
        async with make_session_factory(engine)() as session:
            bots = (
                await session.scalars(
                    select(Bot).where(Bot.platform == "wecom").order_by(Bot.name, Bot.id)
                )
            ).all()
        for bot in bots:
            row: dict[str, object] = {"bot": bot.name, "enabled": bot.enabled}
            rows.append(row)
            try:
                bot_id, secret = policy.bot_credentials(cipher, bot)
            except (ValueError, KeyError, TypeError):
                row["error"] = "missing_credentials"
                continue
            row["wecom_bot_id"] = bot_id
            try:
                token = await gateway.fetch_token(bot_id, secret)
                identity = await gateway.whoami(token)
            except gateway.GatewayError as exc:
                row["error"] = exc.code
                continue
            row["represents"] = identity.authorizer_name
            try:
                await gateway.invoke(
                    token,
                    "/contact/users/search",
                    {"keywords": [identity.authorizer_name or identity.bot_name or "a"]},
                )
            except gateway.GatewayError as exc:
                if exc.code == "wecom_error" and exc.errcode in (850001, 850002, 850003):
                    row["data_access"] = False
                else:
                    row["error"] = exc.code
                continue
            row["data_access"] = True
    finally:
        await engine.dispose()
    print(json.dumps(rows, ensure_ascii=False, indent=2))
    flagged = [row["bot"] for row in rows if row.get("data_access")]
    if flagged:
        print(
            f"{len(flagged)} 个机器人带着创建者本人的企业微信数据权限："
            + "、".join(str(name) for name in flagged)
            + "。建议创建者在电脑端企业微信「工作台 → 智能机器人 → 该机器人 → 可使用权限」"
            "中取消授权；另请确认这些机器人的「使用模式」是「多人使用」。",
            file=sys.stderr,
        )
    return 0


async def _tower_reconcile() -> int:
    from coreman.core.cloud_proxy import reconcile
    from coreman.core.settings_store import SettingsStore

    settings = get_settings()
    key = settings.tower_sender_key.get_secret_value() if settings.tower_sender_key else ""
    if not settings.tower_url or not key:
        print("缺少 TOWER_URL 或 TOWER_SENDER_KEY 配置，无法对账", file=sys.stderr)
        return 1
    configure_logging(
        service="cli", instance="tower-reconcile", level=settings.log_level, stream=sys.stderr
    )
    engine = make_engine(settings.database_url)
    factory = make_session_factory(engine)
    try:
        stats = await reconcile.run(
            factory, SettingsStore(factory), tower_url=settings.tower_url, sender_key=key
        )
    except reconcile.ReconcileError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    print(json.dumps(stats))
    return 0


async def _rules_backup(apply: bool) -> int:
    from datetime import UTC, datetime

    from coreman.core.bots import rules_backup
    from coreman.core.runtime_nodes import transport as runtime_transport
    from coreman.core.settings_store import SettingsStore

    settings = get_settings()
    repo = settings.rules_backup_repo or ""
    token = settings.rules_backup_token.get_secret_value() if settings.rules_backup_token else ""
    if not repo or not token:
        print("缺少 RULES_BACKUP_REPO 或 RULES_BACKUP_TOKEN 配置", file=sys.stderr)
        return 1
    configure_logging(
        service="cli", instance="rules-backup", level=settings.log_level, stream=sys.stderr
    )
    engine = make_engine(settings.database_url)
    factory = make_session_factory(engine)
    runtime_transport.configure(factory)
    try:
        report = await rules_backup.run(factory, repo, token, datetime.now(UTC), apply=apply)
        if apply:
            await SettingsStore(factory).set(rules_backup.STATE_KEY, report)
    except rules_backup.BackupError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        runtime_transport.configure(None)
        await engine.dispose()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


async def _knowledge(args: argparse.Namespace) -> int:
    from datetime import UTC, datetime

    from coreman.core.kb import runner
    from coreman.core.runtime_nodes import transport as runtime_transport
    from coreman.core.settings_store import SettingsStore

    settings = get_settings()
    configure_logging(
        service="cli", instance="knowledge", level=settings.log_level, stream=sys.stderr
    )
    engine = make_engine(settings.database_url)
    factory = make_session_factory(engine)
    store = SettingsStore(factory)
    runtime_transport.configure(factory)
    try:
        if args.operation == "set":
            enabled = True if args.enable else False if args.disable else None
            await runner.configure(
                factory,
                store,
                bot_key=args.bot,
                enabled=enabled,
                hour=args.hour,
                timezone=args.timezone,
                seven_day=args.quota_7d,
                five_hour=args.quota_5h,
                review=args.review,
                keywords=args.keywords.split(",") if args.keywords is not None else None,
            )
        result: object
        if args.operation == "run":
            result = await runner.run(
                factory,
                store,
                datetime.now(UTC),
                apply=args.apply,
                cold_start=args.cold_start,
                limit=args.limit,
                cipher=settings.build_cipher(),
            )
        elif args.operation == "chats":
            result = await runner.chat_rows(factory)
        elif args.operation == "exclude":
            purged = await runner.exclude_chat(factory, store, args.platform, args.chat_id)
            result = {"excluded": args.chat_id, "purged_items": purged}
        elif args.operation == "include":
            done = await runner.include_chat(factory, store, args.platform, args.chat_id)
            result = {"included": args.chat_id if done else None}
        elif args.operation == "purge":
            ids = [int(str(value).upper().removeprefix("K-")) for value in args.items]
            purged = await runner.purge_items(factory, store, ids)
            # 能清就当场把 Wiki 里的内容也清掉；现在没有可用的后端时留给下一次运行。
            result = {
                "purged_items": purged,
                "cleanup": await runner.cleanup(factory, store, datetime.now(UTC)),
            }
        else:
            result = await runner.status(factory, store)
    except ValueError:
        print("条目编号要写成 K-123 这样", file=sys.stderr)
        return 1
    except runner.KnowledgeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        runtime_transport.configure(None)
        await engine.dispose()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


async def _assistant_keys_rewrap(apply: bool) -> int:
    """把个人助理的数据密钥改由当前主密钥包裹；不加 --apply 只统计、不落库。"""
    settings = get_settings()
    configure_logging(
        service="cli", instance="assistant-keys", level=settings.log_level, stream=sys.stderr
    )
    engine = make_engine(settings.database_url, command_timeout=None)
    try:
        async with make_session_factory(engine)() as session:
            touched: list[uuid.UUID] = []
            current, changed = await assistant_keys.rewrap(
                session, settings.build_cipher(), touched=touched
            )
            if apply:
                # 这条命令解开并重新包裹了数据密钥，没有读任何内容：照样让所有者看得到。
                # 与重新包裹在同一个事务里提交。
                for bot_id in await access_log.bots_of(session, touched):
                    await access_log.record(session, bot_id, None, "cli.rewrap")
                await session.commit()
            else:
                await session.rollback()
    finally:
        await engine.dispose()
    print(json.dumps({"current": current, "rewrapped" if apply else "stale": changed}))
    return 0


def _preview_texts(args: argparse.Namespace) -> dict[str, str] | None:
    """预览内容：--file 文件、--sample 某个样例，都不给就是全部样例。"""
    from coreman.core.feishu_cards.samples import SAMPLES

    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            return {args.file: fh.read()}
    if args.sample:
        if args.sample not in SAMPLES:
            print(f"没有样例 {args.sample}，可选：{'、'.join(SAMPLES)}", file=sys.stderr)
            return None
        return {args.sample: SAMPLES[args.sample]}
    return dict(SAMPLES)


async def _feishu_preview(args: argparse.Namespace, texts: dict[str, str]) -> int:
    from coreman.core.feishu_cards import preview

    settings = get_settings()
    engine = make_engine(settings.database_url)
    try:
        factory = make_session_factory(engine)
        target = await preview.resolve(factory, bot_key=args.bot, to=args.to)
        ok = await preview.run(
            target,
            settings.build_cipher(),
            texts,
            apply=args.apply,
            stream=args.stream,
            people=await preview.people_of(factory, texts),
        )
    except preview.PreviewError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        await engine.dispose()
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    """CLI 入口：运维命令（contact-sync、skills sync、wecom-bots audit、feishu-cards preview）
    与管理命令（见 coreman.admin_cli）。"""
    parser = argparse.ArgumentParser(prog="coreman.cli", description="CoreMan 运维命令")
    sub = parser.add_subparsers(dest="command", required=True)
    cs = sub.add_parser("contact-sync", help="同步企业微信或飞书通讯录")
    cs.add_argument("--app", default=None, help="平台应用名称（多个应用时必填）")
    skills = sub.add_parser("skills", help="技能目录维护")
    operations = skills.add_subparsers(dest="operation", required=True)
    sync = operations.add_parser("sync", help="从已登记来源同步技能展示元数据")
    sync.add_argument("url", help="已登记的 marketplace Git 地址")
    sync.add_argument("--source", required=True, help="来源标识")
    admin_cli.register_skills(operations)
    admin_cli.register(sub)
    wecom = sub.add_parser("wecom-bots", help="企业微信 AI 员工机器人检查")
    wecom_ops = wecom.add_subparsers(dest="operation", required=True)
    wecom_ops.add_parser("audit", help="只读检查机器人是否带着创建者的企业微信数据权限")
    tower = sub.add_parser("tower", help="Tower 审批")
    tower_ops = tower.add_subparsers(dest="operation", required=True)
    tower_ops.add_parser("reconcile", help="翻 Tower 状态接口，补上丢失回调的审批决定")
    backup = sub.add_parser("rules-backup", help="立即备份员工规则文档到共用 GitHub 仓库")
    backup.add_argument("--apply", action="store_true", help="真正提交；不加只读取并列出改动")
    kb = sub.add_parser("knowledge", help="调度员知识库")
    kb_ops = kb.add_subparsers(dest="operation", required=True)
    kb_ops.add_parser("status", help="查看设置、条目计数和最近几次运行")
    kb_set = kb_ops.add_parser("set", help="指定承接员工、开关和运行时间")
    kb_set.add_argument("--bot", default=None, help="承接知识库的 AI 员工标识（必须是调度员）")
    kb_toggle = kb_set.add_mutually_exclusive_group()
    kb_toggle.add_argument("--enable", action="store_true", help="开启每天自动运行")
    kb_toggle.add_argument("--disable", action="store_true", help="关闭每天自动运行")
    kb_set.add_argument("--hour", type=int, default=None, help="每天几点开始（0-23）")
    kb_set.add_argument("--timezone", default=None, help="上面这个钟点的时区，如 Asia/Shanghai")
    kb_set.add_argument("--quota-7d", type=int, default=None, help="7 天额度用到百分之几就不再用")
    kb_set.add_argument("--quota-5h", type=int, default=None, help="5 小时额度用到百分之几就不再用")
    kb_run = kb_ops.add_parser("run", help="立即抽取并编译一次")
    kb_run.add_argument("--apply", action="store_true", help="真正运行；不加只列出会读多少材料")
    kb_run.add_argument("--cold-start", action="store_true", help="清空进度，从头对已有数据跑一轮")
    kb_run.add_argument("--limit", type=int, default=None, help="这次最多抽取多少批")
    kb_set.add_argument(
        "--review",
        choices=("daily", "weekly", "off"),
        default=None,
        help="审阅通知多久发一次：每次运行后、每周汇总，或不发",
    )
    kb_set.add_argument(
        "--keywords", default=None, help="敏感群名关键词，逗号分隔；群名带其中一个就不读这个群"
    )
    kb_ops.add_parser("chats", help="列出见过的群：在读的、自动跳过的（带原因）、黑名单里的")
    for name, text in (
        ("exclude", "把一个群加进黑名单，并清除已经从它抽出来的条目"),
        ("include", "把一个群移出黑名单；从今天之后的对话读起"),
    ):
        kb_chat = kb_ops.add_parser(name, help=text)
        kb_chat.add_argument("chat_id", help="群的标识（见 chats 的输出）")
        kb_chat.add_argument("--platform", default="feishu", choices=("feishu", "wecom"))
    kb_purge = kb_ops.add_parser("purge", help="清除指定条目，并把它们的内容从 Wiki 里去掉")
    kb_purge.add_argument("items", nargs="+", metavar="K-编号", help="条目编号，如 K-123")
    akeys = sub.add_parser("assistant-keys", help="个人助理数据密钥")
    akeys_ops = akeys.add_subparsers(dest="operation", required=True)
    rewrap = akeys_ops.add_parser("rewrap", help="主密钥轮换后重新包裹数据密钥")
    rewrap.add_argument("--apply", action="store_true", help="真正写入；不加只统计")
    cards = sub.add_parser("feishu-cards", help="飞书富卡片")
    cards_ops = cards.add_subparsers(dest="operation", required=True)
    pv = cards_ops.add_parser("preview", help="编译样例或文件并发给指定成员，做真机视觉回归")
    pv.add_argument("--to", required=True, help="接收人的登录名或姓名（需有飞书身份）")
    pv.add_argument("--bot", default=None, help="AI 员工标识（只有一个飞书 AI 员工时可省略）")
    pv.add_argument("--sample", default=None, help="只发某个样例；不给则发全部样例")
    pv.add_argument("--file", default=None, help="改用这个 Markdown 文件的内容")
    pv.add_argument("--stream", action="store_true", help="第一张卡按线上流程流式发送")
    pv.add_argument("--apply", action="store_true", help="真正发送；不加只做飞书校验")
    args = parser.parse_args(argv)
    if getattr(args, "local", None):
        return int(args.local(args))
    if getattr(args, "admin", None):
        return admin_cli.run(args)
    if args.command == "feishu-cards" and args.operation == "preview":
        texts = _preview_texts(args)
        return 2 if texts is None else asyncio.run(_feishu_preview(args, texts))
    if args.command == "wecom-bots" and args.operation == "audit":
        return asyncio.run(_wecom_bots_audit())
    if args.command == "skills" and args.operation == "sync":
        return asyncio.run(_skills_sync(args.url, args.source))
    if args.command == "tower" and args.operation == "reconcile":
        return asyncio.run(_tower_reconcile())
    if args.command == "contact-sync":
        return asyncio.run(_contact_sync(args.app))
    if args.command == "assistant-keys" and args.operation == "rewrap":
        return asyncio.run(_assistant_keys_rewrap(args.apply))
    if args.command == "knowledge":
        return asyncio.run(_knowledge(args))
    if args.command == "rules-backup":
        return asyncio.run(_rules_backup(args.apply))
    return 2


if __name__ == "__main__":
    sys.exit(main())
