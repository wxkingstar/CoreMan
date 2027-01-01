"""管理接口的「谁能用」对照表：每条接口都要登录，只给管理角色的接口按角色逐条登记。

新增一条 `/api/admin` 接口、给接口加上或放宽角色要求，都要改下面的表才能通过：先想清楚这条接口
给谁用，再登记。登记进 `ANY_LOGIN` 的，角色或归属检查写在处理函数里，要另有用例证明别人会被拒。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator

import httpx
import pytest
from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.api.errors import ApiError
from coreman.api.permissions import ROLE_ORDER
from coreman.api.security import CSRF_COOKIE
from coreman.core.db.models import User
from tests.api.conftest import login_as
from tests.api.test_csrf import _api_routes

MANAGERS = ("ai_committee", "platform_admin")
LEADS = ("team_lead", *MANAGERS)
ADMINS = ("platform_admin",)
# 依赖里就限定了角色的接口。
GATED: dict[tuple[str, ...], str] = {
    LEADS: """
GET /api/admin/runtime/instances
GET /api/admin/runtime/leases
GET /api/admin/runtime/outbox
GET /api/admin/runtime/queue
GET /api/admin/runtime/tasks
""",
    MANAGERS: """
GET /api/admin/alert-settings
PUT /api/admin/alert-settings
GET /api/admin/announcements
POST /api/admin/announcements
PUT /api/admin/announcements/{ann_id}
DELETE /api/admin/announcements/{ann_id}
POST /api/admin/announcements/{ann_id}/toggle
GET /api/admin/api-clients
POST /api/admin/api-clients
GET /api/admin/api-clients/group-route-options
GET /api/admin/api-clients/silent-write-options
PUT /api/admin/api-clients/{key}
GET /api/admin/api-clients/{key}/group-routes
POST /api/admin/api-clients/{key}/group-routes
DELETE /api/admin/api-clients/{key}/group-routes/{route_id}
POST /api/admin/api-clients/{key}/rotate-secret
GET /api/admin/assistants
GET /api/admin/assistants/extensions
POST /api/admin/assistants/extensions/prepare
PUT /api/admin/assistants/extensions/{release_id}
DELETE /api/admin/assistants/extensions/{release_id}
GET /api/admin/assistants/extensions/{release_id}/archive
POST /api/admin/assistants/{bot_id}/deprovision
GET /api/admin/audit-logs
GET /api/admin/auto-switch-events
GET /api/admin/auto-switch-events/gates
GET /api/admin/auto-switch-events/pending
GET /api/admin/knowledge
GET /api/admin/knowledge/chats
POST /api/admin/knowledge/chats/exclude
POST /api/admin/knowledge/chats/include
GET /api/admin/knowledge/feedback
POST /api/admin/knowledge/feedback/{feedback_id}
GET /api/admin/knowledge/items
POST /api/admin/knowledge/items/purge
GET /api/admin/knowledge/runs
POST /api/admin/knowledge/source
GET /api/admin/knowledge/compare
GET /api/admin/knowledge/todo
GET /api/admin/knowledge/revisions
POST /api/admin/knowledge/revisions/{revision_id}/undo
POST /api/admin/knowledge/pages/{page_id}/statements
PATCH /api/admin/knowledge/pages/{page_id}
PATCH /api/admin/knowledge/statements/{statement_id}
GET /api/admin/knowledge/usage
GET /api/admin/knowledge/page
GET /api/admin/knowledge/pages
POST /api/admin/knowledge/pages/{page_id}/visibility
PUT /api/admin/knowledge/settings
POST /api/admin/model-catalog
POST /api/admin/model-catalog/replace
PATCH /api/admin/model-catalog/{provider}/{model:path}
DELETE /api/admin/model-catalog/{provider}/{model:path}
GET /api/admin/model-providers
POST /api/admin/model-providers
GET /api/admin/model-providers/{provider_id}
PATCH /api/admin/model-providers/{provider_id}
DELETE /api/admin/model-providers/{provider_id}
POST /api/admin/model-providers/{provider_id}/test
POST /api/admin/relay-servers/{relay_id}/agent-probe
PUT /api/admin/relay-servers/{relay_id}/assistant-pool
GET /api/admin/relay-servers/{relay_id}/live-status
POST /api/admin/relay-servers/{relay_id}/probe
GET /api/admin/relay-servers/{relay_id}/provider-bindings
POST /api/admin/relay-servers/{relay_id}/provider-bindings
PATCH /api/admin/relay-servers/{relay_id}/provider-bindings/{binding_id}
DELETE /api/admin/relay-servers/{relay_id}/provider-bindings/{binding_id}
PUT /api/admin/relay-servers/{relay_id}/subscription-models
GET /api/admin/relay-servers/{relay_id}/today-usage
GET /api/admin/repo-gates
PUT /api/admin/repo-gates/{repo:path}
DELETE /api/admin/repo-gates/{repo:path}
POST /api/admin/runtime-nodes/{node_id}/evacuate
POST /api/admin/runtime-nodes/{node_id}/{provider}/refresh-login
POST /api/admin/runtime-nodes/{node_id}/{provider}/seats
DELETE /api/admin/runtime-nodes/{node_id}/{provider}/seats/{seat_id}
POST /api/admin/runtime-nodes/{node_id}/{provider}/seats/{seat_id}/activate
POST /api/admin/runtime-nodes/{node_id}/{provider}/seats/{seat_id}/login
POST /api/admin/runtime-nodes/{node_id}/{provider}/seats/{seat_id}/login/complete
POST /api/admin/runtime-nodes/{node_id}/{provider}/seats/{seat_id}/pause
POST /api/admin/runtime-nodes/{node_id}/{provider}/seats/{seat_id}/quota-probe
POST /api/admin/runtime-nodes/{node_id}/{provider}/seats/{seat_id}/resume
GET /api/admin/runtime-rebalance
POST /api/admin/runtime-rebalance/apply
POST /api/admin/runtime/drain
POST /api/admin/runtime/outbox/{item_id}/retry
POST /api/admin/runtime/tasks/{task_id}/cancel
GET /api/admin/settings
PUT /api/admin/settings
GET /api/admin/system-access-requests
POST /api/admin/system-access-requests/{request_id}/decide
GET /api/admin/system-delivery
POST /api/admin/systems
POST /api/admin/systems/test-access
PUT /api/admin/systems/{key}
DELETE /api/admin/systems/{key}
GET /api/admin/systems/{key}/catalog
POST /api/admin/systems/{key}/catalog/refresh
POST /api/admin/teams
PUT /api/admin/teams/{team_id}
DELETE /api/admin/teams/{team_id}
PUT /api/admin/teams/{team_id}/rules
GET /api/admin/token-providers
GET /api/admin/workspace-copies
DELETE /api/admin/workspace-copies/{identity}
POST /api/admin/workspace-copies/{identity}/confirm
GET /api/admin/workspace-usage
POST /api/infra/systems/test-access
""",
    ADMINS: """
GET /api/admin/batch-alert
PUT /api/admin/batch-alert
POST /api/admin/batch-alert/test
GET /api/admin/jwt-keys
POST /api/admin/jwt-keys/rotate
GET /api/admin/notification-settings
PUT /api/admin/notification-settings
GET /api/admin/onboarding
POST /api/admin/onboarding/complete
GET /api/admin/platform-apps
POST /api/admin/platform-apps
GET /api/admin/platform-apps/{app_id}
PUT /api/admin/platform-apps/{app_id}
DELETE /api/admin/platform-apps/{app_id}
POST /api/admin/platform-apps/{app_id}/sync
GET /api/admin/platform-apps/{app_id}/sync-runs
POST /api/admin/platform-apps/{app_id}/test
GET /api/admin/sync-runs/{run_id}
POST /api/admin/systems/{key}/detach-mcp
GET /api/admin/work-tasks/asks
POST /api/dev/inject-message
GET /api/dev/tasks/{task_id}
""",
}
# 登录就能进处理函数的接口：公开给全员的，和在处理函数里按归属或角色再查一次的。
ANY_LOGIN = """
POST /api/admin/auth/logout
GET /api/admin/auth/me
GET /api/admin/bots
POST /api/admin/bots
GET /api/admin/bots/models
GET /api/admin/bots/{bot_id}
PATCH /api/admin/bots/{bot_id}
DELETE /api/admin/bots/{bot_id}
GET /api/admin/bots/{bot_id}/active-tasks
GET /api/admin/bots/{bot_id}/alert-sources
POST /api/admin/bots/{bot_id}/alert-sources
PATCH /api/admin/bots/{bot_id}/alert-sources/{source_id}
DELETE /api/admin/bots/{bot_id}/alert-sources/{source_id}
GET /api/admin/bots/{bot_id}/allowed-users
PUT /api/admin/bots/{bot_id}/allowed-users
GET /api/admin/bots/{bot_id}/api-access
PATCH /api/admin/bots/{bot_id}/api-access
DELETE /api/admin/bots/{bot_id}/api-aliases/{alias_id}
GET /api/admin/bots/{bot_id}/approvers
PUT /api/admin/bots/{bot_id}/approvers
GET /api/admin/bots/{bot_id}/bot-help
PATCH /api/admin/bots/{bot_id}/bot-help
GET /api/admin/bots/{bot_id}/feishu-app
POST /api/admin/bots/{bot_id}/feishu-app/avatar
PATCH /api/admin/bots/{bot_id}/feishu-app/base
PATCH /api/admin/bots/{bot_id}/feishu-app/bot
GET /api/admin/bots/{bot_id}/feishu-app/observe-permission
POST /api/admin/bots/{bot_id}/feishu-app/publish
POST /api/admin/bots/{bot_id}/feishu-app/scopes/apply
POST /api/admin/bots/{bot_id}/feishu-app/slash-commands
POST /api/admin/bots/{bot_id}/feishu-app/slash-commands/defaults
PATCH /api/admin/bots/{bot_id}/feishu-app/slash-commands/{command_id}
DELETE /api/admin/bots/{bot_id}/feishu-app/slash-commands/{command_id}
GET /api/admin/bots/{bot_id}/feishu-app/visibility
PATCH /api/admin/bots/{bot_id}/feishu-app/visibility
GET /api/admin/bots/{bot_id}/group-observe/decisions
PATCH /api/admin/bots/{bot_id}/group-observe/decisions/{decision_id}
POST /api/admin/bots/{bot_id}/health-report
GET /api/admin/bots/{bot_id}/human-collaborator-options
GET /api/admin/bots/{bot_id}/human-collaborators
POST /api/admin/bots/{bot_id}/human-collaborators
PATCH /api/admin/bots/{bot_id}/human-collaborators/{partner_id}
DELETE /api/admin/bots/{bot_id}/human-collaborators/{partner_id}
GET /api/admin/bots/{bot_id}/members
POST /api/admin/bots/{bot_id}/members
DELETE /api/admin/bots/{bot_id}/members/{user_id}
GET /api/admin/bots/{bot_id}/memories
POST /api/admin/bots/{bot_id}/memories
POST /api/admin/bots/{bot_id}/memories/collect
POST /api/admin/bots/{bot_id}/memories/deploy
GET /api/admin/bots/{bot_id}/memories/{memory_id}
PUT /api/admin/bots/{bot_id}/memories/{memory_id}
DELETE /api/admin/bots/{bot_id}/memories/{memory_id}
GET /api/admin/bots/{bot_id}/skills
DELETE /api/admin/bots/{bot_id}/skills/{skill_id}
POST /api/admin/bots/{bot_id}/skills/{skill_id}/install
POST /api/admin/bots/{bot_id}/skills/{skill_id}/mcp-login
DELETE /api/admin/bots/{bot_id}/skills/{skill_id}/mcp-login
POST /api/admin/bots/{bot_id}/skills/{skill_id}/mcp-login/complete
GET /api/admin/bots/{bot_id}/switch-jobs/{task_id}
POST /api/admin/bots/{bot_id}/switch-jobs/{task_id}/cancel
POST /api/admin/bots/{bot_id}/switch-relay
GET /api/admin/bots/{bot_id}/system-grants
PUT /api/admin/bots/{bot_id}/system-grants
POST /api/admin/bots/{bot_id}/toggle
GET /api/admin/bots/{bot_id}/workspace
GET /api/admin/bots/{bot_id}/workspace/archives
GET /api/admin/bots/{bot_id}/workspace/file
PUT /api/admin/bots/{bot_id}/workspace/file
GET /api/admin/bots/{bot_id}/workspace/files
GET /api/admin/bots/{bot_id}/workspace/git/diff
GET /api/admin/bots/{bot_id}/workspace/git/status
POST /api/admin/bots/{bot_id}/workspace/initialize
POST /api/admin/bots/{bot_id}/workspace/switch-preview
GET /api/admin/bots/{bot_id}/workspace/usage
GET /api/admin/chat-logs
GET /api/admin/chat-logs/stats
GET /api/admin/chat-logs/{log_id}
GET /api/admin/cron-jobs
POST /api/admin/cron-jobs
GET /api/admin/cron-jobs/notification-chats
POST /api/admin/cron-jobs/precheck/test
PUT /api/admin/cron-jobs/{job_id}
DELETE /api/admin/cron-jobs/{job_id}
POST /api/admin/cron-jobs/{job_id}/cancel-run
POST /api/admin/cron-jobs/{job_id}/disable
GET /api/admin/cron-jobs/{job_id}/notification-tests
POST /api/admin/cron-jobs/{job_id}/run
GET /api/admin/cron-jobs/{job_id}/runs
POST /api/admin/cron-jobs/{job_id}/test-notification
GET /api/admin/departments
GET /api/admin/env-presets
PUT /api/admin/env-presets/{key}
POST /api/admin/feishu-app-registrations
GET /api/admin/feishu-app-registrations/{registration_id}
DELETE /api/admin/feishu-app-registrations/{registration_id}
GET /api/admin/model-catalog
GET /api/admin/model-prices
PUT /api/admin/model-prices
GET /api/admin/relay-servers
GET /api/admin/relay-servers/bot-usage
GET /api/admin/relay-servers/{relay_id}/models
GET /api/admin/runtime-nodes
GET /api/admin/runtime-nodes/install-links
POST /api/admin/runtime-nodes/install-links
DELETE /api/admin/runtime-nodes/install-links/{link_id}
PATCH /api/admin/runtime-nodes/{node_id}
DELETE /api/admin/runtime-nodes/{node_id}
GET /api/admin/runtime-nodes/{node_id}/{provider}/session/{session_id}
GET /api/admin/runtime-nodes/{node_id}/{provider}/session/{session_id}/events
GET /api/admin/settings/defaults
GET /api/admin/skill-approvals
POST /api/admin/skill-approvals/{identity}/review
GET /api/admin/skill-sources
POST /api/admin/skill-sources
PUT /api/admin/skill-sources/{identity}
POST /api/admin/skill-sources/{identity}/sync
GET /api/admin/skills
POST /api/admin/skills
PUT /api/admin/skills/{identity}
PATCH /api/admin/skills/{identity}
DELETE /api/admin/skills/{identity}
POST /api/admin/skills/{identity}/env-exports
PUT /api/admin/skills/{identity}/global
POST /api/admin/skills/{identity}/local-install
GET /api/admin/skills/{identity}/mcp-pool
PUT /api/admin/skills/{identity}/mcp-pool
PATCH /api/admin/skills/{identity}/mcp-pool/accounts/{account_id}
DELETE /api/admin/skills/{identity}/mcp-pool/accounts/{account_id}
POST /api/admin/skills/{identity}/mcp-pool/login
POST /api/admin/skills/{identity}/mcp-pool/login/complete
POST /api/admin/skills/{skill_id}/upgrade
GET /api/admin/statistics
GET /api/admin/system-batches
GET /api/admin/system-batches/{batch_id}/items
POST /api/admin/system-batches/{batch_id}/stop
GET /api/admin/systems
GET /api/admin/teams
GET /api/admin/users
POST /api/admin/users/service
GET /api/admin/users/{user_id}
PATCH /api/admin/users/{user_id}
POST /api/admin/wecom-bot-provisions
GET /api/admin/wecom-bot-provisions/{provision_id}
DELETE /api/admin/wecom-bot-provisions/{provision_id}
GET /api/admin/work-tasks
POST /api/admin/work-tasks
GET /api/admin/work-tasks/signals
GET /api/admin/work-tasks/stats
GET /api/admin/work-tasks/tiers
GET /api/admin/work-tasks/{code}
PATCH /api/admin/work-tasks/{code}
POST /api/admin/work-tasks/{code}/answer
POST /api/admin/work-tasks/{code}/assign
GET /api/admin/work-tasks/{code}/attachments
POST /api/admin/work-tasks/{code}/attachments
DELETE /api/admin/work-tasks/{code}/attachments/{attachment_id}
GET /api/admin/work-tasks/{code}/attachments/{attachment_id}/download
GET /api/admin/work-tasks/{code}/attachments/{attachment_id}/thumbnail
POST /api/admin/work-tasks/{code}/cancel
POST /api/admin/work-tasks/{code}/comment
POST /api/admin/work-tasks/{code}/complete
GET /api/admin/work-tasks/{code}/events
POST /api/admin/work-tasks/{code}/ready
POST /api/admin/work-tasks/{code}/reopen
POST /api/admin/work-tasks/{code}/return
POST /api/admin/work-tasks/{code}/start
POST /api/admin/work-tasks/{code}/start-follow-ups
POST /api/admin/work-tasks/{code}/take
POST /api/admin/work-tasks/{code}/watch
GET /api/admin/work-tasks/{code}/writes
"""
# 只服务于登录成员的前缀。
SIGNED_IN = ("/api/admin/", "/api/me/", "/api/self-reminders", "/api/dev/")
# 会话页是聊天里点开的网页：没登录时不回 401，先去登录页，登录后回到原链接。
SESSION_PAGE = "GET /api/admin/runtime-nodes/{node_id}/{provider}/session/{session_id}"


def _entries(text: str) -> set[str]:
    return set(text.split("\n")) - {""}


def _gates(dependant: Dependant) -> Iterator[Dependant]:
    """一条接口依赖树里全部的角色门。"""
    for sub in dependant.dependencies:
        if getattr(sub.call, "__qualname__", "").startswith("require_roles."):
            yield sub
        yield from _gates(sub)


async def _admitted(gates: list[Dependant]) -> tuple[str, ...]:
    """拿每个角色去过一遍门，得到真正放行的角色。"""
    passed = []
    for role in ROLE_ORDER:
        try:
            for gate in gates:
                assert gate.call is not None
                await gate.call(User(role=role))
        except ApiError:
            continue
        passed.append(role)
    return tuple(passed)


async def _request(client: httpx.AsyncClient, entry: str) -> httpx.Response:
    """按登记的「方法 路径」发一次请求；登录与角色都在参数校验之前判定，路径参数随便填。"""
    method, path = entry.split(" ")
    return await client.request(method, re.sub(r"\{[^}]+\}", "1", path))


async def test_every_admin_route_is_registered_with_its_roles(app: FastAPI) -> None:
    actual: dict[str, tuple[str, ...]] = {}
    for route in _api_routes(app.routes):
        gates = list(_gates(route.dependant))
        if gates or route.path.startswith("/api/admin/"):
            roles = await _admitted(gates)
            actual |= {f"{method} {route.path}": roles for method in route.methods}
    registered = {entry: roles for roles, text in GATED.items() for entry in _entries(text)}
    registered |= dict.fromkeys(_entries(ANY_LOGIN), tuple(ROLE_ORDER))
    changed = {
        entry: {"登记": registered.get(entry), "实际": actual.get(entry)}
        for entry in registered.keys() | actual.keys()
        if registered.get(entry) != actual.get(entry)
    }
    assert not changed, f"接口给谁用与对照表不一致，确认后改本文件的表：{changed}"


async def test_signed_out_requests_are_refused(app: FastAPI, client: httpx.AsyncClient) -> None:
    # 跨站校验只比对 cookie 与请求头是否相等，没登录的人两边填一样就能过，挡不住未登录。
    client.cookies.set(CSRF_COOKIE, "same-on-both-sides")
    client.headers["X-CSRF-Token"] = "same-on-both-sides"
    entries = [
        f"{method} {route.path}"
        for route in _api_routes(app.routes)
        if route.path.startswith(SIGNED_IN)
        for method in route.methods
    ]
    assert len(entries) > len(_entries(ANY_LOGIN))  # 路由展平失败时不能假装通过
    entries.remove(SESSION_PAGE)
    wrong = {}
    for entry in entries:
        response = await _request(client, entry)
        if response.status_code != 401:
            wrong[entry] = response.status_code
    assert not wrong, f"没登录也能进：{wrong}"
    page = await client.get(f"/api/admin/runtime-nodes/{uuid.uuid4()}/claude/session/s-1")
    assert page.status_code == 302 and page.headers["location"].startswith("/login?redirect=")


@pytest.mark.parametrize("role", ["member", "team_lead", "ai_committee"])
async def test_roles_below_the_registered_ones_are_refused(
    client: httpx.AsyncClient, db_session: AsyncSession, role: str
) -> None:
    await login_as(client, db_session, role=role)
    # 签名接口先验签名，角色那一层在 test_signed_client_scopes.py 里测。
    entries = [
        entry
        for roles, text in GATED.items()
        if role not in roles
        for entry in sorted(_entries(text))
        if entry.split(" ")[1].startswith(SIGNED_IN)
    ]
    assert entries
    wrong = {}
    for entry in entries:
        response = await _request(client, entry)
        if response.status_code != 403:
            wrong[entry] = response.status_code
    assert not wrong, f"{role} 不该能用：{wrong}"
