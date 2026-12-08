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
