"""技能管理：技能目录、来源同步、批量升级与环境组预设。"""

from __future__ import annotations

import argparse
import json
from typing import Any

from coreman.admin_cli import output
from coreman.admin_cli.base import add_yes, changed, leaf, on_off, pairs, read_text, require_yes
from coreman.admin_cli.client import AdminClient, CliError

SKILLS = "/api/admin/skills"
SOURCES = "/api/admin/skill-sources"
PRESETS = "/api/admin/env-presets"
# PUT /skills/{id} 是整份替换：取回现值、改动给出的字段、原样回传其余字段。
# mcp_config 不回传：缺省时服务端保留原有的加密配置。
SKILL_FIELDS = (
    "name",
    "source_id",
    "description",
    "category",
    "security_level",
    "version",
    "env_groups",
    "selectable_env_groups",
    "data_sources",
    "default_data_source",
    "doris_enabled_groups",
    "user_env_vars",
    "install_type",
    "external_repo_url",
    "security_prompt_template",
    "enabled",
)


def register(ops: Any) -> None:
    """挂到已有的 `skills` 命令下（与 `skills sync` 并列）。"""
    p = leaf(ops, "list", "列出技能目录", list_skills)
    p.add_argument("--status", choices=("enabled", "disabled"))
    leaf(ops, "show", "查看技能详情", show).add_argument("skill", help="技能名称或 id")
    leaf(ops, "enable", "在目录中启用技能", enable).add_argument("skill")
    leaf(ops, "disable", "在目录中停用技能", disable).add_argument("skill")
    p = leaf(ops, "set", "修改技能目录信息（只改给出的字段）", set_skill)
    p.add_argument("skill")
    p.add_argument("--description")
    p.add_argument("--category")
    p.add_argument("--security-level", choices=("public", "internal"), help="internal 安装需审批")
    p.add_argument("--version", dest="skill_version")
    p.add_argument("--repo", help="技能自己的 Git 仓库地址（覆盖来源仓库）")
    p.add_argument("--security-prompt-file", metavar="文件", help="内部技能的安全约束模板")
    leaf(ops, "upgrade", "为已安装该技能的所有 AI 员工重装技能", upgrade).add_argument("skill")
    p = leaf(ops, "global", "设为或取消全局技能（所有普通 AI 员工自动安装）", set_global)
    p.add_argument("skill")
    p.add_argument("state", type=on_off, metavar="on|off")
    p.add_argument(
        "--keep", action="store_true", help="取消全局时保留随全局装上的副本（改按手动安装）"
    )
    p = leaf(ops, "delete", "从目录删除技能", delete)
    p.add_argument("skill")
    add_yes(p)
    leaf(ops, "sources", "列出技能来源", sources)
    leaf(ops, "source-sync", "从来源仓库同步技能目录", source_sync).add_argument(
        "source", help="来源标识"
    )
    leaf(ops, "presets", "列出环境组预设（值已脱敏）", presets)
    p = leaf(ops, "preset-set", "新建或修改环境组预设", preset_set)
    p.add_argument("group", help="环境组标识")
    p.add_argument("--label", help="显示名称（新建时必填）")
    p.add_argument("--var", action="append", metavar="KEY=VALUE", help="新增或修改变量，可重复")
    p.add_argument("--unset", action="append", metavar="KEY", help="删除变量，可重复")
    p.add_argument("--tag", action="append", metavar="标签", help="替换全部标签，可重复")
    register_more(ops)
    register_pool(ops)


# ---- OAuth MCP 技能的账号池 ----------------------------------------------------------------


def register_pool(ops: Any) -> None:
    p = leaf(ops, "mcp-pool", "查看或开关 OAuth MCP 技能的账号池（平台统一授权）", mcp_pool)
    p.add_argument("skill")
    p.add_argument("state", type=on_off, metavar="on|off", nargs="?", help="不给则只查看")
    p = leaf(ops, "mcp-pool-login", "给账号池添加账号：打印授权链接", mcp_pool_login)
    p.add_argument("skill")
    p = leaf(
        ops,
        "mcp-pool-login-complete",
        "提交授权后浏览器跳转到的回调地址，把账号加进账号池",
        mcp_pool_login_complete,
    )
    p.add_argument("skill")
    p.add_argument("login_id", metavar="会话", help="mcp-pool-login 打印的会话")
    p.add_argument("callback_url", metavar="回调地址", help="授权后浏览器地址栏里的完整地址")
    p.add_argument("--label", default="", help="账号名称，不给则自动编号")
    p = leaf(ops, "mcp-pool-account", "修改账号池里的账号（名称、暂停或恢复）", mcp_pool_account)
    p.add_argument("skill")
    p.add_argument("account", help="账号名称或 id")
    p.add_argument("--label", help="新名称")
    p.add_argument("--enabled", type=on_off, metavar="on|off", help="off 暂停，on 恢复并清除冷却")
    p = leaf(ops, "mcp-pool-remove", "从账号池删除账号", mcp_pool_remove)
    p.add_argument("skill")
    p.add_argument("account", help="账号名称或 id")
    add_yes(p)


def pool_url(skill: dict[str, Any]) -> str:
    return f"{SKILLS}/{skill['id']}/mcp-pool"


def print_pool(skill: dict[str, Any], data: dict[str, Any]) -> None:
    print(f"{skill['name']} 账号池：{'已打开' if data['enabled'] else '未打开'}")
    if data["enabled"]:
        output.table(
            data["accounts"],
            [
                ("名称", "label"),
                ("id", "id"),
                ("状态", pool_state),
                ("今日调用", "usage_today"),
                ("今日限流", "limited_today"),
                ("最近限流", "last_limited_at"),
                ("授权人", "authorized_by"),
                ("最近错误", "last_error"),
            ],
            empty="还没有账号，用 mcp-pool-login 添加",
        )


def pool_state(row: dict[str, Any]) -> str:
    if row["status"] == "invalid":
        return "授权失效"
    if not row["enabled"]:
        return "已暂停"
    if row["cooling_until"]:
        return f"冷却到 {row['cooling_until']}"
    return "可用"


async def pool_account_id(c: AdminClient, skill: dict[str, Any], name: str) -> str:
    accounts = (await c.get(pool_url(skill)))["accounts"]
    hits = [a for a in accounts if name in (str(a["id"]), a["label"])]
    if len(hits) != 1:
        raise CliError(f"账号池里{'没有' if not hits else '有多个'}账号「{name}」，请用 id")
    return str(hits[0]["id"])


def pool_reply(args: argparse.Namespace, skill: dict[str, Any], data: dict[str, Any]) -> int:
    if args.json:
        output.dump(data)
    else:
        print_pool(skill, data)
    return 0


async def mcp_pool(c: AdminClient, args: argparse.Namespace) -> int:
    skill = await c.skill(args.skill)
    if args.state is None:
        data = await c.get(pool_url(skill))
    else:
        data = await c.request("PUT", pool_url(skill), body={"enabled": args.state})
    return pool_reply(args, skill, data)


async def mcp_pool_login(c: AdminClient, args: argparse.Namespace) -> int:
    skill = await c.skill(args.skill)
    data = await c.request("POST", f"{pool_url(skill)}/login")
    if args.json:
        output.dump(data)
        return 0
    print(
        f"请在 {data['expires_in']} 秒内在浏览器打开下面的链接，登录要加进账号池的账号并授权：\n"
        f"{data['authorization_url']}"
    )
    print(
        "\n授权后浏览器会跳到一个打不开的回调地址，复制地址栏里的完整地址，执行：\n"
        f"coreman skills mcp-pool-login-complete {skill['name']} {data['login_id']} '回调地址'"
    )
    return 0


async def mcp_pool_login_complete(c: AdminClient, args: argparse.Namespace) -> int:
    skill = await c.skill(args.skill)
    body = {"login_id": args.login_id, "callback_url": args.callback_url, "label": args.label}
    data = await c.request("POST", f"{pool_url(skill)}/login/complete", body=body)
    return pool_reply(args, skill, data)


async def mcp_pool_account(c: AdminClient, args: argparse.Namespace) -> int:
    skill = await c.skill(args.skill)
    body = changed(args, {"label": "label", "enabled": "enabled"})
    if not body:
        raise CliError("至少给出 --label 或 --enabled")
    account = await pool_account_id(c, skill, args.account)
    data = await c.request("PATCH", f"{pool_url(skill)}/accounts/{account}", body=body)
    return pool_reply(args, skill, data)


async def mcp_pool_remove(c: AdminClient, args: argparse.Namespace) -> int:
    skill = await c.skill(args.skill)
    account = await pool_account_id(c, skill, args.account)
    require_yes(args, f"从 {skill['name']} 的账号池删除账号 {args.account}")
    data = await c.request("DELETE", f"{pool_url(skill)}/accounts/{account}")
    return pool_reply(args, skill, data)


async def source_keys(c: AdminClient) -> dict[str, str]:
    return {str(s["id"]): s["key"] for s in await c.get(SOURCES)}


async def list_skills(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.collect(SKILLS)
    if args.status:
        rows = [r for r in rows if r["enabled"] == (args.status == "enabled")]
    if args.json:
        output.dump(rows)
        return 0
    keys = await source_keys(c)
    output.table(
        rows,
        [
            ("名称", "name"),
            ("状态", output.enabled),
            ("全局", lambda r: "是" if r.get("is_global") else ""),
            ("安全级别", "security_level"),
            ("安装方式", "install_type"),
            ("分类", "category"),
            ("版本", "version"),
            ("来源", lambda r: keys.get(str(r["source_id"]))),
        ],
    )
    return 0


async def show(c: AdminClient, args: argparse.Namespace) -> int:
    skill = await c.skill(args.skill)
    if args.json:
        output.dump(skill)
        return 0
    keys = await source_keys(c)
    output.fields(
        skill,
        [
            ("名称", "name"),
            ("id", "id"),
            ("状态", output.enabled),
            ("全局技能", lambda s: "是" if s.get("is_global") else "否"),
            ("来源", lambda s: keys.get(str(s["source_id"]))),
            ("安全级别", "security_level"),
            ("安装方式", "install_type"),
            ("分类", "category"),
            ("版本", "version"),
            ("外部仓库", "external_repo_url"),
            ("固定环境组", "env_groups"),
            ("可选数据库", "selectable_env_groups"),
            ("数据源", "data_sources"),
            ("默认数据源", "default_data_source"),
            ("需填写的变量", lambda s: sorted(s["user_env_vars"] or {})),
            ("安全约束模板", "security_prompt_template"),
            ("描述", "description"),
        ],
    )
    return 0


async def set_status(c: AdminClient, args: argparse.Namespace, want: bool) -> int:
    skill = await c.skill(args.skill)
    word = "启用" if want else "停用"
    if skill["enabled"] == want:
        print(f"{skill['name']} 已经是{word}状态")
        return 0
    data = await c.request(
        "PATCH", f"{SKILLS}/{skill['id']}", body={"enabled": want}, version=skill["revision"]
    )
    if args.json:
        output.dump(data)
    else:
        print(f"已{word}技能 {skill['name']}（待审申请与排队中的安装须重新申请）")
    return 0


async def enable(c: AdminClient, args: argparse.Namespace) -> int:
    return await set_status(c, args, True)


async def disable(c: AdminClient, args: argparse.Namespace) -> int:
    return await set_status(c, args, False)


async def set_skill(c: AdminClient, args: argparse.Namespace) -> int:
    updates = changed(
        args,
        {
            "description": "description",
            "category": "category",
            "security_level": "security_level",
            "skill_version": "version",
            "repo": "external_repo_url",
        },
    )
    if args.security_prompt_file is not None:
        updates["security_prompt_template"] = read_text(args.security_prompt_file)
    if not updates:
        raise CliError("没有要修改的字段，见 --help")
    skill = await c.skill(args.skill)
    body = {key: skill[key] for key in SKILL_FIELDS} | updates
    data = await c.request("PUT", f"{SKILLS}/{skill['id']}", body=body, version=skill["revision"])
    if args.json:
        output.dump(data)
    else:
        print(f"已更新技能 {skill['name']}：{'、'.join(updates)}")
    return 0


async def upgrade(c: AdminClient, args: argparse.Namespace) -> int:
    skill = await c.skill(args.skill)
    data = await c.request("POST", f"{SKILLS}/{skill['id']}/upgrade")
    if args.json:
        output.dump(data)
        return 0
    print(f"{skill['name']}：已排队 {len(data['queued'])} 个，跳过 {len(data['skipped'])} 个")
    output.table(data["queued"], [("AI 员工", "bot_name"), ("任务", "task_id")], empty="")
    if data["skipped"]:
        print("\n跳过：")
        output.table(data["skipped"], [("AI 员工", "bot_name"), ("原因", "reason")])
    return 0


async def set_global(c: AdminClient, args: argparse.Namespace) -> int:
    skill = await c.skill(args.skill)
    if args.keep and args.state:
        raise CliError("--keep 只用于取消全局（off）")
    body = {"is_global": args.state, "keep_installed": args.keep}
    data = await c.request("PUT", f"{SKILLS}/{skill['id']}/global", body=body)
    if args.json:
        output.dump(data)
        return 0
    if args.state:
        queued, skipped = data["queued"], data["skipped"]
        print(
            f"{skill['name']} 已设为全局技能：已排队 {len(queued)} 个，跳过 {len(skipped)} 个；"
            "之后新建或刚分到运行时的 AI 员工会自动补装"
        )
        output.table(queued, [("AI 员工", "bot_name")], empty="")
        if skipped:
            print("\n跳过：")
            output.table(skipped, [("AI 员工", "bot_name"), ("原因", "reason")])
    elif args.keep:
        print(f"{skill['name']} 已取消全局，各 AI 员工上的副本改按手动安装保留")
    else:
        removed = data["uninstalled"]
        print(f"{skill['name']} 已取消全局，卸载了 {len(removed)} 个 AI 员工上自动装的副本")
        output.table(removed, [("AI 员工", "bot_name")], empty="")
    return 0


async def delete(c: AdminClient, args: argparse.Namespace) -> int:
    skill = await c.skill(args.skill)
    require_yes(args, f"从目录删除技能 {skill['name']}")
    await c.request("DELETE", f"{SKILLS}/{skill['id']}", version=skill["revision"])
    print(f"已从目录删除技能 {skill['name']}")
    return 0


async def sources(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get(SOURCES)
    if args.json:
        output.dump(rows)
    else:
        output.table(
            rows,
            [
                ("标识", "key"),
                ("名称", "label"),
                ("仓库", "git_url"),
                ("访问令牌", "has_access_token"),
            ],
        )
    return 0


async def source_sync(c: AdminClient, args: argparse.Namespace) -> int:
    rows = [s for s in await c.get(SOURCES) if s["key"] == args.source]
    if not rows:
        raise CliError(f"找不到技能来源：{args.source}")
    source = rows[0]
    data = await c.request("POST", f"{SOURCES}/{source['id']}/sync", version=source["version"])
    if args.json:
        output.dump(data)
    else:
        print(f"已同步来源 {source['key']}：")
        output.fields(data, [(key, key) for key in data])
    return 0


async def presets(c: AdminClient, args: argparse.Namespace) -> int:
    rows = await c.get(PRESETS)
    if args.json:
        output.dump(rows)
    else:
        output.table(
            rows,
            [
                ("环境组", "group_key"),
                ("名称", "label"),
                ("标签", "tags"),
                ("变量", lambda r: sorted(r["vars"])),
            ],
        )
    return 0


async def preset_set(c: AdminClient, args: argparse.Namespace) -> int:
    current = next((p for p in await c.get(PRESETS) if p["group_key"] == args.group), None)
    if current is None and not args.label:
        raise CliError(f"新建环境组 {args.group} 需要 --label")
    # 其余变量回传脱敏值，服务端按「脱敏 = 不变」保留原值。
    values = dict(current["vars"]) if current else {}
    missing = [k for k in args.unset or [] if k not in values]
    if missing:
        raise CliError(f"没有这些变量：{'、'.join(missing)}")
    for key in args.unset or []:
        del values[key]
    values.update(pairs(args.var))
    body = {
        "group_key": args.group,
        "label": args.label or current["label"],  # type: ignore[index]
        "vars": values,
        "tags": args.tag if args.tag is not None else (current["tags"] if current else []),
    }
    data = await c.request(
        "PUT", f"{PRESETS}/{args.group}", body=body, version=current["version"] if current else 0
    )
    if args.json:
        output.dump(data)
    else:
        print(f"已保存环境组 {args.group}：{'、'.join(sorted(data['vars'])) or '无变量'}")
    return 0


# ---- 新建技能、来源维护、环境变量导出与本地安装 ----


def register_more(ops: Any) -> None:
    p = leaf(ops, "create", "在目录中新建技能（默认停用）", create_skill)
    p.add_argument("name", help="技能名称：字母数字下划线连字符")
    p.add_argument("--source", required=True, help="来源标识")
    p.add_argument("--description")
    p.add_argument("--category")
    p.add_argument("--security-level", choices=("public", "internal"), help="internal 安装需审批")
    p.add_argument("--version", dest="skill_version")
    p.add_argument("--repo", help="技能自己的 Git 仓库地址（覆盖来源仓库）")
    p.add_argument("--install-type", choices=("git", "mcp"), help="安装方式，默认 git")
    p.add_argument("--mcp-config-file", metavar="文件", help="MCP 服务配置（JSON）")
    p.add_argument("--mcp-oauth", type=on_off, metavar="on|off", help="远程 MCP 由节点 OAuth 授权")
    p.add_argument("--mcp-sso-url", help="按发言者 SSO 委托的 MCP HTTPS 地址")
    p.add_argument("--mcp-audience", help="SSO 委托令牌受众")
    p.add_argument("--security-prompt-file", metavar="文件", help="内部技能的安全约束模板")
    p.add_argument("--enable", action="store_true", help="新建后直接启用")
    p = leaf(ops, "source-add", "新建技能来源", source_add)
    p.add_argument("key", help="来源标识")
    p.add_argument("--label", required=True, help="显示名称")
    source_options(p)
    p = leaf(ops, "source-set", "修改技能来源（只改给出的字段）", source_set)
    p.add_argument("key", help="来源标识")
    p.add_argument("--label")
    source_options(p)
    p.add_argument("--remove-token", action="store_true", help="移除访问令牌")
    p = leaf(
        ops, "env-exports", "导出技能环境组的明文 export 语句（平台管理员，记审计）", env_exports
    )
    p.add_argument("skill")
    p.add_argument("--db", action="append", metavar="组", help="选用的可选数据库，可重复")
    p.add_argument("--data-source", choices=("mysql", "doris"), help="数据源，默认按技能配置")
    leaf(
        ops, "local-install", "生成在本机安装技能的命令（30 分钟内有效）", local_install
    ).add_argument("skill")


def source_options(p: Any) -> None:
    p.add_argument("--git-url", help="来源 Git 仓库地址")
    p.add_argument("--username", help="访问仓库用的 Git 用户名")
    p.add_argument("--token-file", metavar="文件", help="访问令牌；- 表示从标准输入读")
    p.add_argument("--sort", type=int, help="排序")
    p.add_argument(
        "--category", action="append", metavar="KEY=名称", help="分类名称，可重复；替换全部分类"
    )


async def create_skill(c: AdminClient, args: argparse.Namespace) -> int:
    source = next((s for s in await c.get(SOURCES) if s["key"] == args.source), None)
    if source is None:
        raise CliError(f"找不到技能来源：{args.source}")
    body: dict[str, Any] = {
        "name": args.name,
        "source_id": source["id"],
        "enabled": args.enable,
        **changed(
            args,
            {
                "description": "description",
                "category": "category",
                "security_level": "security_level",
                "skill_version": "version",
                "repo": "external_repo_url",
                "install_type": "install_type",
                "mcp_oauth": "mcp_oauth",
            },
        ),
    }
    if args.mcp_sso_url or args.mcp_audience:
        if not args.mcp_sso_url or not args.mcp_audience:
            raise CliError("SSO 委托需要同时填写 --mcp-sso-url 和 --mcp-audience")
        body.setdefault("install_type", "mcp")
        body["mcp_sso"] = {
            "url": args.mcp_sso_url,
            "audience": args.mcp_audience,
        }
    if args.mcp_config_file is not None:
        try:
            body["mcp_config"] = json.loads(read_text(args.mcp_config_file))
        except json.JSONDecodeError as exc:
            raise CliError(f"MCP 配置不是合法 JSON：{exc}") from None
        if body.setdefault("install_type", "mcp") != "mcp":
            raise CliError("--mcp-config-file 只用于 MCP 技能，请改成 --install-type mcp")
    if args.security_prompt_file is not None:
        body["security_prompt_template"] = read_text(args.security_prompt_file)
    data = await c.request("POST", SKILLS, body=body)
    if args.json:
        output.dump(data)
    else:
        print(f"已新建技能 {data['name']}（{'启用' if data['enabled'] else '停用'}）")
    return 0


def source_changes(args: argparse.Namespace) -> dict[str, Any]:
    updates = changed(
        args,
        {"label": "label", "git_url": "git_url", "username": "git_username", "sort": "sort_order"},
    )
    if args.category is not None:
        updates["categories"] = pairs(args.category)
    if args.token_file is not None:
        updates["access_token"] = read_text(args.token_file).strip()
    return updates


async def source_add(c: AdminClient, args: argparse.Namespace) -> int:
    data = await c.request("POST", SOURCES, body={"key": args.key, **source_changes(args)})
    if args.json:
        output.dump(data)
    else:
        print(f"已新建技能来源 {data['key']}；用 skills source-sync {data['key']} 同步技能目录")
    return 0


async def source_set(c: AdminClient, args: argparse.Namespace) -> int:
    updates = source_changes(args)
    if args.remove_token:
        updates["remove_access_token"] = True
    if not updates:
        raise CliError("没有要修改的字段，见 --help")
    source = next((s for s in await c.get(SOURCES) if s["key"] == args.key), None)
    if source is None:
        raise CliError(f"找不到技能来源：{args.key}")
    # PUT 是整份替换；访问令牌不回传，缺省时服务端保留原令牌。
    fields = ("key", "label", "git_url", "git_username", "categories", "sort_order")
    body = {key: source[key] for key in fields} | updates
    data = await c.request("PUT", f"{SOURCES}/{source['id']}", body=body, version=source["version"])
    if args.json:
        output.dump(data)
    else:
        print(f"已更新技能来源 {args.key}：{'、'.join(updates)}")
    return 0


async def env_exports(c: AdminClient, args: argparse.Namespace) -> int:
    skill = await c.skill(args.skill)
    body = {"selected_env_groups": args.db or [], "data_source": args.data_source}
    data = await c.request("POST", f"{SKILLS}/{skill['id']}/env-exports", body=body)
    if args.json:
        output.dump(data)
    else:
        print(data["text"])
    return 0


async def local_install(c: AdminClient, args: argparse.Namespace) -> int:
    skill = await c.skill(args.skill)
    data = await c.request("POST", f"{SKILLS}/{skill['id']}/local-install")
    if args.json:
        output.dump(data)
    else:
        print(data["command"])
        print(f"# 有效期至 {data['expires_at']}，命令里的令牌只属于你本人，不要转发")
    return 0
