"""交付物转存（节点侧）：挑条目、分片直传、写说明文件、删本地；各种不能删的情况。"""

import hashlib
import io
import json
import os
import subprocess
import tarfile
import threading
import time

import pytest

from runtime_daemon import archive, workspace
from runtime_daemon.agent import Agent

NOW = time.time()
OLD = 8 * 24 * 3600
MB = 1024 * 1024


def age(path, seconds):
    stamp = NOW - seconds
    for parent, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(parent, name), (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp), follow_symlinks=False)


class Response:
    def __init__(self, status, data=None, headers=None):
        self.status_code = status
        self._data = data
        self.headers = headers or {}

    def json(self):
        return {"code": 0, "data": self._data}


class FakePlatform:
    """平台接口与对象存储的替身：收分片、拼成对象。"""

    def __init__(self, disabled=False, fail_put=False):
        self.disabled = disabled
        self.fail_put = fail_put
        self.calls = []
        self.parts = {}
        self.objects = {}
        self.aborted = []

    def post(self, url, json, headers, **kwargs):
        assert headers["Authorization"] == "Bearer " + "t" * 32
        assert json["server_id"] == "relay-1"
        path = url.split("/api/infra/workspace-archives", 1)[1]
        self.calls.append((path, json))
        if path == "/begin":
            if self.disabled:
                return Response(404)
            identity = f"a{len(self.objects) + len(self.aborted) + len(self.parts)}"
            self.parts[identity] = {}
            return Response(200, {"id": identity})
        identity, action = path.strip("/").split("/")
        if action == "part":
            return Response(
                200, {"url": f"https://storage.example.com/{identity}/{json['number']}"}
            )
        if action == "complete":
            parts = self.parts.pop(identity)
            data = b"".join(parts[p["number"]] for p in json["parts"])
            assert len(data) == json["size"]
            assert hashlib.sha256(data).hexdigest() == json["sha256"]
            self.objects[identity] = data
            return Response(
                200,
                {
                    "url": f"https://platform.example.com/x/{identity}?s=1",
                    "expires_at": "2027-01-11T00:00:00Z",
                },
            )
        if action == "abort":
            self.aborted.append(identity)
            self.objects.pop(identity, None)
            return Response(200, {"result": "aborted"})
        raise AssertionError(path)

    def put(self, url, data, **kwargs):
        if self.fail_put:
            raise ConnectionError("boom")
        identity, number = url.rsplit("/", 2)[-2:]
        self.parts[identity][int(number)] = data.read()
        return Response(200, headers={"ETag": f'"{identity}-{number}"'})


class FakeAgent:
    def __init__(self, platform):
        self.http = platform
        self.api_url = "https://platform.example.com"
        self.token = "t" * 32
        self.relay_id = "relay-1"
        self.lock = threading.Lock()


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "bot"
    path.mkdir()
    return path


@pytest.fixture(autouse=True)
def small_parts(monkeypatch):
    monkeypatch.setattr(archive, "PART_SIZE", 256 * 1024)


def deliverable(root, relative, size=2 * MB, seconds=OLD):
    path = root / relative
    path.mkdir(parents=True)
    (path / "poster.png").write_bytes(os.urandom(size))
    (path / "notes").mkdir()
    (path / "notes" / "brief.txt").write_text("brief")
    age(path, seconds)
    return path


def run(root, platform):
    return archive.run(FakeAgent(platform), root, str(root), archive.Round(), NOW)


def test_old_directory_is_uploaded_as_tar_and_replaced_by_note(root):
    entry = deliverable(root, "outputs/poster-a")
    expected = (entry / "poster.png").read_bytes()
    platform = FakePlatform()
    assert run(root, platform) == 1
    assert not entry.exists()
    begin = platform.calls[0][1]
    assert begin["path"] == "outputs/poster-a" and begin["kind"] == "tar"
    assert begin["working_dir"] == str(root)
    data = next(iter(platform.objects.values()))
    assert len([c for c in platform.calls if c[0].endswith("/part")]) > 1
    with tarfile.open(fileobj=io.BytesIO(data)) as packed:
        assert packed.extractfile("poster-a/poster.png").read() == expected
        assert packed.extractfile("poster-a/notes/brief.txt").read() == b"brief"
    note = (root / "outputs" / "poster-a.archived.md").read_text()
    assert "https://platform.example.com/x/" in note and "2027-01-11" in note
    assert "| tar -xf - -C outputs" in note


def test_single_file_is_uploaded_as_is(root):
    folder = root / "jobs"
    folder.mkdir()
    video = folder / "final.mp4"
    content = os.urandom(3 * MB)
    video.write_bytes(content)
    age(video, OLD)
    platform = FakePlatform()
    assert run(root, platform) == 1
    assert platform.calls[0][1]["kind"] == "file"
    assert next(iter(platform.objects.values())) == content
    assert not video.exists()
    assert "-o jobs/final.mp4" in (folder / "final.mp4.archived.md").read_text()


def test_skips_recent_small_symlinks_notes_and_other_folders(root):
    deliverable(root, "outputs/recent", seconds=3 * 24 * 3600)
    deliverable(root, "deliverables/tiny", size=10)
    deliverable(root, "reports/old")
    (root / "outputs" / "link").symlink_to(root / "reports" / "old")
    note = root / "outputs" / "x.archived.md"
    note.write_bytes(os.urandom(2 * MB))
    age(note, OLD)
    # 刚改过一个深处的文件：整个条目算在用。
    deep = deliverable(root, "jobs/job-1")
    (deep / "notes" / "brief.txt").write_text("edited")
    platform = FakePlatform()
    assert run(root, platform) == 0
    assert platform.calls == []


def test_entries_tracked_by_git_are_left_alone(root, monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    entry = deliverable(root, "outputs/tracked")
    deliverable(root, "outputs/untracked")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "T",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "T",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=env)
    subprocess.run(["git", "add", "outputs/tracked"], cwd=root, check=True, env=env)
    age(entry, OLD)
    platform = FakePlatform()
    assert run(root, platform) == 1
    assert entry.exists() and not (root / "outputs" / "untracked").exists()


def test_entry_changed_during_upload_is_kept_and_archive_aborted(root, monkeypatch):
    entry = deliverable(root, "outputs/busy")
    original = archive.stream

    def stream(path, upload):
        original(path, upload)
        (entry / "late.txt").write_text("new")

    monkeypatch.setattr(archive, "stream", stream)
    platform = FakePlatform()
    assert run(root, platform) == 0
    assert entry.exists() and not (root / "outputs" / "busy.archived.md").exists()
    assert platform.aborted and not platform.objects


def test_lock_busy_or_syncing_keeps_local_files(root):
    entry = deliverable(root, "outputs/a")
    platform = FakePlatform()
    agent = FakeAgent(platform)
    agent.lock.acquire()
    try:
        assert archive.run(agent, root, str(root), archive.Round(), NOW) == 0
    finally:
        agent.lock.release()
    assert entry.exists() and platform.aborted
    (root / workspace.MARKER).write_text(json.dumps({"syncing": True}))
    platform = FakePlatform()
    assert run(root, platform) == 0
    assert entry.exists() and platform.aborted


def test_upload_failure_keeps_files_and_waits_a_day(root, monkeypatch):
    entry = deliverable(root, "outputs/a")
    platform = FakePlatform(fail_put=True)
    monkeypatch.setattr(archive.time, "sleep", lambda seconds: None)
    assert run(root, platform) == 0
    assert entry.exists() and platform.aborted
    state = json.loads((root / archive.STATE).read_text())
    assert "outputs/a" in state["failed"]
    platform = FakePlatform()
    assert run(root, platform) == 0 and platform.calls == []


def test_platform_without_archive_support_disables_the_round(root):
    deliverable(root, "outputs/a")
    with pytest.raises(archive.Disabled):
        run(root, FakePlatform(disabled=True))
    assert (root / "outputs" / "a").exists()


def test_round_budget_stops_after_limit(root):
    for name in ("a", "b", "c"):
        deliverable(root, f"outputs/{name}")
    budget = archive.Round()
    budget.left = 3 * MB
    platform = FakePlatform()
    assert archive.run(FakeAgent(platform), root, str(root), budget, NOW) == 1


def test_agent_job_backs_off_when_platform_disabled(tmp_path, monkeypatch):
    agent = Agent(
        root=tmp_path, api_url="https://platform.example.com", token="t" * 32, relay_id="relay-1"
    )
    workspace_dir = tmp_path / "bot"
    deliverable(workspace_dir, "outputs/a")
    monkeypatch.setattr(agent, "assigned_workspaces", lambda: [str(workspace_dir)])
    monkeypatch.setattr(agent, "workspace", lambda raw: workspace_dir)
    calls = []

    def disabled(*args, **kwargs):
        calls.append(1)
        raise archive.Disabled

    monkeypatch.setattr(archive, "run", disabled)
    agent.archive_deliverables()
    agent.archive_deliverables()
    assert len(calls) == 1


@pytest.mark.parametrize("why", ["name-too-long", "write-refused"])
def test_entry_whose_note_cannot_be_written_does_not_hold_up_the_rest(root, monkeypatch, why):
    # 加上说明文件的后缀就超过文件系统 255 字节的上限；或者名字没问题、写的时候被拒。
    name = "a" * 250 if why == "name-too-long" else "refused"
    first = deliverable(root, f"outputs/{name}", seconds=OLD + 100)
    later = deliverable(root, "outputs/later")
    write = archive.write_atomic

    def refuse(path, content):
        if path.name == "refused" + archive.STUB_SUFFIX:
            raise PermissionError(13, "Permission denied")
        write(path, content)

    monkeypatch.setattr(archive, "write_atomic", refuse)
    platform = FakePlatform()
    assert run(root, platform) == 1
    assert first.exists() and not later.exists()
    assert len(platform.objects) == 1
    begun = [body["path"] for path, body in platform.calls if path == "/begin"]
    if why == "name-too-long":
        assert begun == ["outputs/later"]  # 放不下说明文件的不白传一遍
    # 一小时后的下一轮：不再重传。
    archive.run(FakeAgent(platform), root, str(root), archive.Round(), NOW + 3600)
    assert [body["path"] for path, body in platform.calls if path == "/begin"] == begun


def test_folder_that_cannot_be_written_is_not_uploaded(root, monkeypatch):
    entry = deliverable(root, "outputs/a")
    later = deliverable(root, "jobs/b")
    access = os.access
    monkeypatch.setattr(
        archive.os, "access", lambda path, mode: path != root / "outputs" and access(path, mode)
    )
    platform = FakePlatform()
    assert run(root, platform) == 1
    assert entry.exists() and not later.exists()
    assert [body["path"] for path, body in platform.calls if path == "/begin"] == ["jobs/b"]


@pytest.mark.parametrize("why", ["name-too-long", "write-refused"])
def test_entry_whose_note_cannot_be_written_does_not_hold_up_the_rest(root, monkeypatch, why):
    # 加上说明文件的后缀就超过文件系统 255 字节的上限；或者名字没问题、写的时候被拒。
    name = "a" * 250 if why == "name-too-long" else "refused"
    first = deliverable(root, f"outputs/{name}", seconds=OLD + 100)
    later = deliverable(root, "outputs/later")
    write = archive.write_atomic

    def refuse(path, content):
        if path.name == "refused" + archive.STUB_SUFFIX:
            raise PermissionError(13, "Permission denied")
        write(path, content)

    monkeypatch.setattr(archive, "write_atomic", refuse)
    platform = FakePlatform()
    assert run(root, platform) == 1
    assert first.exists() and not later.exists()
    assert len(platform.objects) == 1
    begun = [body["path"] for path, body in platform.calls if path == "/begin"]
    if why == "name-too-long":
        assert begun == ["outputs/later"]  # 放不下说明文件的不白传一遍
    # 一小时后的下一轮：不再重传。
    archive.run(FakeAgent(platform), root, str(root), archive.Round(), NOW + 3600)
    assert [body["path"] for path, body in platform.calls if path == "/begin"] == begun


def test_folder_that_cannot_be_written_is_not_uploaded(root, monkeypatch):
    entry = deliverable(root, "outputs/a")
    later = deliverable(root, "jobs/b")
    access = os.access
    monkeypatch.setattr(
        archive.os, "access", lambda path, mode: path != root / "outputs" and access(path, mode)
    )
    platform = FakePlatform()
    assert run(root, platform) == 1
    assert entry.exists() and not later.exists()
    assert [body["path"] for path, body in platform.calls if path == "/begin"] == ["jobs/b"]
