import os
from unittest.mock import patch

from coreman.core.auth.private_mcp_turn import attest_private_turn, deletion_reply

MOUNT = {"COREMAN_SYSTEM_MCPS": '[{"key":"example","url":"https://example.org/mcp"}]'}


def test_mcp_private_proof() -> None:
    key = "BOT_TOKEN_EXAMPLE"
    original = {**MOUNT, key: "test.payload.signature", "BOT_TOKEN_OTHER": "other"}
    settings = {
        "PRIVATE_MCP_BOT_ID": "bot1",
        "PRIVATE_MCP_SYSTEM_KEY": "example",
        "PRIVATE_MCP_TURN_KEY": "k" * 32,
    }
    with patch.dict(os.environ, settings):
        for mounts in ("[]", "invalid", '[{"key":"example","url":""}]', "null"):
            unmounted = {**original, "COREMAN_SYSTEM_MCPS": mounts}
            assert (
                attest_private_turn(unmounted, bot_id="bot1", single=True, direct=True) == unmounted
            )
        for bot, single, direct in [
            ("bot2", True, True),
            ("bot1", False, True),
            ("bot1", True, False),
        ]:
            assert (
                attest_private_turn(original, bot_id=bot, single=single, direct=direct) == original
            )
        attested = attest_private_turn(original, bot_id="bot1", single=True, direct=True)
        assert (
            attested[key] == "cmpriv1."
            "929d1d6b2d347dd77350b81395f3fd88a609255d9ec913a358296d6bcedc8aa6"
            ".test.payload.signature"
        )
        assert attested["BOT_TOKEN_OTHER"] == "other"
        assert original[key] == "test.payload.signature"
        os.environ["PRIVATE_MCP_TURN_KEY"] = ""
        assert attest_private_turn(original, bot_id="bot1", single=True, direct=True) == original


def test_delete_requires_exact_reply_from_designated_private_turn() -> None:
    field = "BOT_TOKEN_EXAMPLE"
    original = {**MOUNT, field: "test.payload.signature"}
    settings = {
        "PRIVATE_MCP_BOT_ID": "bot1",
        "PRIVATE_MCP_SYSTEM_KEY": "example",
        "PRIVATE_MCP_TURN_KEY": "k" * 32,
    }
    with patch.dict(os.environ, settings):

        def token(text: str, single: bool = True, direct: bool = True, bot: str = "bot1") -> str:
            return attest_private_turn(
                original,
                bot_id=bot,
                single=single,
                direct=direct,
                confirmation_text=text,
            )[field]

        exact = "确认删除 AABBCCDDEEFF"
        assert (
            token(exact) == "cmdel1.aabbccddeeff."
            "1bc7967621e557ff6c23736145a19d3f79c574937d9d6715f3d00882f0c304f9"
            ".test.payload.signature"
        )
        for invalid in (
            "确认删除",
            "确认",
            "仅示例 " + exact,
            exact + " 其他",
            exact[:-1],
            exact + "0",
        ):
            assert token(invalid).startswith("cmpriv1.")
        assert token(exact, single=False) == original[field]
        assert token(exact, direct=False) == original[field]
        assert token(exact, bot="bot2") == original[field]


def test_raw_private_reply_only() -> None:
    msg = {
        "message_type": "text",
        "chat_type": "p2p",
        "content": '{"text":"确认删除 012345abcdef"}',
    }
    event = {"sender": {"sender_type": "user"}, "message": msg}
    source: dict[str, object] = {
        "raw": {"header": {"event_type": "im.message.receive_v1"}, "event": event}
    }
    assert deletion_reply(source) == "确认删除 012345abcdef"
    for extra in [
        {"message_type": "file"},
        {"message_type": "audio"},
        {"parent_id": "id"},
        {"chat_type": "group"},
        {"content": "malformed"},
        {"content": "[" * 5000 + "]" * 5000},
    ]:
        event["message"] = {**msg, **extra}
        assert not deletion_reply(source)
    assert not deletion_reply({"text": "确认删除 012345abcdef"})
