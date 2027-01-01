"""Simulated SPT Masa — tax return header plus its aggregated detail lines.

One header row per tenant per form type per period. A pembetulan does not
create a new row (unlike bupot) — it bumps ``correction_no`` on the same row and
resets it to draft, so the overpayment-carryover chain stays a simple query.

Header amounts are never written by clients; the posting service recomputes
them from faktur/slip sources every time. ``tax_return_lines`` snapshots the
aggregation per Bagian/KJS so a reported SPT keeps its shape even if the
underlying documents are later edited.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, UniqueConstraint
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field

from app.models.base import TimestampMixin
from app.models.enums import (
    LbTreatment,
    SignerCapacity,
    TaxReturnKind,
    TaxReturnStatus,
    TaxReturnType,
)


class TaxReturn(TimestampMixin, table=True):
    __tablename__ = "tax_returns"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "siswa_id",
            "return_type",
            "tax_year",
            "tax_month",
            name="uq_spt_tenant_siswa_type_period",
        ),
    )

    id: int | None = Field(default=None, primary_key=True)
    tenant_id: int = Field(
        sa_column=Column(ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    class_id: int | None = Field(
        default=None,
        sa_column=Column(ForeignKey("classes.id", ondelete="SET NULL"), nullable=True, index=True),
    )
    siswa_id: int = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    created_by_id: int = Field(
        sa_column=Column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False, index=True)
    )

    return_type: TaxReturnType = Field(
        sa_column=Column(SAEnum(TaxReturnType, name="tax_return_type"), nullable=False, index=True)
    )
    kind: TaxReturnKind = Field(
        default=TaxReturnKind.normal,
        sa_column=Column(SAEnum(TaxReturnKind, name="tax_return_kind"), nullable=False),
    )
    #: 0 = normal; n = pembetulan ke-n. Same-row correction counter.
    correction_no: int = Field(default=0, ge=0)
    status: TaxReturnStatus = Field(
        default=TaxReturnStatus.draft,
        sa_column=Column(
            SAEnum(TaxReturnStatus, name="tax_return_status"), nullable=False, index=True
        ),
    )
    tax_month: int = Field(ge=1, le=12, index=True)
    tax_year: int = Field(ge=2020, le=2100, index=True)
    #: ``masa`` for SPT Masa, ``tahunan`` for SPT Tahunan OP/Badan (PER-11/PJ/2025).
    period_type: str = Field(default="masa", max_length=16, index=True)
    #: Structured Induk + Lampiran JSON payload for SPT Tahunan OP & Badan.
    payload: dict[str, Any] | None = Field(
        default=None,
        sa_column=Column(JSONB, nullable=True),
    )

    # --- Pernyataan (statement) ---
    signer_npwp: str | None = Field(default=None, max_length=32)
    signer_name: str | None = Field(default=None, max_length=150)
    signer_capacity: SignerCapacity = Field(
        default=SignerCapacity.wajib_pajak,
        sa_column=Column(SAEnum(SignerCapacity, name="signer_capacity"), nullable=False),
    )
    submitted_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    submitted_by_id: int | None = Field(
        default=None,
        sa_column=Column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
    )

    #: Bukti Penerimaan Elektronik number, issued once the SPT is reported.
    #: Format ``BPE-SIM-{urut:05d}/{YYYY}``, sequential per tenant per year.
    bpe_number: str | None = Field(default=None, max_length=20, unique=True, index=True)
    #: When the SPT was received (reported). Mirrors submitted_at on first report.
    received_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))

    # --- Bagian I (PPN penyerahan), aggregated from issued faktur keluaran ---
    penyerahan_dpp: int = Field(default=0, ge=0, sa_type=BigInteger)
    penyerahan_dpp_nilai_lain: int = Field(default=0, ge=0, sa_type=BigInteger)
    penyerahan_ppn: int = Field(default=0, ge=0, sa_type=BigInteger)
    penyerahan_ppnbm: int = Field(default=0, ge=0, sa_type=BigInteger)

    # --- Bagian II (PPN masukan), aggregated from credited faktur masukan ---
    masukan_dpp: int = Field(default=0, ge=0, sa_type=BigInteger)
    masukan_dpp_nilai_lain: int = Field(default=0, ge=0, sa_type=BigInteger)
    masukan_ppn: int = Field(default=0, ge=0, sa_type=BigInteger)
    #: II.E — carryover overpayment from earlier reported SPT PPN periods.
    kompensasi_lebih_bayar: int = Field(default=0, ge=0, sa_type=BigInteger)

    # --- Bagian III (PPN) / Induk B (PPh) — exactly one of the two is nonzero ---
    ppn_kurang_bayar: int = Field(default=0, ge=0, sa_type=BigInteger)
    ppn_lebih_bayar: int = Field(default=0, ge=0, sa_type=BigInteger)
    #: Perlakuan lebih bayar PPN — wajib diisi saat submit bila lebih bayar.
    #: "restitusi" tidak dibawa ke kompensasi masa berikutnya.
    lb_treatment: LbTreatment | None = Field(
        default=None,
        sa_column=Column(SAEnum(LbTreatment, name="lb_treatment"), nullable=True),
    )
    total_income_tax: int = Field(default=0, ge=0, sa_type=BigInteger)

    #: Value the billing is issued for: PPN kurang bayar, or the PPh total.
    amount_due: int = Field(default=0, ge=0, sa_type=BigInteger)

    #: Referensi pembayaran non-billing (mis. "DEPOSIT:<mutation_id>").
    payment_ref: str | None = Field(default=None, max_length=64)

    score: int | None = Field(default=None, ge=0, le=100)
    teacher_feedback: str | None = Field(default=None, max_length=500)


class TaxReturnLine(TimestampMixin, table=True):
    """One aggregated row of a posted SPT.

    ``section`` encodes the form region — PPN: ``I_A1|I_A2|I_B1|I_B2|I_B3|I_C``;
    PPh unifikasi: ``pasal_4_2|pasal_15|pasal_22|pasal_23|pasal_26``.
    ``code`` is the Faktur Pajak kode for PPN rows (e.g. ``04``) or the full
    KAP-KJS for PPh rows (e.g. ``411124-100``).
    """

    __tablename__ = "tax_return_lines"

    id: int | None = Field(default=None, primary_key=True)
    return_id: int = Field(
        sa_column=Column(
            ForeignKey("tax_returns.id", ondelete="CASCADE"), nullable=False, index=True
        )
    )
    section: str = Field(max_length=20, index=True)
    code: str = Field(max_length=20)
    description: str = Field(max_length=255)

    # --- PPN rows ---
    dpp: int = Field(default=0, ge=0, sa_type=BigInteger)
    dpp_nilai_lain: int = Field(default=0, ge=0, sa_type=BigInteger)
    ppn: int = Field(default=0, ge=0, sa_type=BigInteger)
    ppnbm: int = Field(default=0, ge=0, sa_type=BigInteger)

    # --- PPh rows ---
    setor_sendiri: int = Field(default=0, ge=0, sa_type=BigInteger)
    pemotongan: int = Field(default=0, ge=0, sa_type=BigInteger)
    ditanggung_pemerintah: int = Field(default=0, ge=0, sa_type=BigInteger)
    dibayar_dari_spt_dibetulkan: int = Field(default=0, ge=0, sa_type=BigInteger)
