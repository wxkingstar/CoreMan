"""整份飞书目录的抓取：按授权范围收齐部门和成员，数据对不上时整体中止。"""

import httpx
import pytest

from coreman.core.contacts.feishu_source import fetch_feishu_directory, parse_feishu_directory
from coreman.core.contacts.types import Directory
from coreman.core.platforms.feishu import FeishuClient, FeishuError

BASE = "/open-apis/contact/v3"


def _dept(did: str, parent: str = "0", **extra: object) -> dict[str, object]:
    return {"department_id": did, "parent_department_id": parent, "name": f"部门{did}", **extra}


def _member(uid: str, *departments: str, **extra: object) -> dict[str, object]:
    return {"user_id": uid, "name": f"成员{uid}", "department_ids": list(departments), **extra}


class FakeFeishu:
    """按飞书通讯录接口的规则作答：下级部门默认只给直属一层，根部门 0 没有详情。

    编号类型要写明：不写时飞书给的是 open_id 类编号，跟库里存的对不上。
    """

    def __init__(self, departments=(), members=(), scopes=None):  # type: ignore[no-untyped-def]
        self.departments = {str(d["department_id"]): d for d in departments}
        self.members = {str(m["user_id"]): m for m in members}
        self.scopes = scopes or {"": {"department_ids": ["0"], "has_more": False}}
        # 个别接口要回异常数据时，按路径直接指定 data。
        self.overrides: dict[str, dict[str, object]] = {}

    def _below(self, root: str, *, nested: bool) -> list[dict[str, object]]:
        found = []
        for row in self.departments.values():
            if row["parent_department_id"] == root:
                found.append(row)
                if nested:
                    found += self._below(str(row["department_id"]), nested=True)
        return found

    def _data(self, path: str, params: httpx.QueryParams) -> dict[str, object] | None:
        if path in self.overrides:
            return self.overrides[path]
        if path == f"{BASE}/scopes":
            return self.scopes.get(params["page_token"])
        if path == f"{BASE}/users/find_by_department":
            did = params["department_id"]
            rows = [m for m in self.members.values() if did in m["department_ids"]]  # type: ignore[operator]
            return {"items": rows, "has_more": False}
        kind, _, rest = path.removeprefix(f"{BASE}/").partition("/")
        if kind == "users" and rest in self.members:
            return {"user": self.members[rest]}
        if kind == "departments" and rest.endswith("/children"):
            nested = params.get("fetch_child") == "true"
            rows = self._below(rest.removesuffix("/children"), nested=nested)
            return {"items": rows, "has_more": False}
        if kind == "departments" and rest in self.departments:
            return {"department": self.departments[rest]}
        return None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "tenant-token", "expire": 7200}
            )
        params = request.url.params
        kinds = (params.get("department_id_type"), params.get("user_id_type"))
        if kinds != ("department_id", "user_id"):
            return httpx.Response(400, json={"code": 40001, "msg": "unexpected id type"})
        data = self._data(request.url.path, params)
        if data is None:
            return httpx.Response(400, json={"code": 40004, "msg": "no such object"})
        return httpx.Response(200, json={"code": 0, "data": data})

    async def fetch(self) -> Directory:
        async with httpx.AsyncClient(
            base_url="https://open.feishu.cn", transport=httpx.MockTransport(self)
        ) as http:
            return await fetch_feishu_directory(FeishuClient("cli_demo", "synthetic", http=http))


async def test_whole_company_scope_collects_every_department_and_root_member() -> None:
    feishu = FakeFeishu(
        departments=[_dept("d1"), _dept("d2", "d1"), _dept("d3", "d2")],
        members=[_member("root", "0"), _member("mid", "d1"), _member("deep", "d3")],
    )
    directory = await feishu.fetch()
    parents = {d.platform_dept_id: d.parent_platform_dept_id for d in directory.departments}
    # 根部门 0 不是一个真实部门：不建它，但直属它的人不能漏。
    assert parents == {"d1": "0", "d2": "d1", "d3": "d2"}
    assert {u.platform_user_id for u in directory.users} == {"root", "mid", "deep"}
    assert all(u.active for u in directory.users)


async def test_scope_spread_over_pages_is_merged() -> None:
    feishu = FakeFeishu(
        departments=[_dept("d1"), _dept("d2"), _dept("d3")],
        members=[
            _member("in-first", "d1"),
            _member("in-second", "d2"),
            _member("in-third", "d3"),
            _member("alone-first", "0"),
            _member("alone-third", "0"),
        ],
        scopes={
            "": {
                "department_ids": ["d1"],
                "user_ids": ["alone-first"],
                "has_more": True,
                "page_token": "page-2",
            },
            "page-2": {"department_ids": ["d2"], "has_more": True, "page_token": "page-3"},
            "page-3": {
                "department_ids": ["d3"],
                "user_ids": ["alone-third"],
                "has_more": False,
            },
        },
    )
    directory = await feishu.fetch()
    assert {d.platform_dept_id for d in directory.departments} == {"d1", "d2", "d3"}
    assert {u.platform_user_id for u in directory.users} == {
        "in-first",
        "in-second",
        "in-third",
        "alone-first",
        "alone-third",
    }


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ({"is_activated": True}, True),
        ({"is_frozen": True, "is_activated": True}, False),
        ({"is_unjoin": True}, False),
        ({"is_exited": True}, None),
        ({"is_resigned": True}, None),
    ],
    ids=["normal", "frozen", "not-joined", "exited", "resigned"],
)
async def test_account_status_decides_active_or_left(
    status: dict[str, bool], expected: bool | None
) -> None:
    feishu = FakeFeishu(
        departments=[_dept("d1")], members=[_member("u1", "d1", status=status), _member("u2", "d1")]
    )
    directory = await feishu.fetch()
    active = {u.platform_user_id: u.active for u in directory.users}
    assert active.get("u1") is expected
    assert active["u2"] is True


@pytest.mark.parametrize(
    ("path", "data", "reason"),
    [
        ("/departments/d1", {"department": _dept("d9")}, "invalid scoped department"),
        ("/departments/d1", {}, "invalid scoped department"),
        (
            "/departments/d1/children",
            {"items": [{"name": "没有编号"}], "has_more": False},
            "invalid department id",
        ),
        # d2 下面的 d3 又在 d1 下面出现一次，挂的上级却不一样。
        (
            "/departments/d1/children",
            {"items": [_dept("d3", "d1")], "has_more": False},
            "inconsistent scoped department",
        ),
        ("/users/alone", {"user": _member("someone-else", "0")}, "invalid scoped user"),
        ("/users/alone", {}, "invalid scoped user"),
    ],
    ids=[
        "other-department",
        "no-department",
        "child-without-id",
        "department-in-two-places",
        "other-user",
        "no-user",
    ],
)
async def test_mismatched_details_stop_the_whole_fetch(
    path: str, data: dict[str, object], reason: str
) -> None:
    feishu = FakeFeishu(
        departments=[_dept("d1"), _dept("d2"), _dept("d3", "d2")],
        members=[_member("u1", "d1"), _member("alone", "0")],
        scopes={
            "": {"department_ids": ["d1", "d2"], "user_ids": ["alone"], "has_more": False},
        },
    )
    # 数据都对得上时能抓完：下面的失败只因为被换掉的那一份。
    assert {u.platform_user_id for u in (await feishu.fetch()).users} == {"u1", "alone"}
    feishu.overrides[f"{BASE}{path}"] = data
    with pytest.raises(FeishuError, match=reason):
        await feishu.fetch()


@pytest.mark.parametrize(
    "departments",
    [[_dept("d1"), _dept("d1", name="同号")], [{"name": "没有编号"}], [_dept("")]],
    ids=["repeated", "missing", "blank"],
)
def test_departments_need_unique_ids(departments: list[dict[str, object]]) -> None:
    with pytest.raises(FeishuError, match="department id"):
        parse_feishu_directory(departments, [])
