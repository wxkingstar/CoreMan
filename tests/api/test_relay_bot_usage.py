from datetime import UTC, datetime, timedelta
from decimal import Decimal

from coreman.core.db.models import Bot, ChatLog, RelayServer
from tests.api.conftest import login_as

PATH = "/api/admin/relay-servers/bot-usage"


def _log(bot: Bot, relay: RelayServer, at: datetime, **usage: object) -> ChatLog:
    return ChatLog(
        bot_id=bot.id,
        bot_key=bot.bot_key,
        platform="wecom",
        relay_server_id=relay.id,
        chat_type="single",
        message_type="text",
        status="success",
        request_at=at,
        **usage,
    )


async def test_bot_usage_lists_bound_bots_with_usage_on_that_relay(client, db_session) -> None:
    user = await login_as(client, db_session, role="member")
    relay = RelayServer(name="a", host="a.test", clawrelay_port=1, model_provider="claude")
    other = RelayServer(name="b", host="b.test", clawrelay_port=2, model_provider="claude")
    hidden = RelayServer(
        name="c", host="c.test", clawrelay_port=3, model_provider="claude", visibility="admins"
    )
    db_session.add_all([relay, other, hidden])
    await db_session.flush()

    def bot(key: str, relay_server: RelayServer) -> Bot:
        return Bot(
            bot_key=key,
            platform="wecom",
            name=key,
            created_by=user.id,
            relay_server_id=relay_server.id,
            model="claude-sonnet",
            working_dir="/w",
            credentials_enc="enc:v1:x",
        )

    busy, idle, elsewhere, secret = (
        bot("busy", relay),
        bot("idle", relay),
        bot("elsewhere", other),
        bot("secret", hidden),
    )
    db_session.add_all([busy, idle, elsewhere, secret])
    await db_session.flush()
    now = datetime.now(UTC)
    db_session.add_all(
        [
            _log(busy, relay, now, input_tokens=10, output_tokens=2, cost_usd=Decimal("0.5")),
            _log(busy, relay, now, input_tokens=5, output_tokens=1),
            # 窗口外与其他实例上的对话不计入。
            _log(busy, relay, now - timedelta(days=10), input_tokens=999),
            _log(busy, other, now, input_tokens=777),
        ]
    )
    await db_session.commit()

    resp = await client.get(
        PATH, params=[("relay_id", str(relay.id)), ("relay_id", str(hidden.id))]
    )
    data = resp.json()["data"]
    assert resp.status_code == 200 and data["days"] == 7
    by_key = {item["bot_key"]: item for item in data["items"]}
    assert set(by_key) == {"busy", "idle"}
    assert by_key["busy"]["messages"] == 2
    assert by_key["busy"]["input_tokens"] == 15 and by_key["busy"]["output_tokens"] == 3
    assert by_key["busy"]["cost_usd"] == 0.5 and by_key["busy"]["cost_measured"] == 1
    assert by_key["idle"]["messages"] == 0 and by_key["idle"]["input_tokens"] is None

    resp = await client.get(PATH, params={"relay_id": str(relay.id), "days": 30})
    busy_30 = next(i for i in resp.json()["data"]["items"] if i["bot_key"] == "busy")
    assert busy_30["input_tokens"] == 1014

    assert (await client.get(PATH)).status_code == 422
    assert (
        await client.get(PATH, params={"relay_id": str(relay.id), "days": 0})
    ).status_code == 422
