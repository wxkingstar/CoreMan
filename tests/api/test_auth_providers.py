"""`/api/auth/providers` 的首次启动提示字段。"""

from __future__ import annotations

from types import ModuleType

import httpx
import pytest

from coreman.api.routers import auth_feishu, auth_wecom
from runtime_daemon import egress


async def test_providers_first_run_hint(client, app):
    data = (await client.get("/api/auth/providers")).json()["data"]
    assert data["deployment"] == "standard"
    assert data["first_run_hint"] is True


async def test_providers_hint_off_after_onboarding(client, app):
    await app.state.settings_store.set("onboarding_completed_at", "2026-12-01T00:00:00+00:00")
    data = (await client.get("/api/auth/providers")).json()["data"]
    assert data["first_run_hint"] is False


async def test_providers_hint_off_when_bootstrap_disabled(client, app):
    await app.state.settings_store.set("bootstrap_admin_enabled", False)
    data = (await client.get("/api/auth/providers")).json()["data"]
    assert data["first_run_hint"] is False


async def test_providers_reports_password_switch(client, app):
    assert (await client.get("/api/auth/providers")).json()["data"]["password"] is True
    await app.state.settings_store.set("bootstrap_admin_enabled", False)
    assert (await client.get("/api/auth/providers")).json()["data"]["password"] is False


async def test_providers_reports_public_plain_http_address(client, app, monkeypatch):
    async def reported() -> bool:
        data = (await client.get("/api/auth/providers")).json()["data"]
        return data["public_http"]

    assert await reported() is False
    monkeypatch.setattr(app.state.settings, "public_base_url", "http://coreman.example.com")
    assert await reported() is True
    monkeypatch.setattr(app.state.settings, "public_base_url", "https://coreman.example.com")
    assert await reported() is False


@pytest.mark.parametrize(
    "address",
    [
        "http://coreman.example.com",
        "http://localhost:8080",
        "https://coreman.example.com",
        "https://coreman.example.com:8443/base",
        "https://192.0.2.10",
        "https://[2001:db8::1]:8443",
    ],
)
async def test_providers_reports_an_address_assistants_cannot_reach(
    client, app, monkeypatch, address
):
    monkeypatch.setattr(app.state.settings, "public_base_url", address)
    data = (await client.get("/api/auth/providers")).json()["data"]
    # 以节点沙箱真正的放行规则为准：放行名单里没有平台地址，助理就连不上。
    assert data["assistant_unreachable"] is (egress.endpoint(address) is None)


@pytest.mark.parametrize("provider", ["wecom", "feishu", "oidc"])
async def test_callback_state_with_nul_is_just_invalid(
    client: httpx.AsyncClient, provider: str
) -> None:
    r = await client.get(f"/api/auth/{provider}/callback?code=c&state=a%00")
    assert (r.status_code, r.headers["location"]) == (302, "/login?error=invalid_state")


@pytest.mark.parametrize("module", [auth_wecom, auth_feishu])
def test_redirect_with_nul_falls_back_to_home(module: ModuleType) -> None:
    """登录后要去的地址会存进数据库，存不了的字符按无效地址处理。"""
    assert module._safe_redirect("/bots\x00") == "/"
    assert module._safe_redirect("/bots?x=1#y") == "/bots?x=1#y"
