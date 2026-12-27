"""组织接口：给外部系统和 AI 员工按人、按部门找同事用。"""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.auth.signatures import sign_request
from coreman.core.db.models import Department, User, UserDepartment, UserIdentity

MEMBERS = "/api/infra/org/members"


class OrgCaller:
    """登记过 org 接口组的外部系统：每次请求带自己的签名。"""

    def __init__(self, http: httpx.AsyncClient, secret: str) -> None:
        self._http, self._secret = http, secret

    async def get(self, path: str, **params: str) -> Any:
        ts = str(int(time.time()))
        signature = sign_request("GET", path, params, ts, "org-reader", self._secret)
        response = await self._http.get(
            path,
            params=params,
            headers={"X-App-Key": "org-reader", "X-Timestamp": ts, "X-Signature": signature},
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]


@pytest.fixture
async def caller(admin_client: httpx.AsyncClient) -> OrgCaller:
    # admin_client 是引导管理员：库里因此总有一个在职的引导账号。
    created = await admin_client.post(
        "/api/admin/api-clients",
        json={"app_key": "org-reader", "name": "组织读取", "scopes": ["org"]},
    )
    return OrgCaller(admin_client, created.json()["data"]["secret"])


async def _add(
    db_session: AsyncSession,
    login_name: str,
    display_name: str,
    *paths: str,
    accounts: dict[str, str] | None = None,
    source: str = "sync",
    **fields: object,
) -> User:
    """建一个成员；paths 第一个是主部门。副部门先落库，免得结果碰巧等于插入顺序。"""
    user = User(login_name=login_name, display_name=display_name, source=source, **fields)
    db_session.add(user)
    await db_session.flush()
    for index, path in reversed(list(enumerate(paths))):
        department = Department(
            platform="feishu",
            platform_dept_id=f"{login_name}-{index}",
            name=path.rsplit("/", 1)[-1],
            path=path,
        )
        db_session.add(department)
        await db_session.flush()
        db_session.add(
            UserDepartment(user_id=user.id, department_id=department.id, is_primary=index == 0)
        )
        await db_session.flush()
    for platform, account in (accounts or {}).items():
        db_session.add(UserIdentity(user_id=user.id, platform=platform, platform_user_id=account))
    await db_session.commit()
    return user


@pytest.fixture
async def ann_and_bob(db_session: AsyncSession) -> tuple[User, User]:
    # bob 先入库且是手工建的账号：列表按登录名排，手工账号也是同事。
    bob = await _add(db_session, "bob", "鲍勃", accounts={"feishu": "feishu-bob"}, source="manual")
    ann = await _add(
        db_session,
        "ann",
        "安娜",
        "公司/B组",
        "公司/A组",
        accounts={"wecom": "wecom-ann", "feishu": "feishu-ann"},
        position="设计师",
        skills="Figma 原型",
        locale="en",
        bot_accessible=False,
    )
    await _add(
        db_session,
        "carl",
        "已离职",
        "公司/B组",
        accounts={"wecom": "wecom-carl"},
        skills="Figma",
        locale="en",
        status="disabled",
    )
    return ann, bob


@pytest.mark.parametrize("path", [MEMBERS, "/api/robot/organization/members"])
async def test_members_lists_people_in_service_with_every_field(
    caller: OrgCaller, ann_and_bob: tuple[User, User], path: str
) -> None:
    ann, bob = ann_and_bob
    data = await caller.get(path)
    assert data["total"] == 2
    assert data["list"] == [
        {
            "id": str(ann.id),
            "username": "ann",
            "real_name": "安娜",
            "department": "公司/B组",
            "departments": ["公司/B组", "公司/A组"],
            "position": "设计师",
            "skills": "Figma 原型",
            "bot_accessible": False,
            "wework_user_id": "wecom-ann",
            "feishu_user_id": "feishu-ann",
            "language": "en",
        },
        {
            "id": str(bob.id),
            "username": "bob",
            "real_name": "鲍勃",
            "department": "",
            "departments": [],
            "position": None,
            "skills": None,
            "bot_accessible": True,
            "wework_user_id": None,
            "feishu_user_id": "feishu-bob",
            "language": "zh",
        },
    ]


async def test_members_can_be_narrowed_down(
    caller: OrgCaller, ann_and_bob: tuple[User, User]
) -> None:
    expected: list[tuple[dict[str, str], list[str]]] = [
        ({"keyword": "ANN"}, ["ann"]),
        ({"keyword": "鲍"}, ["bob"]),
        ({"keyword": "figma"}, ["ann"]),
        ({"keyword": "没有这个人"}, []),
        ({"department": "公司/B组"}, ["ann"]),
        ({"department": "A组"}, ["ann"]),
        ({"department": "C组"}, []),
        ({"language": "en"}, ["ann"]),
        ({"language": "zh"}, ["bob"]),
        ({"language": "ja"}, []),
        # 几个条件一起给时要同时满足。
        ({"keyword": "鲍", "language": "en"}, []),
        ({"keyword": "鲍", "department": "B组"}, []),
    ]
    found = []
    for filters, _ in expected:
        data = await caller.get(MEMBERS, **filters)
        assert data["total"] == len(data["list"])
        found.append((filters, [m["username"] for m in data["list"]]))
    assert found == expected


def _outline(nodes: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (
            n["name"],
            n["member_count"],
            [m["real_name"] for m in n["members"]],
            _outline(n["children"]),
        )
        for n in nodes
    ]


async def test_tree_and_full_keep_levels_counts_and_people_without_department(
    caller: OrgCaller, db_session: AsyncSession
) -> None:
    await _add(db_session, "a", "负责人", "公司")
    await _add(db_session, "b", "技术一", "公司/技术", "公司/兼职")
    await _add(db_session, "c", "服务端一", "公司/技术/服务端")
    await _add(db_session, "d", "服务端二", "公司/技术/服务端")
    await _add(db_session, "e", "没部门的人")
    await _add(db_session, "g", "产品一", "公司/产品")
    await _add(db_session, "f", "已离职", "公司/技术", status="disabled")

    # 每级人数含下级；成员只挂在自己的主部门上；同级按名称排。
    tree = await caller.get("/api/infra/org/tree")
    assert _outline(tree) == [
        (
            "公司",
            5,
            ["负责人"],
            [
                ("产品", 1, ["产品一"], []),
                ("技术", 3, ["技术一"], [("服务端", 2, ["服务端一", "服务端二"], [])]),
            ],
        ),
        ("未分配部门", 1, ["没部门的人"], []),
    ]

    full = await caller.get("/api/infra/org/full")
    assert full["total"] == 6
    assert full["members"] == (await caller.get(MEMBERS))["list"]
    assert full["tree"] == tree
    # 兼职部门不在树上，部门清单里要有。
    assert full["departments"] == [
        "公司",
        "公司/产品",
        "公司/兼职",
        "公司/技术",
        "公司/技术/服务端",
    ]
