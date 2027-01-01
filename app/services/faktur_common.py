"""Shared engine, validation, batch loading, and CRUD helpers for e-Faktur routers."""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from collections.abc import Sequence
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from fastapi import HTTPException, Response, status
from sqlmodel import Session, select

from app.core.helpers import escape_like, sanitize_csv_value
from app.core.money import apply_basis_points, basis_points_to_percent, percent_to_basis_points
from app.models.enums import BuyerIdentityType, Role, TaxInvoiceKind, TaxInvoiceStatus
from app.models.school_class import SchoolClass
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.tax_invoice_common import DPP_OTHER_CODES

#: DPP Nilai Lain is 11/12 of the selling price (PMK 131/2024), so a 12% rate
#: over that base yields the same 11% effective PPN.
DPP_OTHER_NUMERATOR = Decimal("11")
DPP_OTHER_DENOMINATOR = Decimal("12")

__all__ = [
    "DPP_OTHER_CODES",
    "DPP_OTHER_DENOMINATOR",
    "DPP_OTHER_NUMERATOR",
    "add_invoice_line_op",
    "apply_invoice_access_filters",
    "batch_invoice_lines",
    "batch_siswa_names",
    "build_invoice_line",
    "calculate_line",
    "can_read_invoice_doc",
    "delete_invoice_line_op",
    "dpp_nilai_lain",
    "escape_like",
    "invoice_line_to_read",
    "load_invoice_lines",
    "milli_to_quantity",
    "quantity_to_milli",
    "recalculate_invoice_lines",
    "reject_pengganti",
    "render_csv_response",
    "render_invoice_pdf_response",
    "replace_invoice_lines",
    "require_draft",
    "rollup_totals",
    "sanitize_csv_value",
    "update_invoice_line_op",
    "validate_identity",
    "validate_tax_period",
]


def quantity_to_milli(quantity: Decimal) -> int:
    value = quantity * Decimal("1000")
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def milli_to_quantity(quantity_milli: int) -> float:
    return float((Decimal(quantity_milli) / Decimal("1000")).quantize(Decimal("0.001")))


def dpp_nilai_lain(dpp: int) -> int:
    value = Decimal(dpp) * DPP_OTHER_NUMERATOR / DPP_OTHER_DENOMINATOR
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def calculate_line(line: Any) -> None:
    """Fill a faktur line's derived amounts in place from its inputs."""
    total = Decimal(line.unit_price) * Decimal(line.quantity_milli) / Decimal("1000")
    line.total_price = int(total.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    line.dpp = max(line.total_price - line.discount, 0)

    if line.use_dpp_other:
        line.dpp_other = dpp_nilai_lain(line.dpp)
        line.ppn = apply_basis_points(line.dpp_other, line.ppn_rate_basis_points)
    else:
        line.dpp_other = 0
        line.ppn = apply_basis_points(line.dpp, line.ppn_rate_basis_points)

    line.ppnbm = apply_basis_points(line.dpp, line.ppnbm_rate_basis_points)


def load_invoice_lines(session: Session, line_model: type, invoice_id: int | None) -> list:
    if invoice_id is None:
        return []
    return list(
        session.exec(
            select(line_model)
            .where(line_model.invoice_id == invoice_id)
            .order_by(line_model.line_order, line_model.id)
        ).all()
    )


def batch_invoice_lines(
    session: Session, line_model: type, invoice_ids: Sequence[int | None]
) -> dict[int, list]:
    ids = [iid for iid in invoice_ids if iid is not None]
    if not ids:
        return {}
    grouped: dict[int, list] = defaultdict(list)
    rows = session.exec(
        select(line_model)
        .where(line_model.invoice_id.in_(ids))
        .order_by(line_model.invoice_id, line_model.line_order, line_model.id)
    ).all()
    for row in rows:
        grouped[row.invoice_id].append(row)
    return grouped


def batch_siswa_names(session: Session, items: Sequence[Any]) -> dict[int, str]:
    siswa_ids = {item.siswa_id for item in items if item.siswa_id is not None}
    if not siswa_ids:
        return {}
    return dict(
        session.exec(select(User.id, User.full_name).where(User.id.in_(siswa_ids))).all()
    )


def rollup_totals(session: Session, invoice: Any, lines: Sequence[Any]) -> None:
    """Sum stored line amounts into the invoice header without overwriting manual values."""
    invoice.total_price = sum(line.total_price for line in lines)
    invoice.total_discount = sum(line.discount for line in lines)
    invoice.total_dpp = sum(line.dpp for line in lines)
    invoice.total_dpp_other = sum(line.dpp_other for line in lines)
    invoice.total_ppn = sum(line.ppn for line in lines)
    invoice.total_ppnbm = sum(line.ppnbm for line in lines)
    session.add(invoice)


def recalculate_invoice_lines(session: Session, invoice: Any, line_model: type) -> None:
    """Recompute every line and roll the results up into the header totals."""
    lines = load_invoice_lines(session, line_model, invoice.id)
    forced = invoice.transaction_code in DPP_OTHER_CODES
    for line in lines:
        if forced:
            line.use_dpp_other = True
        calculate_line(line)
        session.add(line)
    rollup_totals(session, invoice, lines)


def build_invoice_line(
    line_model: type,
    data: Any,
    *,
    invoice_id: int,
    line_order: int,
    forced_dpp_other: bool = False,
) -> Any:
    quantity_milli = quantity_to_milli(data.quantity)
    total = Decimal(data.unit_price) * Decimal(quantity_milli) / Decimal("1000")
    total_price = int(total.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    dpp = data.dpp if data.dpp is not None else max(total_price - data.discount, 0)
    use_dpp_other = True if forced_dpp_other else data.use_dpp_other
    if data.dpp_other is not None:
        dpp_other = data.dpp_other if use_dpp_other else 0
    else:
        dpp_other = dpp_nilai_lain(dpp) if use_dpp_other else 0
    ppn_bp = percent_to_basis_points(data.ppn_rate_percent)
    ppnbm_bp = percent_to_basis_points(data.ppnbm_rate_percent)
    ppn = (
        data.ppn
        if data.ppn is not None
        else apply_basis_points(dpp_other if use_dpp_other else dpp, ppn_bp)
    )
    ppnbm = data.ppnbm if data.ppnbm is not None else apply_basis_points(dpp, ppnbm_bp)
    return line_model(
        invoice_id=invoice_id,
        line_order=line_order,
        line_type=data.line_type,
        item_code=data.item_code,
        item_name=data.item_name,
        unit=data.unit,
        unit_price=data.unit_price,
        quantity_milli=quantity_milli,
        total_price=total_price,
        discount=data.discount,
        dpp=dpp,
        use_dpp_other=use_dpp_other,
        dpp_other=dpp_other,
        ppn_rate_basis_points=ppn_bp,
        ppn=ppn,
        ppnbm_rate_basis_points=ppnbm_bp,
        ppnbm=ppnbm,
    )


def invoice_line_to_read(line: Any, read_model: type) -> Any:
    return read_model.model_validate(
        {
            **line.model_dump(),
            "quantity": milli_to_quantity(line.quantity_milli),
            "ppn_rate_percent": basis_points_to_percent(line.ppn_rate_basis_points),
            "ppnbm_rate_percent": basis_points_to_percent(line.ppnbm_rate_basis_points),
        }
    )


def replace_invoice_lines(
    session: Session, invoice: Any, line_model: type, lines: Sequence[Any]
) -> None:
    for existing in load_invoice_lines(session, line_model, invoice.id):
        session.delete(existing)
    session.flush()
    forced = invoice.transaction_code in DPP_OTHER_CODES
    for order, line_data in enumerate(lines):
        session.add(
            build_invoice_line(
                line_model,
                line_data,
                invoice_id=invoice.id,
                line_order=order,
                forced_dpp_other=forced,
            )
        )
    session.flush()


def can_read_invoice_doc(session: Session, current_user: User, invoice: Any) -> bool:
    if current_user.role == Role.superadmin:
        return True
    if current_user.role == Role.admin:
        return invoice.tenant_id == current_user.tenant_id
    if current_user.role == Role.siswa:
        return invoice.siswa_id == current_user.id
    if current_user.role == Role.guru and invoice.class_id is not None:
        school_class = session.get(SchoolClass, invoice.class_id)
        return school_class is not None and school_class.guru_id == current_user.id
    return False


def apply_invoice_access_filters(query: Any, model: type, current_user: User) -> Any:
    if current_user.role == Role.superadmin:
        return query
    if current_user.role == Role.admin:
        return query.where(model.tenant_id == current_user.tenant_id)
    if current_user.role == Role.siswa:
        return query.where(model.siswa_id == current_user.id)
    taught_class_ids = select(SchoolClass.id).where(SchoolClass.guru_id == current_user.id)
    return query.where(model.class_id.in_(taught_class_ids))


def require_draft(invoice: Any, label: str, action: str) -> None:
    if invoice.status != TaxInvoiceStatus.draft:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Hanya {label} draft yang dapat {action}",
        )


def validate_tax_period(invoice_date: date, tax_month: int, tax_year: int) -> None:
    """Tanggal Faktur must fall inside the chosen Masa Pajak / Tahun Pajak."""
    if invoice_date.month != tax_month or invoice_date.year != tax_year:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Tanggal faktur harus sesuai dengan masa pajak yang dipilih",
        )


def reject_pengganti(kind: TaxInvoiceKind) -> None:
    """Jenis faktur pengganti is not implemented yet — keep it disabled."""
    if kind == TaxInvoiceKind.pengganti:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Jenis faktur pengganti belum didukung",
        )


def validate_identity(
    identity_type: BuyerIdentityType,
    identity_number: str | None,
    document_number: str | None,
) -> None:
    """Simulator identity rules for the pembeli."""
    number = (identity_number or "").strip()
    doc = (document_number or "").strip()

    if identity_type == BuyerIdentityType.nik:
        if not number.isdigit() or len(number) != 16:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="NIK harus 16 digit angka",
            )
    elif identity_type == BuyerIdentityType.npwp:
        cleaned = number.replace(".", "").replace("-", "")
        if not cleaned or not cleaned.isdigit() or not (15 <= len(cleaned) <= 16):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Nomor NPWP tidak valid",
            )
    else:  # paspor / identitas_lain
        if not number:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Nomor identitas wajib diisi untuk paspor/identitas lain",
            )
        if not doc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Nomor dokumen wajib diisi untuk paspor/identitas lain",
            )


def render_invoice_pdf_response(
    session: Session, invoice: Any, line_model: type, label: str
) -> Response:
    from app.services.faktur_pdf import render_faktur_pdf

    if invoice.status == TaxInvoiceStatus.draft:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"PDF hanya tersedia untuk {label} yang telah terbit",
        )
    tenant = session.get(Tenant, invoice.tenant_id)
    lines = load_invoice_lines(session, line_model, invoice.id)
    pdf_bytes = render_faktur_pdf(invoice, lines, tenant.name if tenant else None)
    number = "".join(ch for ch in (invoice.invoice_number or "") if ch.isalnum() or ch in "-_")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="FakturPajak-{number or invoice.id}.pdf"'
        },
    )


def render_csv_response(
    columns: Sequence[str], rows: Sequence[Sequence[Any]], filename: str
) -> Response:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(columns)
    for row in rows:
        writer.writerow(row)
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def add_invoice_line_op(
    session: Session, invoice: Any, line_model: type, data: Any
) -> None:
    existing = load_invoice_lines(session, line_model, invoice.id)
    session.add(
        build_invoice_line(line_model, data, invoice_id=invoice.id, line_order=len(existing))
    )
    session.flush()
    recalculate_invoice_lines(session, invoice, line_model)
    session.commit()
    session.refresh(invoice)


def update_invoice_line_op(
    session: Session, invoice: Any, line_model: type, line_id: int, data: Any
) -> None:
    line = session.get(line_model, line_id)
    if line is None or line.invoice_id != invoice.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Detail transaksi tidak ditemukan"
        )
    payload = data.model_dump(exclude_unset=True)
    if "quantity" in payload:
        line.quantity_milli = quantity_to_milli(payload.pop("quantity"))
    if "ppn_rate_percent" in payload:
        line.ppn_rate_basis_points = percent_to_basis_points(payload.pop("ppn_rate_percent"))
    if "ppnbm_rate_percent" in payload:
        line.ppnbm_rate_basis_points = percent_to_basis_points(payload.pop("ppnbm_rate_percent"))
    for field, value in payload.items():
        setattr(line, field, value)
    session.add(line)
    session.flush()
    recalculate_invoice_lines(session, invoice, line_model)
    session.commit()
    session.refresh(invoice)


def delete_invoice_line_op(
    session: Session, invoice: Any, line_model: type, line_id: int
) -> None:
    line = session.get(line_model, line_id)
    if line is None or line.invoice_id != invoice.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Detail transaksi tidak ditemukan"
        )
    session.delete(line)
    session.flush()
    recalculate_invoice_lines(session, invoice, line_model)
    session.commit()
    session.refresh(invoice)
