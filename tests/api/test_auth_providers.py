"""`/api/auth/providers` 的首次启动提示字段。"""

from __future__ import annotations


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
