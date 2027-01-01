"""Shared router helpers: LIKE escaping, CSV neutralization, date/masa utils, pagination."""

from __future__ import annotations

import calendar
from datetime import date

from fastapi import HTTPException, status
from sqlmodel import Session, func, select

from app.models.enums import Role
from app.models.tenant import Tenant
from app.models.user import User


def escape_like(value: str) -> str:
    """Escape SQL LIKE/ILIKE wildcards using backslash as the escape character."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def sanitize_csv_value(value: str) -> str:
    """Prefix leading spreadsheet-formula triggers with an apostrophe."""
    if value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def add_months(base: date, months: int) -> date:
    """Add ``months`` calendar months to ``base``, clamping the day to month end."""
    month = base.month - 1 + months
    year = base.year + month // 12
    month = month % 12 + 1
    return date(year, month, min(base.day, calendar.monthrange(year, month)[1]))


def validate_masa(masa: str) -> None:
    """Validate MMYYYY (6 digits, month 01..12)."""
    if len(masa) != 6 or not masa.isdigit() or not 1 <= int(masa[:2]) <= 12:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Masa harus MMYYYY (6 digit)",
        )


def resolve_target_tenant_id(
    current_user: User,
    requested_tenant_id: int | None,
    *,
    superadmin_detail: str = "tenant_id wajib diisi oleh superadmin",
    forbidden_detail: str = "Anda hanya dapat mengakses data instansi Anda sendiri",
    missing_detail: str = "Instansi tidak ditemukan",
) -> int:
    """Resolve target tenant_id with admin self-scoping and superadmin validation."""
    if current_user.role == Role.superadmin:
        if requested_tenant_id is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=superadmin_detail,
            )
        return requested_tenant_id
    if requested_tenant_id is not None and requested_tenant_id != current_user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=forbidden_detail,
        )
    if current_user.tenant_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=missing_detail,
        )
    return current_user.tenant_id


def resolve_target_tenant(
    session: Session,
    current_user: User,
    requested_tenant_id: int | None,
    *,
    superadmin_detail: str = "Parameter tenant_id wajib diisi oleh superadmin",
    forbidden_detail: str = "Anda hanya dapat mengakses pengaturan instansi Anda sendiri",
    missing_detail: str = "Instansi tidak ditemukan",
) -> Tenant:
    """Resolve and load the target Tenant row with role-based scoping."""
    target_id = resolve_target_tenant_id(
        current_user,
        requested_tenant_id,
        superadmin_detail=superadmin_detail,
        forbidden_detail=forbidden_detail,
        missing_detail=missing_detail,
    )
    tenant = session.get(Tenant, target_id)
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=missing_detail)
    return tenant


def paginate_query(
    session: Session,
    model,
    conditions: list,
    *,
    scope_fn=None,
    order_by=None,
    page: int = 1,
    size: int = 20,
) -> tuple[list, int]:
    """Run paired COUNT(*) and paginated SELECT queries with an optional scope filter."""
    count_stmt = select(func.count()).select_from(model).where(*conditions)
    items_stmt = select(model).where(*conditions)
    if scope_fn is not None:
        count_stmt = scope_fn(count_stmt)
        items_stmt = scope_fn(items_stmt)
    if order_by is not None:
        items_stmt = items_stmt.order_by(order_by)
    total = int(session.exec(count_stmt).one())
    items = list(session.exec(items_stmt.offset((page - 1) * size).limit(size)).all())
    return items, total
