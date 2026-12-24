"""看过一个提交之后又有新提交：评审报告、人的验收和同意还算不算数（merge_review.delta）。"""

from __future__ import annotations

from typing import Any

import pytest

from coreman.core.work_tasks import merge_review

PR = "https://github.com/o/r/pull/7"
SEEN, NOW, MERGE, EXTRA = "a" * 40, "b" * 40, "c" * 40, "d" * 40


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
    people: bool,
) -> merge_review.Delta:
    """`step`：之后改到的文件；`before`、`after`：PR 自己的改动；`commits`：PR 现在的提交；
    `changed`：单个提交改到的文件。"""
    commits = commits or [_commit(SEEN), _commit(NOW)]
    answers: dict[str, Any] = {
        f"compare/{SEEN}...{NOW}": {"status": status, "files": step},
        f"compare/main...{SEEN}": {"files": before or [CODE], "commits": [_commit(SEEN)]},
        f"compare/main...{NOW}": {
            "files": after or [CODE],
            "commits": commits,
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
    assert found.ok and found.note == "只同步了主干、解决了冲突、改了测试"
    assert not (await _delta([RECODED], people=False, **args)).ok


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
