"""Upgrade Claude Opus and Sonnet to 5.6 in Claude and Antigravity."""

import json
import re

import sqlalchemy as sa
from alembic import op

revision = "0217"
down_revision = "0216"
branch_labels = None
depends_on = None

REPLACEMENTS = {
    "claude-opus-5-5": ("claude-opus-5-6", "Claude Opus 5.6"),
    "claude-sonnet-5-5": ("claude-sonnet-5-6", "Claude Sonnet 5.6"),
    "antigravity/claude-opus-5-5": ("antigravity/claude-opus-5-6", "Claude Opus 5.6 (Antigravity)"),
    "antigravity/claude-sonnet-5-5": (
        "antigravity/claude-sonnet-5-6",
        "Claude Sonnet 5.6 (Antigravity)",
    ),
}
SNAPSHOT = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$")


def upgrade() -> None:
    conn = op.get_bind()
    for provider in ("claude", "antigravity"):
        catalog = {
            row.model: row
            for row in conn.execute(
                sa.text(
                    "SELECT model, is_default, sort_order FROM model_catalog "
                    "WHERE provider = :provider"
                ),
                {"provider": provider},
            )
        }
        relays = conn.execute(
            sa.text(
                "SELECT id, supported_models FROM relay_servers WHERE model_provider = :provider "
                "AND supported_models_mode = 'restricted' AND supported_models IS NOT NULL"
            ),
            {"provider": provider},
        ).all()
        names = set(catalog)
        names.update(
            conn.execute(
                sa.text(
                    "SELECT DISTINCT b.model FROM bots b "
                    "LEFT JOIN relay_servers r ON b.relay_server_id = r.id "
                    "WHERE r.model_provider = :provider OR b.relay_server_id IS NULL"
                ),
                {"provider": provider},
            ).scalars()
        )
        for _, supported in relays:
            names.update(supported)
        moves = {}
        for old, (new, display) in REPLACEMENTS.items():
            if old not in catalog:
                continue
            replaced = [m for m in names if SNAPSHOT.sub("", m.removeprefix("vllm/")) == old]
            moves.update(dict.fromkeys(replaced, new))
            params = {"provider": provider, "old": replaced, "new": new}
            conn.execute(
                sa.text(
                    "UPDATE model_catalog SET retired = true, is_default = false "
                    "WHERE provider = :provider AND model = ANY(:old)"
                ),
                params,
            )
            conn.execute(
                sa.text(
                    "INSERT INTO model_catalog (provider, model, display_name, sort_order, "
                    "is_default, retired, supports_xhigh, supports_max) "
                    "VALUES (:provider, :new, :display, :sort_order, "
                    ":default, false, :native, :native) "
                    "ON CONFLICT (provider, model) DO UPDATE SET retired = false, "
                    "is_default = model_catalog.is_default OR EXCLUDED.is_default, "
                    "display_name = COALESCE(model_catalog.display_name, EXCLUDED.display_name), "
                    "sort_order = EXCLUDED.sort_order, supports_xhigh = EXCLUDED.supports_xhigh, "
                    "supports_max = EXCLUDED.supports_max"
                ),
                {
                    **params,
                    "display": display,
                    "sort_order": catalog[old].sort_order,
                    "default": any(catalog[m].is_default for m in replaced if m in catalog),
                    "native": provider == "claude",
                },
            )
            moved = conn.execute(
                sa.text(
                    "UPDATE bots SET model = :new, version = version + 1 "
                    "WHERE model = ANY(:old) AND (relay_server_id IS NULL OR relay_server_id IN "
                    "(SELECT id FROM relay_servers WHERE model_provider = :provider)) RETURNING id"
                ),
                params,
            ).scalars()
            for bot_id in moved:
                conn.execute(
                    sa.text("SELECT pg_notify('config_changed', :payload)"),
                    {"payload": json.dumps({"table": "bots", "id": str(bot_id)})},
                )

        for relay_id, supported in relays:
            if any(m in moves for m in supported):
                models = list(dict.fromkeys(moves.get(m, m) for m in supported))
                conn.execute(
                    sa.text(
                        "UPDATE relay_servers SET supported_models = :models, "
                        "version = version + 1 WHERE id = :id"
                    ),
                    {"models": models, "id": relay_id},
                )


def downgrade() -> None:
    # As in 0061, keep model selections on downgrade.
    pass
