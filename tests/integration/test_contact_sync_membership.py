"""通讯录归并：认人、分团队、停用人数保护，以及两边同时同步。"""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from coreman.core.contacts.sync import ContactSyncService, SyncAborted, SyncStats
from coreman.core.contacts.types import Directory, DirectoryDept, DirectoryUser
from coreman.core.db.models import Department, Team, TeamRule, User, UserIdentity
from coreman.core.db.session import make_session_factory

DEPTS = [DirectoryDept("1", None, "公司", 100), DirectoryDept("2", "1", "服务端", 90)]


def _person(uid: str, name: str | None = None, **kw: object) -> DirectoryUser:
    base: dict[str, object] = dict(
        platform_user_id=uid,
        name=name or uid,
        dept_ids=["2"],
        main_dept_id="2",
        position=None,
        mobile=None,
        email=None,
        avatar_url=None,
        active=True,
        profile={},
    )
    base.update(kw)
    return DirectoryUser(**base)  # type: ignore[arg-type]


def _directory(*users: DirectoryUser, platform: str = "wecom") -> Directory:
    return Directory(platform, DEPTS, list(users))


async def _people(factory: async_sessionmaker[AsyncSession]) -> dict[str, User]:
    async with factory() as s:
        return {u.display_name: u for u in await s.scalars(select(User))}


async def _identities(factory: async_sessionmaker[AsyncSession]) -> dict[tuple[str, str], object]:
    async with factory() as s:
        rows = await s.scalars(select(UserIdentity))
        return {(i.platform, i.platform_user_id): i.user_id for i in rows}


# ---- 停用人数保护 ----


async def test_too_many_people_missing_aborts_and_changes_nothing(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_directory(*(_person(f"u{i}") for i in range(102))))

    # 只剩 1 人，缺席 101 人；名单里还夹着改名、新人和新部门，中止时都不能落库。
    shrunk = Directory(
        "wecom",
        [*DEPTS, DirectoryDept("3", "1", "新部门", 80)],
        [_person("u0", "改过的名字"), _person("newcomer", "新人", dept_ids=["3"])],
    )
    with pytest.raises(SyncAborted, match="停用 101 人，超过上限"):
        await svc.apply(shrunk)
    people = await _people(factory)
    assert set(people) == {f"u{i}" for i in range(102)}
    assert {u.status for u in people.values()} == {"active"}
    async with factory() as s:
        assert set(await s.scalars(select(Department.name))) == {"公司", "服务端"}

    # 正好 100 人缺席仍算正常变动，照常停用。
    stats = await svc.apply(_directory(_person("u0", "改过的名字"), _person("u1")))
    assert stats.disabled == 100
    people = await _people(factory)
    assert {n for n, u in people.items() if u.status == "active"} == {"改过的名字", "u1"}


async def test_people_who_left_earlier_do_not_count_again(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_directory(_person("stays"), _person("leaves")))
    assert (await svc.apply(_directory(_person("stays")))).disabled == 1
    assert (await svc.apply(_directory(_person("stays")))).disabled == 0

    # 历年离职的人累计超过上限后，同步仍要能继续更新。
    async with factory() as s:
        former = [
            User(display_name=f"former{i}", source="sync", status="disabled") for i in range(101)
        ]
        s.add_all(former)
        await s.flush()
        s.add_all(
            UserIdentity(user_id=u.id, platform="wecom", platform_user_id=u.display_name)
            for u in former
        )
        await s.commit()
    stats = await svc.apply(_directory(_person("stays", "改过的名字")))
    assert (stats.disabled, stats.updated) == (0, 1)
    assert (await _people(factory))["改过的名字"].status == "active"


async def test_missing_accounts_not_made_by_sync_stay_active(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    # 停用只针对同步建出来的人：别的来源即使挂着平台身份、目录里又没有，也不动。
    async with factory() as s:
        for source in ("bootstrap", "manual"):
            user = User(display_name=source, source=source)
            s.add(user)
            await s.flush()
            s.add(UserIdentity(user_id=user.id, platform="wecom", platform_user_id=source))
        await s.commit()
    stats = await svc.apply(_directory(_person("stays")))
    assert stats.disabled == 0
    assert {n: u.status for n, u in (await _people(factory)).items()} == {
        "bootstrap": "active",
        "manual": "active",
        "stays": "active",
    }


# ---- 归队规则 ----


async def test_team_set_by_hand_survives_the_next_sync(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    everyone = _directory(_person("moved"), _person("cleared"), _person("untouched"))
    await svc.apply(everyone)
    async with factory() as s:
        by_rule, by_hand = (
            Team(slug="backend", name_zh="服务端"),
            Team(slug="other", name_zh="别的"),
        )
        s.add_all([by_rule, by_hand])
        await s.flush()
        s.add(TeamRule(team_id=by_rule.id, dept_path_contains="服务端"))
        people = {u.display_name: u for u in await s.scalars(select(User))}
        people["moved"].team_id = by_hand.id
        people["cleared"].manual_fields = ["team_id"]
        await s.commit()
    await svc.apply(everyone)
    # 规则只补「还没有团队」的人；调过去的、特意清空的都不动。
    assert {n: u.team_id for n, u in (await _people(factory)).items()} == {
        "moved": by_hand.id,
        "cleared": None,
        "untouched": by_rule.id,
    }


async def test_first_matching_rule_wins_and_platform_rules_stay_on_their_platform(
    db_engine: AsyncEngine,
) -> None:
    factory = make_session_factory(db_engine)
    created = datetime(2026, 1, 1, tzinfo=UTC)
    # 按插入顺序：靠后的、只限飞书的（排序最前）、并列里后建的、并列里先建的。
    rules = [
        ("late", None, 5, created),
        ("feishu-only", "feishu", 0, created),
        ("tie-newer", None, 1, created + timedelta(days=1)),
        ("tie-older", None, 1, created),
    ]
    teams = {}
    async with factory() as s:
        for slug, platform, order, at in rules:
            team = Team(slug=slug, name_zh=slug)
            s.add(team)
            await s.flush()
            teams[slug] = team.id
            s.add(
                TeamRule(
                    team_id=team.id,
                    platform=platform,
                    dept_path_contains="服务端",
                    sort_order=order,
                    created_at=at,
                )
            )
            await s.flush()
        await s.commit()
    svc = ContactSyncService(factory)
    await svc.apply(_directory(_person("in-wecom")))
    await svc.apply(_directory(_person("in-feishu"), platform="feishu"))
    assert {n: u.team_id for n, u in (await _people(factory)).items()} == {
        "in-wecom": teams["tie-older"],
        "in-feishu": teams["feishu-only"],
    }


async def test_rule_also_matches_a_secondary_department(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    async with factory() as s:
        team = Team(slug="backend", name_zh="服务端")
        s.add(team)
        await s.flush()
        s.add(TeamRule(team_id=team.id, dept_path_contains="服务端"))
        await s.commit()
    await ContactSyncService(factory).apply(
        _directory(
            _person("part-time", dept_ids=["1", "2"], main_dept_id="1"),
            _person("elsewhere", dept_ids=["1"], main_dept_id="1"),
        )
    )
    assert {n: u.team_id for n, u in (await _people(factory)).items()} == {
        "part-time": team.id,
        "elsewhere": None,
    }


# ---- 跨平台认人 ----


async def test_same_mobile_without_email_is_the_same_person(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_directory(_person("wecom-a", "员工", mobile="13900000000")))
    stats = await svc.apply(
        _directory(
            _person("feishu-a", "员工", mobile="13900000000"),
            _person("feishu-b", "别人", mobile="13900000001"),
            platform="feishu",
        )
    )
    assert (stats.created, stats.updated, stats.field_conflicts) == (1, 1, [])
    people, identities = await _people(factory), await _identities(factory)
    assert set(people) == {"员工", "别人"}
    assert identities == {
        ("wecom", "wecom-a"): people["员工"].id,
        ("feishu", "feishu-a"): people["员工"].id,
        ("feishu", "feishu-b"): people["别人"].id,
    }


async def test_mobile_still_matches_when_only_one_side_has_email(db_engine: AsyncEngine) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_directory(_person("wecom-a", "员工", mobile="13900000000")))
    stats = await svc.apply(
        _directory(
            _person("feishu-a", "员工", mobile="13900000000", email="a@example.com"),
            platform="feishu",
        )
    )
    assert (stats.created, stats.updated) == (0, 1)
    people, identities = await _people(factory), await _identities(factory)
    assert people["员工"].email == "a@example.com"
    assert set(identities.values()) == {people["员工"].id}


async def _blocked(factory: async_sessionmaker[AsyncSession], count: int) -> None:
    """等到本库里恰有 count 个会话在等别人放锁。"""
    query = text(
        "SELECT count(*) FROM pg_stat_activity"
        " WHERE datname = current_database() AND cardinality(pg_blocking_pids(pid)) > 0"
    )
    async with factory() as probe:
        while await probe.scalar(query) != count:
            await probe.rollback()
            await asyncio.sleep(0.01)


async def _sync_everyone(svc: ContactSyncService, person: DirectoryUser) -> SyncStats:
    return await svc.apply(_directory(person, platform="feishu"))


async def _sync_at_login(svc: ContactSyncService, person: DirectoryUser) -> SyncStats:
    return await svc.merge_one("feishu", person)


@pytest.mark.parametrize("second", [_sync_everyone, _sync_at_login], ids=["directory", "login"])
async def test_two_syncs_at_once_make_one_account(
    db_engine: AsyncEngine,
    second: Callable[[ContactSyncService, DirectoryUser], Awaitable[SyncStats]],
) -> None:
    factory = make_session_factory(db_engine)
    svc = ContactSyncService(factory)
    await svc.apply(_directory(_person("old", "老员工")))

    async with factory() as holder:
        # 占住老员工那一行，让企微同步停在「新人已写入、还没提交」的地方。
        await holder.execute(select(User.id).where(User.login_name == "old").with_for_update())
        first = asyncio.ensure_future(
            svc.apply(
                _directory(
                    _person("wecom-new", "新人", email="new@example.com"),
                    _person("old", "老员工改名"),
                )
            )
        )
        await asyncio.wait_for(_blocked(factory, 1), 10)
        other = asyncio.ensure_future(
            second(svc, _person("feishu-new", "新人", email="new@example.com"))
        )
        await asyncio.wait_for(_blocked(factory, 2), 10)
        await holder.rollback()
    done = await asyncio.wait_for(asyncio.gather(first, other, return_exceptions=True), 10)

    # 后到的那次排在后面，看得到前一次刚建的人：认成同一人，而不是再建一个或撞唯一约束。
    assert [getattr(d, "created", d) for d in done] == [1, 0]
    people, identities = await _people(factory), await _identities(factory)
    assert set(people) == {"老员工改名", "新人"}
    assert identities[("wecom", "wecom-new")] == people["新人"].id
    assert identities[("feishu", "feishu-new")] == people["新人"].id
