"""平台保管知识库之后的命令：换正本、看句、改句、改页、历史、撤销、待处理。"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from coreman.core.db.models import User
from tests.api.test_admin_cli_knowledge import cli  # noqa: F401
from tests.api.test_knowledge_edit import Site, site  # noqa: F401


@pytest.fixture
def kb(cli):  # type: ignore[no-untyped-def]  # noqa: F811
    async def run(name: str, *argv: str) -> tuple[int, str, str]:
        return await cli("knowledge", *argv, "--as", name)

    return run


async def test_the_platform_commands(kb, site: Site, db_session) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    name = await db_session.scalar(select(User.login_name).where(User.role == "platform_admin"))

    async def run(*argv: str) -> tuple[int, str, str]:
        return await kb(name, *argv)

    code, out, err = await run("status")
    assert code == 0 and "承接员工的工作目录" in out, err
    code, out, _ = await run("set", "--shadow", "--json")
    assert code == 0 and json.loads(out)["platform"]["shadow"] is True
    code, out, err = await run("compare")
    assert code == 0 and "影子版还没有跑过" in out, err
    code, out, _ = await run("pages", "--edition", "shadow")
    assert code == 0 and "systems/refund" in out
    code, _, err = await run("page", "systems/refund", "--edition", "shadow", "--hidden")
    assert code == 1 and "影子版" in err

    code, _, err = await run("switch", "platform")
    assert code == 1 and "--yes" in err
    # 正本还没换，改不了。
    code, _, err = await run("edit-page", "systems/refund", "--title", "退款")
    assert code == 1 and "切换" in err
    code, _, err = await run("set", "--bot", "lead", "--readers", "all")
    assert code == 0, err
    code, out, err = await run("switch", "platform", "--yes")
    assert code == 0 and "现在在平台" in out, err

    async def lines() -> dict[str, dict]:  # type: ignore[type-arg]
        code, out, err = await run("sentences", "systems/refund", "--json")
        assert code == 0, err
        return {row["text"]: row for row in json.loads(out)}

    code, out, _ = await run("todo")
    assert code == 0 and "五天到账" in out and "待确认 1 句" in out
    three = f"S-{(await lines())['三天到账']['id']}"
    code, _, err = await run("sentence", "systems/refund", three, "edit")
    assert code == 1 and "--text" in err
    code, _, err = await run("sentence", "systems/refund", "S-999999", "confirm")
    assert code == 1 and "没有 S-999999" in err
    code, out, err = await run(
        "sentence", "systems/refund", three, "edit", "--text", "两天到账", "--reason", "新规则"
    )
    assert code == 0 and "已改好" in out, err
    code, out, err = await run("add-sentence", "systems/refund", "节假日顺延", "--section", "规则")
    assert code == 0, err
    assert {"两天到账", "节假日顺延"} <= set(await lines())

    code, out, _ = await run("history", "systems/refund", "--json")
    edited = next(row for row in json.loads(out) if row["action"] == "edit")
    assert edited["before"] == "三天到账" and edited["reason"] == "新规则"
    code, out, err = await run("undo", str(edited["id"]))
    assert code == 0 and "已撤销" in out, err
    assert "三天到账" in await lines()
    code, out, _ = await run("history")
    assert code == 0 and "新规则" in out

    code, out, err = await run("edit-page", "playbooks/refund", "--merge-into", "systems/refund")
    assert code == 0 and "已并进 systems/refund" in out, err
    code, out, err = await run("switch", "workspace", "--yes")
    assert code == 0 and "工作目录" in out, err
