"""Add SPT Tahunan OP & Badan support (enum values, period_type, payload JSONB).

Revision ID: e017spt_tahunan
Revises: e016pengaturaninstansi
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "e017spt_tahunan"
down_revision: str | None = "e016pengaturaninstansi"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TYPE tax_return_type ADD VALUE IF NOT EXISTS 'pph_op_tahunan'")
    op.execute("ALTER TYPE tax_return_type ADD VALUE IF NOT EXISTS 'pph_badan_tahunan'")
    op.add_column(
        "tax_returns",
        sa.Column(
            "period_type",
            sa.String(length=16),
            nullable=False,
            server_default="masa",
        ),
    )
    op.create_index("ix_tax_returns_period_type", "tax_returns", ["period_type"])
    op.add_column(
        "tax_returns",
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
    )
    # Enable the two new annual SPT modules for existing tenants that already
    # have explicit module lists configured (NULL/JSON null implies all modules).
    for col in ("allowed_modules", "enabled_modules"):
        for mod in ("spt_tahunan_op", "spt_tahunan_badan"):
            op.execute(
                f"""
                UPDATE tenants
                SET {col} = {col} || '["{mod}"]'::jsonb
                WHERE {col} IS NOT NULL
                  AND jsonb_typeof({col}) = 'array'
                  AND NOT ({col} ? '{mod}')
                """
            )


def downgrade() -> None:
    op.drop_column("tax_returns", "payload")
    op.drop_index("ix_tax_returns_period_type", table_name="tax_returns")
    op.drop_column("tax_returns", "period_type")
