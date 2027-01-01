"""Schemas for Pajak Masukan (input-tax) — mirrors Pajak Keluaran.

Clients send human units — quantity as Decimal, rates as percentages —
and never send derived amounts. Totals are computed server-side.
credit_status is orthogonal to status (draft/issued/invalid).
"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, Field

from app.models.enums import TaxInputCreditStatus, TaxInputOrigin, TaxInvoiceKind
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
    "TaxInputBase",
    "TaxInputBroadcastCreate",
    "TaxInputBroadcastResult",
    "TaxInputBulkCredit",
    "TaxInputBulkCreditResult",
    "TaxInputBulkDelete",
    "TaxInputBulkDeleteResult",
    "TaxInputBulkUncredit",
    "TaxInputBulkUncreditDecision",
    "TaxInputBulkUncreditDecisionResult",
    "TaxInputBulkUncreditResult",
    "TaxInputCancel",
    "TaxInputCreate",
    "TaxInputLineBase",
    "TaxInputLineCreate",
    "TaxInputLineRead",
    "TaxInputLineUpdate",
    "TaxInputListResponse",
    "TaxInputRead",
    "TaxInputReview",
    "TaxInputSummary",
    "TaxInputUpdate",
]


class TaxInputLineBase(BaseTaxInvoiceLineBase):
    pass


class TaxInputLineCreate(TaxInputLineBase):
    """A Detail Transaksi row for masukan."""


class TaxInputLineUpdate(BaseTaxInvoiceLineUpdate):
    pass


class TaxInputLineRead(BaseTaxInvoiceLineRead):
    pass


class TaxInputBase(BaseTaxInvoiceBase):
    source_invoice_id: int | None = None
    invoice_number: str | None = Field(default=None, max_length=24, pattern=r"^\d{17}$")


class TaxInputCreate(TaxInputBase):
    """Create a masukan draft together with its Detail Transaksi rows.

    If source_invoice_id is set, header+lines are copied from the keluaran source
    (validated: same tenant, issued, readable). Lines may be omitted then (copied).
    """

    lines: list[TaxInputLineCreate] = Field(default_factory=list, max_length=100)


class TaxInputBroadcastCreate(BaseModel):
    """Guru/Admin sends one Pajak Masukan template to every student in a class."""

    class_id: int
    is_advance_payment: bool = False
    is_settlement: bool = False
    transaction_code: str = Field(pattern=r"^(0[1-9]|10)$")
    invoice_date: date
    invoice_kind: TaxInvoiceKind = TaxInvoiceKind.normal
    tax_month: int = Field(ge=1, le=12)
    tax_year: int = Field(ge=2020, le=2100)
    reference: str | None = Field(default=None, max_length=255)

    seller_npwp: str | None = Field(default=None, max_length=32)
    seller_name: str = Field(min_length=1, max_length=150)
    seller_address: str | None = Field(default=None, max_length=255)
    seller_idtku: str | None = Field(default="000000", max_length=32)

    lines: list[TaxInputLineCreate] = Field(min_length=1, max_length=100)


class TaxInputBroadcastResult(BaseModel):
    sent: int = 0
    class_id: int
    invoice_ids: list[int] = Field(default_factory=list)


class TaxInputUpdate(BaseTaxInvoiceUpdate):
    lines: list[TaxInputLineCreate] | None = Field(default=None, max_length=100)


class TaxInputRead(BaseTaxInvoiceRead):
    credit_status: TaxInputCreditStatus
    credited_at: datetime | None
    source_invoice_id: int | None
    origin: TaxInputOrigin
    lines: list[TaxInputLineRead] = Field(default_factory=list)


class TaxInputListResponse(BaseModel):
    items: list[TaxInputRead]
    total: int
    page: int
    size: int


class TaxInputSummary(BaseModel):
    draft: int = 0
    credited: int = 0
    not_credited: int = 0
    uncredited: int = 0
    invalid: int = 0
    total: int = 0


class TaxInputReview(BaseTaxInvoiceReview):
    pass


class TaxInputCancel(BaseTaxInvoiceCancel):
    pass


class TaxInputBulkCredit(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=200)


class TaxInputBulkCreditResult(BaseModel):
    credited: int = 0
    skipped: int = 0
    errors: list[str] = Field(default_factory=list)


class TaxInputBulkUncredit(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=200)


class TaxInputBulkUncreditResult(BaseModel):
    uncredited: int = 0
    skipped: int = 0
    errors: list[str] = Field(default_factory=list)


class TaxInputBulkUncreditDecision(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=200)


class TaxInputBulkUncreditDecisionResult(BaseModel):
    updated: int = 0
    skipped: int = 0
    errors: list[str] = Field(default_factory=list)


class TaxInputBulkDelete(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=200)


class TaxInputBulkDeleteResult(BaseModel):
    deleted: int = 0
    skipped: int = 0
    errors: list[str] = Field(default_factory=list)
