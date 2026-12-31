"""仓库放行命令：repo-gates list / set / remove，经管理接口执行。"""

from __future__ import annotations

import json

from sqlalchemy import select

from coreman.core.db.models import RepoGate
from tests.api.test_admin_cli import add_user, cli  # noqa: F401


async def test_repo_gates_set_list_remove(cli, db_session):  # noqa: F811
    await add_user(db_session, "ops", "ai_committee")
    alice = await add_user(db_session, "alice", display_name="爱丽丝")
    bob = await add_user(db_session, "bob")
    await add_user(db_session, "dave")

    # 普通成员不能登记。
    code, _, err = await cli(
        "repo-gates", "set", "example-org/web-app", "--kind", "external",
        "--approver", "alice", "--as", "dave",
    )  # fmt: skip
    assert code == 1 and err

    # 放行人按命令行上的先后；仓库链接归一成 <组织>/<仓库>。
    code, out, err = await cli(
        "repo-gates", "set", "https://github.com/Example-Org/Web-App", "--kind", "external",
        "--approver", "bob", "--approver", "爱丽丝", "--note", "主站", "--as", "ops",
    )  # fmt: skip
    assert code == 0, err
    assert "example-org/web-app" in out and out.index("bob") < out.index("爱丽丝")
    row = (await db_session.scalars(select(RepoGate))).one()
    assert row.repo == "example-org/web-app" and row.kind == "external" and row.note == "主站"
    assert row.approvers == [bob.id, alice.id]

    code, _, err = await cli(
        "repo-gates", "set", "example-org/web-app", "--kind", "external",
        "--approver", "nobody", "--as", "ops",
    )  # fmt: skip
    assert code == 1 and "找不到成员" in err

    code, out, err = await cli("repo-gates", "list", "--json", "--as", "ops")
    assert code == 0, err
    listed = json.loads(out)
    assert [u["name"] for u in listed[0]["approvers"]] == ["bob", "爱丽丝"]
    code, out, _ = await cli("repo-gates", "list", "--as", "ops")
    assert code == 0 and "example-org/web-app" in out and "主站" in out

    code, out, err = await cli("repo-gates", "remove", "Example-Org/Web-App", "--as", "ops")
    assert code == 0, err
    assert "example-org/web-app" in out
    db_session.expire_all()
    assert list(await db_session.scalars(select(RepoGate))) == []
    assert (await cli("repo-gates", "remove", "example-org/web-app", "--as", "ops"))[0] == 1


async def test_repo_gates_release_steps(cli, db_session):  # noqa: F811
    await add_user(db_session, "ops", "ai_committee")
    await add_user(db_session, "alice", display_name="爱丽丝")
    base = (
        "repo-gates", "set", "example-org/web-app", "--kind", "external",
        "--approver", "alice", "--as", "ops",
    )  # fmt: skip
    code, out, err = await cli(
        *base, "--release", "sand=promote.yml,tag={tag},dry-run=false",
        "--release", "prod=prod.yml,migrate:run-migrations=true",
    )  # fmt: skip
    assert code == 0, err
    assert "sand（promote.yml） → prod（prod.yml，执行表结构改动：run-migrations=true）" in out
    steps = [
        {"env": "sand", "workflow": "promote.yml", "inputs": {"tag": "{tag}", "dry-run": "false"}},
        {
            "env": "prod",
            "workflow": "prod.yml",
            "inputs": {},
            "migrate_inputs": {"run-migrations": "true"},
        },
    ]
    assert await db_session.scalar(select(RepoGate.releases)) == steps
    code, out, _ = await cli("repo-gates", "list", "--as", "ops")
    assert code == 0 and "promote.yml" in out

    code, out, err = await cli(*base, "--release", "prod=prod.yml", "--no-verify")
    assert code == 0 and "合并后不复测" in out, err
    off = [{"env": "prod", "workflow": "prod.yml", "inputs": {}, "verify": False}]
    assert await db_session.scalar(select(RepoGate.releases)) == off
    assert (await cli(*base, "--no-verify"))[0] == 1
    again = ["--release", "sand=promote.yml,tag={tag},dry-run=false"]
    again += ["--release", "prod=prod.yml,migrate:run-migrations=true"]
    assert (await cli(*base, *again))[0] == 0

    # 只改别的不动发布步骤；写法不对、两个一起给都拦下；--no-releases 清掉。
    assert (await cli(*base, "--note", "主站"))[0] == 0
    assert await db_session.scalar(select(RepoGate.releases)) == steps
    code, _, err = await cli(*base, "--release", "sand")
    assert code == 1 and "环境=流程文件" in err
    assert (await cli(*base, "--release", "sand=a.yml", "--no-releases"))[0] == 1
    assert (await cli(*base, "--no-releases"))[0] == 0
    assert await db_session.scalar(select(RepoGate.releases)) == []


async def test_repo_gates_watch_live(cli, db_session):  # noqa: F811
    await add_user(db_session, "ops", "ai_committee")
    await add_user(db_session, "alice")
    base = (
        "repo-gates", "set", "example-org/web-app", "--kind", "external",
        "--approver", "alice", "--as", "ops",
    )  # fmt: skip
    code, out, err = await cli(*base, "--watch-live")
    assert code == 0 and "上线后要做线上验收" in out, err
    # 不写保持原来的，写 --no-watch-live 才关。
    assert "上线后要做线上验收" in (await cli(*base))[1]
    assert "线上验收" in (await cli("repo-gates", "list", "--as", "ops"))[1]
    code, out, _ = await cli(*base, "--no-watch-live")
    assert code == 0 and "上线后要做线上验收" not in out
    assert await db_session.scalar(select(RepoGate.watch_live)) is False


async def test_repo_gates_by_hand(cli, db_session):  # noqa: F811
    await add_user(db_session, "ops", "ai_committee")
    await add_user(db_session, "alice")
    base = (
        "repo-gates", "set", "example-org/cluster-config", "--kind", "external",
        "--approver", "alice", "--as", "ops",
    )  # fmt: skip
    code, out, err = await cli(*base, "--by-hand")
    assert code == 0 and "合并后手工生效" in out, err
    assert "合并后手工生效" in (await cli(*base))[1]
    assert "合并后手工生效" in (await cli("repo-gates", "list", "--as", "ops"))[1]
    code, out, _ = await cli(*base, "--no-by-hand")
    assert code == 0 and "手工生效" not in out
