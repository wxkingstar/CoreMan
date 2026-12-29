import pytest

from coreman.core.contacts.feishu_source import fetch_feishu_directory, fetch_feishu_user
from coreman.core.platforms.feishu import FeishuClient, FeishuError


async def test_individual_scope_never_reads_root_department(monkeypatch):
    client = FeishuClient("test", "synthetic")
    calls = []

    async def call(method, path, **kwargs):
        calls.append(path)
        if path.endswith("/scopes"):
            return {"data": {"department_ids": [], "user_ids": ["u1"], "has_more": False}}
        assert path.endswith("/users/u1")
        return {"data": {"user": {"user_id": "u1", "name": "Tester", "department_ids": ["0"]}}}

    monkeypatch.setattr(client, "call", call)
    try:
        directory = await fetch_feishu_directory(client)
        assert [u.platform_user_id for u in directory.users] == ["u1"]
        assert len(calls) == 2
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "data",
    [
        {"user_ids": [], "has_more": True, "page_token": ""},
        {"user_ids": [], "has_more": False, "group_ids": ["g1"]},
        {"user_ids": ["../x"], "has_more": False},
    ],
)
async def test_incomplete_or_unsupported_scope_fails_closed(monkeypatch, data):
    client = FeishuClient("test", "synthetic")

    async def call(method, path, **kwargs):
        if path.endswith("/scopes"):
            return {"data": data}
        raise FeishuError(99991672)

    monkeypatch.setattr(client, "call", call)
    try:
        with pytest.raises(FeishuError):
            await fetch_feishu_directory(client)
    finally:
        await client.aclose()


async def test_scoped_department_collects_descendants_and_members(monkeypatch):
    client = FeishuClient("test", "synthetic")

    async def call(method, path, **kwargs):
        if path.endswith("/scopes"):
            return {"data": {"department_ids": ["d1"], "user_ids": [], "has_more": False}}
        assert path.endswith("/departments/d1")
        return {"data": {"department": {"department_id": "d1", "name": "Team"}}}

    async def pages(path, params):
        if path.endswith("/children"):
            assert "/d1/" in path
            return [{"department_id": "d2", "name": "Child", "parent_department_id": "d1"}]
        assert params["department_id"] in {"d1", "d2"}
        return [{"user_id": "u1", "name": "Tester"}]

    monkeypatch.setattr(client, "call", call)
    monkeypatch.setattr(client, "pages", pages)
    try:
        directory = await fetch_feishu_directory(client)
        assert len(directory.departments) == 2
        assert len(directory.users) == 1
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"user_id": "u1", "name": "Tester", "department_ids": ["d1"]}, "u1"),
        ({"user_id": "u1", "name": "Tester", "status": {"is_resigned": True}}, None),
    ],
)
async def test_fetch_single_user(monkeypatch, row, expected):
    client = FeishuClient("test", "synthetic")
    calls = []

    async def call(method, path, **kwargs):
        calls.append((path, kwargs["params"]["user_id_type"]))
        return {"data": {"user": row}}

    monkeypatch.setattr(client, "call", call)
    try:
        member = await fetch_feishu_user(client, "u1")
        assert (member.platform_user_id if member else None) == expected
        assert calls == [("/open-apis/contact/v3/users/u1", "user_id")]
    finally:
        await client.aclose()


@pytest.mark.parametrize(("user_id", "returned"), [("../x", "../x"), ("u1", "u2")])
async def test_fetch_single_user_fails_closed(monkeypatch, user_id, returned):
    client = FeishuClient("test", "synthetic")

    async def call(method, path, **kwargs):
        assert "/" not in user_id
        return {"data": {"user": {"user_id": returned}}}

    monkeypatch.setattr(client, "call", call)
    try:
        with pytest.raises(FeishuError):
            await fetch_feishu_user(client, user_id)
    finally:
        await client.aclose()


async def test_pages_reads_configured_items_key(monkeypatch):
    client = FeishuClient("test", "synthetic")

    async def call(method, path, **kwargs):
        return {"data": {"memberlist": [{"member_id": "u1"}], "has_more": False}}

    monkeypatch.setattr(client, "call", call)
    try:
        rows = await client.pages(
            "/open-apis/contact/v3/group/g1/member/simplelist", {}, items_key="memberlist"
        )
        assert rows == [{"member_id": "u1"}]
    finally:
        await client.aclose()


async def test_full_directory_scope_with_groups_ignores_group_ids(monkeypatch):
    client = FeishuClient("test", "synthetic")
    calls = []

    async def call(method, path, **kwargs):
        calls.append(path)
        if path.endswith("/scopes"):
            return {
                "data": {
                    "department_ids": ["d1"],
                    "user_ids": ["u9"],
                    "group_ids": ["g1"],
                    "has_more": False,
                }
            }
        assert path in {
            "/open-apis/contact/v3/departments/0/children",
            "/open-apis/contact/v3/users/find_by_department",
        }
        return {"data": {}}

    async def pages(path, params, *, items_key="items"):
        assert "simplelist" not in path
        if path.endswith("/children"):
            assert "/departments/0/" in path
            assert params["fetch_child"] == "true"
            return [{"department_id": "d1", "name": "Team", "parent_department_id": "0"}]
        assert path.endswith("/users/find_by_department")
        assert params["department_id"] in {"0", "d1"}
        return [{"user_id": "u1", "name": "Tester", "department_ids": ["d1"]}]

    monkeypatch.setattr(client, "call", call)
    monkeypatch.setattr(client, "pages", pages)
    try:
        directory = await fetch_feishu_directory(client)
        assert [d.platform_dept_id for d in directory.departments] == ["d1"]
        assert [u.platform_user_id for u in directory.users] == ["u1"]
        assert not any("simplelist" in path for path in calls)
        assert "/open-apis/contact/v3/users/u9" not in calls
    finally:
        await client.aclose()


@pytest.mark.parametrize("denied_code", [40004, 99991672])
async def test_partial_scope_expands_group_members(monkeypatch, denied_code):
    client = FeishuClient("test", "synthetic")
    calls = []

    async def call(method, path, **kwargs):
        calls.append(path)
        if path.endswith("/scopes"):
            return {
                "data": {
                    "department_ids": ["d2"],
                    "user_ids": ["u2"],
                    "group_ids": ["g1"],
                    "has_more": False,
                }
            }
        if (
            path
            in {
                "/open-apis/contact/v3/departments/0/children",
                "/open-apis/contact/v3/users/find_by_department",
            }
            and kwargs["params"].get("page_size") == 1
        ):
            raise FeishuError(denied_code)
        if path.endswith("/departments/d2"):
            return {"data": {"department": {"department_id": "d2", "name": "Grouped"}}}
        assert path == "/open-apis/contact/v3/users/u2"
        return {"data": {"user": {"user_id": "u2", "name": "Member", "department_ids": ["d2"]}}}

    async def pages(path, params, *, items_key="items"):
        if path.endswith("/member/simplelist"):
            assert path == "/open-apis/contact/v3/group/g1/member/simplelist"
            assert items_key == "memberlist"
            if params["member_type"] == "user":
                assert params["member_id_type"] == "user_id"
                return [{"member_id": "u2"}]
            assert params["member_type"] == "department"
            assert params["member_id_type"] == "department_id"
            return [{"member_id": "d2"}]
        if path.endswith("/children"):
            assert "/departments/d2/" in path
            return []
        assert params["department_id"] == "d2"
        return []

    monkeypatch.setattr(client, "call", call)
    monkeypatch.setattr(client, "pages", pages)
    try:
        directory = await fetch_feishu_directory(client)
        assert [d.platform_dept_id for d in directory.departments] == ["d2"]
        assert [u.platform_user_id for u in directory.users] == ["u2"]
        assert calls.count("/open-apis/contact/v3/departments/d2") == 1
        assert calls.count("/open-apis/contact/v3/users/u2") == 1
        assert calls.count("/open-apis/contact/v3/departments/0/children") == 1
        assert calls.count("/open-apis/contact/v3/users/find_by_department") == 0
    finally:
        await client.aclose()


async def test_partial_scope_group_expansion_missing_permission_fails_closed(monkeypatch):
    client = FeishuClient("test", "synthetic")

    async def call(method, path, **kwargs):
        if path.endswith("/scopes"):
            return {"data": {"group_ids": ["g1"], "has_more": False}}
        raise FeishuError(99991672)

    monkeypatch.setattr(client, "call", call)
    try:
        with pytest.raises(FeishuError) as exc_info:
            await fetch_feishu_directory(client)
        assert exc_info.value.code == 99991672
    finally:
        await client.aclose()


@pytest.mark.parametrize("code", [-1, 503, 40003])
async def test_group_scope_probe_transient_error_is_not_downgraded(monkeypatch, code):
    client = FeishuClient("test", "synthetic")
    group_called = False

    async def call(method, path, **kwargs):
        if path.endswith("/scopes"):
            return {"data": {"group_ids": ["g1"], "has_more": False}}
        raise FeishuError(code)

    async def pages(path, params, *, items_key="items"):
        nonlocal group_called
        group_called = True
        return []

    monkeypatch.setattr(client, "call", call)
    monkeypatch.setattr(client, "pages", pages)
    try:
        with pytest.raises(FeishuError) as exc_info:
            await fetch_feishu_directory(client)
        assert exc_info.value.code == code
        assert not group_called
    finally:
        await client.aclose()


async def test_invalid_group_id_fails_closed(monkeypatch):
    client = FeishuClient("test", "synthetic")

    async def call(method, path, **kwargs):
        assert path.endswith("/scopes")
        return {"data": {"group_ids": ["../g1"], "has_more": False}}

    monkeypatch.setattr(client, "call", call)
    try:
        with pytest.raises(FeishuError):
            await fetch_feishu_directory(client)
    finally:
        await client.aclose()


async def test_invalid_group_member_id_fails_closed(monkeypatch):
    client = FeishuClient("test", "synthetic")

    async def call(method, path, **kwargs):
        if path.endswith("/scopes"):
            return {"data": {"group_ids": ["g1"], "has_more": False}}
        raise FeishuError(99991672)

    async def pages(path, params, *, items_key="items"):
        return [{"member_id": "../u1"}]

    monkeypatch.setattr(client, "call", call)
    monkeypatch.setattr(client, "pages", pages)
    try:
        with pytest.raises(FeishuError):
            await fetch_feishu_directory(client)
    finally:
        await client.aclose()
