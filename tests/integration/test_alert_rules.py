"""Prometheus 告警规则、抓取目标与代码里真实的指标、端口对得上；对不上时告警永远不响。"""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from prometheus_client.parser import text_string_to_metric_families
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from coreman.core.bus import instances, leases, tasks
from coreman.core.bus.tasks import NewTask
from coreman.core.db.models import RelayServer
from coreman.core.db.session import make_session_factory
from coreman.core.observability.metrics import render
from coreman.runtime.base import HEALTH_PORTS
from coreman.runtime.scheduler import reaper
from tests.integration.test_scheduler_reaper import _bot

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
Samples = dict[str, list[dict[str, str]]]


def _load(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((DEPLOY / name).read_text(encoding="utf-8"))
    return loaded


def _rules() -> dict[str, str]:
    groups = _load("monitoring/alerts.yml")["groups"]
    return {rule["alert"]: rule["expr"] for group in groups for rule in group["rules"]}


async def _metrics(engine: AsyncEngine) -> list[Any]:
    body = (await render(make_session_factory(engine))).decode()
    return [s for family in text_string_to_metric_families(body) for s in family.samples]


async def _finish(session: AsyncSession, bot_id: Any, status: str) -> None:
    task = await tasks.enqueue(session, NewTask(bot_id=bot_id, kind="chat", payload={}))
    assert task
    await session.commit()
    assert await tasks.claim(session, lane="normal", instance_id="w1")
    await tasks.start(session, task.id)
    await tasks.finish(session, task.id, status=status)
    await session.commit()


async def test_alert_rules_only_use_metrics_and_labels_we_export(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    bot = await _bot(db_session)
    await instances.register(
        db_session, instance_id="w1", service="worker", version="dev", capacity=1
    )
    db_session.add(RelayServer(name="r1", model_provider="claude"))
    for status in ("succeeded", "failed", "timed_out"):
        await _finish(db_session, bot.id, status)
    exported: Samples = {}
    for sample in await _metrics(db_engine):
        exported.setdefault(sample.name, []).append(sample.labels)

    checked = set()
    for alert, expr in _rules().items():
        # 每个指标，连同它后面的标签条件
        for name, selector in re.findall(r"\b(coreman_\w+)(?:\{([^}]*)\})?", expr):
            assert name in exported, f"{alert} 用了不存在的指标 {name}"
            checked.add(name)
            for label, op, value in re.findall(r'(\w+)(=~|!=|=)"([^"]*)"', selector):
                seen = {labels.get(label) for labels in exported[name]}
                wanted = set(value.split("|")) if op == "=~" else {value}
                assert wanted <= seen, f"{alert} 的条件 {label}{op}{value} 对不上 {name}：{seen}"
        for grouped in re.findall(r"\bby\s*\(([^)]*)\)", expr):
            used = [labels for n in re.findall(r"coreman_\w+", expr) for labels in exported[n]]
            for label in re.split(r"\s*,\s*", grouped.strip()):
                assert all(label in labels for labels in used), f"{alert} 按 {label} 分组"
    # 平时最该响的几条确实都在规则里
    assert {
        "coreman_tasks_queued",
        "coreman_outbox_failed",
        "coreman_outbox_lag_seconds",
        "coreman_gateway_connections",
        "coreman_relay_health",
        "coreman_task_duration_seconds_count",
    } <= checked


async def test_bots_left_without_a_gateway_show_up_as_disconnected(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """网关按域名发现，两侧都没了就没有抓取目标，「实例失联」不会响，靠机器人连接数兜住。"""

    async def not_subscribed() -> float:
        # 与规则 CoreManGatewayDisconnected 的条件相同：state 不是 subscribed 的机器人数
        return sum(
            sample.value
            for sample in await _metrics(db_engine)
            if sample.name == "coreman_gateway_connections"
            and sample.labels["state"] != "subscribed"
        )

    bot = await _bot(db_session)
    await instances.register(
        db_session, instance_id="g1", service="gateway-wecom", version="dev", capacity=None
    )
    await leases.ensure_rows(db_session, "wecom")
    assert await leases.acquire(db_session, bot_id=bot.id, platform="wecom", instance_id="g1")
    await leases.set_state(db_session, bot.id, "subscribed", instance_id="g1")
    await db_session.commit()
    assert await not_subscribed() == 0

    later = datetime.now(UTC) + timedelta(minutes=5)
    assert await reaper.release_stale_leases(db_session, later) == 1
    await db_session.commit()
    assert await not_subscribed() == 1


async def test_relay_alert_fires_for_unhealthy_relays_only(
    db_session: AsyncSession, db_engine: AsyncEngine
) -> None:
    """规则里比较的数值与指标的取值约定一致：没探测过的不报，坏了的才报。"""
    relays = {
        state: RelayServer(name=state, model_provider="claude", health_status=state)
        for state in ("healthy", "unknown", "down", "auth_fail", "timeout")
    }
    db_session.add_all(relays.values())
    await db_session.commit()
    match = re.search(r"\(coreman_relay_health\) == (-?\d+)$", _rules()["CoreManRelayUnhealthy"])
    assert match
    firing = {
        sample.labels["relay"]
        for sample in await _metrics(db_engine)
        if sample.name == "coreman_relay_health" and sample.value == float(match.group(1))
    }
    assert firing == {str(relays[state].id) for state in ("down", "auth_fail", "timeout")}


def _scraped() -> dict[str, dict[str, int]]:
    """抓取任务名 → {服务名: 端口}。"""
    jobs: dict[str, dict[str, int]] = {}
    for job in _load("monitoring/prometheus.yml")["scrape_configs"]:
        found = jobs.setdefault(job["job_name"], {})
        for static in job.get("static_configs", []):
            for target in static["targets"]:
                host, port = target.split(":")
                found[host] = int(port)
        for dns in job.get("dns_sd_configs", []):
            found |= dict.fromkeys(dns["names"], dns["port"])
    return jobs


def test_every_long_running_service_is_scraped_on_its_health_port() -> None:
    services = _load("docker-compose.yml")["services"]
    expected = {"api-1": 8000, "api-2": 8000}
    for name, service in services.items():
        kind = (service.get("environment") or {}).get("COREMAN_SERVICE")
        if kind:
            expected[name] = HEALTH_PORTS[kind]
    assert {"worker-a", "worker-b", "scheduler", "gateway-wecom-b", "gateway-feishu-b"} < set(
        expected
    )
    scraped = {host: port for job in _scraped().values() for host, port in job.items()}
    assert scraped == expected
    # Prometheus 要和它们在同一个网络里
    network = set(services["prometheus"]["networks"])
    assert all(network & set(services[name]["networks"]) for name in expected)


def test_target_down_rule_covers_every_scrape_job_and_the_rules_are_loaded() -> None:
    match = re.search(r'up\{job=~"([^"]+)"\}', _rules()["CoreManTargetDown"])
    assert match
    assert all(re.fullmatch(match.group(1), job) for job in _scraped())
    mounts = [
        v.split(":") for v in _load("docker-compose.yml")["services"]["prometheus"]["volumes"]
    ]
    mounted = {inside: source for source, inside, *_ in mounts}
    (rule_file,) = _load("monitoring/prometheus.yml")["rule_files"]
    assert mounted[rule_file] == "./deploy/monitoring/alerts.yml"
    assert mounted["/etc/prometheus/prometheus.yml"] == "./deploy/monitoring/prometheus.yml"
