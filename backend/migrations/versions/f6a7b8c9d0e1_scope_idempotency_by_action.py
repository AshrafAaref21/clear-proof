"""scope idempotency keys by organization and action

Revision ID: f6a7b8c9d0e1
Revises: f5c6d7e8f9a0
Create Date: 2026-12-06 00:00:00.000000

"""

from collections.abc import Sequence

from alembic import op

revision: str = "f6a7b8c9d0e1"
down_revision: str | Sequence[str] | None = "f5c6d7e8f9a0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("uq_idempotency_keys_org_key", "idempotency_keys", type_="unique")
    op.create_unique_constraint(
        "uq_idempotency_keys_org_action_key",
        "idempotency_keys",
        ["organization_id", "action", "key"],
    )
    op.execute("GRANT DELETE ON idempotency_keys TO clearproof_app")


def downgrade() -> None:
    op.execute("REVOKE DELETE ON idempotency_keys FROM clearproof_app")
    op.drop_constraint("uq_idempotency_keys_org_action_key", "idempotency_keys", type_="unique")
    op.create_unique_constraint(
        "uq_idempotency_keys_org_key",
        "idempotency_keys",
        ["organization_id", "key"],
    )
