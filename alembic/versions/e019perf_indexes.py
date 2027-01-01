"""Add composite indexes for dashboard and list ordering by (siswa_id, updated_at).

Revision ID: e019perf_indexes
Revises: e018faktur_fasilitas
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "e019perf_indexes"
down_revision: str | None = "e018faktur_fasilitas"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_INDEXES = (
    ("ix_withholding_slips_siswa_updated", "withholding_slips", ["siswa_id", "updated_at"]),
    ("ix_tax_invoices_siswa_updated", "tax_invoices", ["siswa_id", "updated_at"]),
    ("ix_tax_input_invoices_siswa_updated", "tax_input_invoices", ["siswa_id", "updated_at"]),
    ("ix_tax_returns_siswa_updated", "tax_returns", ["siswa_id", "updated_at"]),
)


def upgrade() -> None:
    for name, table, cols in _INDEXES:
        op.create_index(name, table, cols)


def downgrade() -> None:
    for name, table, _ in reversed(_INDEXES):
        op.drop_index(name, table_name=table)
