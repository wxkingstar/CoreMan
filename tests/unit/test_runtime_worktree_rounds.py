"""开发模式的会话 worktree：第二轮起照常开工；一个坏了不拖累别的；没有默认分支记录时找得到主干。"""

import base64
import json

import httpx
import pytest

import runtime_daemon.daemon as daemon_module
from runtime_daemon import parking, worktree
from runtime_daemon.agent import Agent
from runtime_daemon.daemon import Daemon
from tests.unit import test_runtime_worktree as repositories
from tests.unit.runtime_daemon_support import make_daemon
from tests.unit.test_runtime_worktree import (
    commit_in,
    git,
    ignored_tree,
    make_agent,
    make_idle,
    push_upstream,
)

identity, remote = repositories.identity, repositories.remote
repo, workspace = repositories.repo, repositories.workspace


# ---- 每一轮都把主检出里的技能与 MCP 配置备好 ----


async def test_later_turns_of_a_session_start_with_the_skills_already_linked(
    tmp_path, repo, monkeypatch
):
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps({"workspace_root": str(repo.parent), "api_url": "http://localhost"})
    )
    node = Daemon(config)
    node.agents["claude"] = make_agent(repo.parent, tmp_path)
    node.socket_dir = tmp_path
    forwarded = []

    def handler(request):
        forwarded.append(json.loads(request.content)["working_dir"])
        return httpx.Response(200, json={})

    async def send_frames(identity, frames):
        pass

    monkeypatch.setattr(
        daemon_module.httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(handler)
    )
    node.send_frames = send_frames
    body = {"working_dir": str(repo), "session_id": "s1", "worktree": True}

    async def turn(number):
        await node.execute(
            {
                "id": f"t{number}",
                "provider": "claude",
                "method": "POST",
                "path": "/v1/chat/completions",
                "body": base64.b64encode(json.dumps(body).encode()).decode(),
            }
        )

    (repo / ".agents/skills/query").mkdir(parents=True)
    (repo / ".agents/skills/query/SKILL.md").write_text("skill")
    (repo / ".claude").mkdir()
    (repo / ".claude/skills").symlink_to("../.agents/skills")
    await turn(1)
    # 两轮之间才装的 MCP，下一轮也要看得到。
    (repo / ".mcp.json").write_text("{}")
    await turn(2)
    await turn(3)

    tree = repo / worktree.DIRECTORY / "s1"
    assert forwarded == [str(tree)] * 3
    for skills in (".agents/skills", ".claude/skills"):
        assert (tree / skills).is_symlink()
        assert (tree / skills / "query/SKILL.md").read_text() == "skill"
    assert (tree / ".mcp.json").read_text() == "{}"
    assert git(tree, "status", "--porcelain") == ""


def test_shared_files_committed_to_the_repository_stay_its_own(repo):
    """仓库自己带着 MCP 配置和技能：检出来的就是，不拿主检出里的换掉，改了也不动主检出。"""
    (repo / ".claude/skills/review").mkdir(parents=True)
    (repo / ".claude/skills/review/SKILL.md").write_text("committed")
    (repo / ".mcp.json").write_text("committed")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "shared")
    git(repo, "push", "-q", "origin", "main")

    tree = worktree.ensure(repo, "s1")
    assert not (tree / ".mcp.json").is_symlink() and not (tree / ".claude/skills").is_symlink()
    (tree / ".mcp.json").write_text("edited in the session")
    assert worktree.ensure(repo, "s1") == tree
    assert (tree / ".mcp.json").read_text() == "edited in the session"
    assert (tree / ".claude/skills/review/SKILL.md").read_text() == "committed"
    assert (repo / ".mcp.json").read_text() == "committed"
    assert git(tree, "status", "--porcelain") == "M .mcp.json"


def test_dangling_skill_link_does_not_stop_later_turns(repo):
    """主检出里的技能链接指向的目录还没有：链接照样带过来，每轮都能开始，目录补上就看得到。"""
    (repo / ".claude").mkdir()
    (repo / ".claude/skills").symlink_to("../.agents/skills")
    tree = worktree.ensure(repo, "s1")
    assert worktree.ensure(repo, "s1") == tree
    (repo / ".agents/skills/query").mkdir(parents=True)
    (repo / ".agents/skills/query/SKILL.md").write_text("skill")
    assert (tree / ".claude/skills/query/SKILL.md").read_text() == "skill"


# ---- 定期清理：一个处理不了的不影响后面的 ----


def break_worktree(tree):
    """元数据登记丢了的会话 worktree（换机残留）：在里面跑什么 git 命令都报错。"""
    text = (tree / ".git").read_text().strip()
    (tree / ".git").write_text(f"{text}-gone\n")


def test_refresh_goes_on_after_a_broken_worktree(repo):
    # 按名字排序，坏的排在前面。
    broken, merged = worktree.ensure(repo, "a-broken"), worktree.ensure(repo, "b-merged")
    (broken / "draft.txt").write_text("keep")
    break_worktree(broken)
    make_idle(broken, merged)
    worktree.refresh(repo)
    assert not merged.exists()
    assert "coreman/session-b-merged" not in git(repo, "branch")
    assert (broken / "draft.txt").read_text() == "keep"


def test_refresh_goes_on_when_leftover_files_cannot_be_moved_away(repo):
    """回收站的位置被一个普通文件占着：剩下的文件挪不走，那个 worktree 留着，后面的照样清。"""
    leftover, merged = worktree.ensure(repo, "a-leftover"), worktree.ensure(repo, "b-merged")
    (leftover / "shot.png").write_text("png")
    (repo / worktree.DIRECTORY / worktree.TRASH).write_text("in the way")
    make_idle(leftover, merged)
    worktree.refresh(repo)
    assert not merged.exists()
    assert (leftover / "shot.png").read_text() == "png"


def test_refresh_goes_on_after_a_broken_repository_in_the_workspace(workspace, remote):
    api, web = workspace / "repos" / "api", workspace / "repos" / "web"
    worktree.ensure(api, "s1")
    tree = worktree.ensure(web, "s1")
    make_idle(tree)
    push_upstream(remote, "two\n")
    (api / ".git" / "HEAD").write_text("garbled\n")
    worktree.refresh(workspace)
    # 排在后面的仓库：主检出照样快进，闲置的照样清掉。
    assert (web / "README.md").read_text() == "two\n"
    assert not tree.exists()


def test_cleaning_a_left_behind_directory_goes_on_after_a_broken_worktree(repo):
    broken, idle = ignored_tree(repo, "a-broken"), ignored_tree(repo, "b-idle")
    break_worktree(broken)
    make_idle(broken, idle)
    worktree.clean_idle(repo)
    assert (idle / ".git").is_file() and not (idle / "node_modules").exists()
    assert (broken / "node_modules" / "pkg" / "index.js").exists()


# ---- 没有 origin/HEAD 的仓库 ----


@pytest.mark.parametrize("trunk", ["main", "master"])
def test_trunk_is_found_without_a_recorded_default_branch(repo, remote, trunk):
    """`git init` 加远端建起来的仓库没有默认分支记录：从 main、没有就从 master 的最新提交开始。"""
    seed, bare = remote
    if trunk == "main":
        # 改名之后还留着旧的 master：认 main。
        git(bare, "branch", "master", "main")
    else:
        git(bare, "branch", "-m", "main", "master")
        git(seed, "branch", "-m", "main", "master")
        git(repo, "branch", "-m", "main", "master")
        # 本地自己留着一个 main：远端没有，不能当主干。
        git(repo, "branch", "main")
    git(repo, "fetch", "-q", "--prune", "origin")
    git(repo, "remote", "set-head", "origin", "--delete")
    # 新版 Git 拉取时会自己补上这条记录；关掉，和旧版、离线时一样。
    git(repo, "config", "remote.origin.followRemoteHEAD", "never")
    commit_in(seed, "README.md", "two\n")
    git(seed, "push", "-q", str(bare), trunk)

    tree = worktree.ensure(repo, "s1")
    assert git(repo, "for-each-ref", "refs/remotes/origin/HEAD") == ""
    assert git(tree, "rev-parse", "HEAD") == git(seed, "rev-parse", "HEAD")
    assert (tree / "README.md").read_text() == "two\n"
    # 主检出也认得主干，照样快进。
    worktree.refresh(repo)
    assert (repo / "README.md").read_text() == "two\n"


def test_on_demand_turn_stays_in_the_main_checkout_until_a_worktree_is_made(
    repo, monkeypatch, capsys
):
    """定时任务：不预先建；Agent 用 `coreman-worktree .` 建过之后，下一轮照样备好。"""
    assert worktree.ensure(repo, "s1", on_demand=True) == repo
    tree = repo / worktree.DIRECTORY / "s1"
    assert not tree.exists()
    monkeypatch.chdir(repo)
    monkeypatch.setenv(worktree.SESSION_ENV, "s1")
    assert worktree.main(["."]) == 0
    assert capsys.readouterr().out.strip() == str(tree)
    worktree.mark_used(tree, 1_000_000)
    assert parking.park(repo, tree) is not None
    assert worktree.ensure(repo, "s1", on_demand=True) == repo
    assert (tree / "README.md").exists() and worktree.last_used(tree) > 1_000_000


async def test_daemon_runs_an_on_demand_turn_in_the_working_directory(tmp_path, repo, monkeypatch):
    node = make_daemon(tmp_path / "node")
    node.socket_dir = tmp_path
    agent = Agent(
        root=repo.parent, home=tmp_path, api_url="http://localhost", token="x" * 32, relay_id="r"
    )
    node.agents["claude"] = agent
    received = []

    def handler(request):
        received.append(json.loads(request.content))
        return httpx.Response(200, json={})

    async def send_frames(identity, frames):
        pass

    monkeypatch.setattr(
        daemon_module.httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(handler)
    )
    node.send_frames = send_frames
    body = {
        "working_dir": str(repo),
        "session_id": "s1",
        "worktree": True,
        "worktree_on_demand": True,
    }
    await node.execute(
        {
            "id": "t1",
            "provider": "claude",
            "method": "POST",
            "path": "/v1/chat/completions",
            "body": base64.b64encode(json.dumps(body).encode()).decode(),
        }
    )
    [sent] = received
    assert sent["working_dir"] == str(repo)
    assert sent["env_vars"][worktree.SESSION_ENV] == "s1"
    assert "worktree" not in sent and "worktree_on_demand" not in sent
    assert not (repo / worktree.DIRECTORY / "s1").exists()


@pytest.mark.parametrize("case", ["edited", "branch", "blocked"])
def test_on_demand_turn_gets_a_worktree_when_the_main_checkout_is_not_current(repo, remote, case):
    """主检出停在旧代码上时，定时任务不能拿它干活；续跑也留在同一个目录。"""
    worktree.ensure(repo, "other")
    if case == "edited":
        (repo / "README.md").write_text("local edit")
    elif case == "branch":
        git(repo, "switch", "-q", "-c", "feature")
    else:
        (repo / "new.txt").write_text("in the way")
    push_upstream(remote, "two", name="new.txt")
    tree = worktree.ensure(repo, "s1", on_demand=True)
    assert tree == repo / worktree.DIRECTORY / "s1"
    assert (tree / "new.txt").read_text() == "two"
    git(repo, "stash", "-q", "-u")
    git(repo, "switch", "-q", worktree.default_branch(repo))
    assert worktree.ensure(repo, "s2", on_demand=True) == repo
    assert worktree.ensure(repo, "s1", on_demand=True) == tree


def test_on_demand_turn_reads_the_latest_code_in_the_main_checkout(repo, remote):
    """早先换机落下的 `.env.example` 先放回来，不再挡着快进。"""
    push_upstream(remote, "A=", name=".env.example")
    git(repo, "pull", "-q")
    (repo / ".env.example").unlink()
    push_upstream(remote, "two", name="new.txt")
    assert worktree.ensure(repo, "s1", on_demand=True) == repo
    assert (repo / "new.txt").read_text() == "two" and (repo / ".env.example").exists()
