from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from coreman.core.contacts.sync import DISABLE_LIMIT, ContactSyncService, SyncAborted
from coreman.core.contacts.types import Directory, DirectoryDept, DirectoryUser
from coreman.core.db.models import (
    ContactSyncRun,
    Department,
    PlatformApp,
    Team,
    TeamRule,
    User,
    UserDepartment,
    UserIdentity,
)
from coreman.core.db.session import make_session_factory


def _user(uid: str, name: str, dept: str, **kw: object) -> DirectoryUser:
    base: dict[str, object] = dict(
        platform_user_id=uid,
        name=name,
        dept_ids=[dept],
        main_dept_id=dept,
        position=None,
        mobile=None,
        email=None,
        avatar_url=None,
        active=True,
        profile={},
    )
    base.update(kw)
    return DirectoryUser(**base)  # type: ignore[arg-type]


DEPTS = [
    DirectoryDept("1", None, "公司", 100),
    DirectoryDept("2", "1", "技术", 90),
    DirectoryDept("3", "2", "服务端", 80),
]


def _dir(users: list[DirectoryUser]) -> Directory:
    return Directory(platform="wecom", departments=DEPTS, users=users)


async def test_create_merge_and_team_rule(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    async with factory() as s:
        team = Team(slug="backend", name_zh="服务端")
        s.add(team)
        await s.flush()
        s.add(TeamRule(team_id=team.id, dept_path_contains="服务端", sort_order=1))
        s.add(User(display_name="老账号", email="Li@Example.com", source="sync"))  # 按邮箱归并
        await s.commit()
    svc = ContactSyncService(factory)
    stats = await svc.apply(
        _dir(
            [
                _user("zhangsan", "张三", "3", email="zhangsan@example.com", position="工程师"),
                _user("lisi", "李四", "2", email="li@example.com", mobile="13900000000"),
            ]
        )
    )
    assert (stats.departments, stats.created, stats.updated, stats.disabled) == (3, 1, 1, 0)
    async with factory() as s:
        zs = (await s.execute(select(User).where(User.login_name == "zhangsan"))).scalar_one()
        assert zs.team_id == team.id and zs.position == "工程师" and zs.display_name == "张三"
        li = (await s.execute(select(User).where(User.login_name == "li"))).scalar_one()
        assert li.display_name == "李四" and li.mobile == "13900000000" and li.team_id is None
        assert (
            await s.execute(select(UserIdentity).where(UserIdentity.platform_user_id == "lisi"))
        ).scalar_one().user_id == li.id
        paths = {
            d.platform_dept_id: d.path for d in (await s.execute(select(Department))).scalars()
        }
        assert paths == {"1": "公司", "2": "公司/技术", "3": "公司/技术/服务端"}
        ud = (
            await s.execute(select(UserDepartment).where(UserDepartment.user_id == zs.id))
        ).scalar_one()
        assert ud.is_primary is True


async def test_default_team_only_for_new_members_without_rule(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    async with factory() as s:
        backend = Team(slug="backend", name_zh="服务端")
        fallback = Team(slug="everyone", name_zh="全员", is_default=True)
        s.add_all([backend, fallback])
        await s.flush()
        s.add(TeamRule(team_id=backend.id, dept_path_contains="服务端"))
        s.add(User(display_name="老账号", email="old@example.com", source="sync"))
        await s.commit()
    svc = ContactSyncService(factory)
    await svc.apply(
        _dir(
            [
                _user("zhangsan", "张三", "3"),
                _user("lisi", "李四", "2"),
                _user("old", "老账号", "2", email="old@example.com"),
            ]
        )
    )
    async with factory() as s:
        teams = {u.display_name: u.team_id for u in (await s.execute(select(User))).scalars()}
    # 命中规则的按规则；没命中的新成员进默认团队；已有成员不动
    assert teams == {"张三": backend.id, "李四": fallback.id, "老账号": None}

    async with factory() as s:
        (await s.get(Team, fallback.id)).enabled = False  # type: ignore[union-attr]
        await s.commit()
    await svc.merge_one("wecom", _user("wangwu", "王五", "2"))
    async with factory() as s:
        ww = (await s.execute(select(User).where(User.display_name == "王五"))).scalar_one()
    assert ww.team_id is None  # 默认团队停用后不再分配


async def test_manual_fields_and_login_name_conflict(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_dir([_user("wangwu", "王五", "2", position="A")]))
    async with factory() as s:
        u = (await s.execute(select(User).where(User.login_name == "wangwu"))).scalar_one()
        u.position, u.manual_fields = "手工职务", ["position"]
        s.add(User(display_name="占名", login_name="zhaoliu", source="manual"))
        await s.commit()
    stats = await svc.apply(
        _dir([_user("wangwu", "王五改", "2", position="B"), _user("zhaoliu", "赵六", "2")])
    )
    assert stats.login_name_conflicts == ["zhaoliu"]
    async with factory() as s:
        u = (await s.execute(select(User).where(User.login_name == "wangwu"))).scalar_one()
        assert u.position == "手工职务" and u.display_name == "王五改"
        zl = (
            await s.execute(select(UserIdentity).where(UserIdentity.platform_user_id == "zhaoliu"))
        ).scalar_one()
        assert (await s.get(User, zl.user_id)).login_name is None  # type: ignore[union-attr]


async def test_field_conflicts_are_skipped_and_recorded(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    async with factory() as s:
        s.add(
            User(
                display_name="已有",
                email="taken@example.com",
                mobile="13100000000",
                source="manual",
            )
        )
        await s.commit()
    svc = ContactSyncService(factory)
    stats = await svc.apply(
        _dir(
            [
                # 邮箱与他人冲突（大小写不同）
                _user("new1", "新人一", "2", email="Taken@Example.com"),
                # 手机与他人冲突
                _user("new2", "新人二", "2", mobile="13100000000"),
            ]
        )
    )
    assert sorted(stats.field_conflicts) == ["new1:email", "new2:mobile"]
    async with factory() as s:
        # new1 未设 email（被冲突跳过），login_name 按 _login_name_for 取的是目录里 du.email
        # 的前缀（"taken"，与目录传入的 "Taken@Example.com" 对应），而不是 platform_user_id。
        n1 = (await s.execute(select(User).where(User.login_name == "taken"))).scalar_one()
        n2 = (await s.execute(select(User).where(User.login_name == "new2"))).scalar_one()
        assert n1.email is None and n2.mobile is None
        assert (
            await s.execute(select(User).where(User.email == "taken@example.com"))
        ).scalar_one().source == "manual"


async def test_email_merge_uses_equality_not_ilike(db_engine: AsyncEngine) -> None:
    """邮箱归并必须是等值比较：ILIKE 把目录邮箱当 LIKE 模式，`_` 会通配任意字符，
    两个不同的人会被错误地归并成同一行。"""
    factory = make_session_factory(db_engine)
    async with factory() as s:
        s.add(User(display_name="已有X", email="johnXdoe@example.com", source="sync"))
        s.add(User(display_name="已有下划线", email="jane_doe@example.com", source="sync"))
        await s.commit()
    svc = ContactSyncService(factory)
    # 目录邮箱里的 `_` 在 ILIKE 下是通配符，会命中库里的 johnXdoe 那一行
    first = await svc.apply(_dir([_user("john", "John", "2", email="john_doe@example.com")]))
    assert (first.created, first.updated) == (1, 0)
    # 反向：库里带 `_`、目录里是别的字符，同样必须各自成行
    second = await svc.apply(_dir([_user("jane", "Jane", "2", email="janeXdoe@example.com")]))
    assert (second.created, second.updated) == (1, 0)
    async with factory() as s:
        assert {u.email for u in (await s.execute(select(User))).scalars()} == {
            "johnXdoe@example.com",
            "jane_doe@example.com",
            "john_doe@example.com",
            "janeXdoe@example.com",
        }


async def test_disable_missing_and_reactivate(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_dir([_user("a", "A", "2"), _user("b", "B", "2")]))
    stats = await svc.apply(_dir([_user("a", "A", "2")]))
    assert stats.disabled == 1
    async with factory() as s:
        b = (await s.execute(select(User).where(User.login_name == "b"))).scalar_one()
        assert b.status == "disabled"
    stats = await svc.apply(_dir([_user("a", "A", "2"), _user("b", "B", "2")]))
    assert stats.reactivated == 1


async def test_manual_disable_is_not_reactivated(db_engine: AsyncEngine) -> None:
    """管理员手工停用（manual_fields 含 status）的人，即便还在目录里也不重新激活。"""
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_dir([_user("a", "A", "2")]))
    async with factory() as s:
        u = (await s.execute(select(User).where(User.login_name == "a"))).scalar_one()
        u.status, u.manual_fields = "disabled", ["status"]
        await s.commit()
    stats = await svc.apply(_dir([_user("a", "A", "2")]))
    assert stats.reactivated == 0
    async with factory() as s:
        row = (await s.execute(select(User).where(User.login_name == "a"))).scalar_one()
        assert row.status == "disabled"


async def test_abort_when_too_many_disabled(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_dir([_user(f"u{i}", f"U{i}", "2") for i in range(DISABLE_LIMIT + 1)]))
    with pytest.raises(SyncAborted):
        await svc.apply(_dir([]))
    async with factory() as s:
        assert all(u.status == "active" for u in (await s.execute(select(User))).scalars())


async def test_empty_directory_aborts(db_engine: AsyncEngine) -> None:
    """空目录多半是抓取异常，不能当成「全公司都离职了」：直接中止，一行都不改。"""
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_dir([_user("a", "A", "2")]))
    with pytest.raises(SyncAborted, match="目录为空"):
        await svc.apply(_dir([]))
    async with factory() as s:
        row = (await s.execute(select(User).where(User.login_name == "a"))).scalar_one()
        assert row.status == "active"


async def test_inactive_in_directory_counts_toward_limit(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_dir([_user(f"u{i}", f"U{i}", "2") for i in range(DISABLE_LIMIT + 1)]))
    with pytest.raises(SyncAborted):
        await svc.apply(
            _dir([_user(f"u{i}", f"U{i}", "2", active=False) for i in range(DISABLE_LIMIT + 1)])
        )
    stats = await svc.apply(
        _dir(
            [_user("u0", "U0", "2", active=False)]
            + [_user(f"u{i}", f"U{i}", "2") for i in range(1, DISABLE_LIMIT + 1)]
        )
    )
    assert stats.disabled == 1
    stats = await svc.apply(
        _dir(
            [_user("u0", "U0", "2", active=False)]
            + [_user(f"u{i}", f"U{i}", "2") for i in range(1, DISABLE_LIMIT + 1)]
        )
    )
    assert stats.disabled == 0  # 已停用者保持停用，不重复计数


async def test_bootstrap_user_untouched(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    async with factory() as s:
        s.add(User(display_name="引导", role="platform_admin", source="bootstrap"))
        await s.commit()
    await ContactSyncService(factory).apply(_dir([_user("a", "A", "2")]))
    async with factory() as s:
        assert (
            await s.execute(select(User).where(User.source == "bootstrap"))
        ).scalar_one().status == "active"


async def test_feishu_identity_merges_with_wecom_and_preserves_manual_disable(db_engine):
    factory = make_session_factory(db_engine)
    service = ContactSyncService(factory)
    await service.apply(_dir([_user("wecom-a", "员工", "1", email="shared@example.com")]))
    async with factory() as session:
        user = await session.scalar(select(User))
        uid = user.id
        user.status = "disabled"
        user.manual_fields = ["status"]
        await session.commit()
    directory = Directory(
        "feishu",
        DEPTS,
        [
            _user(
                "feishu-a",
                "同一员工",
                "1",
                email="SHARED@example.com",
                profile={"open_id": "ou_a", "union_id": "on_a"},
            )
        ],
    )
    stats = await service.apply(directory)
    assert stats.created == 0
    async with factory() as session:
        users = list(await session.scalars(select(User)))
        assert len(users) == 1 and users[0].id == uid and users[0].status == "disabled"
        identity = await session.scalar(
            select(UserIdentity).where(UserIdentity.platform == "feishu")
        )
        assert (
            identity.user_id == uid and identity.open_id == "ou_a" and identity.union_id == "on_a"
        )


async def test_cross_platform_conflicting_email_and_mobile_aborts(db_engine):
    factory = make_session_factory(db_engine)
    service = ContactSyncService(factory)
    await service.apply(
        _dir(
            [
                _user("a", "A", "1", email="a@example.com", mobile="111"),
                _user("b", "B", "1", email="b@example.com", mobile="222"),
            ]
        )
    )
    with pytest.raises(SyncAborted, match="不同账号"):
        await service.apply(
            Directory("feishu", DEPTS, [_user("c", "C", "1", email="a@example.com", mobile="222")])
        )
    async with factory() as session:
        assert not list(
            await session.scalars(select(UserIdentity).where(UserIdentity.platform == "feishu"))
        )


async def test_merge_one_links_known_departments_and_disables_nobody(db_engine):
    factory = make_session_factory(db_engine)
    service = ContactSyncService(factory)
    async with factory() as session:
        team = Team(slug="backend", name_zh="服务端")
        session.add(team)
        await session.flush()
        session.add(TeamRule(team_id=team.id, platform="feishu", dept_path_contains="服务端"))
        await session.commit()
    await service.apply(
        Directory("feishu", DEPTS, [_user("old", "老员工", "2", email="old@example.com")])
    )
    newcomer = _user(
        "new",
        "新员工",
        "3",
        dept_ids=["3", "missing"],
        email="new@example.com",
        profile={"open_id": "ou_new"},
    )
    stats = await service.merge_one("feishu", newcomer)
    assert (stats.created, stats.disabled) == (1, 0)
    async with factory() as session:
        users = {u.login_name: u for u in await session.scalars(select(User))}
        assert users["old"].status == "active"
        new = users["new"]
        assert new.team_id == team.id
        paths = list(
            await session.scalars(
                select(Department.path)
                .join(UserDepartment, UserDepartment.department_id == Department.id)
                .where(UserDepartment.user_id == new.id)
            )
        )
        assert paths == ["公司/技术/服务端"]
        assert len(list(await session.scalars(select(Department)))) == 3


async def test_sync_never_touches_service_users(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    async with factory() as s:
        s.add(
            User(
                login_name="svc-demo",
                display_name="服务",
                email="svc-demo@example.com",
                source="service",
            )
        )
        await s.commit()
    await ContactSyncService(factory).apply(
        _dir([_user("u1", "同邮箱", "3", email="svc-demo@example.com")])
    )
    async with factory() as s:
        service = (await s.execute(select(User).where(User.login_name == "svc-demo"))).scalar_one()
        assert service.source == "service" and service.status == "active"
        assert service.display_name == "服务"
        idents = await s.execute(select(UserIdentity).where(UserIdentity.user_id == service.id))
        assert idents.first() is None


async def _both_platforms(factory) -> None:
    async with factory() as s:
        for platform in ("wecom", "feishu"):
            s.add(
                PlatformApp(
                    platform=platform,
                    name=platform,
                    capabilities=["contact_sync"],
                    secret_enc="unused",
                )
            )
        await s.commit()


def _on(platform: str, *names: str, **kw: object) -> Directory:
    users = [_user(f"{platform}-{n}", n, "2", email=f"{n}@example.com", **kw) for n in names]
    return Directory(platform, DEPTS, users)


async def _status(factory, name: str) -> str:
    async with factory() as s:
        return (await s.execute(select(User.status).where(User.display_name == name))).scalar_one()


@pytest.mark.parametrize("how", ["removed", "inactive"])
async def test_person_gone_from_one_platform_stays_active_until_gone_from_both(
    db_engine: AsyncEngine, how: str
) -> None:
    factory = make_session_factory(db_engine)
    await _both_platforms(factory)
    svc = ContactSyncService(factory)
    await svc.apply(_on("wecom", "ann", "bob"))
    await svc.apply(_on("feishu", "ann", "bob"))

    def without_ann(platform: str) -> Directory:
        directory = _on(platform, "bob")
        if how == "inactive":
            directory.users.extend(_on(platform, "ann", active=False).users)
        return directory

    for _ in range(2):
        stats = await svc.apply(without_ann("wecom"))
        assert (stats.disabled, await _status(factory, "ann")) == (0, "active")
        stats = await svc.apply(_on("feishu", "ann", "bob"))
        assert (stats.reactivated, await _status(factory, "ann")) == (0, "active")
    stats = await svc.apply(without_ann("feishu"))
    assert (stats.disabled, await _status(factory, "ann")) == (1, "disabled")
    stats = await svc.apply(without_ann("wecom"))
    assert (stats.reactivated, await _status(factory, "ann")) == (0, "disabled")
    assert await _status(factory, "bob") == "active"
    await svc.apply(_on("wecom", "ann", "bob"))
    assert await _status(factory, "ann") == "active"


async def test_platform_that_no_longer_syncs_does_not_keep_leavers_active(
    db_engine: AsyncEngine,
) -> None:
    factory = make_session_factory(db_engine)
    await _both_platforms(factory)
    svc = ContactSyncService(factory)
    await svc.apply(_on("wecom", "ann", "bob"))
    await svc.apply(_on("feishu", "ann", "bob"))
    async with factory() as s:
        app = (
            await s.execute(select(PlatformApp).where(PlatformApp.platform == "wecom"))
        ).scalar_one()
        app.enabled = False
        await s.commit()
    await svc.apply(_on("feishu", "bob"))
    assert await _status(factory, "ann") == "disabled"


async def _last_synced(factory, platform: str, days: int) -> None:
    """这个平台最近一次成功的同步在 `days` 天前。"""
    at = datetime.now(UTC) - timedelta(days=days)
    async with factory() as s:
        app_id = await s.scalar(select(PlatformApp.id).where(PlatformApp.platform == platform))
        await s.execute(delete(ContactSyncRun).where(ContactSyncRun.platform_app_id == app_id))
        s.add(
            ContactSyncRun(platform_app_id=app_id, status="success", started_at=at, finished_at=at)
        )
        # 之后每天都失败。
        s.add(
            ContactSyncRun(platform_app_id=app_id, status="failed", finished_at=datetime.now(UTC))
        )
        await s.execute(
            update(UserIdentity)
            .where(UserIdentity.platform == platform, UserIdentity.synced_at.is_not(None))
            .values(synced_at=at)
        )
        await s.commit()


@pytest.mark.parametrize(
    ("other_days", "own_days", "status"),
    [
        (6, 1, "active"),  # 还没到 7 天
        (8, 1, "disabled"),
        (8, 8, "active"),  # 两边都停了很久，本平台刚恢复：先不停用
    ],
)
async def test_platform_failing_for_over_a_week_does_not_keep_leavers_active(
    db_engine: AsyncEngine, other_days: int, own_days: int, status: str
) -> None:
    factory = make_session_factory(db_engine)
    await _both_platforms(factory)
    svc = ContactSyncService(factory)
    await svc.apply(_on("wecom", "ann", "bob"))
    await svc.apply(_on("feishu", "ann", "bob"))
    await _last_synced(factory, "wecom", other_days)
    await _last_synced(factory, "feishu", own_days)
    await svc.apply(_on("feishu", "bob"))
    assert await _status(factory, "ann") == status
    assert await _status(factory, "bob") == "active"


async def test_leavers_are_disabled_once_the_recovered_platform_syncs_again(
    db_engine: AsyncEngine,
) -> None:
    """两边都停了很久：先恢复的那个平台再成功一次，另一个仍没恢复，离职的人照常停用。"""
    factory = make_session_factory(db_engine)
    await _both_platforms(factory)
    svc = ContactSyncService(factory)
    await svc.apply(_on("wecom", "ann", "bob"))
    await svc.apply(_on("feishu", "ann", "bob"))
    for platform in ("wecom", "feishu"):
        await _last_synced(factory, platform, 8)
    await svc.apply(_on("feishu", "bob"))
    assert await _status(factory, "ann") == "active"
    await _last_synced(factory, "feishu", 1)
    await svc.apply(_on("feishu", "bob"))
    assert await _status(factory, "ann") == "disabled"
    # 另一个平台恢复后他还在职：重新启用。
    await svc.apply(_on("wecom", "ann", "bob"))
    assert await _status(factory, "ann") == "active"


async def test_person_gone_from_one_platform_leaves_its_departments(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    await _both_platforms(factory)
    svc = ContactSyncService(factory)
    await svc.apply(_on("wecom", "ann", "bob"))
    await svc.apply(_on("feishu", "ann", "bob"))
    await svc.apply(_on("wecom", "bob"))
    async with factory() as s:
        platforms = await s.scalars(
            select(Department.platform)
            .join(UserDepartment, UserDepartment.department_id == Department.id)
            .join(User, User.id == UserDepartment.user_id)
            .where(User.display_name == "ann")
        )
        assert list(platforms) == ["feishu"]


async def test_the_platform_someone_left_does_not_overwrite_their_profile(
    db_engine: AsyncEngine,
) -> None:
    """停用的那边留着旧邮箱：盖过去的话，业务系统会按旧邮箱认人。"""
    factory = make_session_factory(db_engine)
    await _both_platforms(factory)
    svc = ContactSyncService(factory)
    await svc.apply(_on("wecom", "ann", "bob"))
    await svc.apply(_on("feishu", "ann", "bob"))
    gone = _on("wecom", "bob")
    gone.users.append(_user("wecom-ann", "旧名字", "2", email="old-ann@example.com", active=False))
    await svc.apply(gone)
    async with factory() as s:
        ann = await s.scalar(select(User).where(User.email == "ann@example.com"))
        assert ann is not None and (ann.display_name, ann.status) == ("ann", "active")
        platforms = await s.scalars(
            select(Department.platform)
            .join(UserDepartment, UserDepartment.department_id == Department.id)
            .where(UserDepartment.user_id == ann.id)
        )
        assert list(platforms) == ["feishu"]


async def test_renamed_moved_and_removed_departments(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_dir([_user("ann", "ann", "3"), _user("bob", "bob", "2")]))
    await svc.apply(Directory("feishu", DEPTS, [_user("fs", "fs", "3")]))
    moved = [
        DirectoryDept("1", None, "公司", 100),
        DirectoryDept("2", "1", "研发", 90),
        DirectoryDept("3", "1", "后端", 80),
    ]
    await svc.apply(Directory("wecom", moved, [_user("ann", "ann", "3"), _user("bob", "bob", "2")]))

    async def departments(platform: str) -> dict[str, str]:
        async with factory() as s:
            rows = await s.execute(
                select(Department.platform_dept_id, Department.path).where(
                    Department.platform == platform
                )
            )
            return {dept_id: path for dept_id, path in rows}

    assert await departments("wecom") == {"1": "公司", "2": "公司/研发", "3": "公司/后端"}

    # 撤掉「研发」，它下面留着的部门挂到公司；ann 所在的「后端」一并撤掉，人并到新部门
    merged = [DirectoryDept("1", None, "公司", 100), DirectoryDept("4", "1", "平台", 70)]
    await svc.apply(
        Directory("wecom", merged, [_user("ann", "ann", "4"), _user("bob", "bob", "4")])
    )
    assert await departments("wecom") == {"1": "公司", "4": "公司/平台"}
    assert len(await departments("feishu")) == 3  # 另一个平台的部门不受影响
    async with factory() as s:
        links = await s.execute(
            select(User.display_name, Department.path)
            .join(UserDepartment, UserDepartment.user_id == User.id)
            .join(Department, Department.id == UserDepartment.department_id)
            .where(Department.platform == "wecom")
            .order_by(User.display_name)
        )
        assert [tuple(row) for row in links] == [("ann", "公司/平台"), ("bob", "公司/平台")]


async def test_department_survives_when_only_its_parent_is_removed(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_dir([_user("ann", "ann", "3")]))
    # 可见范围收窄：目录里只剩「服务端」，它的上级已经读不到
    await svc.apply(
        Directory("wecom", [DirectoryDept("3", "2", "服务端", 80)], [_user("ann", "ann", "3")])
    )
    async with factory() as s:
        (left,) = await s.scalars(select(Department))
        assert (left.platform_dept_id, left.path, left.parent_id) == ("3", "服务端", None)
