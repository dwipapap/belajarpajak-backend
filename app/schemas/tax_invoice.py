"""Schemas for the simulated e-Faktur Pajak Keluaran workflow.

Clients send human units — ``quantity`` as a decimal, rates as percentages —
and never send derived amounts. Every ``total_*``/``dpp``/``ppn`` value in a
read schema was computed server-side from the lines, so a student cannot submit
a faktur whose arithmetic disagrees with the tax rules being taught.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.schemas.tax_invoice_common import (
    DPP_OTHER_CODES,
    TRANSACTION_CODES,
    BaseTaxInvoiceBase,
    BaseTaxInvoiceCancel,
    BaseTaxInvoiceLineBase,
    BaseTaxInvoiceLineRead,
    BaseTaxInvoiceLineUpdate,
    BaseTaxInvoiceRead,
    BaseTaxInvoiceReview,
    BaseTaxInvoiceUpdate,
)

__all__ = [
    "DPP_OTHER_CODES",
    "TRANSACTION_CODES",
    "TaxInvoiceBase",
    "TaxInvoiceBulkIssue",
    "TaxInvoiceBulkIssueResult",
    "TaxInvoiceCancel",
    "TaxInvoiceCreate",
    "TaxInvoiceIssue",
    "TaxInvoiceLineBase",
    "TaxInvoiceLineCreate",
    "TaxInvoiceLineRead",
    "TaxInvoiceLineUpdate",
    "TaxInvoiceListResponse",
    "TaxInvoiceRead",
    "TaxInvoiceReview",
    "TaxInvoiceSummary",
    "TaxInvoiceUpdate",
]


class TaxInvoiceLineBase(BaseTaxInvoiceLineBase):
    pass


class TaxInvoiceLineCreate(TaxInvoiceLineBase):
    """A Detail Transaksi row as submitted by the form."""


class TaxInvoiceLineUpdate(BaseTaxInvoiceLineUpdate):
    dpp: int | None = Field(default=None, ge=0)
    dpp_other: int | None = Field(default=None, ge=0)
    ppn: int | None = Field(default=None, ge=0)
    ppnbm: int | None = Field(default=None, ge=0)


class TaxInvoiceLineRead(BaseTaxInvoiceLineRead):
    pass


class TaxInvoiceBase(BaseTaxInvoiceBase):
    additional_info_code: str | None = Field(default=None, max_length=32)
    facility_stamp_code: str | None = Field(default=None, max_length=32)
    buyer_siswa_id: int | None = None


class TaxInvoiceCreate(TaxInvoiceBase):
    """Create a faktur draft together with its Detail Transaksi rows.

    For siswa, ``siswa_id`` is ignored and forced to the current user. Admin/guru
    may create on behalf of a siswa inside their allowed tenant/class scope.
    """

    lines: list[TaxInvoiceLineCreate] = Field(default_factory=list, max_length=100)


class TaxInvoiceUpdate(BaseTaxInvoiceUpdate):
    additional_info_code: str | None = Field(default=None, max_length=32)
    facility_stamp_code: str | None = Field(default=None, max_length=32)
    buyer_siswa_id: int | None = None

    #: When present, replaces the whole Detail Transaksi set.
    lines: list[TaxInvoiceLineCreate] | None = Field(default=None, max_length=100)


class TaxInvoiceRead(BaseTaxInvoiceRead):
    signer_id: int | None
    signer_name: str | None
    buyer_siswa_id: int | None
    additional_info_code: str | None = None
    facility_stamp_code: str | None = None
    lines: list[TaxInvoiceLineRead] = Field(default_factory=list)


class TaxInvoiceListResponse(BaseModel):
    items: list[TaxInvoiceRead]
    total: int
    page: int
    size: int


class TaxInvoiceSummary(BaseModel):
    draft: int = 0
    issued: int = 0
    invalid: int = 0
    total: int = 0


class TaxInvoiceReview(BaseTaxInvoiceReview):
    pass


class TaxInvoiceCancel(BaseTaxInvoiceCancel):
    pass


class TaxInvoiceIssue(BaseModel):
    """Terbitkan dengan penandatangan simulasi.

    ``signer_name`` defaults to the current user's name; ``kode_otorisasi``
    is a learning proxy for Kode Otorisasi (wajib, min 6 karakter).
    """

    signer_name: str | None = Field(default=None, max_length=150)
    kode_otorisasi: str = Field(max_length=100)


class TaxInvoiceBulkIssue(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=200)
    signer_name: str | None = Field(default=None, max_length=150)
    kode_otorisasi: str = Field(max_length=100)


class TaxInvoiceBulkIssueResult(BaseModel):
    issued: int = 0
    skipped: int = 0
    errors: list[str] = Field(default_factory=list)
