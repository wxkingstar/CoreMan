import subprocess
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
