"""Simulated e-Faktur Pajak Keluaran routes.

Only one document type lives here, so there is no router factory — just one
``APIRouter``. What is different from e-Bupot is the shape: a faktur owns many
Detail Transaksi lines, and every stored amount is derived from them. Clients
send prices, quantities and rates; the server computes total_price, DPP, PPN and
PPnBM and recomputes the header totals on every mutation, so a student's faktur
can never carry arithmetic that disagrees with the rules being taught.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import or_
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, func, select

from app.core.deps import CurrentUser, SessionDep, require_roles
from app.core.scope import resolve_document_scope
from app.models.enrollment import Enrollment
from app.models.enums import (
    Role,
    SlipSptFlag,
    TaxInputCreditStatus,
    TaxInvoiceKind,
    TaxInvoiceStatus,
)
from app.models.tax_input_invoice import TaxInputInvoice
from app.models.tax_invoice import TaxInvoice, TaxInvoiceLine
from app.models.user import User
from app.schemas.tax_invoice import (
    DPP_OTHER_CODES,
    TaxInvoiceBulkIssue,
    TaxInvoiceBulkIssueResult,
    TaxInvoiceCancel,
    TaxInvoiceCreate,
    TaxInvoiceIssue,
    TaxInvoiceLineCreate,
    TaxInvoiceLineRead,
    TaxInvoiceLineUpdate,
    TaxInvoiceListResponse,
    TaxInvoiceRead,
    TaxInvoiceReview,
    TaxInvoiceSummary,
    TaxInvoiceUpdate,
)
from app.services.audit import log_action
from app.services.faktur_common import (
    DPP_OTHER_DENOMINATOR,
    DPP_OTHER_NUMERATOR,
    add_invoice_line_op,
    apply_invoice_access_filters,
    batch_invoice_lines,
    batch_siswa_names,
    build_invoice_line,
    calculate_line,
    can_read_invoice_doc,
    delete_invoice_line_op,
    dpp_nilai_lain,
    escape_like,
    invoice_line_to_read,
    load_invoice_lines,
    milli_to_quantity,
    quantity_to_milli,
    recalculate_invoice_lines,
    reject_pengganti,
    render_csv_response,
    render_invoice_pdf_response,
    replace_invoice_lines,
    require_draft,
    rollup_totals,
    sanitize_csv_value,
    update_invoice_line_op,
    validate_identity,
    validate_tax_period,
)
from app.services.faktur_masukan import create_prepopulated_input
from app.services.faktur_status import (
    StatusFaktur,
    keluaran_status_condition,
    keluaran_status_faktur,
)
from app.services.signing import require_kode_otorisasi

LABEL = "Faktur Pajak Keluaran"
MAX_EXPORT_ROWS = 5_000

_CSV_COLUMNS = (
    "Nomor Faktur",
    "Tanggal Faktur",
    "Masa Pajak",
    "Tahun",
    "Kode Transaksi",
    "Jenis Faktur",
    "Status",
    "NPWP Pembeli / Identitas lainnya",
    "Nama Pembeli",
    "Harga Jual/DPP (Rp)",
    "DPP Nilai Lain (Rp)",
    "PPN (Rp)",
    "PPnBM (Rp)",
)

router = APIRouter(prefix="/faktur-keluaran", tags=["faktur-keluaran"])

_roles = Depends(require_roles(Role.superadmin, Role.admin, Role.guru, Role.siswa))
_write_roles = Depends(require_roles(Role.admin, Role.guru, Role.siswa))
_review_roles = Depends(require_roles(Role.admin, Role.guru))
_cancel_roles = Depends(require_roles(Role.admin))

# Re-exported helper aliases for existing callers (auto_grade, seed, tests).
_escape_like = escape_like
_sanitize_csv_value = sanitize_csv_value
_validate_tax_period = validate_tax_period
_reject_pengganti = reject_pengganti
_validate_identity = validate_identity
__all__ = [
    "DPP_OTHER_DENOMINATOR",
    "DPP_OTHER_NUMERATOR",
    "LABEL",
    "apply_access_filters",
    "build_line",
    "calculate_line",
    "can_read_invoice",
    "dpp_nilai_lain",
    "generate_invoice_number",
    "invoice_to_read",
    "issue_invoice",
    "line_to_read",
    "milli_to_quantity",
    "quantity_to_milli",
    "recalculate_invoice",
    "rollup_invoice_totals",
    "router",
]


def recalculate_invoice(session: Session, invoice: TaxInvoice) -> None:
    recalculate_invoice_lines(session, invoice, TaxInvoiceLine)


def build_line(
    data: TaxInvoiceLineCreate,
    *,
    invoice_id: int,
    line_order: int,
    forced_dpp_other: bool = False,
) -> TaxInvoiceLine:
    return build_invoice_line(
        TaxInvoiceLine,
        data,
        invoice_id=invoice_id,
        line_order=line_order,
        forced_dpp_other=forced_dpp_other,
    )


def rollup_invoice_totals(session: Session, invoice: TaxInvoice) -> None:
    rollup_totals(session, invoice, _invoice_lines(session, invoice.id))


def generate_invoice_number(session: Session, invoice: TaxInvoice) -> str:
    """17-digit NSFP per PER-11/PJ/2025 Pasal 37.

    {tx:2}{status:2}{YY:2}{serial:11} where status 00=normal, 01,02..=pengganti ke-n.
    Serial is 11-digit per tenant per tax_year, secured via pg_advisory_xact_lock.
    """
    status_code = "01" if invoice.invoice_kind == TaxInvoiceKind.pengganti else "00"
    yy = f"{invoice.tax_year % 100:02d}"

    session.execute(
        sa_text("SELECT pg_advisory_xact_lock(:key1, :key2)"),
        {"key1": invoice.tenant_id, "key2": 10_000_000 + invoice.tax_year},
    )

    used = session.exec(
        select(TaxInvoice.invoice_number).where(
            TaxInvoice.tenant_id == invoice.tenant_id,
            TaxInvoice.tax_year == invoice.tax_year,
            TaxInvoice.invoice_number.is_not(None),
            func.length(TaxInvoice.invoice_number) == 17,
        )
    ).all()
    serials = [int(n[-11:]) for n in used if n and n[-11:].isdigit()]
    serial = max(serials, default=0) + 1
    if serial > 99_999_999_999:
        raise HTTPException(
            status_code=409,
            detail="Nomor seri faktur melebihi kapasitas tahun berjalan",
        )
    return f"{invoice.transaction_code}{status_code}{yy}{serial:011d}"


def can_read_invoice(session: Session, current_user: User, invoice: TaxInvoice) -> bool:
    return can_read_invoice_doc(session, current_user, invoice)


def apply_access_filters(query, current_user: User):
    return apply_invoice_access_filters(query, TaxInvoice, current_user)


def _invoice_lines(session: Session, invoice_id: int | None) -> list[TaxInvoiceLine]:
    return load_invoice_lines(session, TaxInvoiceLine, invoice_id)


def line_to_read(line: TaxInvoiceLine) -> TaxInvoiceLineRead:
    return invoice_line_to_read(line, TaxInvoiceLineRead)


def invoice_to_read(
    session: Session,
    invoice: TaxInvoice,
    siswa_name: str | None = None,
    lines: list[TaxInvoiceLine] | None = None,
) -> TaxInvoiceRead:
    resolved_lines = lines if lines is not None else _invoice_lines(session, invoice.id)
    return TaxInvoiceRead.model_validate(
        {
            **invoice.model_dump(),
            "siswa_name": siswa_name,
            "status_faktur": keluaran_status_faktur(invoice),
            "lines": [line_to_read(line) for line in resolved_lines],
        }
    )


def _validate_buyer_siswa(
    session: Session,
    *,
    buyer_siswa_id: int | None,
    tenant_id: int,
    class_id: int | None,
    siswa_id: int,
) -> User | None:
    if buyer_siswa_id is None:
        return None
    buyer = session.get(User, buyer_siswa_id)
    if buyer is None or buyer.role != Role.siswa or not buyer.is_active:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Pembeli peserta kelas tidak valid",
        )
    if buyer.tenant_id != tenant_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Pembeli harus dari institusi yang sama",
        )
    if buyer.id == siswa_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Pembeli tidak boleh diri sendiri",
        )
    if class_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Pilih kelas dulu untuk menentukan pembeli peserta kelas",
        )
    enrolled = session.exec(
        select(Enrollment).where(
            Enrollment.class_id == class_id, Enrollment.siswa_id == buyer.id
        )
    ).first()
    if enrolled is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Pembeli harus teman sekelas",
        )
    return buyer


def _prepopulate_for_buyer(
    session: Session, source: TaxInvoice, buyer: User, *, actor_id: int
) -> None:
    from app.routers.tax_input_invoices import recalculate_input_invoice

    invoice = create_prepopulated_input(session, source, buyer, actor_id=actor_id)
    recalculate_input_invoice(session, invoice)


def _get_accessible_invoice(
    invoice_id: int, current_user: CurrentUser, session: SessionDep
) -> TaxInvoice:
    invoice = session.get(TaxInvoice, invoice_id)
    if invoice is None or not can_read_invoice(session, current_user, invoice):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"{LABEL} tidak ditemukan"
        )
    return invoice


def _require_draft(invoice: TaxInvoice, action: str) -> None:
    require_draft(invoice, LABEL, action)


def issue_invoice(
    session: Session,
    invoice: TaxInvoice,
    *,
    signer_id: int | None,
    signer_name: str | None,
) -> None:
    invoice.status = TaxInvoiceStatus.issued
    invoice.issued_at = datetime.now(UTC)
    invoice.electronic_signature_status = "signed"
    invoice.invoice_number = generate_invoice_number(session, invoice)
    if signer_id is not None:
        invoice.signer_id = signer_id
    if signer_name:
        invoice.signer_name = signer_name


def _invoice_conditions(
    *,
    status: TaxInvoiceStatus | None = None,
    status_faktur: list[StatusFaktur] | None = None,
    tenant_id: int | None = None,
    class_id: int | None = None,
    siswa_id: int | None = None,
    tax_year: int | None = None,
    tax_month: int | None = None,
    transaction_code: str | None = None,
    buyer_name: str | None = None,
    buyer_identity_number: str | None = None,
    q: str | None = None,
    current_user: User,
) -> list:
    conditions = []
    if status is not None:
        conditions.append(TaxInvoice.status == status)
    if status_faktur:
        conditions.append(keluaran_status_condition(TaxInvoice, status_faktur))
    if tax_year is not None:
        conditions.append(TaxInvoice.tax_year == tax_year)
    if tax_month is not None:
        conditions.append(TaxInvoice.tax_month == tax_month)
    if transaction_code is not None:
        conditions.append(TaxInvoice.transaction_code == transaction_code)
    if buyer_name:
        conditions.append(TaxInvoice.buyer_name.ilike(f"%{escape_like(buyer_name)}%", escape="\\"))
    if buyer_identity_number:
        conditions.append(
            TaxInvoice.buyer_identity_number.ilike(
                f"%{escape_like(buyer_identity_number)}%", escape="\\"
            )
        )
    if q and q.strip():
        pattern = f"%{escape_like(q.strip())}%"
        siswa_matches = select(User.id).where(
            or_(
                User.full_name.ilike(pattern, escape="\\"),
                User.username.ilike(pattern, escape="\\"),
            )
        )
        conditions.append(
            or_(
                TaxInvoice.buyer_name.ilike(pattern, escape="\\"),
                TaxInvoice.invoice_number.ilike(pattern, escape="\\"),
                TaxInvoice.reference.ilike(pattern, escape="\\"),
                TaxInvoice.siswa_id.in_(siswa_matches),
            )
        )
    if current_user.role == Role.superadmin and tenant_id is not None:
        conditions.append(TaxInvoice.tenant_id == tenant_id)
    if class_id is not None:
        conditions.append(TaxInvoice.class_id == class_id)
    if siswa_id is not None and current_user.role != Role.siswa:
        conditions.append(TaxInvoice.siswa_id == siswa_id)
    return conditions


# --- endpoints ----------------------------------------------------------------


@router.get("", response_model=TaxInvoiceListResponse, dependencies=[_roles])
def list_invoices(
    current_user: CurrentUser,
    session: SessionDep,
    status_filter: Annotated[TaxInvoiceStatus | None, Query(alias="status")] = None,
    status_faktur: Annotated[list[StatusFaktur] | None, Query()] = None,
    tenant_id: int | None = None,
    class_id: int | None = None,
    siswa_id: int | None = None,
    tax_year: Annotated[int | None, Query(ge=2020, le=2100)] = None,
    tax_month: Annotated[int | None, Query(ge=1, le=12)] = None,
    transaction_code: Annotated[str | None, Query(pattern=r"^(0[1-9]|10)$")] = None,
    buyer_name: str | None = None,
    buyer_identity_number: str | None = None,
    q: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> TaxInvoiceListResponse:
    conditions = _invoice_conditions(
        status=status_filter,
        status_faktur=status_faktur,
        tenant_id=tenant_id,
        class_id=class_id,
        siswa_id=siswa_id,
        tax_year=tax_year,
        tax_month=tax_month,
        transaction_code=transaction_code,
        buyer_name=buyer_name,
        buyer_identity_number=buyer_identity_number,
        q=q,
        current_user=current_user,
    )

    total = session.exec(
        apply_access_filters(
            select(func.count()).select_from(TaxInvoice).where(*conditions), current_user
        )
    ).one()
    items = session.exec(
        apply_access_filters(
            select(TaxInvoice)
            .where(*conditions)
            .order_by(TaxInvoice.id.desc())
            .offset((page - 1) * size)
            .limit(size),
            current_user,
        )
    ).all()
    siswa_names = batch_siswa_names(session, items)
    lines_by_invoice = batch_invoice_lines(session, TaxInvoiceLine, [i.id for i in items])
    return TaxInvoiceListResponse(
        items=[
            invoice_to_read(
                session,
                item,
                siswa_name=siswa_names.get(item.siswa_id),
                lines=lines_by_invoice.get(item.id, []),
            )
            for item in items
        ],
        total=total,
        page=page,
        size=size,
    )


@router.get("/summary", response_model=TaxInvoiceSummary, dependencies=[_roles])
def invoice_summary(current_user: CurrentUser, session: SessionDep) -> TaxInvoiceSummary:
    counts = dict(
        session.exec(
            apply_access_filters(
                select(TaxInvoice.status, func.count())
                .select_from(TaxInvoice)
                .group_by(TaxInvoice.status),
                current_user,
            )
        ).all()
    )
    return TaxInvoiceSummary(
        draft=counts.get(TaxInvoiceStatus.draft, 0),
        issued=counts.get(TaxInvoiceStatus.issued, 0),
        invalid=counts.get(TaxInvoiceStatus.invalid, 0),
        total=sum(counts.values()),
    )


@router.get("/export-csv", dependencies=[_roles])
def export_csv(
    current_user: CurrentUser,
    session: SessionDep,
    status_filter: Annotated[TaxInvoiceStatus | None, Query(alias="status")] = None,
    tenant_id: int | None = None,
    class_id: int | None = None,
    siswa_id: int | None = None,
    tax_year: Annotated[int | None, Query(ge=2020, le=2100)] = None,
    tax_month: Annotated[int | None, Query(ge=1, le=12)] = None,
    transaction_code: Annotated[str | None, Query(pattern=r"^(0[1-9]|10)$")] = None,
    buyer_name: str | None = None,
    buyer_identity_number: str | None = None,
) -> Response:
    conditions = _invoice_conditions(
        status=status_filter,
        tenant_id=tenant_id,
        class_id=class_id,
        siswa_id=siswa_id,
        tax_year=tax_year,
        tax_month=tax_month,
        transaction_code=transaction_code,
        buyer_name=buyer_name,
        buyer_identity_number=buyer_identity_number,
        current_user=current_user,
    )
    total = session.exec(
        apply_access_filters(
            select(func.count()).select_from(TaxInvoice).where(*conditions), current_user
        )
    ).one()
    if total > MAX_EXPORT_ROWS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Terlalu banyak data untuk ekspor. Persempit filter masa pajak atau status.",
        )
    invoices = session.exec(
        apply_access_filters(
            select(TaxInvoice).where(*conditions).order_by(TaxInvoice.id).limit(MAX_EXPORT_ROWS),
            current_user,
        )
    ).all()
    rows = [
        [
            sanitize_csv_value(inv.invoice_number or ""),
            inv.invoice_date.isoformat(),
            inv.tax_month,
            inv.tax_year,
            inv.transaction_code,
            inv.invoice_kind.value,
            inv.status.value,
            sanitize_csv_value(inv.buyer_identity_number),
            sanitize_csv_value(inv.buyer_name),
            inv.total_dpp,
            inv.total_dpp_other,
            inv.total_ppn,
            inv.total_ppnbm,
        ]
        for inv in invoices
    ]
    return render_csv_response(_CSV_COLUMNS, rows, "faktur_keluaran_export.csv")


@router.post(
    "",
    response_model=TaxInvoiceRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[_write_roles],
)
def create_invoice(
    data: TaxInvoiceCreate, current_user: CurrentUser, session: SessionDep
) -> TaxInvoiceRead:
    tenant_id, class_id, siswa_id = resolve_document_scope(
        session=session,
        current_user=current_user,
        class_id=data.class_id,
        siswa_id=data.siswa_id,
        label=LABEL,
    )
    reject_pengganti(data.invoice_kind)
    validate_tax_period(data.invoice_date, data.tax_month, data.tax_year)
    validate_identity(
        data.buyer_identity_type, data.buyer_identity_number, data.buyer_document_number
    )
    _validate_buyer_siswa(
        session,
        buyer_siswa_id=data.buyer_siswa_id,
        tenant_id=tenant_id,
        class_id=class_id,
        siswa_id=siswa_id,
    )
    payload = data.model_dump(exclude={"class_id", "siswa_id", "lines"})
    if payload.get("transaction_code") not in ("07", "08"):
        payload["additional_info_code"] = None
        payload["facility_stamp_code"] = None
    invoice = TaxInvoice(
        **payload,
        tenant_id=tenant_id,
        class_id=class_id,
        siswa_id=siswa_id,
        created_by_id=current_user.id,
    )
    session.add(invoice)
    session.flush()

    forced = data.transaction_code in DPP_OTHER_CODES
    for order, line_data in enumerate(data.lines):
        session.add(
            build_line(
                line_data,
                invoice_id=invoice.id,
                line_order=order,
                forced_dpp_other=forced,
            )
        )
    session.flush()
    rollup_invoice_totals(session, invoice)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Terjadi benturan data, silakan coba lagi",
        ) from exc
    session.refresh(invoice)
    return invoice_to_read(session, invoice)


@router.post("/bulk-issue", response_model=TaxInvoiceBulkIssueResult, dependencies=[_write_roles])
def bulk_issue(
    data: TaxInvoiceBulkIssue, current_user: CurrentUser, session: SessionDep
) -> TaxInvoiceBulkIssueResult:
    require_kode_otorisasi(data.kode_otorisasi)
    signer_name = data.signer_name or current_user.full_name
    result = TaxInvoiceBulkIssueResult()
    for invoice_id in data.ids:
        try:
            invoice = session.get(TaxInvoice, invoice_id)
            if invoice is None or not can_read_invoice(session, current_user, invoice):
                result.skipped += 1
                result.errors.append(f"#{invoice_id}: {LABEL} tidak ditemukan")
                continue
            if invoice.status != TaxInvoiceStatus.draft:
                result.skipped += 1
                result.errors.append(f"#{invoice_id}: bukan draft")
                continue
            if not _invoice_lines(session, invoice.id):
                result.skipped += 1
                result.errors.append(f"#{invoice_id}: belum ada detail transaksi")
                continue
            issue_invoice(session, invoice, signer_id=current_user.id, signer_name=signer_name)
            session.add(invoice)
            session.flush()
            session.commit()
            result.issued += 1
        except IntegrityError:
            session.rollback()
            result.skipped += 1
            result.errors.append(f"#{invoice_id}: nomor faktur bentrok, coba lagi")
    return result


@router.get("/{invoice_id}", response_model=TaxInvoiceRead, dependencies=[_roles])
def get_invoice(
    invoice_id: int, current_user: CurrentUser, session: SessionDep
) -> TaxInvoiceRead:
    return invoice_to_read(session, _get_accessible_invoice(invoice_id, current_user, session))


@router.get("/{invoice_id}/pdf", dependencies=[_roles])
def download_invoice_pdf(
    invoice_id: int, current_user: CurrentUser, session: SessionDep
) -> Response:
    invoice = _get_accessible_invoice(invoice_id, current_user, session)
    return render_invoice_pdf_response(session, invoice, TaxInvoiceLine, LABEL)


@router.patch("/{invoice_id}", response_model=TaxInvoiceRead, dependencies=[_write_roles])
def update_invoice(
    invoice_id: int, data: TaxInvoiceUpdate, current_user: CurrentUser, session: SessionDep
) -> TaxInvoiceRead:
    invoice = _get_accessible_invoice(invoice_id, current_user, session)
    _require_draft(invoice, "diubah")

    payload = data.model_dump(exclude_unset=True)
    lines = payload.pop("lines", None)

    tenant_id, resolved_class_id, resolved_siswa_id = resolve_document_scope(
        session=session,
        current_user=current_user,
        class_id=payload.get("class_id", invoice.class_id),
        siswa_id=payload.get("siswa_id", invoice.siswa_id),
        label=LABEL,
    )
    invoice.tenant_id = tenant_id
    invoice.class_id = resolved_class_id
    invoice.siswa_id = resolved_siswa_id

    for field, value in payload.items():
        if field in {"class_id", "siswa_id"}:
            continue
        setattr(invoice, field, value)

    if invoice.transaction_code not in ("07", "08"):
        invoice.additional_info_code = None
        invoice.facility_stamp_code = None

    reject_pengganti(invoice.invoice_kind)
    validate_tax_period(invoice.invoice_date, invoice.tax_month, invoice.tax_year)
    validate_identity(
        invoice.buyer_identity_type,
        invoice.buyer_identity_number,
        invoice.buyer_document_number,
    )
    _validate_buyer_siswa(
        session,
        buyer_siswa_id=invoice.buyer_siswa_id,
        tenant_id=invoice.tenant_id,
        class_id=invoice.class_id,
        siswa_id=invoice.siswa_id,
    )

    if lines is not None:
        replace_invoice_lines(
            session,
            invoice,
            TaxInvoiceLine,
            [TaxInvoiceLineCreate.model_validate(x) for x in lines],
        )
        rollup_invoice_totals(session, invoice)
    else:
        recalculate_invoice(session, invoice)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Terjadi benturan data, silakan coba lagi",
        ) from exc
    session.refresh(invoice)
    return invoice_to_read(session, invoice)


@router.delete("/{invoice_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[_write_roles])
def delete_invoice(invoice_id: int, current_user: CurrentUser, session: SessionDep) -> None:
    invoice = _get_accessible_invoice(invoice_id, current_user, session)
    _require_draft(invoice, "dihapus")
    session.delete(invoice)
    session.commit()


@router.post("/{invoice_id}/issue", response_model=TaxInvoiceRead, dependencies=[_write_roles])
def issue(
    invoice_id: int,
    data: TaxInvoiceIssue,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxInvoiceRead:
    invoice = _get_accessible_invoice(invoice_id, current_user, session)
    _require_draft(invoice, "diterbitkan")
    if not _invoice_lines(session, invoice.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{LABEL} belum memiliki detail transaksi",
        )
    require_kode_otorisasi(data.kode_otorisasi)
    signer_name = data.signer_name or current_user.full_name
    issue_invoice(session, invoice, signer_id=current_user.id, signer_name=signer_name)
    session.add(invoice)
    session.flush()
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Nomor faktur bentrok, silakan coba lagi",
        ) from exc
    log_action(
        session,
        actor=current_user,
        action="document.issue",
        entity="faktur_keluaran",
        entity_id=invoice.id,
        tenant_id=invoice.tenant_id,
        summary=f"Menerbitkan Faktur {invoice.invoice_number} atas nama {invoice.buyer_name}",
    )
    session.commit()
    session.refresh(invoice)
    return invoice_to_read(session, invoice)


@router.post("/{invoice_id}/cancel", response_model=TaxInvoiceRead, dependencies=[_cancel_roles])
def cancel(
    invoice_id: int, data: TaxInvoiceCancel, current_user: CurrentUser, session: SessionDep
) -> TaxInvoiceRead:
    invoice = _get_accessible_invoice(invoice_id, current_user, session)
    if invoice.status != TaxInvoiceStatus.issued:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Hanya {LABEL} terbit yang dapat dibatalkan",
        )
    derived = list(
        session.exec(
            select(TaxInputInvoice).where(
                TaxInputInvoice.source_invoice_id == invoice.id,
                TaxInputInvoice.status != TaxInvoiceStatus.invalid,
            )
        ).all()
    )
    for child in derived:
        if (
            child.credit_status == TaxInputCreditStatus.credited
            and child.spt_flag == SlipSptFlag.reported_in_spt
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Faktur turunan sudah dipakai SPT dilaporkan, betulkan SPT dulu",
            )
    invoice.status = TaxInvoiceStatus.invalid
    invoice.invoice_kind = TaxInvoiceKind.dibatalkan
    invoice.invalid_reason = data.reason or "Dibatalkan oleh penjual"
    session.add(invoice)
    for child in derived:
        child.status = TaxInvoiceStatus.invalid
        child.invoice_kind = TaxInvoiceKind.dibatalkan
        child.invalid_reason = "Faktur sumber dibatalkan penjual"
        session.add(child)
    log_action(
        session,
        actor=current_user,
        action="document.cancel",
        entity="faktur_keluaran",
        entity_id=invoice.id,
        tenant_id=invoice.tenant_id,
        summary=f"Membatalkan Faktur {invoice.invoice_number}",
    )
    session.commit()
    session.refresh(invoice)
    return invoice_to_read(session, invoice)


@router.patch("/{invoice_id}/review", response_model=TaxInvoiceRead, dependencies=[_review_roles])
def review(
    invoice_id: int, data: TaxInvoiceReview, current_user: CurrentUser, session: SessionDep
) -> TaxInvoiceRead:
    invoice = _get_accessible_invoice(invoice_id, current_user, session)
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(invoice, field, value)
    session.add(invoice)
    log_action(
        session,
        actor=current_user,
        action="document.review",
        entity="faktur_keluaran",
        entity_id=invoice.id,
        tenant_id=invoice.tenant_id,
        summary=f"Menilai Faktur {invoice.invoice_number} (skor {invoice.score})",
    )
    session.commit()
    session.refresh(invoice)
    return invoice_to_read(session, invoice)


@router.post(
    "/{invoice_id}/lines",
    response_model=TaxInvoiceRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[_write_roles],
)
def add_line(
    invoice_id: int,
    data: TaxInvoiceLineCreate,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxInvoiceRead:
    invoice = _get_accessible_invoice(invoice_id, current_user, session)
    _require_draft(invoice, "ditambah detail transaksi")
    add_invoice_line_op(session, invoice, TaxInvoiceLine, data)
    return invoice_to_read(session, invoice)


@router.patch(
    "/{invoice_id}/lines/{line_id}", response_model=TaxInvoiceRead, dependencies=[_write_roles]
)
def update_line(
    invoice_id: int,
    line_id: int,
    data: TaxInvoiceLineUpdate,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxInvoiceRead:
    invoice = _get_accessible_invoice(invoice_id, current_user, session)
    _require_draft(invoice, "diubah detail transaksinya")
    update_invoice_line_op(session, invoice, TaxInvoiceLine, line_id, data)
    return invoice_to_read(session, invoice)


@router.delete(
    "/{invoice_id}/lines/{line_id}", response_model=TaxInvoiceRead, dependencies=[_write_roles]
)
def delete_line(
    invoice_id: int, line_id: int, current_user: CurrentUser, session: SessionDep
) -> TaxInvoiceRead:
    invoice = _get_accessible_invoice(invoice_id, current_user, session)
    _require_draft(invoice, "dihapus detail transaksinya")
    delete_invoice_line_op(session, invoice, TaxInvoiceLine, line_id)
    return invoice_to_read(session, invoice)
