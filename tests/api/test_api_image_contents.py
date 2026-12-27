"""接口镜像里没有源码仓库，只有 Dockerfile.api 拷进去的文件：接口按仓库路径读的那些要都在。"""

import hashlib
import uuid
from pathlib import Path

import pytest
from sqlalchemy import select

from coreman.api.routers import runtime_nodes, runtime_protocol
from coreman.core.config import Settings
from coreman.core.db.models import ChatLog
from tests.api.conftest import login_as
from tests.api.test_chat_logs import _seed
from tests.api.test_runtime_nodes import enrollment
from tests.fakes import image_build

PLATFORMS = [(system, arch) for system in ("linux", "darwin") for arch in ("amd64", "arm64")]


@pytest.fixture
def image_root(tmp_path: Path) -> Path:
    """接口镜像的 /app。网页和安装包由构建阶段产出，用几个小文件代替。"""
    web, bundles = tmp_path / "built" / "web", tmp_path / "built" / "bundles"
    web.mkdir(parents=True)
    bundles.mkdir()
    (web / "index.html").write_text("<title>demo console</title>", encoding="utf-8")
    for system, arch in PLATFORMS:
        name = f"coreman-runtime-{system}-{arch}.tar.gz"
        (bundles / name).write_bytes(f"{system}/{arch}".encode())
        digest = hashlib.sha256((bundles / name).read_bytes()).hexdigest()
        (bundles / f"{name}.sha256").write_text(f"{digest}\n")
    return image_build.lay_out(
        "coreman-api", tmp_path / "image", {"web": web, "runtime-bundles": bundles}
    )


@pytest.fixture
def api_settings(api_settings: Settings, image_root: Path) -> Settings:
    env = image_build.environment("coreman-api", {})
    return api_settings.model_copy(
        update={
            "web_dist_dir": str(image_root.parent / env["WEB_DIST_DIR"].lstrip("/")),
            "runtime_bundle_dir": str(image_root / api_settings.runtime_bundle_dir),
        }
    )


@pytest.fixture(autouse=True)
def run_from_the_image(image_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """接口模块在镜像里位于 /app/coreman/…，往上找到的仓库根目录就是 /app。"""
    for module in (runtime_nodes, runtime_protocol):
        monkeypatch.setattr(module, "ROOT", image_root)


async def test_node_installation_is_served_from_the_image(client, db_session) -> None:
    await login_as(client, db_session, role="platform_admin")
    created = await client.post(
        "/api/admin/runtime-nodes/install-links",
        json={"workspace_root": "/home/ai/projects", "name": "demo"},
    )
    assert created.status_code == 200, created.text
    link = created.json()["data"]["url"].removesuffix("/install.sh")
    script = await client.get(f"{link}/install.sh")
    assert script.status_code == 200, script.text
    assert script.text.startswith("#!") and "__COREMAN_CONFIG__" not in script.text
    for system, arch in PLATFORMS:
        bundle = await client.get(f"{link}/{system}/{arch}/bundle")
        assert bundle.status_code == 200, bundle.text
        assert bundle.content == f"{system}/{arch}".encode()


async def test_session_viewer_is_served_from_the_image(client, db_session) -> None:
    _, node, _ = await enrollment(client, db_session)
    await _seed(db_session)
    row = (await db_session.scalars(select(ChatLog))).first()
    row.relay_session_id = uuid.uuid4()
    await db_session.commit()
    page = await client.get(
        f"/api/admin/runtime-nodes/{node['node_id']}/claude/session/{row.relay_session_id}"
    )
    assert page.status_code == 200, page.text
    assert str(row.relay_session_id) in page.text


async def test_console_is_served_from_the_image(client) -> None:
    page = await client.get("/")
    assert page.status_code == 200
    assert "demo console" in page.text
