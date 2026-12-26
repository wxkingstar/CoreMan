import os
import stat
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
RENDER = ROOT / "deploy/quickstart/render.sh"
CORE = {"migrate", "storage-init", "api", "worker", "scheduler", "gateway-feishu", "gateway-wecom"}


def _render(prefix="ghcr.io/example/", tag="v9.9.9") -> tuple[str, dict]:
    text = subprocess.run(
        [str(RENDER), prefix, tag], check=True, capture_output=True, text=True
    ).stdout
    return text, yaml.safe_load(text)


def test_placeholders_replaced():
    text, _ = _render()
    assert "__IMAGE_" not in text
    assert "ghcr.io/example/coreman-api:v9.9.9" in text
    assert "ghcr.io/example/coreman-runtime:v9.9.9" in text


def test_empty_prefix_gives_local_images():
    text, _ = _render(prefix="", tag="dev")
    assert "image: coreman-api:dev" in text


def test_services():
    _, doc = _render()
    assert set(doc["services"]) == CORE | {"init", "postgres", "caddy", "setup-info"}
    assert doc["services"]["setup-info"]["profiles"] == ["tools"]


def test_only_caddy_publishes_ports():
    _, doc = _render()
    published = {name for name, svc in doc["services"].items() if svc.get("ports")}
    assert published == {"caddy"}
    assert doc["services"]["caddy"]["ports"] == ["${COREMAN_PORT:-8080}:80"]


def test_caddy_does_not_expose_metrics():
    """/metrics 本身不要求登录，和生产部署一样由 Caddy 对外返回 404，其余路径照常转发。"""
    _, doc = _render()
    script = doc["services"]["caddy"]["command"][-1]
    lines = [line.strip() for line in script.splitlines()]
    production = (ROOT / "deploy/Caddyfile").read_text(encoding="utf-8").splitlines()
    rules = [line for line in production if "@privateMetrics" in line]
    assert len(rules) == 2
    assert set(rules) <= set(lines)
    assert "reverse_proxy api:8000" in lines


def test_no_local_builds():
    _, doc = _render()
    assert all("build" not in svc for svc in doc["services"].values())


def test_core_services_load_secrets_and_mark_quickstart():
    _, doc = _render()
    for name in CORE | {"setup-info"}:
        svc = doc["services"][name]
        assert ". /run/coreman/coreman.env" in " ".join(svc["entrypoint"]), name
        assert svc["environment"]["COREMAN_DEPLOYMENT"] == "quickstart", name
        assert "secrets:/run/coreman:ro" in svc["volumes"], name


def test_init_never_prints_password():
    text, doc = _render()
    script = doc["services"]["init"]["command"][-1]
    assert "print(" in script
    assert "BOOTSTRAP_ADMIN_PASSWORD" not in "".join(
        line for line in script.splitlines() if "print(" in line
    )


def _run_init(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    """在临时目录里跑 init 脚本：换掉卷路径，属主改成当前用户。"""
    _, doc = _render()
    script = doc["services"]["init"]["command"][-1]
    assert 'pathlib.Path("/run/coreman")' in script
    assert 'pwd.getpwnam("coreman")' in script
    script = script.replace('"/run/coreman"', repr(str(tmp_path))).replace(
        'pwd.getpwnam("coreman")', "pwd.getpwuid(os.getuid())"
    )
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PUBLIC_BASE_URL": "http://localhost:8080"},
    )


def _env_values(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def test_init_generates_both_files_and_keeps_them(tmp_path):
    first = _run_init(tmp_path)
    assert first.returncode == 0, first.stderr
    env, pg = tmp_path / "coreman.env", tmp_path / "postgres_password"
    values = _env_values(env)
    assert pg.read_text() == values["POSTGRES_PASSWORD"]
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert stat.S_IMODE(pg.stat().st_mode) == 0o644
    assert sorted(p.name for p in tmp_path.iterdir()) == ["coreman.env", "postgres_password"]
    assert values["BOOTSTRAP_ADMIN_PASSWORD"] not in first.stdout + first.stderr
    second = _run_init(tmp_path)
    assert second.returncode == 0, second.stderr
    assert _env_values(env) == values


def test_init_refuses_half_written_secrets(tmp_path):
    for keep in ("coreman.env", "postgres_password"):
        (tmp_path / keep).write_text("old")
        res = _run_init(tmp_path)
        assert res.returncode != 0
        assert "docker compose down -v" in res.stderr
        # 不补生成另一半，也不动已有的那个。
        assert [p.name for p in tmp_path.iterdir()] == [keep]
        assert (tmp_path / keep).read_text() == "old"
        (tmp_path / keep).unlink()


def test_init_writes_postgres_password_first_via_replace():
    _, doc = _render()
    script = doc["services"]["init"]["command"][-1]
    assert script.index("put(pg, pw)") < script.index("put(env,")
    assert "os.replace(tmp, path)" in script
    assert script.index("os.chmod(tmp") < script.index("os.replace(tmp")
