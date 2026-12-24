"""Custom external model providers and per-runtime provider bindings.

- `model_providers`: platform-held endpoint/API key/model catalog for external gateways.
- `relay_provider_bindings`: which external provider a runtime instance may use, with the
  protocol and model allowlist for that instance. Heartbeats never touch this table.
- `relay_servers.allow_subscription_models`: when false, an instance exposes only its bound
  external models, not the node's local subscription models.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0223"
down_revision = "0222"
branch_labels = None
depends_on = None


def _trigger(table: str) -> None:
    op.execute(
        f"CREATE TRIGGER trg_{table}_updated_at BEFORE UPDATE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION set_updated_at()"
    )


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "model_providers",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("display_name", sa.Text(), nullable=False),
        sa.Column("endpoints", postgresql.JSONB(), nullable=False),
        sa.Column("api_key_enc", sa.Text(), nullable=False),
        sa.Column("extra_headers_enc", sa.Text()),
        sa.Column(
            "models",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("slug", name="uq_model_providers_slug"),
    )
    _trigger("model_providers")
    op.create_table(
        "relay_provider_bindings",
        sa.Column("id", sa.Uuid(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "relay_server_id",
            sa.Uuid(),
            sa.ForeignKey("relay_servers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider_id", sa.Uuid(), sa.ForeignKey("model_providers.id"), nullable=False),
        sa.Column("protocol", sa.Text(), nullable=False),
        sa.Column("allowed_models", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "relay_server_id",
            "provider_id",
            name="uq_relay_provider_bindings_relay_provider",
        ),
        sa.CheckConstraint(
            "protocol IN ('anthropic', 'openai_responses', 'openai_chat')", name="protocol"
        ),
    )
    _trigger("relay_provider_bindings")
    op.create_index(
        "ix_relay_provider_bindings_relay_server_id",
        "relay_provider_bindings",
        ["relay_server_id"],
    )
    op.create_index(
        "ix_relay_provider_bindings_provider_id",
        "relay_provider_bindings",
        ["provider_id"],
    )
    op.add_column(
        "relay_servers",
        sa.Column(
            "allow_subscription_models",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("relay_servers", "allow_subscription_models")
    op.drop_index("ix_relay_provider_bindings_provider_id", table_name="relay_provider_bindings")
    op.drop_index(
        "ix_relay_provider_bindings_relay_server_id", table_name="relay_provider_bindings"
    )
    op.drop_table("relay_provider_bindings")
    op.drop_table("model_providers")
