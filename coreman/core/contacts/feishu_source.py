"""完整抓取成功后才把飞书目录交给公共归并服务。"""

from __future__ import annotations

import asyncio
from typing import Any, TypeGuard

from coreman.core.contacts.types import Directory, DirectoryDept, DirectoryUser
from coreman.core.platforms.feishu import FeishuClient, FeishuError


def parse_feishu_directory(
    departments: list[dict[str, Any]], users: list[dict[str, Any]]
) -> Directory:
    depts = []
    ids: set[str] = set()
    for row in departments:
        did = row.get("department_id")
        if not isinstance(did, str) or not did or did in ids:
            raise FeishuError(-2, "invalid or duplicate department id")
        ids.add(did)
        depts.append(
            DirectoryDept(
                did,
                row.get("parent_department_id") or None,
                str(row.get("name") or did),
                int(row.get("order") or 0),
            )
        )
    members: dict[str, DirectoryUser] = {}
    for row in users:
        uid = row.get("user_id")
        if not isinstance(uid, str) or not uid:
            raise FeishuError(-2, "user_id permission required")
        status = row.get("status") or {}
        if status.get("is_resigned") or status.get("is_exited"):
            continue
        departments_of_user = [str(v) for v in row.get("department_ids") or []]
        user = DirectoryUser(
            platform_user_id=uid,
            name=str(row.get("name") or uid),
            dept_ids=departments_of_user,
            main_dept_id=departments_of_user[0] if departments_of_user else None,
            position=row.get("job_title") or None,
            mobile=row.get("mobile") or None,
            email=(row.get("enterprise_email") or row.get("email") or "").strip() or None,
            avatar_url=(row.get("avatar") or {}).get("avatar_240") or None,
            active=not status.get("is_frozen", False) and not status.get("is_unjoin", False),
            profile={"open_id": row.get("open_id"), "union_id": row.get("union_id")},
        )
        previous = members.get(uid)
        if previous and previous != user:
            raise FeishuError(-2, "inconsistent user across directory pages")
        members[uid] = user
    return Directory("feishu", depts, list(members.values()))


# 飞书明确的权限/范围拒绝码：仅这些业务码表示“当前应用没有全员根部门权限”，
# 网络错误（-1）、协议错误（-2）、内部错误（40003）、429/5xx 等瞬时故障必须继续向上抛出。
_SCOPE_DENIED_CODES = frozenset({40004, 40014, 41050, 99991640, 99991672, 99991679})


def _valid_identifier(value: Any) -> TypeGuard[str]:
    return isinstance(value, str) and bool(value) and not any(c in value for c in "/?#")


async def _has_full_directory_scope(client: FeishuClient, params: dict[str, Any]) -> bool:
    """探测根部门 0 的下级部门与直属成员；任一被拒即视为部分授权。"""
    probes = (
        ("/open-apis/contact/v3/departments/0/children", {**params, "page_size": 1}),
        (
            "/open-apis/contact/v3/users/find_by_department",
            {**params, "department_id": "0", "page_size": 1},
        ),
    )
    for path, probe_params in probes:
        try:
            await client.call("GET", path, params=probe_params)
        except FeishuError as exc:
            if exc.code not in _SCOPE_DENIED_CODES:
                raise
            return False
    return True


async def _expand_feishu_group(
    client: FeishuClient,
    group_id: str,
    roots: set[str],
    direct_users: set[str],
) -> None:
    """展开用户组成员；缺权限或非法标识直接抛错，保持 fail-closed。"""
    for member_type, member_id_type, target in (
        ("user", "user_id", direct_users),
        ("department", "department_id", roots),
    ):
        rows = await client.pages(
            f"/open-apis/contact/v3/group/{group_id}/member/simplelist",
            {"member_type": member_type, "member_id_type": member_id_type},
            items_key="memberlist",
        )
        for row in rows:
            member_id = row.get("member_id")
            if not _valid_identifier(member_id):
                raise FeishuError(-2, "invalid directory scope identifiers")
            target.add(member_id)


async def fetch_feishu_directory(client: FeishuClient) -> Directory:
    async with asyncio.timeout(600):
        params = {"department_id_type": "department_id", "user_id_type": "user_id"}
        # An individual-only grant does not authorize reading department 0.
        roots: set[str] = set()
        direct_users: set[str] = set()
        groups: set[str] = set()
        page_token = ""
        seen: set[str] = set()
        for _ in range(2000):
            body = await client.call(
                "GET",
                "/open-apis/contact/v3/scopes",
                params={**params, "page_size": 100, "page_token": page_token},
            )
            data = body.get("data")
            if not isinstance(data, dict):
                raise FeishuError(-2, "invalid scope response")
            for key, target in (
                ("department_ids", roots),
                ("user_ids", direct_users),
                ("group_ids", groups),
            ):
                values = data.get(key, [])
                if not isinstance(values, list) or any(not _valid_identifier(v) for v in values):
                    raise FeishuError(-2, "invalid directory scope identifiers")
                target.update(values)
            if len(roots) + len(direct_users) + len(groups) > 100_000:
                raise FeishuError(-2, "directory scope limit exceeded")
            if data.get("has_more") is False:
                break
            next_token = data.get("page_token")
            if not isinstance(next_token, str) or not next_token or next_token in seen:
                raise FeishuError(-2, "incomplete scope pagination")
            seen.add(next_token)
            page_token = next_token
        else:
            raise FeishuError(-2, "scope page limit exceeded")
        if groups:
            if await _has_full_directory_scope(client, params):
                # 全员范围已覆盖租户全部部门与根部门直属成员，忽略 user/group 列表，
                # 也不需要额外申请 contact:group:readonly。
                roots = {"0"}
                direct_users.clear()
            else:
                for gid in sorted(groups):
                    await _expand_feishu_group(client, gid, roots, direct_users)
                    if len(roots) + len(direct_users) > 100_000:
                        raise FeishuError(-2, "directory scope limit exceeded")
        departments: dict[str, dict[str, Any]] = {}
        for did in sorted(roots):
            if did != "0":
                body = await client.call(
                    "GET", f"/open-apis/contact/v3/departments/{did}", params=params
                )
                row = (body.get("data") or {}).get("department")
                if not isinstance(row, dict) or row.get("department_id") != did:
                    raise FeishuError(-2, "invalid scoped department")
                departments[did] = row
            for row in await client.pages(
                f"/open-apis/contact/v3/departments/{did}/children",
                {**params, "fetch_child": "true"},
            ):
                identity = row.get("department_id")
                if not isinstance(identity, str) or not identity:
                    raise FeishuError(-2, "invalid department id")
                if identity in departments and departments[identity] != row:
                    raise FeishuError(-2, "inconsistent scoped department")
                departments[identity] = row
        users: list[dict[str, Any]] = []
        for did in sorted(set(departments) | roots):
            users.extend(
                await client.pages(
                    "/open-apis/contact/v3/users/find_by_department",
                    {**params, "department_id": did},
                )
            )
            if len(users) > 200_000:
                raise FeishuError(-2, "directory membership limit exceeded")
        already = {row.get("user_id") for row in users}
        for uid in sorted(direct_users - already):
            body = await client.call("GET", f"/open-apis/contact/v3/users/{uid}", params=params)
            row = (body.get("data") or {}).get("user")
            if not isinstance(row, dict) or row.get("user_id") != uid:
                raise FeishuError(-2, "invalid scoped user")
            users.append(row)
        return parse_feishu_directory(list(departments.values()), users)


async def fetch_feishu_user(client: FeishuClient, user_id: str) -> DirectoryUser | None:
    """按 user_id 取一个成员；不在应用通讯录范围内时飞书返回错误码（FeishuError）。

    已离职/退出的成员返回 None，与整份目录同步时跳过他们一致。
    """
    if not user_id or any(c in user_id for c in "/?#"):
        raise FeishuError(-2, "invalid user id")
    body = await client.call(
        "GET",
        f"/open-apis/contact/v3/users/{user_id}",
        params={"department_id_type": "department_id", "user_id_type": "user_id"},
    )
    row = (body.get("data") or {}).get("user")
    if not isinstance(row, dict) or row.get("user_id") != user_id:
        raise FeishuError(-2, "invalid scoped user")
    users = parse_feishu_directory([], [row]).users
    return users[0] if users else None
