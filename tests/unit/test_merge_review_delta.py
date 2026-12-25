"""看过一个提交之后又有新提交：评审报告、人的验收和同意还算不算数（merge_review.delta）。"""

from __future__ import annotations

from typing import Any

import pytest

from coreman.core.work_tasks import merge_review

PR = "https://github.com/o/r/pull/7"
SEEN, NOW, MERGE, EXTRA = "a" * 40, "b" * 40, "c" * 40, "d" * 40
# 同步主干之前、之后，PR 从主干的哪个提交分出来。
OLD_BASE, NEW_BASE = "1" * 40, "2" * 40


def _file(name: str, body: str = "+x", **more: Any) -> dict[str, Any]:
    return {"filename": name, "status": "modified", "patch": f"@@ -1 +1 @@\n{body}", **more}


def _commit(sha: str, parents: int = 1) -> dict[str, Any]:
    return {"sha": sha, "parents": [{}] * parents}


CODE, RECODED = _file("app/x.py", "+fix"), _file("app/x.py", "+fix differently")


async def _delta(
    step: list[dict[str, Any]],
    *,
    status: str = "ahead",
    before: list[dict[str, Any]] | None = None,
    after: list[dict[str, Any]] | None = None,
    commits: list[dict[str, Any]] | None = None,
    total: int | None = None,
    changed: dict[str, list[dict[str, Any]]] | None = None,
    main: list[Any] | None = None,
    people: bool,
) -> merge_review.Delta:
    """`step`：之后改到的文件；`before`、`after`：PR 自己的改动；`commits`：PR 现在的提交；
    `changed`：单个提交改到的文件；`main`：同步进来的主干改到的文件，默认和 PR 改了同一个。"""
    commits = commits or [_commit(SEEN), _commit(NOW)]
    answers: dict[str, Any] = {
        f"compare/{SEEN}...{NOW}": {"status": status, "files": step},
        f"compare/{OLD_BASE}...{NEW_BASE}": (
            {"files": [CODE] if main is None else main} if main != [None] else None
        ),
        f"compare/main...{SEEN}": {
            "files": before or [CODE],
            "commits": [_commit(SEEN)],
            "merge_base_commit": {"sha": OLD_BASE},
        },
        f"compare/main...{NOW}": {
            "files": after or [CODE],
            "commits": commits,
            "merge_base_commit": {"sha": NEW_BASE},
            "total_commits": len(commits) if total is None else total,
        },
        **{f"commits/{sha}": {"files": files} for sha, files in (changed or {}).items()},
    }

    async def get(path: str) -> Any:
        assert path.startswith("o/r/")
        return answers.get(path.removeprefix("o/r/"))

    return await merge_review.delta(PR, SEEN, NOW, base="main", get=get, people=people)


@pytest.mark.parametrize(
    ("names", "report", "people", "note"),
    [
        (["tests/test_x.py", "web/src/x.spec.ts"], True, True, "只改了测试"),
        (["internal/generated/api.go", "src/schema.gen.ts"], True, True, "只重新生成了文件"),
        (["docs/guide.md", "README.md"], False, True, "只改了文档"),
        (["docs/guide.md", "tests/test_x.py"], False, True, "只改了文档、改了测试"),
        (["web/pnpm-lock.yaml", "uv.lock", "go.sum"], False, True, "只更新了锁文件"),
        # 生成的文案、图标，内容目录里的 md：人看得见，照常要看。
        (["src/__generated__/copy.ts"], False, False, "src/__generated__/copy.ts"),
        (["src/copy.generated.ts"], False, False, "src/copy.generated.ts"),
        (["src/icons.gen.tsx"], False, False, "src/icons.gen.tsx"),
        (["content/about.md"], False, False, "content/about.md"),
        (["app/y.py", "tests/test_x.py"], False, False, "app/y.py"),
    ],
)
async def test_files_nobody_needs_to_look_at_again(
    names: list[str], report: bool, people: bool, note: str
):
    """文档只有人不用再看，评审员照样复审。"""
    files = [_file(name) for name in names]
    for kind, ok in ((False, report), (True, people)):
        found = await _delta(files, after=[CODE, *files], people=kind)
        assert found.ok is ok, (kind, found)
        if ok:
            assert found.note == note
        elif kind:
            assert note in found.note


async def test_code_renamed_to_a_test_file_is_still_a_code_change():
    moved = _file("tests/y.py", previous_filename="app/y.py", status="renamed")
    for people in (False, True):
        for step in ([moved], [moved, _file("app/main.py")]):
            found = await _delta(step, after=[CODE, moved], people=people)
            assert not found.ok and "app/y.py" in found.note


async def test_rewritten_branch_is_compared_by_its_own_changes():
    """变基、压成一个提交以后，PR 自己的改动没变的，人不用再看；改了的照常要看。"""
    same: dict[str, Any] = {"status": "diverged", "after": [_file("app/x.py", "+fix")]}
    report = await _delta([CODE], people=False, **same)
    assert not report.ok and "改写" in report.note
    kept = await _delta([CODE], people=True, **same)
    assert kept.ok and kept.note == "只同步了主干"
    changed = await _delta([CODE], status="diverged", after=[RECODED], people=True)
    assert not changed.ok and "app/x.py" in changed.note
    # 改写时把看过的代码丢掉了，只剩测试。
    tests = [_file("tests/test_x.py")]
    dropped = await _delta(tests, status="diverged", after=tests, people=True)
    assert not dropped.ok and "app/x.py" in dropped.note


async def test_resolving_conflicts_does_not_need_people_again():
    """合并主干、解决冲突改到了同一个文件，另外只补了测试：人不用再看，评审员要复审。"""
    args: dict[str, Any] = {
        "after": [RECODED, _file("tests/test_x.py")],
        "commits": [_commit(SEEN), _commit(MERGE, 2), _commit(NOW)],
        "changed": {NOW: [_file("tests/test_x.py")]},
    }
    found = await _delta([RECODED], people=True, **args)
    assert found.ok and found.note == "只同步了主干、解决了冲突（改到 app/x.py）、改了测试"
    assert found.resolved == ("app/x.py",)
    assert not (await _delta([RECODED], people=False, **args)).ok


@pytest.mark.parametrize(
    "why", ["new file", "no conflict", "same base", "main unread", "main full"]
)
async def test_a_merge_commit_that_brings_in_more_than_conflicts(why: str):
    """合并提交不是免检的：带进了新文件、改了没有冲突的业务文件，或看不出是不是冲突的，要人再看。"""
    after, main = [RECODED], [CODE]
    named = "app/x.py"
    if why == "new file":
        after, named = [RECODED, _file("app/new.py", status="added")], "多了 app/new.py"
    elif why == "no conflict":
        other = _file("app/z.py", "+z")
        after, main = [CODE, _file("app/z.py", "+z2")], [CODE]
        named = "改了 app/z.py"
    elif why == "same base":
        main = []
    elif why == "main full":
        main = [_file(f"app/{n}.py") for n in range(merge_review.FILES_MAX)]
        named = "看不出"
    args: dict[str, Any] = {
        "before": [CODE, other] if why == "no conflict" else [CODE],
        "after": after,
        "commits": [_commit(SEEN), _commit(NOW, 2)],
        "main": main,
    }
    if why == "main unread":
        args["before"] = [CODE]
        args["main"] = [None]
    found = await _delta(after, people=True, **args)
    assert not found.ok and named in found.note and not found.resolved


def _migration(number: int, body: str = "+op.add_column()") -> dict[str, Any]:
    lines = f'+"""add\n+\n+Revision ID: {number:04d}\n+Revises: {number - 1:04d}\n+"""\n'
    order = f'+revision = "{number:04d}"\n+down_revision = "{number - 1:04d}"\n'
    return _file(
        f"db/migrations/versions/{number:04d}_add.py", lines + order + body, status="added"
    )


async def test_a_migration_that_only_got_a_new_number():
    """主干上先占了那个编号，只换了编号的不用再看；内容也变了的要看。"""
    args: dict[str, Any] = {
        "before": [CODE, _migration(7)],
        "commits": [_commit(SEEN), _commit(MERGE, 2), _commit(NOW)],
        "changed": {NOW: [_migration(8)]},
    }
    kept = await _delta([_migration(8)], after=[CODE, _migration(8)], people=True, **args)
    assert kept.ok and kept.note == "只同步了主干、改了迁移编号"
    # 同时还解决了冲突。
    both = await _delta([_migration(8)], after=[RECODED, _migration(8)], people=True, **args)
    assert both.ok and both.resolved == ("app/x.py",)
    other = _migration(8, "+op.drop_table()")
    changed = await _delta([other], after=[CODE, other], people=True, **args)
    assert not changed.ok and "0008_add.py" in changed.note
    assert not (await _delta([_migration(8)], after=[CODE, _migration(8)], people=False, **args)).ok


@pytest.mark.parametrize("why", ["code", "no merge", "listed partly", "unread", "too many"])
async def test_code_changed_besides_resolving_conflicts(why: str):
    """除了解决冲突还改了代码，或提交看不全：照常请人看。"""
    commits = [_commit(SEEN), _commit(MERGE, 2), _commit(EXTRA), _commit(NOW)]
    changed = {EXTRA: [_file("tests/test_x.py")], NOW: [_file("tests/test_y.py")]}
    total = None
    if why == "code":
        changed[EXTRA] = [_file("tests/test_x.py"), CODE]
    elif why == "no merge":
        commits.pop(1)
    elif why == "listed partly":
        total = 300
    elif why == "unread":
        changed.pop(EXTRA)
    else:
        for n in range(merge_review.COMMITS_MAX):
            commits.append(_commit(f"{n:040d}"))
            changed[f"{n:040d}"] = [_file("tests/test_x.py")]
    found = await _delta(
        [RECODED], after=[RECODED], commits=commits, total=total, changed=changed, people=True
    )
    assert not found.ok and "app/x.py" in found.note


async def test_changes_that_cannot_be_listed_in_full_need_a_look():
    many = [_file(f"tests/test_{n}.py") for n in range(merge_review.FILES_MAX)]
    for people in (False, True):
        assert not (await _delta(many, after=many, people=people)).ok

    async def unreadable(path: str) -> None:
        return None

    for url in (PR, "https://example.com/x"):
        found = await merge_review.delta(url, SEEN, NOW, base="main", get=unreadable, people=True)
        assert not found.ok and "读不到" in found.note
