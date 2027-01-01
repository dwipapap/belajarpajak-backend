"""Simulated SPT Masa routes — Konsep → Pernyataan → Bayar dan Lapor.

The lifecycle mirrors the real portal sidebar: a draft is "Konsep SPT",
``awaiting_payment`` is "SPT menunggu pembayaran", ``reported`` is "SPT yang
dilaporkan". Posting recomputes every figure from source documents (faktur and
bupot); submit decides kurang bayar (billing issued, SPT parked awaiting
payment) versus lebih bayar/nihil (reported immediately).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlmodel import Session, func, or_, select

from app.core.deps import CurrentUser, SessionDep, require_roles
from app.core.security import verify_password
from app.models.billing import BillingCode
from app.models.enrollment import Enrollment
from app.models.enums import (
    BillingStatus,
    Role,
    TaxReturnKind,
    TaxReturnStatus,
    TaxReturnType,
)
from app.models.school_class import SchoolClass
from app.models.tax_return import TaxReturn, TaxReturnLine
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.spt_tahunan import SptPayloadUpdate, SptPrepopulateResult
from app.schemas.tax_return import (
    BillingRead,
    SptLampiranResponse,
    TaxReturnCreate,
    TaxReturnListResponse,
    TaxReturnPernyataan,
    TaxReturnRead,
    TaxReturnReview,
    TaxReturnSubmit,
    TaxReturnSummary,
)
from app.services import spt as spt_service
from app.services.audit import log_action
from app.services.spt_tahunan_calc import (
    calculate_spt_badan,
    calculate_spt_op,
    default_badan_payload,
    default_op_payload,
)
from app.services.spt_tahunan_prepopulate import prepopulate_spt_tahunan

LABEL = "SPT Masa"

router = APIRouter(prefix="/spt", tags=["spt"])

_roles = Depends(require_roles(Role.superadmin, Role.admin, Role.guru, Role.siswa))
# Mutating SPT endpoints — the superadmin is deliberately excluded
# (read-only + account management only).
_write_roles = Depends(require_roles(Role.admin, Role.guru, Role.siswa))
_review_roles = Depends(require_roles(Role.admin, Role.guru))


# --- access helpers -----------------------------------------------------------


def can_read_return(session: Session, current_user: User, tax_return: TaxReturn) -> bool:
    if current_user.role == Role.superadmin:
        return True
    if current_user.role == Role.admin:
        return tax_return.tenant_id == current_user.tenant_id
    if current_user.role == Role.siswa:
        if tax_return.siswa_id == current_user.id:
            return True
        # Allow siswa to read reported guru example SPTs for classes they are enrolled in
        if (
            tax_return.status == TaxReturnStatus.reported
            and tax_return.class_id is not None
            and tax_return.tenant_id == current_user.tenant_id
        ):
            owner = session.get(User, tax_return.siswa_id)
            if owner is not None and owner.role == Role.guru:
                enrolled = session.exec(
                    select(Enrollment).where(
                        Enrollment.class_id == tax_return.class_id,
                        Enrollment.siswa_id == current_user.id,
                    )
                ).first()
                return enrolled is not None
        return False
    if current_user.role == Role.guru:
        if tax_return.siswa_id == current_user.id:
            return True
        if tax_return.class_id is not None:
            school_class = session.get(SchoolClass, tax_return.class_id)
            return school_class is not None and school_class.guru_id == current_user.id
    return False


def apply_access_filters(query, current_user: User):
    if current_user.role == Role.superadmin:
        return query
    if current_user.role == Role.admin:
        return query.where(TaxReturn.tenant_id == current_user.tenant_id)
    if current_user.role == Role.siswa:
        return query.where(TaxReturn.siswa_id == current_user.id)

    taught_class_ids = select(SchoolClass.id).where(SchoolClass.guru_id == current_user.id)
    return query.where(
        or_(
            TaxReturn.class_id.in_(taught_class_ids),
            TaxReturn.siswa_id == current_user.id,
        )
    )


def _get_accessible_return(
    return_id: int, current_user: CurrentUser, session: SessionDep
) -> TaxReturn:
    from app.core.deps import ensure_module_enabled
    from app.core.modules import spt_return_type_to_module

    tax_return = session.get(TaxReturn, return_id)
    if tax_return is None or not can_read_return(session, current_user, tax_return):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"{LABEL} tidak ditemukan"
        )
    ensure_module_enabled(
        session, current_user, spt_return_type_to_module(tax_return.return_type)
    )
    return tax_return


def return_to_read(
    session: Session,
    tax_return: TaxReturn,
    *,
    lines: list[TaxReturnLine] | None = None,
    siswa_name: str | None = None,
    _owner_loaded: bool = False,
) -> TaxReturnRead:
    if lines is None:
        lines = session.exec(
            select(TaxReturnLine)
            .where(TaxReturnLine.return_id == tax_return.id)
            .order_by(TaxReturnLine.id)
        ).all()
    if not _owner_loaded:
        owner = session.get(User, tax_return.siswa_id)
        siswa_name = owner.full_name if owner else None
    return TaxReturnRead.model_validate(
        {
            **tax_return.model_dump(),
            "siswa_name": siswa_name,
            "lines": [line.model_dump() for line in lines],
        }
    )


def _batch_returns_to_read(session: Session, items: list[TaxReturn]) -> list[TaxReturnRead]:
    if not items:
        return []
    return_ids = [item.id for item in items if item.id is not None]
    siswa_ids = {item.siswa_id for item in items if item.siswa_id is not None}

    lines_by_return: dict[int, list[TaxReturnLine]] = {}
    if return_ids:
        for line in session.exec(
            select(TaxReturnLine)
            .where(TaxReturnLine.return_id.in_(return_ids))
            .order_by(TaxReturnLine.return_id, TaxReturnLine.id)
        ).all():
            lines_by_return.setdefault(line.return_id, []).append(line)

    siswa_names: dict[int, str] = {}
    if siswa_ids:
        siswa_names = dict(
            session.exec(select(User.id, User.full_name).where(User.id.in_(siswa_ids))).all()
        )

    return [
        return_to_read(
            session,
            item,
            lines=lines_by_return.get(item.id, []),
            siswa_name=siswa_names.get(item.siswa_id),
            _owner_loaded=True,
        )
        for item in items
    ]


def _reject_future_period(
    tax_year: int, tax_month: int, *, is_annual: bool = False
) -> None:
    today = datetime.now(tz=UTC)
    if is_annual:
        if tax_year > today.year:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Tahun pajak SPT tidak boleh masa depan",
            )
        return
    if (tax_year, tax_month) > (today.year, today.month):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Periode SPT tidak boleh masa depan",
        )


def _format_spt_period(tax_return: TaxReturn) -> str:
    if spt_service.is_tahunan(tax_return.return_type):
        return f"tahun {tax_return.tax_year}"
    return f"masa {tax_return.tax_month:02d}/{tax_return.tax_year}"


# --- routes -------------------------------------------------------------------


@router.get("", response_model=TaxReturnListResponse, dependencies=[_roles])
def list_returns(
    current_user: CurrentUser,
    session: SessionDep,
    return_type: TaxReturnType | None = None,
    period_type: str | None = None,
    status_filter: Annotated[TaxReturnStatus | None, Query(alias="status")] = None,
    tenant_id: int | None = None,
    class_id: int | None = None,
    siswa_id: int | None = None,
    mine_only: bool = False,
    exclude_guru: bool = False,
    tax_year: Annotated[int | None, Query(ge=2020, le=2100)] = None,
    tax_month: Annotated[int | None, Query(ge=1, le=12)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> TaxReturnListResponse:
    from app.core.deps import ensure_module_enabled, get_user_effective_modules
    from app.core.modules import enabled_spt_return_types, spt_return_type_to_module

    conditions = []
    if return_type is not None:
        ensure_module_enabled(
            session, current_user, spt_return_type_to_module(return_type)
        )
        conditions.append(TaxReturn.return_type == return_type)
    elif current_user.role != Role.superadmin:
        allowed_types = enabled_spt_return_types(
            get_user_effective_modules(session, current_user)
        )
        if not allowed_types:
            return TaxReturnListResponse(items=[], total=0)
        conditions.append(TaxReturn.return_type.in_(allowed_types))

    if period_type in ("masa", "tahunan"):
        conditions.append(TaxReturn.period_type == period_type)
    if status_filter is not None:
        conditions.append(TaxReturn.status == status_filter)
    if current_user.role == Role.superadmin and tenant_id is not None:
        conditions.append(TaxReturn.tenant_id == tenant_id)
    if class_id is not None:
        conditions.append(TaxReturn.class_id == class_id)
    if siswa_id is not None and current_user.role != Role.siswa:
        conditions.append(TaxReturn.siswa_id == siswa_id)
    if mine_only:
        conditions.append(TaxReturn.siswa_id == current_user.id)
    if exclude_guru and current_user.role == Role.guru:
        conditions.append(TaxReturn.siswa_id != current_user.id)
    if tax_year is not None:
        conditions.append(TaxReturn.tax_year == tax_year)
    if tax_month is not None:
        conditions.append(TaxReturn.tax_month == tax_month)

    base_count = apply_access_filters(
        select(func.count()).select_from(TaxReturn).where(*conditions),
        current_user,
    )
    base_items = apply_access_filters(
        select(TaxReturn)
        .where(*conditions)
        .order_by(TaxReturn.id.desc())
        .offset((page - 1) * size)
        .limit(size),
        current_user,
    )
    total = session.exec(base_count).one()
    items = session.exec(base_items).all()
    return TaxReturnListResponse(
        items=_batch_returns_to_read(session, items),
        total=total,
    )


@router.get("/guru-examples", response_model=TaxReturnListResponse, dependencies=[_roles])
def list_guru_examples(
    current_user: CurrentUser,
    session: SessionDep,
    return_type: TaxReturnType | None = None,
) -> TaxReturnListResponse:
    """Reported guru practice SPTs shared with classes the siswa is enrolled in."""
    if current_user.role != Role.siswa:
        return TaxReturnListResponse(items=[], total=0)
    enrolled_class_ids = select(Enrollment.class_id).where(
        Enrollment.siswa_id == current_user.id
    )
    guru_ids = select(User.id).where(
        User.tenant_id == current_user.tenant_id,
        User.role == Role.guru,
    )
    conds = [
        TaxReturn.tenant_id == current_user.tenant_id,
        TaxReturn.status == TaxReturnStatus.reported,
        TaxReturn.class_id.in_(enrolled_class_ids),
        TaxReturn.siswa_id.in_(guru_ids),
    ]
    if return_type is not None:
        conds.append(TaxReturn.return_type == return_type)
    items = session.exec(
        select(TaxReturn).where(*conds).order_by(TaxReturn.id.desc()).limit(25)
    ).all()
    return TaxReturnListResponse(
        items=_batch_returns_to_read(session, items),
        total=len(items),
    )


@router.get("/summary", response_model=TaxReturnSummary, dependencies=[_roles])
def return_summary(
    current_user: CurrentUser,
    session: SessionDep,
    return_type: TaxReturnType | None = None,
    exclude_guru: bool = False,
) -> TaxReturnSummary:
    from app.core.deps import ensure_module_enabled, get_user_effective_modules
    from app.core.modules import enabled_spt_return_types, spt_return_type_to_module

    type_conds = []
    if return_type is not None:
        ensure_module_enabled(
            session, current_user, spt_return_type_to_module(return_type)
        )
        type_conds.append(TaxReturn.return_type == return_type)
    elif current_user.role != Role.superadmin:
        allowed_types = enabled_spt_return_types(
            get_user_effective_modules(session, current_user)
        )
        if not allowed_types:
            return TaxReturnSummary(draft=0, awaiting_payment=0, reported=0, total=0)
        type_conds.append(TaxReturn.return_type.in_(allowed_types))
    if exclude_guru and current_user.role == Role.guru:
        type_conds.append(TaxReturn.siswa_id != current_user.id)

    query = apply_access_filters(
        select(TaxReturn.status, func.count())
        .select_from(TaxReturn)
        .where(*type_conds)
        .group_by(TaxReturn.status),
        current_user,
    )
    counts = dict(session.exec(query).all())
    return TaxReturnSummary(
        draft=counts.get(TaxReturnStatus.draft, 0),
        awaiting_payment=counts.get(TaxReturnStatus.awaiting_payment, 0),
        reported=counts.get(TaxReturnStatus.reported, 0),
        total=sum(counts.values()),
    )


@router.post(
    "",
    response_model=TaxReturnRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[_write_roles],
)
def create_return(
    data: TaxReturnCreate,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxReturnRead:
    from app.core.deps import ensure_module_enabled
    from app.core.modules import spt_return_type_to_module

    ensure_module_enabled(
        session, current_user, spt_return_type_to_module(data.return_type)
    )
    annual = spt_service.is_tahunan(data.return_type)
    effective_month = 12 if annual else data.tax_month
    effective_period_type = "tahunan" if annual else "masa"
    _reject_future_period(data.tax_year, effective_month, is_annual=annual)

    siswa_id = (
        current_user.id if current_user.role == Role.siswa else (data.siswa_id or current_user.id)
    )
    if current_user.role == Role.guru and data.class_id is not None:
        sc = session.get(SchoolClass, data.class_id)
        if sc is None or sc.guru_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Kelas bukan milik Anda",
            )

    existing = session.exec(
        select(TaxReturn).where(
            TaxReturn.tenant_id == current_user.tenant_id,
            TaxReturn.siswa_id == siswa_id,
            TaxReturn.return_type == data.return_type,
            TaxReturn.tax_year == data.tax_year,
            TaxReturn.tax_month == effective_month,
        )
    ).first()
    if existing is not None:
        period_str = (
            f"tahun {data.tax_year}" if annual else f"{effective_month:02d}/{data.tax_year}"
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"SPT {data.return_type.value} periode {period_str} sudah ada",
        )
    if data.kind == TaxReturnKind.pembetulan:
        filed = session.exec(
            select(TaxReturn).where(
                TaxReturn.tenant_id == current_user.tenant_id,
                TaxReturn.siswa_id == siswa_id,
                TaxReturn.return_type == data.return_type,
                TaxReturn.tax_year == data.tax_year,
                TaxReturn.tax_month == effective_month,
                TaxReturn.status == TaxReturnStatus.reported,
            )
        ).first()
        # Unreachable via the uniqueness check above, but kept as a guard if the
        # same-period SPT exists yet was never reported.
        if filed is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Pembetulan hanya bisa dibuat untuk SPT yang sudah dilaporkan",
            )

    initial_payload = None
    if annual:
        owner_user = session.get(User, siswa_id)
        tenant_obj = session.get(Tenant, current_user.tenant_id)
        if data.return_type == TaxReturnType.pph_op_tahunan:
            raw_init = default_op_payload(
                npwp_nik=(owner_user.username or "") if owner_user else "",
                nama_wp=(owner_user.full_name or "") if owner_user else "",
            )
            initial_payload, _ = calculate_spt_op(session, raw_init, data.tax_year)
        else:
            raw_init = default_badan_payload(
                npwp_badan=(owner_user.username or "") if owner_user else "",
                nama_badan=(
                    tenant_obj.name
                    if tenant_obj
                    else ((owner_user.full_name or "") if owner_user else "")
                ),
                sektor=data.sektor_usaha or "L-1C",
            )
            initial_payload, _ = calculate_spt_badan(session, raw_init, data.tax_year)

    tax_return = TaxReturn(
        tenant_id=current_user.tenant_id,
        class_id=data.class_id,
        siswa_id=siswa_id,
        created_by_id=current_user.id,
        return_type=data.return_type,
        kind=data.kind,
        tax_month=effective_month,
        tax_year=data.tax_year,
        period_type=effective_period_type,
        payload=initial_payload,
    )
    session.add(tax_return)
    session.commit()
    session.refresh(tax_return)
    return return_to_read(session, tax_return)


@router.get("/{return_id}", response_model=TaxReturnRead, dependencies=[_roles])
def get_return(
    return_id: int,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxReturnRead:
    return return_to_read(session, _get_accessible_return(return_id, current_user, session))



@router.patch("/{return_id}/payload", response_model=TaxReturnRead, dependencies=[_write_roles])
def save_tahunan_payload(
    return_id: int,
    data: SptPayloadUpdate,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxReturnRead:
    """Save Induk + Lampiran JSON payload for SPT Tahunan OP/Badan and recalculate."""
    tax_return = _get_accessible_return(return_id, current_user, session)
    if not spt_service.is_tahunan(tax_return.return_type):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Endpoint payload hanya berlaku untuk SPT Tahunan OP/Badan",
        )
    if tax_return.status != TaxReturnStatus.draft:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Isian SPT hanya bisa diubah saat berstatus konsep",
        )
    tax_return.payload = data.payload
    spt_service.posting(session, tax_return)
    session.commit()
    session.refresh(tax_return)
    return return_to_read(session, tax_return)


@router.post(
    "/{return_id}/prepopulate",
    response_model=SptPrepopulateResult,
    dependencies=[_write_roles],
)
def prepopulate_return(
    return_id: int,
    current_user: CurrentUser,
    session: SessionDep,
) -> SptPrepopulateResult:
    """Pull annual issued withholding slips & paid PPh 25/UMKM billings into draft."""
    tax_return = _get_accessible_return(return_id, current_user, session)
    if not spt_service.is_tahunan(tax_return.return_type):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Prepopulate bukti potong tahunan hanya berlaku untuk SPT Tahunan OP/Badan",
        )
    if tax_return.status != TaxReturnStatus.draft:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Prepopulate hanya dapat dijalankan pada SPT berstatus konsep",
        )
    updated_payload, imported_slips, imported_billings, ref_omzet, notes = (
        prepopulate_spt_tahunan(session, tax_return)
    )
    tax_return.payload = updated_payload
    spt_service.posting(session, tax_return)
    session.commit()
    session.refresh(tax_return)
    return SptPrepopulateResult(
        imported_slips=imported_slips,
        imported_billings=imported_billings,
        reference_faktur_omzet=ref_omzet,
        notes=notes,
        tax_return=return_to_read(session, tax_return).model_dump(),
    )


@router.post("/{return_id}/posting", response_model=TaxReturnRead, dependencies=[_write_roles])
def post_return(
    return_id: int,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxReturnRead:
    tax_return = _get_accessible_return(return_id, current_user, session)
    if tax_return.status != TaxReturnStatus.draft:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Hanya SPT berstatus konsep yang bisa diposting",
        )
    spt_service.posting(session, tax_return)
    session.commit()
    session.refresh(tax_return)
    return return_to_read(session, tax_return)


@router.post("/{return_id}/pernyataan", response_model=TaxReturnRead, dependencies=[_write_roles])
def save_pernyataan(
    return_id: int,
    data: TaxReturnPernyataan,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxReturnRead:
    tax_return = _get_accessible_return(return_id, current_user, session)
    if tax_return.status != TaxReturnStatus.draft:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Pernyataan hanya bisa diisi saat SPT masih konsep",
        )
    tax_return.signer_name = data.signer_name
    tax_return.signer_npwp = data.signer_npwp
    tax_return.signer_capacity = data.signer_capacity
    session.add(tax_return)
    session.commit()
    session.refresh(tax_return)
    return return_to_read(session, tax_return)


@router.post("/{return_id}/submit", response_model=TaxReturnRead, dependencies=[_write_roles])
def submit_return(
    return_id: int,
    data: TaxReturnSubmit,
    current_user: CurrentUser,
    session: SessionDep,
    metode: Annotated[str, Query(description="billing | deposit")] = "billing",
) -> TaxReturnRead:
    """Bayar dan Lapor.

    PPN dengan nihil/lebih bayar (dan PPh tanpa nominal) langsung dilaporkan;
    kurang bayar membuat kode billing dan memarkir SPT di 'menunggu pembayaran'
    — kecuali ``metode='deposit'``: saldo deposit (disinkron dulu dari billing
    mandiri deposit yang paid) dipotong penuh sekaligus, SPT langsung reported
    TANPA billing, dan ``payment_ref`` mencatat mutasi deposit pemakai.
    """
    from app.routers.deposit import pakai_deposit, sinkronisasi_deposit

    if metode not in ("billing", "deposit"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="metode harus 'billing' atau 'deposit'",
        )
    tax_return = _get_accessible_return(return_id, current_user, session)
    if tax_return.status != TaxReturnStatus.draft:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Hanya SPT berstatus konsep yang bisa dilaporkan",
        )
    if not tax_return.signer_name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Isi pernyataan (penanda tangan) sebelum bayar dan lapor",
        )
    if not verify_password(data.passphrase, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Kata sandi penandatanganan salah. Untuk SPT gunakan kata sandi akun Anda.",
        )

    # Numbers must reflect the documents as of this moment.
    spt_service.posting(session, tax_return)
    annual = spt_service.is_tahunan(tax_return.return_type)
    annual_lb = int(((tax_return.payload or {}).get("calculated") or {}).get("pph_lebih_bayar", 0))

    if data.lb_treatment is not None:
        if tax_return.return_type != TaxReturnType.ppn and not annual:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Perlakuan lebih bayar hanya berlaku untuk SPT Masa PPN atau SPT Tahunan",
            )
        tax_return.lb_treatment = data.lb_treatment
    if tax_return.ppn_lebih_bayar > 0 and tax_return.lb_treatment is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Pilih perlakuan lebih bayar: dikompensasikan atau dikembalikan (restitusi)",
        )
    if annual and annual_lb > 0 and tax_return.lb_treatment is None:
        tax_return.lb_treatment = "restitusi"  # Default PPh 28A restitusi/pengembalian pendahuluan

    period_label = _format_spt_period(tax_return)
    if tax_return.amount_due > 0:
        if metode == "deposit":
            # Aturan lunas-sekaligus: tak ada cicilan deposit; saldo kurang → 422.
            sinkronisasi_deposit(session, current_user)
            mutation = pakai_deposit(
                session, current_user, tax_return.amount_due, "spt", tax_return.id
            )
            spt_service.mark_reported(session, tax_return, now=datetime.now(tz=UTC))
            tax_return.submitted_by_id = current_user.id
            tax_return.payment_ref = f"DEPOSIT:{mutation.id}"
            summary = (
                f"Melaporkan SPT {tax_return.return_type.value} {period_label} — lunas via deposit"
            )
        else:
            spt_service.ensure_billing(session, tax_return)
            tax_return.status = TaxReturnStatus.awaiting_payment
            summary = (
                f"Melaporkan SPT {tax_return.return_type.value} {period_label} — kurang bayar, "
                "kode billing diterbitkan"
            )
    else:
        spt_service.mark_reported(session, tax_return, now=datetime.now(tz=UTC))
        tax_return.submitted_by_id = current_user.id
        summary = (
            f"Melaporkan SPT {tax_return.return_type.value} {period_label} — nihil/lebih bayar"
        )
    log_action(
        session,
        actor=current_user,
        action="spt.submit",
        entity="spt",
        entity_id=tax_return.id,
        tenant_id=tax_return.tenant_id,
        summary=summary,
    )
    session.add(tax_return)
    session.commit()
    session.refresh(tax_return)
    return return_to_read(session, tax_return)


@router.post("/{return_id}/pembetulan", response_model=TaxReturnRead, dependencies=[_write_roles])
def create_pembetulan(
    return_id: int,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxReturnRead:
    tax_return = _get_accessible_return(return_id, current_user, session)
    if tax_return.status != TaxReturnStatus.reported:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Pembetulan hanya bisa dibuat untuk SPT yang sudah dilaporkan",
        )
    tax_return.kind = TaxReturnKind.pembetulan
    tax_return.correction_no += 1
    tax_return.status = TaxReturnStatus.draft
    tax_return.submitted_at = None
    tax_return.submitted_by_id = None
    # Old receipt stays in the audit log; the reopened row gets a fresh BPE on report.
    tax_return.bpe_number = None
    tax_return.received_at = None
    for line in session.exec(
        select(TaxReturnLine).where(TaxReturnLine.return_id == tax_return.id)
    ).all():
        session.delete(line)
    tax_return.penyerahan_dpp = 0
    tax_return.penyerahan_dpp_nilai_lain = 0
    tax_return.penyerahan_ppn = 0
    tax_return.penyerahan_ppnbm = 0
    tax_return.masukan_dpp = 0
    tax_return.masukan_dpp_nilai_lain = 0
    tax_return.masukan_ppn = 0
    tax_return.kompensasi_lebih_bayar = 0
    tax_return.ppn_kurang_bayar = 0
    tax_return.ppn_lebih_bayar = 0
    tax_return.lb_treatment = None
    tax_return.total_income_tax = 0
    tax_return.amount_due = 0
    log_action(
        session,
        actor=current_user,
        action="spt.pembetulan",
        entity="spt",
        entity_id=tax_return.id,
        tenant_id=tax_return.tenant_id,
        summary=(
            f"Pembetulan {tax_return.correction_no} untuk SPT masa "
            f"{tax_return.tax_month:02d}/{tax_return.tax_year}"
        ),
    )
    session.add(tax_return)
    session.commit()
    session.refresh(tax_return)
    return return_to_read(session, tax_return)


@router.delete("/{return_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[_write_roles])
def delete_return(
    return_id: int,
    current_user: CurrentUser,
    session: SessionDep,
) -> Response:
    """Hapus konsep SPT — only a draft may be removed, as in the real portal."""
    tax_return = _get_accessible_return(return_id, current_user, session)
    if tax_return.status != TaxReturnStatus.draft:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Hanya SPT berstatus konsep yang bisa dihapus",
        )
    session.delete(tax_return)
    session.commit()


@router.get(
    "/{return_id}/lampiran/{kode}",
    response_model=SptLampiranResponse,
    dependencies=[_roles],
)
def get_lampiran(
    return_id: int,
    kode: str,
    current_user: CurrentUser,
    session: SessionDep,
    page: Annotated[int, Query(ge=1)] = 1,
    size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> SptLampiranResponse:
    """Detail rows behind one SPT lampiran tab — same sources as posting."""
    tax_return = _get_accessible_return(return_id, current_user, session)
    try:
        rows = spt_service.lampiran_rows(session, tax_return, kode)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    total = len(rows)
    start = (page - 1) * size
    return SptLampiranResponse(items=rows[start : start + size], total=total, page=page, size=size)


@router.post("/{return_id}/batal", response_model=TaxReturnRead, dependencies=[_write_roles])
def batal_return(
    return_id: int,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxReturnRead:
    """BATAL: return an awaiting-payment SPT to draft, voiding unpaid billing.

    Mirrors the reference portal text: the BATAL button moves the SPT from
    MENUNGGU PEMBAYARAN back to KONSEP. Paid billing can never be voided.
    """
    tax_return = _get_accessible_return(return_id, current_user, session)
    if tax_return.status != TaxReturnStatus.awaiting_payment:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Hanya SPT menunggu pembayaran yang bisa dibatalkan ke konsep",
        )
    billings = session.exec(select(BillingCode).where(BillingCode.spt_id == tax_return.id)).all()
    if any(b.status == BillingStatus.paid for b in billings):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Kode billing sudah dibayar — SPT tidak bisa dibatalkan",
        )
    for billing in billings:
        if billing.status == BillingStatus.unpaid:
            billing.status = BillingStatus.cancelled
            session.add(billing)
    tax_return.status = TaxReturnStatus.draft
    session.add(tax_return)
    log_action(
        session,
        actor=current_user,
        action="spt.batal",
        entity="spt",
        entity_id=tax_return.id,
        tenant_id=tax_return.tenant_id,
        summary=(
            f"Membatalkan SPT {tax_return.return_type.value} masa "
            f"{tax_return.tax_month:02d}/{tax_return.tax_year} ke konsep"
        ),
    )
    session.commit()
    session.refresh(tax_return)
    return return_to_read(session, tax_return)


@router.get("/{return_id}/billing", response_model=BillingRead, dependencies=[_roles])
def get_return_billing(
    return_id: int,
    current_user: CurrentUser,
    session: SessionDep,
) -> BillingRead:
    tax_return = _get_accessible_return(return_id, current_user, session)
    billing = session.exec(
        select(BillingCode)
        .where(BillingCode.spt_id == tax_return.id)
        .order_by(BillingCode.id.desc())
    ).first()
    if billing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Belum ada kode billing untuk SPT ini",
        )
    return BillingRead.model_validate(billing.model_dump())


@router.get("/{return_id}/bpe", dependencies=[_roles])
def download_bpe(
    return_id: int,
    current_user: CurrentUser,
    session: SessionDep,
) -> Response:
    """Unduh BPE (PDF) untuk SPT yang sudah dilaporkan."""
    from app.services.spt_bpe_pdf import render_spt_bpe_pdf

    tax_return = _get_accessible_return(return_id, current_user, session)
    if tax_return.status != TaxReturnStatus.reported or not tax_return.bpe_number:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="BPE hanya tersedia untuk SPT yang sudah dilaporkan",
        )
    pdf_bytes = render_spt_bpe_pdf(tax_return)
    filename = tax_return.bpe_number.replace("/", "-")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="BPE-{filename}.pdf"'},
    )


@router.get("/{return_id}/pdf", dependencies=[_roles])
def download_spt_pdf(
    return_id: int,
    current_user: CurrentUser,
    session: SessionDep,
) -> Response:
    """Unduh dokumen SPT (PDF) — tersedia setelah SPT diposting atau dilaporkan."""
    from app.models.tenant import Tenant
    from app.services.spt_pdf import render_spt_pdf

    tax_return = _get_accessible_return(return_id, current_user, session)
    lines = session.exec(
        select(TaxReturnLine)
        .where(TaxReturnLine.return_id == tax_return.id)
        .order_by(TaxReturnLine.id)
    ).all()
    # A draft only has content once it was posted (posting writes the line snapshot);
    # awaiting_payment/reported SPT are always posted. SPT Tahunan always has payload content.
    if (
        tax_return.status == TaxReturnStatus.draft
        and not lines
        and not spt_service.is_tahunan(tax_return.return_type)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="PDF SPT tersedia setelah SPT diposting. Lakukan Posting SPT terlebih dahulu",
        )
    tenant = session.get(Tenant, tax_return.tenant_id)
    siswa = session.get(User, tax_return.siswa_id)
    pdf_bytes = render_spt_pdf(
        tax_return,
        lines,
        tenant.name if tenant else None,
        siswa.full_name if siswa else None,
    )
    if spt_service.is_tahunan(tax_return.return_type):
        filename = f"SPT-{tax_return.return_type.value}-{tax_return.tax_year}"
    else:
        filename = (
            f"SPT-{tax_return.return_type.value}-{tax_return.tax_year}-{tax_return.tax_month:02d}"
        )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}.pdf"'},
    )


@router.patch("/{return_id}/review", response_model=TaxReturnRead, dependencies=[_review_roles])
def review_return(
    return_id: int,
    data: TaxReturnReview,
    current_user: CurrentUser,
    session: SessionDep,
) -> TaxReturnRead:
    tax_return = _get_accessible_return(return_id, current_user, session)
    tax_return.score = data.score
    tax_return.teacher_feedback = data.teacher_feedback
    session.add(tax_return)
    log_action(
        session,
        actor=current_user,
        action="spt.review",
        entity="spt",
        entity_id=tax_return.id,
        tenant_id=tax_return.tenant_id,
        summary=(
            f"Menilai SPT masa {tax_return.tax_month:02d}/{tax_return.tax_year} (skor {data.score})"
        ),
    )
    session.commit()
    session.refresh(tax_return)
    return return_to_read(session, tax_return)
