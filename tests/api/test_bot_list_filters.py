"""员工列表按平台、运行时、模型、团队筛选。"""

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import RelayServer
from tests.api.conftest import login_as
from tests.api.test_bots import _bot_body, _team
from tests.fakes.runtime_node import attach_node

SONNET, OPUS = "claude-sonnet-5-6", "claude-opus-5-6"


@pytest.fixture
async def filter_values(client: httpx.AsyncClient, db_session: AsyncSession) -> dict[str, str]:
    """四位员工的平台、运行时、模型、团队互相错开；返回运行时与团队的名字 → id。"""
    teams = {name: str((await _team(db_session, name)).id) for name in ("north", "south")}
    relays = {name: RelayServer(name=name, model_provider="claude") for name in ("r1", "r2")}
    db_session.add_all(relays.values())
    for relay in relays.values():
        await attach_node(db_session, relay)
    await db_session.commit()
    values = {**teams, **{name: str(relay.id) for name, relay in relays.items()}}
    await login_as(client, db_session, role="ai_committee")
    for key, platform, relay_name, model, team in (
        ("bot1", "wecom", "r1", SONNET, "north"),
        ("bot2", "wecom", "r2", OPUS, "north"),
        ("bot3", "feishu", "r1", OPUS, "south"),
        ("bot4", "feishu", "r2", SONNET, "south"),
    ):
        credentials = (
            {"bot_id": f"wx-{key}", "secret": "demo-secret"}
            if platform == "wecom"
            else {"app_id": f"cli_{key}", "app_secret": "demo-secret"}
        )
        body = _bot_body(
            bot_key=key,
            platform=platform,
            relay_server_id=values[relay_name],
            model=model,
            team_id=values[team],
            working_dir=f"/data/skills/{key}",
            credentials=credentials,
        )
        r = await client.post("/api/admin/bots", json=body)
        assert r.status_code == 201, r.text
    return values


async def _listed(client: httpx.AsyncClient, **params: str) -> list[str]:
    r = await client.get("/api/admin/bots", params={"scope": "all", **params})
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["total"] == len(data["items"])
    return sorted(b["bot_key"] for b in data["items"])


@pytest.mark.parametrize(
    ("field", "expected"),
    [
        ("platform", {"wecom": ["bot1", "bot2"], "feishu": ["bot3", "bot4"]}),
        ("relay_server_id", {"r1": ["bot1", "bot3"], "r2": ["bot2", "bot4"]}),
        ("model", {SONNET: ["bot1", "bot4"], OPUS: ["bot2", "bot3"], "claude-opus": []}),
        ("team_id", {"north": ["bot1", "bot2"], "south": ["bot3", "bot4"]}),
    ],
)
async def test_each_filter_narrows_the_list(
    client: httpx.AsyncClient,
    filter_values: dict[str, str],
    field: str,
    expected: dict[str, list[str]],
) -> None:
    for value, keys in expected.items():
        assert await _listed(client, **{field: filter_values.get(value, value)}) == keys, value


async def test_filters_combine(client: httpx.AsyncClient, filter_values: dict[str, str]) -> None:
    assert await _listed(client) == ["bot1", "bot2", "bot3", "bot4"]
    r1, r2, south = (filter_values[name] for name in ("r1", "r2", "south"))
    # 每一对条件都要同时生效：少算其中任何一个，名单都会多出人来。
    for params, keys in (
        ({"platform": "wecom", "relay_server_id": r1}, ["bot1"]),
        ({"platform": "wecom", "model": OPUS}, ["bot2"]),
        ({"relay_server_id": r1, "model": OPUS}, ["bot3"]),
        ({"relay_server_id": r2, "team_id": south}, ["bot4"]),
        ({"model": SONNET, "team_id": south}, ["bot4"]),
        ({"platform": "wecom", "team_id": south}, []),
    ):
        assert await _listed(client, **params) == keys, params
