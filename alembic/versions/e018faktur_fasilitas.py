"""Add additional_info_code and facility_stamp_code to tax_invoices.

Revision ID: e018faktur_fasilitas
Revises: e017spt_tahunan
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "e018faktur_fasilitas"
down_revision: str | None = "e017spt_tahunan"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tax_invoices",
        sa.Column("additional_info_code", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "tax_invoices",
        sa.Column("facility_stamp_code", sa.String(length=32), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("tax_invoices", "facility_stamp_code")
    op.drop_column("tax_invoices", "additional_info_code")
