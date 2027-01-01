"""Simulated e-Faktur Pajak Masukan routes.

Mirrors Pajak Keluaran but without NSFP generation — the invoice_number is
copied from the source keluaran (or a manual dummy). Kreditkan/Batal Kredit
toggles credit_status orthogonally to the draft/issued/invalid lifecycle.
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
    BuyerIdentityType,
    Role,
    TaxInputCreditStatus,
    TaxInputOrigin,
    TaxInvoiceKind,
    TaxInvoiceStatus,
)
from app.models.school_class import SchoolClass
from app.models.tax_input_invoice import TaxInputInvoice, TaxInputLine
from app.models.tax_invoice import TaxInvoice
from app.models.user import User
from app.schemas.tax_input_invoice import (
    DPP_OTHER_CODES,
    TaxInputBroadcastCreate,
    TaxInputBroadcastResult,
    TaxInputBulkCredit,
    TaxInputBulkCreditResult,
    TaxInputBulkDelete,
    TaxInputBulkDeleteResult,
    TaxInputBulkUncredit,
    TaxInputBulkUncreditDecision,
    TaxInputBulkUncreditDecisionResult,
    TaxInputBulkUncreditResult,
    TaxInputCancel,
    TaxInputCreate,
    TaxInputLineCreate,
    TaxInputLineRead,
    TaxInputLineUpdate,
    TaxInputListResponse,
    TaxInputRead,
    TaxInputReview,
    TaxInputSummary,
    TaxInputUpdate,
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
from app.services.faktur_masukan import (
    apply_source_header,
    build_input_line_from_source,
    list_source_lines,
)
from app.services.faktur_status import (
    StatusFaktur,
    masukan_status_condition,
    masukan_status_faktur,
)

LABEL = "Faktur Pajak Masukan"
MAX_EXPORT_ROWS = 5_000

_CSV_COLUMNS = (
    "Nomor Faktur",
    "Tanggal Faktur",
    "Masa Pajak",
    "Tahun",
    "Kode Transaksi",
    "Jenis Faktur",
    "Status",
    "Kredit",
    "NPWP Penjual",
    "Nama Penjual",
    "NPWP Pembeli / Identitas lainnya",
    "Nama Pembeli",
    "Harga Jual/DPP (Rp)",
    "DPP Nilai Lain (Rp)",
    "PPN (Rp)",
    "PPnBM (Rp)",
)

router = APIRouter(prefix="/faktur-masukan", tags=["faktur-masukan"])

_roles = Depends(require_roles(Role.superadmin, Role.admin, Role.guru, Role.siswa))
_write_roles = Depends(require_roles(Role.admin, Role.guru, Role.siswa))
_review_roles = Depends(require_roles(Role.admin, Role.guru))
_credit_roles = Depends(require_roles(Role.admin, Role.guru, Role.siswa))

# Re-exported helper aliases for existing callers (seed, tax_invoice_returns, tests).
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
    "build_input_line",
    "calculate_line",
    "can_read_input_invoice",
    "dpp_nilai_lain",
    "invoice_to_read",
    "line_to_read",
    "milli_to_quantity",
    "quantity_to_milli",
    "recalculate_input_invoice",
    "rollup_input_totals",
    "router",
]


def recalculate_input_invoice(session: Session, invoice: TaxInputInvoice) -> None:
    recalculate_invoice_lines(session, invoice, TaxInputLine)


def build_input_line(
    data: TaxInputLineCreate,
    *,
    invoice_id: int,
    line_order: int,
    forced_dpp_other: bool = False,
) -> TaxInputLine:
    return build_invoice_line(
        TaxInputLine,
        data,
        invoice_id=invoice_id,
        line_order=line_order,
        forced_dpp_other=forced_dpp_other,
    )


def rollup_input_totals(session: Session, invoice: TaxInputInvoice) -> None:
    rollup_totals(session, invoice, _input_lines(session, invoice.id))


def _generate_input_invoice_numbers(
    session: Session,
    *,
    tenant_id: int,
    tax_year: int,
    transaction_code: str,
    count: int,
) -> list[str]:
    yy = f"{tax_year % 100:02d}"
    session.execute(
        sa_text("SELECT pg_advisory_xact_lock(:key1, :key2)"),
        {"key1": tenant_id, "key2": 20_000_000 + tax_year},
    )
    used = session.exec(
        select(TaxInputInvoice.invoice_number).where(
            TaxInputInvoice.tenant_id == tenant_id,
            TaxInputInvoice.tax_year == tax_year,
            TaxInputInvoice.invoice_number.is_not(None),
            func.length(TaxInputInvoice.invoice_number) == 17,
        )
    ).all()
    serials = [int(n[-11:]) for n in used if n and n[-11:].isdigit()]
    start = max(serials, default=0) + 1
    return [f"{transaction_code}00{yy}{(start + idx):011d}" for idx in range(count)]


def can_read_input_invoice(session: Session, current_user: User, invoice: TaxInputInvoice) -> bool:
    return can_read_invoice_doc(session, current_user, invoice)


def can_read_keluaran_for_source(session: Session, current_user: User, source: TaxInvoice) -> bool:
    if current_user.role == Role.superadmin:
        return True
    if current_user.role == Role.admin:
        return source.tenant_id == current_user.tenant_id
    if current_user.role == Role.siswa:
        if source.tenant_id != current_user.tenant_id:
            return False
        if source.siswa_id == current_user.id:
            return True
        if source.class_id is not None:
            enrolled = session.exec(
                select(Enrollment).where(
                    Enrollment.class_id == source.class_id, Enrollment.siswa_id == current_user.id
                )
            ).first()
            return enrolled is not None
        return False
    if current_user.role == Role.guru and source.class_id is not None:
        school_class = session.get(SchoolClass, source.class_id)
        return school_class is not None and school_class.guru_id == current_user.id
    return source.tenant_id == current_user.tenant_id


def apply_access_filters(query, current_user: User):
    return apply_invoice_access_filters(query, TaxInputInvoice, current_user)


def _input_lines(session: Session, invoice_id: int | None) -> list[TaxInputLine]:
    return load_invoice_lines(session, TaxInputLine, invoice_id)


def line_to_read(line: TaxInputLine) -> TaxInputLineRead:
    return invoice_line_to_read(line, TaxInputLineRead)


def invoice_to_read(
    session: Session,
    invoice: TaxInputInvoice,
    siswa_name: str | None = None,
    lines: list[TaxInputLine] | None = None,
) -> TaxInputRead:
    resolved_lines = lines if lines is not None else _input_lines(session, invoice.id)
    return TaxInputRead.model_validate(
        {
            **invoice.model_dump(),
            "siswa_name": siswa_name,
            "status_faktur": masukan_status_faktur(invoice),
            "lines": [line_to_read(line) for line in resolved_lines],
        }
    )


def _get_accessible_input_invoice(
    invoice_id: int, current_user: CurrentUser, session: SessionDep
) -> TaxInputInvoice:
    invoice = session.get(TaxInputInvoice, invoice_id)
    if invoice is None or not can_read_input_invoice(session, current_user, invoice):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"{LABEL} tidak ditemukan")
    return invoice


def _require_draft(invoice: TaxInputInvoice, action: str) -> None:
    require_draft(invoice, LABEL, action)


def _require_not_credited_for_mutation(invoice: TaxInputInvoice) -> None:
    if invoice.credit_status == TaxInputCreditStatus.credited:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{LABEL} yang sudah dikreditkan tidak dapat diubah/dihapus",
        )


def _check_credit_permission(
    session: Session, invoice: TaxInputInvoice, current_user: User
) -> None:
    if current_user.role == Role.guru:
        if invoice.class_id is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Guru hanya dapat mengkreditkan faktur kelas yang diajar",
            )
        school_class = session.get(SchoolClass, invoice.class_id)
        if school_class is None or school_class.guru_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bukan kelas Anda")
        return
    if current_user.role == Role.siswa and invoice.siswa_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tidak dapat mengkreditkan milik orang lain",
        )
    if current_user.role == Role.admin and invoice.tenant_id != current_user.tenant_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Akses tenant ditolak")


def _run_bulk_op(
    session: Session,
    current_user: User,
    ids: list[int],
    result: object,
    counter_field: str,
    op,
    *,
    integrity_msg: str,
):
    for invoice_id in ids:
        try:
            invoice = session.get(TaxInputInvoice, invoice_id)
            if invoice is None or not can_read_input_invoice(session, current_user, invoice):
                result.skipped += 1
                result.errors.append(f"#{invoice_id}: {LABEL} tidak ditemukan")
                continue
            err = op(session, invoice, current_user)
            if err is not None:
                result.skipped += 1
                result.errors.append(f"#{invoice_id}: {err}")
                continue
            session.commit()
            setattr(result, counter_field, getattr(result, counter_field) + 1)
        except HTTPException as he:
            session.rollback()
            result.skipped += 1
            result.errors.append(f"#{invoice_id}: {he.detail}")
        except IntegrityError:
            session.rollback()
            result.skipped += 1
            result.errors.append(f"#{invoice_id}: {integrity_msg}")
    return result


def _input_conditions(
    *,
    status: TaxInvoiceStatus | None = None,
    status_faktur: list[StatusFaktur] | None = None,
    credit_status: TaxInputCreditStatus | None = None,
    tenant_id: int | None = None,
    class_id: int | None = None,
    siswa_id: int | None = None,
    tax_year: int | None = None,
    tax_month: int | None = None,
    transaction_code: str | None = None,
    seller_name: str | None = None,
    buyer_name: str | None = None,
    invoice_number: str | None = None,
    origin: TaxInputOrigin | None = None,
    q: str | None = None,
    current_user: User,
) -> list:
    conditions = []
    if status is not None:
        conditions.append(TaxInputInvoice.status == status)
    if status_faktur:
        conditions.append(masukan_status_condition(TaxInputInvoice, status_faktur))
    if credit_status is not None:
        conditions.append(TaxInputInvoice.credit_status == credit_status)
    if origin is not None:
        conditions.append(TaxInputInvoice.origin == origin)
    if tax_year is not None:
        conditions.append(TaxInputInvoice.tax_year == tax_year)
    if tax_month is not None:
        conditions.append(TaxInputInvoice.tax_month == tax_month)
    if transaction_code is not None:
        conditions.append(TaxInputInvoice.transaction_code == transaction_code)
    if seller_name:
        conditions.append(
            TaxInputInvoice.seller_name.ilike(f"%{escape_like(seller_name)}%", escape="\\")
        )
    if buyer_name:
        conditions.append(
            TaxInputInvoice.buyer_name.ilike(f"%{escape_like(buyer_name)}%", escape="\\")
        )
    if invoice_number:
        conditions.append(
            TaxInputInvoice.invoice_number.ilike(f"%{escape_like(invoice_number)}%", escape="\\")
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
                TaxInputInvoice.seller_name.ilike(pattern, escape="\\"),
                TaxInputInvoice.invoice_number.ilike(pattern, escape="\\"),
                TaxInputInvoice.reference.ilike(pattern, escape="\\"),
                TaxInputInvoice.siswa_id.in_(siswa_matches),
            )
        )
    if current_user.role == Role.superadmin and tenant_id is not None:
        conditions.append(TaxInputInvoice.tenant_id == tenant_id)
    if class_id is not None:
        conditions.append(TaxInputInvoice.class_id == class_id)
    if siswa_id is not None and current_user.role != Role.siswa:
        conditions.append(TaxInputInvoice.siswa_id == siswa_id)
    return conditions


# --- endpoints ----------------------------------------------------------------


@router.get("", response_model=TaxInputListResponse, dependencies=[_roles])
def list_input_invoices(
    current_user: CurrentUser,
    session: SessionDep,
    status_filter: Annotated[TaxInvoiceStatus | None, Query(alias="status")] = None,
    status_faktur: Annotated[list[StatusFaktur] | None, Query()] = None,
    credit_status: TaxInputCreditStatus | None = None,
    tenant_id: int | None = None,
    class_id: int | None = None,
    siswa_id: int | None = None,
    tax_year: Annotated[int | None, Query(ge=2020, le=2100)] = None,
    tax_month: Annotated[int | None, Query(ge=1, le=12)] = None,
    transaction_code: Annotated[str | None, Query(pattern=r"^(0[1-9]|10)$")] = None,
    seller_name: str | None = None,
    buyer_name: str | None = None,
    invoice_number: str | None = None,
    origin: TaxInputOrigin | None = None,
    q: str | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> TaxInputListResponse:
    conditions = _input_conditions(
        status=status_filter,
        status_faktur=status_faktur,
        credit_status=credit_status,
        tenant_id=tenant_id,
        class_id=class_id,
        siswa_id=siswa_id,
        tax_year=tax_year,
        tax_month=tax_month,
        transaction_code=transaction_code,
        seller_name=seller_name,
        buyer_name=buyer_name,
        invoice_number=invoice_number,
        origin=origin,
        q=q,
        current_user=current_user,
    )

    total = session.exec(
        apply_access_filters(
            select(func.count()).select_from(TaxInputInvoice).where(*conditions), current_user
        )
    ).one()
    items = session.exec(
        apply_access_filters(
            select(TaxInputInvoice)
            .where(*conditions)
            .order_by(TaxInputInvoice.id.desc())
            .offset((page - 1) * size)
            .limit(size),
            current_user,
        )
    ).all()
    siswa_names = batch_siswa_names(session, items)
    lines_by_invoice = batch_invoice_lines(session, TaxInputLine, [i.id for i in items])
    return TaxInputListResponse(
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


@router.get("/summary", response_model=TaxInputSummary, dependencies=[_roles])
def input_summary(current_user: CurrentUser, session: SessionDep) -> TaxInputSummary:
    status_counts = dict(
        session.exec(
            apply_access_filters(
                select(TaxInputInvoice.status, func.count())
                .select_from(TaxInputInvoice)
                .group_by(TaxInputInvoice.status),
                current_user,
            )
        ).all()
    )
    credit_counts = dict(
        session.exec(
            apply_access_filters(
                select(TaxInputInvoice.credit_status, func.count())
                .select_from(TaxInputInvoice)
                .where(TaxInputInvoice.status != TaxInvoiceStatus.invalid)
                .group_by(TaxInputInvoice.credit_status),
                current_user,
            )
        ).all()
    )
    return TaxInputSummary(
        draft=status_counts.get(TaxInvoiceStatus.draft, 0),
        credited=credit_counts.get(TaxInputCreditStatus.credited, 0),
        not_credited=credit_counts.get(TaxInputCreditStatus.not_credited, 0),
        uncredited=credit_counts.get(TaxInputCreditStatus.uncredited, 0),
        invalid=status_counts.get(TaxInvoiceStatus.invalid, 0),
        total=sum(status_counts.values()),
    )


@router.get("/export-csv", dependencies=[_roles])
def export_csv(
    current_user: CurrentUser,
    session: SessionDep,
    status_filter: Annotated[TaxInvoiceStatus | None, Query(alias="status")] = None,
    credit_status: TaxInputCreditStatus | None = None,
    tenant_id: int | None = None,
    class_id: int | None = None,
    siswa_id: int | None = None,
    tax_year: Annotated[int | None, Query(ge=2020, le=2100)] = None,
    tax_month: Annotated[int | None, Query(ge=1, le=12)] = None,
    transaction_code: Annotated[str | None, Query(pattern=r"^(0[1-9]|10)$")] = None,
    seller_name: str | None = None,
    buyer_name: str | None = None,
    invoice_number: str | None = None,
) -> Response:
    conditions = _input_conditions(
        status=status_filter,
        credit_status=credit_status,
        tenant_id=tenant_id,
        class_id=class_id,
        siswa_id=siswa_id,
        tax_year=tax_year,
        tax_month=tax_month,
        transaction_code=transaction_code,
        seller_name=seller_name,
        buyer_name=buyer_name,
        invoice_number=invoice_number,
        current_user=current_user,
    )
    total = session.exec(
        apply_access_filters(
            select(func.count()).select_from(TaxInputInvoice).where(*conditions), current_user
        )
    ).one()
    if total > MAX_EXPORT_ROWS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Terlalu banyak data untuk ekspor. Persempit filter masa pajak atau status.",
        )
    invoices = session.exec(
        apply_access_filters(
            select(TaxInputInvoice).where(*conditions).order_by(TaxInputInvoice.id).limit(MAX_EXPORT_ROWS),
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
            inv.credit_status.value,
            sanitize_csv_value(inv.seller_npwp or ""),
            sanitize_csv_value(inv.seller_name or ""),
            sanitize_csv_value(inv.buyer_identity_number),
            sanitize_csv_value(inv.buyer_name),
            inv.total_dpp,
            inv.total_dpp_other,
            inv.total_ppn,
            inv.total_ppnbm,
        ]
        for inv in invoices
    ]
    return render_csv_response(_CSV_COLUMNS, rows, "faktur_masukan_export.csv")


@router.post(
    "",
    response_model=TaxInputRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[_write_roles],
)
def create_input_invoice(
    data: TaxInputCreate, current_user: CurrentUser, session: SessionDep
) -> TaxInputRead:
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

    source: TaxInvoice | None = None
    if data.source_invoice_id is not None:
        source = session.get(TaxInvoice, data.source_invoice_id)
        if source is None or not can_read_keluaran_for_source(session, current_user, source):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Faktur sumber tidak ditemukan"
            )
        if source.tenant_id != tenant_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="Sumber beda tenant tidak dapat dipakai"
            )
        if source.status != TaxInvoiceStatus.issued:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Hanya faktur sumber terbit yang dapat dikreditkan",
            )

    payload = data.model_dump(exclude={"class_id", "siswa_id", "lines", "source_invoice_id"})
    invoice = TaxInputInvoice(
        **payload,
        tenant_id=tenant_id,
        class_id=class_id,
        siswa_id=siswa_id,
        created_by_id=current_user.id,
        source_invoice_id=data.source_invoice_id,
        origin=TaxInputOrigin.manual,
    )
    if source is not None:
        apply_source_header(invoice, source, payload)
    session.add(invoice)
    session.flush()

    if data.source_invoice_id is not None and not data.lines:
        for order, sline in enumerate(list_source_lines(session, source.id)):
            session.add(build_input_line_from_source(sline, invoice_id=invoice.id, line_order=order))
        session.flush()
        recalculate_input_invoice(session, invoice)
    else:
        forced = data.transaction_code in DPP_OTHER_CODES
        for order, line_data in enumerate(data.lines):
            session.add(
                build_input_line(
                    line_data,
                    invoice_id=invoice.id,
                    line_order=order,
                    forced_dpp_other=forced,
                )
            )
        session.flush()
        rollup_input_totals(session, invoice)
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


@router.post(
    "/broadcast",
    response_model=TaxInputBroadcastResult,
    status_code=status.HTTP_201_CREATED,
    dependencies=[_review_roles],
)
def broadcast_input_invoice(
    data: TaxInputBroadcastCreate, current_user: CurrentUser, session: SessionDep
) -> TaxInputBroadcastResult:
    school_class = session.get(SchoolClass, data.class_id)
    if school_class is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Kelas tidak ditemukan")
    if current_user.role == Role.guru and school_class.guru_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Bukan kelas Anda")
    if current_user.role == Role.admin and school_class.tenant_id != current_user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Akses lintas tenant ditolak"
        )

    reject_pengganti(data.invoice_kind)
    validate_tax_period(data.invoice_date, data.tax_month, data.tax_year)

    students = list(
        session.exec(
            select(User)
            .join(Enrollment, Enrollment.siswa_id == User.id)
            .where(
                Enrollment.class_id == school_class.id,
                User.role == Role.siswa,
                User.is_active.is_(True),
            )
            .order_by(User.id)
        ).all()
    )
    if not students:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Belum ada siswa aktif yang terdaftar pada kelas ini",
        )

    numbers = _generate_input_invoice_numbers(
        session,
        tenant_id=school_class.tenant_id,
        tax_year=data.tax_year,
        transaction_code=data.transaction_code,
        count=len(students),
    )
    now = datetime.now(UTC)
    forced = data.transaction_code in DPP_OTHER_CODES
    created_ids: list[int] = []

    for student, inv_number in zip(students, numbers, strict=True):
        raw_digits = "".join(ch for ch in (student.username or "") if ch.isdigit())
        buyer_npwp = raw_digits.zfill(16)[-16:] if raw_digits else f"{student.id:016d}"
        inv = TaxInputInvoice(
            tenant_id=school_class.tenant_id,
            class_id=school_class.id,
            siswa_id=student.id,
            created_by_id=current_user.id,
            status=TaxInvoiceStatus.issued,
            invoice_number=inv_number,
            issued_at=now,
            electronic_signature_status="signed",
            credit_status=TaxInputCreditStatus.not_credited,
            origin=TaxInputOrigin.prepopulated,
            is_advance_payment=data.is_advance_payment,
            is_settlement=data.is_settlement,
            transaction_code=data.transaction_code,
            invoice_date=data.invoice_date,
            invoice_kind=data.invoice_kind,
            tax_month=data.tax_month,
            tax_year=data.tax_year,
            reference=data.reference,
            seller_npwp=data.seller_npwp,
            seller_name=data.seller_name,
            seller_address=data.seller_address,
            seller_idtku=data.seller_idtku or "000000",
            buyer_identity_type=BuyerIdentityType.npwp,
            buyer_identity_number=buyer_npwp,
            buyer_country="ID",
            buyer_name=student.full_name,
            buyer_idtku="000000",
            buyer_email=student.email,
        )
        session.add(inv)
        session.flush()
        for order, line_data in enumerate(data.lines):
            session.add(
                build_input_line(
                    line_data,
                    invoice_id=inv.id,
                    line_order=order,
                    forced_dpp_other=forced,
                )
            )
        session.flush()
        rollup_input_totals(session, inv)
        created_ids.append(inv.id)

    log_action(
        session,
        actor=current_user,
        action="faktur_masukan.broadcast",
        entity="faktur_masukan",
        entity_id=school_class.id,
        tenant_id=school_class.tenant_id,
        summary=(
            f"Mengirim Pajak Masukan dari {data.seller_name} "
            f"ke {len(created_ids)} siswa kelas {school_class.name}"
        ),
    )
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Terjadi benturan nomor faktur, silakan coba lagi",
        ) from exc
    return TaxInputBroadcastResult(
        sent=len(created_ids),
        class_id=school_class.id,
        invoice_ids=created_ids,
    )


@router.post("/bulk-credit", response_model=TaxInputBulkCreditResult, dependencies=[_credit_roles])
def bulk_credit(
    data: TaxInputBulkCredit, current_user: CurrentUser, session: SessionDep
) -> TaxInputBulkCreditResult:
    def _op(sess, invoice, user):
        if invoice.status == TaxInvoiceStatus.invalid:
            return "tidak dapat dikreditkan, status tidak valid"
        if invoice.credit_status == TaxInputCreditStatus.credited:
            return "sudah dikreditkan"
        _check_credit_permission(sess, invoice, user)
        invoice.credit_status = TaxInputCreditStatus.credited
        invoice.credited_at = datetime.now(UTC)
        sess.add(invoice)
        return None

    return _run_bulk_op(
        session,
        current_user,
        data.ids,
        TaxInputBulkCreditResult(),
        "credited",
        _op,
        integrity_msg="gagal kredit, coba lagi",
    )


@router.post("/bulk-uncredit", response_model=TaxInputBulkUncreditResult, dependencies=[_credit_roles])
def bulk_uncredit(
    data: TaxInputBulkUncredit, current_user: CurrentUser, session: SessionDep
) -> TaxInputBulkUncreditResult:
    def _op(sess, invoice, user):
        if invoice.credit_status != TaxInputCreditStatus.credited:
            return "belum dikreditkan"
        _check_credit_permission(sess, invoice, user)
        invoice.credit_status = TaxInputCreditStatus.not_credited
        invoice.credited_at = None
        sess.add(invoice)
        return None

    return _run_bulk_op(
        session,
        current_user,
        data.ids,
        TaxInputBulkUncreditResult(),
        "uncredited",
        _op,
        integrity_msg="gagal batal kredit, coba lagi",
    )


@router.post("/bulk-delete", response_model=TaxInputBulkDeleteResult, dependencies=[_write_roles])
def bulk_delete(
    data: TaxInputBulkDelete, current_user: CurrentUser, session: SessionDep
) -> TaxInputBulkDeleteResult:
    def _op(sess, invoice, _user):
        if invoice.status != TaxInvoiceStatus.draft:
            return "hanya draft yang dapat dihapus"
        if invoice.credit_status == TaxInputCreditStatus.credited:
            return "sudah dikreditkan tidak dapat dihapus"
        sess.delete(invoice)
        return None

    return _run_bulk_op(
        session,
        current_user,
        data.ids,
        TaxInputBulkDeleteResult(),
        "deleted",
        _op,
        integrity_msg="gagal hapus, coba lagi",
    )


@router.get("/{invoice_id}", response_model=TaxInputRead, dependencies=[_roles])
def get_input_invoice(
    invoice_id: int, current_user: CurrentUser, session: SessionDep
) -> TaxInputRead:
    return invoice_to_read(session, _get_accessible_input_invoice(invoice_id, current_user, session))


@router.get("/{invoice_id}/pdf", dependencies=[_roles])
def download_invoice_pdf(
    invoice_id: int, current_user: CurrentUser, session: SessionDep
) -> Response:
    invoice = _get_accessible_input_invoice(invoice_id, current_user, session)
    return render_invoice_pdf_response(session, invoice, TaxInputLine, LABEL)


@router.patch("/{invoice_id}", response_model=TaxInputRead, dependencies=[_write_roles])
def update_input_invoice(
    invoice_id: int, data: TaxInputUpdate, current_user: CurrentUser, session: SessionDep
) -> TaxInputRead:
    invoice = _get_accessible_input_invoice(invoice_id, current_user, session)
    _require_draft(invoice, "diubah")
    _require_not_credited_for_mutation(invoice)

    payload = data.model_dump(exclude_unset=True)
    lines = payload.pop("lines", None)
    old_transaction_code = invoice.transaction_code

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

    reject_pengganti(invoice.invoice_kind)
    validate_tax_period(invoice.invoice_date, invoice.tax_month, invoice.tax_year)
    validate_identity(
        invoice.buyer_identity_type, invoice.buyer_identity_number, invoice.buyer_document_number
    )

    if (
        old_transaction_code in DPP_OTHER_CODES
        and invoice.transaction_code not in DPP_OTHER_CODES
        and lines is None
    ):
        for existing in _input_lines(session, invoice.id):
            existing.use_dpp_other = False
            session.add(existing)
        session.flush()

    if lines is not None:
        replace_invoice_lines(
            session, invoice, TaxInputLine, [TaxInputLineCreate.model_validate(x) for x in lines]
        )
        rollup_input_totals(session, invoice)
    else:
        recalculate_input_invoice(session, invoice)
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
def delete_input_invoice(invoice_id: int, current_user: CurrentUser, session: SessionDep) -> None:
    invoice = _get_accessible_input_invoice(invoice_id, current_user, session)
    _require_draft(invoice, "dihapus")
    _require_not_credited_for_mutation(invoice)
    session.delete(invoice)
    session.commit()


@router.post("/{invoice_id}/credit", response_model=TaxInputRead, dependencies=[_credit_roles])
def credit(invoice_id: int, current_user: CurrentUser, session: SessionDep) -> TaxInputRead:
    invoice = _get_accessible_input_invoice(invoice_id, current_user, session)
    if invoice.status == TaxInvoiceStatus.invalid:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{LABEL} tidak valid tidak dapat dikreditkan",
        )
    if invoice.credit_status == TaxInputCreditStatus.credited:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=f"{LABEL} sudah dikreditkan"
        )
    _check_credit_permission(session, invoice, current_user)
    invoice.credit_status = TaxInputCreditStatus.credited
    invoice.credited_at = datetime.now(UTC)
    session.add(invoice)
    log_action(
        session,
        actor=current_user,
        action="document.credit",
        entity="faktur_masukan",
        entity_id=invoice.id,
        tenant_id=invoice.tenant_id,
        summary=f"Mengkreditkan Faktur {invoice.invoice_number} dari {invoice.seller_name}",
    )
    session.commit()
    session.refresh(invoice)
    return invoice_to_read(session, invoice)


def _do_tidak_kreditkan(
    session: Session, invoice: TaxInputInvoice, current_user: User
) -> TaxInputInvoice:
    if invoice.status == TaxInvoiceStatus.invalid:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{LABEL} tidak valid tidak dapat diputuskan",
        )
    if invoice.credit_status == TaxInputCreditStatus.credited:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{LABEL} sudah dikreditkan, batalkan kredit dulu",
        )
    if invoice.credit_status == TaxInputCreditStatus.uncredited:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{LABEL} sudah berstatus tidak dikreditkan",
        )
    _check_credit_permission(session, invoice, current_user)
    invoice.credit_status = TaxInputCreditStatus.uncredited
    invoice.credited_at = None
    session.add(invoice)
    log_action(
        session,
        actor=current_user,
        action="document.uncredit",
        entity="faktur_masukan",
        entity_id=invoice.id,
        tenant_id=invoice.tenant_id,
        summary=f"Tidak mengkreditkan Faktur {invoice.invoice_number} dari {invoice.seller_name}",
    )
    return invoice


def _do_kembali_approved(
    session: Session, invoice: TaxInputInvoice, current_user: User
) -> TaxInputInvoice:
    if invoice.credit_status != TaxInputCreditStatus.uncredited:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{LABEL} tidak dalam status tidak dikreditkan",
        )
    _check_credit_permission(session, invoice, current_user)
    invoice.credit_status = TaxInputCreditStatus.not_credited
    invoice.credited_at = None
    session.add(invoice)
    log_action(
        session,
        actor=current_user,
        action="document.uncredit",
        entity="faktur_masukan",
        entity_id=invoice.id,
        tenant_id=invoice.tenant_id,
        summary=f"Mengembalikan Faktur {invoice.invoice_number} ke status Approved",
    )
    return invoice


@router.post("/{invoice_id}/tidak-kreditkan", response_model=TaxInputRead, dependencies=[_credit_roles])
def tidak_kreditkan(invoice_id: int, current_user: CurrentUser, session: SessionDep) -> TaxInputRead:
    invoice = _get_accessible_input_invoice(invoice_id, current_user, session)
    _do_tidak_kreditkan(session, invoice, current_user)
    session.commit()
    session.refresh(invoice)
    return invoice_to_read(session, invoice)


@router.post("/{invoice_id}/kembali-approved", response_model=TaxInputRead, dependencies=[_credit_roles])
def kembali_approved(invoice_id: int, current_user: CurrentUser, session: SessionDep) -> TaxInputRead:
    invoice = _get_accessible_input_invoice(invoice_id, current_user, session)
    _do_kembali_approved(session, invoice, current_user)
    session.commit()
    session.refresh(invoice)
    return invoice_to_read(session, invoice)


@router.post(
    "/bulk-tidak-kreditkan",
    response_model=TaxInputBulkUncreditDecisionResult,
    dependencies=[_credit_roles],
)
def bulk_tidak_kreditkan(
    data: TaxInputBulkUncreditDecision, current_user: CurrentUser, session: SessionDep
) -> TaxInputBulkUncreditDecisionResult:
    return _run_bulk_op(
        session,
        current_user,
        data.ids,
        TaxInputBulkUncreditDecisionResult(),
        "updated",
        lambda s, inv, u: _do_tidak_kreditkan(s, inv, u) and None,
        integrity_msg="gagal memproses, coba lagi",
    )


@router.post(
    "/bulk-kembali-approved",
    response_model=TaxInputBulkUncreditDecisionResult,
    dependencies=[_credit_roles],
)
def bulk_kembali_approved(
    data: TaxInputBulkUncreditDecision, current_user: CurrentUser, session: SessionDep
) -> TaxInputBulkUncreditDecisionResult:
    return _run_bulk_op(
        session,
        current_user,
        data.ids,
        TaxInputBulkUncreditDecisionResult(),
        "updated",
        lambda s, inv, u: _do_kembali_approved(s, inv, u) and None,
        integrity_msg="gagal memproses, coba lagi",
    )


@router.post("/{invoice_id}/uncredit", response_model=TaxInputRead, dependencies=[_credit_roles])
def uncredit(invoice_id: int, current_user: CurrentUser, session: SessionDep) -> TaxInputRead:
    invoice = _get_accessible_input_invoice(invoice_id, current_user, session)
    if invoice.credit_status != TaxInputCreditStatus.credited:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=f"{LABEL} belum dikreditkan"
        )
    _check_credit_permission(session, invoice, current_user)
    invoice.credit_status = TaxInputCreditStatus.not_credited
    invoice.credited_at = None
    session.add(invoice)
    log_action(
        session,
        actor=current_user,
        action="document.uncredit",
        entity="faktur_masukan",
        entity_id=invoice.id,
        tenant_id=invoice.tenant_id,
        summary=f"Batal kredit Faktur {invoice.invoice_number} dari {invoice.seller_name}",
    )
    session.commit()
    session.refresh(invoice)
    return invoice_to_read(session, invoice)


@router.post(
    "/{invoice_id}/cancel",
    response_model=TaxInputRead,
    dependencies=[Depends(require_roles(Role.admin))],
)
def cancel(
    invoice_id: int, data: TaxInputCancel, current_user: CurrentUser, session: SessionDep
) -> TaxInputRead:
    invoice = _get_accessible_input_invoice(invoice_id, current_user, session)
    if invoice.status == TaxInvoiceStatus.invalid:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=f"{LABEL} sudah tidak valid"
        )
    invoice.status = TaxInvoiceStatus.invalid
    invoice.invoice_kind = TaxInvoiceKind.dibatalkan
    invoice.invalid_reason = data.reason or "Dibatalkan"
    session.add(invoice)
    session.commit()
    session.refresh(invoice)
    return invoice_to_read(session, invoice)


@router.patch("/{invoice_id}/review", response_model=TaxInputRead, dependencies=[_review_roles])
def review(
    invoice_id: int, data: TaxInputReview, current_user: CurrentUser, session: SessionDep
) -> TaxInputRead:
    invoice = _get_accessible_input_invoice(invoice_id, current_user, session)
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(invoice, field, value)
    session.add(invoice)
    session.commit()
    session.refresh(invoice)
    return invoice_to_read(session, invoice)


@router.post(
    "/{invoice_id}/lines",
    response_model=TaxInputRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[_write_roles],
)
def add_line(
    invoice_id: int,
    data: TaxInputLineCreate,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxInputRead:
    invoice = _get_accessible_invoice_for_line(invoice_id, current_user, session)
    add_invoice_line_op(session, invoice, TaxInputLine, data)
    return invoice_to_read(session, invoice)


def _get_accessible_invoice_for_line(
    invoice_id: int, current_user: CurrentUser, session: SessionDep
) -> TaxInputInvoice:
    invoice = _get_accessible_input_invoice(invoice_id, current_user, session)
    _require_draft(invoice, "diubah detail transaksinya")
    _require_not_credited_for_mutation(invoice)
    return invoice


@router.patch(
    "/{invoice_id}/lines/{line_id}", response_model=TaxInputRead, dependencies=[_write_roles]
)
def update_line(
    invoice_id: int,
    line_id: int,
    data: TaxInputLineUpdate,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxInputRead:
    invoice = _get_accessible_invoice_for_line(invoice_id, current_user, session)
    update_invoice_line_op(session, invoice, TaxInputLine, line_id, data)
    return invoice_to_read(session, invoice)


@router.delete(
    "/{invoice_id}/lines/{line_id}", response_model=TaxInputRead, dependencies=[_write_roles]
)
def delete_line(
    invoice_id: int, line_id: int, current_user: CurrentUser, session: SessionDep
) -> TaxInputRead:
    invoice = _get_accessible_invoice_for_line(invoice_id, current_user, session)
    delete_invoice_line_op(session, invoice, TaxInputLine, line_id)
    return invoice_to_read(session, invoice)
