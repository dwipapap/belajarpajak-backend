"""Dashboard aggregation helpers.

All aggregates use grouped COUNT / MAX queries (one per source table), never
per-student loops, so the cost is constant in the number of students.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime

from sqlalchemy import String, and_, cast, literal, union_all
from sqlmodel import Session, func, select

from app.models.angsuran import Angsuran, AngsuranStatus
from app.models.assignment import Assignment, AssignmentSubmission
from app.models.billing import BillingCode
from app.models.enrollment import Enrollment
from app.models.enums import (
    AssignmentStatus,
    BillingStatus,
    Role,
    SlipStatus,
    TaxInputCreditStatus,
    TaxInvoiceStatus,
    TaxReturnStatus,
)
from app.models.pbk import PbkRequest, PbkStatus
from app.models.school_class import SchoolClass
from app.models.slip import WithholdingSlip
from app.models.tagihan import Tagihan, TagihanStatus
from app.models.tax_input_invoice import TaxInputInvoice
from app.models.tax_invoice import TaxInvoice
from app.models.tax_return import TaxReturn
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.dashboard import (
    GradingItem,
    GradingModuleCount,
    GuruClassOption,
    GuruDashboard,
    GuruStudentProgress,
    PlatformDashboard,
    QuotaUsage,
    SiswaBillingCounts,
    SiswaDashboard,
    SiswaDocument,
    SiswaGradeStats,
    SiswaMasukanCounts,
    SiswaSptCounts,
    SiswaTodo,
    StatusCounts,
    TenantOverview,
)

MODULE_KELUARAN = "faktur-keluaran"
MODULE_MASUKAN = "faktur-masukan"
MODULE_SPT = "spt"

MODULE_LABELS: dict[str, str] = {
    "bp21": "BP21",
    "bp23": "BP23",
    "bp26": "BP26",
    "bppu": "BPPU",
    "bpmp": "BPMP",
    "bpnr": "BPNR",
    "sp": "SP",
    "cy": "CY",
    MODULE_KELUARAN: "e-Faktur Keluaran",
    MODULE_MASUKAN: "e-Faktur Masukan",
    MODULE_SPT: "SPT",
}

SPT_TYPE_LABELS = {
    "ppn": "SPT Masa PPN",
    "pph_unifikasi": "SPT PPh Unifikasi",
    "pph_21_26": "SPT PPh 21/26",
    "pph21_26": "SPT PPh 21/26",
    "pph_op_tahunan": "SPT Tahunan OP",
    "pph_badan_tahunan": "SPT Tahunan Badan",
}

QUEUE_LIMIT = 20


def _period(month: int | None, year: int | None) -> str | None:
    if not month or not year:
        return None
    return f"{month:02d}/{year}"


def _val(x) -> str:
    return getattr(x, "value", x)


def _maxdt(a: datetime | None, b: datetime | None) -> datetime | None:
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)


def _enabled_slip_types(effective: set[str]) -> list:
    from app.models.enums import SlipType

    out = []
    for st in (
        SlipType.bp21,
        SlipType.bp26,
        SlipType.bppu,
        SlipType.bpmp,
        SlipType.bpnr,
        SlipType.sp,
        SlipType.cy,
    ):
        if st.value in effective:
            out.append(st)
    return out


# --- Guru -----------------------------------------------------------------------


def _guru_grading_conditions(class_id: int, effective: set[str]):
    """(model, extra where) for each gradable source: issued/credited/reported, no score."""
    from app.core.modules import enabled_spt_return_types

    slip_types = _enabled_slip_types(effective)
    spt_types = enabled_spt_return_types(effective)
    return [
        (
            WithholdingSlip,
            and_(
                WithholdingSlip.class_id == class_id,
                WithholdingSlip.status == SlipStatus.issued,
                WithholdingSlip.score.is_(None),
                WithholdingSlip.slip_type.in_(slip_types)
                if slip_types
                else WithholdingSlip.id == -1,
            ),
        ),
        (
            TaxInvoice,
            and_(
                TaxInvoice.class_id == class_id,
                TaxInvoice.status == TaxInvoiceStatus.issued,
                TaxInvoice.score.is_(None),
                *([] if "faktur_keluaran" in effective else [TaxInvoice.id == -1]),
            ),
        ),
        (
            TaxInputInvoice,
            and_(
                TaxInputInvoice.class_id == class_id,
                TaxInputInvoice.credit_status == TaxInputCreditStatus.credited,
                TaxInputInvoice.status != TaxInvoiceStatus.invalid,
                TaxInputInvoice.score.is_(None),
                *([] if "faktur_masukan" in effective else [TaxInputInvoice.id == -1]),
            ),
        ),
        (
            TaxReturn,
            and_(
                TaxReturn.class_id == class_id,
                TaxReturn.status == TaxReturnStatus.reported,
                TaxReturn.score.is_(None),
                TaxReturn.return_type.in_(spt_types)
                if spt_types
                else TaxReturn.id == -1,
            ),
        ),
    ]


def _pending_by_class(
    session: Session, class_ids: list[int], effective: set[str]
) -> dict[int, int]:
    from app.core.modules import enabled_spt_return_types

    result: dict[int, int] = defaultdict(int)
    if not class_ids:
        return result
    slip_types = _enabled_slip_types(effective)
    spt_types = enabled_spt_return_types(effective)

    branches = []
    if slip_types:
        branches.append(
            select(WithholdingSlip.class_id.label("cid"), func.count().label("n"))
            .where(
                WithholdingSlip.class_id.in_(class_ids),
                WithholdingSlip.status == SlipStatus.issued,
                WithholdingSlip.slip_type.in_(slip_types),
                WithholdingSlip.score.is_(None),
            )
            .group_by(WithholdingSlip.class_id)
        )
    if "faktur_keluaran" in effective:
        branches.append(
            select(TaxInvoice.class_id.label("cid"), func.count().label("n"))
            .where(
                TaxInvoice.class_id.in_(class_ids),
                TaxInvoice.status == TaxInvoiceStatus.issued,
                TaxInvoice.score.is_(None),
            )
            .group_by(TaxInvoice.class_id)
        )
    if "faktur_masukan" in effective:
        branches.append(
            select(TaxInputInvoice.class_id.label("cid"), func.count().label("n"))
            .where(
                TaxInputInvoice.class_id.in_(class_ids),
                TaxInputInvoice.credit_status == TaxInputCreditStatus.credited,
                TaxInputInvoice.status != TaxInvoiceStatus.invalid,
                TaxInputInvoice.score.is_(None),
            )
            .group_by(TaxInputInvoice.class_id)
        )
    if spt_types:
        branches.append(
            select(TaxReturn.class_id.label("cid"), func.count().label("n"))
            .where(
                TaxReturn.class_id.in_(class_ids),
                TaxReturn.status == TaxReturnStatus.reported,
                TaxReturn.return_type.in_(spt_types),
                TaxReturn.score.is_(None),
            )
            .group_by(TaxReturn.class_id)
        )
    if not branches:
        return result
    for cid, n in session.exec(union_all(*branches)).all():
        result[cid] += int(n)
    return result


def _guru_extra_counts(
    session: Session, tenant_id: int | None, effective: set[str]
) -> tuple[int, int, int]:
    """Single SQL query for guru summary badges (pbk_pending, tagihan_open, angsuran_active)."""
    if tenant_id is None:
        return 0, 0, 0
    zero = literal(0)
    pbk_sq = (
        select(func.count())
        .select_from(PbkRequest)
        .where(PbkRequest.tenant_id == tenant_id, PbkRequest.status == PbkStatus.diajukan)
        .scalar_subquery()
        if "pbk" in effective
        else zero
    )
    tagihan_sq = (
        select(func.count())
        .select_from(Tagihan)
        .where(Tagihan.tenant_id == tenant_id, Tagihan.status != TagihanStatus.lunas)
        .scalar_subquery()
        if "tagihan" in effective
        else zero
    )
    angsuran_sq = (
        select(func.count())
        .select_from(Angsuran)
        .where(Angsuran.tenant_id == tenant_id, Angsuran.status == AngsuranStatus.berjalan)
        .scalar_subquery()
        if "angsuran" in effective
        else zero
    )
    row = session.exec(select(pbk_sq, tagihan_sq, angsuran_sq)).one()
    return int(row[0]), int(row[1]), int(row[2])


def build_guru_dashboard(
    session: Session, guru: User, class_id: int | None
) -> GuruDashboard | None:
    """Returns None when ``class_id`` is not one of the guru's own classes."""
    from app.core.deps import get_user_effective_modules
    from app.core.modules import enabled_assignment_doc_types, enabled_spt_return_types

    effective = get_user_effective_modules(session, guru)
    slip_types = _enabled_slip_types(effective)
    spt_types = enabled_spt_return_types(effective)

    own = session.exec(
        select(SchoolClass)
        .where(SchoolClass.guru_id == guru.id)
        .order_by(SchoolClass.archived, SchoolClass.name)
    ).all()
    own_ids = [c.id for c in own]
    if class_id is not None and class_id not in own_ids:
        return None
    if class_id is None and own:
        class_id = own[0].id

    counts = (
        dict(
            session.exec(
                select(Enrollment.class_id, func.count())
                .where(Enrollment.class_id.in_(own_ids))
                .group_by(Enrollment.class_id)
            ).all()
        )
        if own_ids
        else {}
    )
    pending = _pending_by_class(session, own_ids, effective)
    options = [
        GuruClassOption(
            id=c.id,
            name=c.name,
            academic_year=c.academic_year,
            archived=c.archived,
            student_count=counts.get(c.id, 0),
            pending_grading=pending.get(c.id, 0),
        )
        for c in own
    ]
    pbk_pending, tagihan_open, angsuran_active = _guru_extra_counts(
        session, guru.tenant_id, effective
    )
    if class_id is None:
        return GuruDashboard(
            classes=options,
            class_id=None,
            students=[],
            grading_total=0,
            grading_by_module=[],
            grading_items=[],
            pbk_pending=pbk_pending,
            tagihan_open=tagihan_open,
            angsuran_active=angsuran_active,
        )

    students = session.exec(
        select(User)
        .join(Enrollment, Enrollment.siswa_id == User.id)
        .where(Enrollment.class_id == class_id, User.role == Role.siswa)
        .order_by(User.full_name)
    ).all()
    sids = [s.id for s in students]
    prog: dict[int, dict] = {sid: defaultdict(int) | {"last": None} for sid in sids}
    by_module: dict[str, int] = defaultdict(int)
    pending_by_student: dict[int, int] = defaultdict(int)

    def touch(sid: int, key: str, n: int, last: datetime | None) -> None:
        p = prog.get(sid)
        if p is None:
            return
        p[key] += n
        p["last"] = _maxdt(p["last"], last)

    if sids:
        if slip_types:
            for sid, st_type, st, n, pend_n, last in session.exec(
                select(
                    WithholdingSlip.siswa_id,
                    WithholdingSlip.slip_type,
                    WithholdingSlip.status,
                    func.count(),
                    func.count().filter(
                        WithholdingSlip.status == SlipStatus.issued,
                        WithholdingSlip.score.is_(None),
                    ),
                    func.max(WithholdingSlip.updated_at),
                )
                .where(
                    WithholdingSlip.class_id == class_id,
                    WithholdingSlip.siswa_id.in_(sids),
                    WithholdingSlip.slip_type.in_(slip_types),
                )
                .group_by(
                    WithholdingSlip.siswa_id, WithholdingSlip.slip_type, WithholdingSlip.status
                )
            ).all():
                if _val(st) == "issued":
                    touch(sid, "ebupot_issued", n, last)
                elif _val(st) == "draft":
                    touch(sid, "ebupot_draft", n, last)
                else:
                    touch(sid, "other", n, last)
                if pend_n:
                    by_module[_val(st_type)] += int(pend_n)
                    pending_by_student[sid] += int(pend_n)

        if "faktur_keluaran" in effective:
            for sid, st, n, pend_n, last in session.exec(
                select(
                    TaxInvoice.siswa_id,
                    TaxInvoice.status,
                    func.count(),
                    func.count().filter(
                        TaxInvoice.status == TaxInvoiceStatus.issued,
                        TaxInvoice.score.is_(None),
                    ),
                    func.max(TaxInvoice.updated_at),
                )
                .where(TaxInvoice.class_id == class_id, TaxInvoice.siswa_id.in_(sids))
                .group_by(TaxInvoice.siswa_id, TaxInvoice.status)
            ).all():
                touch(
                    sid,
                    "faktur_keluaran_issued" if _val(st) == "issued" else "other",
                    n,
                    last,
                )
                if pend_n:
                    by_module[MODULE_KELUARAN] += int(pend_n)
                    pending_by_student[sid] += int(pend_n)

        if "faktur_masukan" in effective:
            for sid, cs, n, pend_n, last in session.exec(
                select(
                    TaxInputInvoice.siswa_id,
                    TaxInputInvoice.credit_status,
                    func.count(),
                    func.count().filter(
                        TaxInputInvoice.credit_status == TaxInputCreditStatus.credited,
                        TaxInputInvoice.status != TaxInvoiceStatus.invalid,
                        TaxInputInvoice.score.is_(None),
                    ),
                    func.max(TaxInputInvoice.updated_at),
                )
                .where(
                    TaxInputInvoice.class_id == class_id,
                    TaxInputInvoice.siswa_id.in_(sids),
                )
                .group_by(TaxInputInvoice.siswa_id, TaxInputInvoice.credit_status)
            ).all():
                touch(
                    sid,
                    "faktur_masukan_credited" if _val(cs) == "credited" else "other",
                    n,
                    last,
                )
                if pend_n:
                    by_module[MODULE_MASUKAN] += int(pend_n)
                    pending_by_student[sid] += int(pend_n)

        if spt_types:
            for sid, rt, st, n, pend_n, last in session.exec(
                select(
                    TaxReturn.siswa_id,
                    TaxReturn.return_type,
                    TaxReturn.status,
                    func.count(),
                    func.count().filter(
                        TaxReturn.status == TaxReturnStatus.reported,
                        TaxReturn.score.is_(None),
                    ),
                    func.max(TaxReturn.updated_at),
                )
                .where(
                    TaxReturn.class_id == class_id,
                    TaxReturn.siswa_id.in_(sids),
                    TaxReturn.return_type.in_(spt_types),
                )
                .group_by(TaxReturn.siswa_id, TaxReturn.return_type, TaxReturn.status)
            ).all():
                if _val(st) == "reported":
                    key = {
                        "ppn": "spt_ppn",
                        "pph_unifikasi": "spt_pph_unifikasi",
                        "pph_op_tahunan": "spt_tahunan_op",
                        "pph_badan_tahunan": "spt_tahunan_badan",
                    }.get(_val(rt), "spt_pph_21_26")
                    touch(sid, "spt_reported", n, last)
                    touch(sid, key, 0, None)
                    prog[sid][key] += n
                else:
                    touch(sid, "other", n, last)
                if pend_n:
                    by_module[MODULE_SPT] += int(pend_n)
                    pending_by_student[sid] += int(pend_n)

        for sid, n, last in session.exec(
            select(BillingCode.siswa_id, func.count(), func.max(BillingCode.updated_at))
            .where(
                BillingCode.siswa_id.in_(sids),
                BillingCode.tenant_id == guru.tenant_id,
                BillingCode.status == BillingStatus.paid,
            )
            .group_by(BillingCode.siswa_id)
        ).all():
            touch(sid, "billing_paid", n, last)

    # Grading queue: newest pending items across enabled tables in one UNION ALL.
    items: list[GradingItem] = []
    names = {s.id: s.full_name for s in students}
    (_, slip_w), (_, kel_w), (_, mas_w), (_, spt_w) = _guru_grading_conditions(
        class_id, effective
    )
    q_branches = []
    if slip_types:
        q_branches.append(
            select(
                cast(WithholdingSlip.slip_type, String).label("mod"),
                WithholdingSlip.id.label("doc_id"),
                func.coalesce(
                    WithholdingSlip.recipient_name,
                    WithholdingSlip.withholding_number,
                    cast(literal(""), String),
                ).label("title"),
                WithholdingSlip.tax_month.label("tax_month"),
                WithholdingSlip.tax_year.label("tax_year"),
                WithholdingSlip.siswa_id.label("siswa_id"),
                WithholdingSlip.updated_at.label("at"),
            )
            .where(slip_w)
            .order_by(WithholdingSlip.updated_at.desc())
            .limit(QUEUE_LIMIT)
        )
    if "faktur_keluaran" in effective:
        q_branches.append(
            select(
                literal(MODULE_KELUARAN).label("mod"),
                TaxInvoice.id.label("doc_id"),
                func.coalesce(
                    TaxInvoice.buyer_name,
                    TaxInvoice.invoice_number,
                    cast(literal(""), String),
                ).label("title"),
                TaxInvoice.tax_month.label("tax_month"),
                TaxInvoice.tax_year.label("tax_year"),
                TaxInvoice.siswa_id.label("siswa_id"),
                TaxInvoice.updated_at.label("at"),
            )
            .where(kel_w)
            .order_by(TaxInvoice.updated_at.desc())
            .limit(QUEUE_LIMIT)
        )
    if "faktur_masukan" in effective:
        q_branches.append(
            select(
                literal(MODULE_MASUKAN).label("mod"),
                TaxInputInvoice.id.label("doc_id"),
                func.coalesce(
                    TaxInputInvoice.seller_name,
                    TaxInputInvoice.invoice_number,
                    cast(literal(""), String),
                ).label("title"),
                TaxInputInvoice.tax_month.label("tax_month"),
                TaxInputInvoice.tax_year.label("tax_year"),
                TaxInputInvoice.siswa_id.label("siswa_id"),
                TaxInputInvoice.updated_at.label("at"),
            )
            .where(mas_w)
            .order_by(TaxInputInvoice.updated_at.desc())
            .limit(QUEUE_LIMIT)
        )
    if spt_types:
        q_branches.append(
            select(
                literal(MODULE_SPT).label("mod"),
                TaxReturn.id.label("doc_id"),
                cast(TaxReturn.return_type, String).label("title"),
                TaxReturn.tax_month.label("tax_month"),
                TaxReturn.tax_year.label("tax_year"),
                TaxReturn.siswa_id.label("siswa_id"),
                TaxReturn.updated_at.label("at"),
            )
            .where(spt_w)
            .order_by(TaxReturn.updated_at.desc())
            .limit(QUEUE_LIMIT)
        )
    if q_branches:
        for mod, doc_id, raw_title, tax_month, tax_year, siswa_id, at in session.exec(
            union_all(*q_branches)
        ).all():
            if mod == MODULE_SPT:
                title = SPT_TYPE_LABELS.get(raw_title, "SPT")
            elif mod in (MODULE_KELUARAN, MODULE_MASUKAN):
                title = raw_title or f"Faktur #{doc_id}"
            else:
                title = raw_title or f"Bukti potong #{doc_id}"
            items.append(
                GradingItem(
                    module=mod,
                    module_label=MODULE_LABELS.get(mod, mod),
                    id=doc_id,
                    title=title,
                    period=_period(tax_month, tax_year),
                    siswa_id=siswa_id,
                    siswa_name=names.get(siswa_id, "-"),
                    at=at,
                )
            )
        items.sort(key=lambda i: i.at or datetime.min.replace(tzinfo=None), reverse=True)

    rows = []
    for s in students:
        p = prog[s.id]
        total = sum(
            p[k]
            for k in (
                "ebupot_issued",
                "ebupot_draft",
                "faktur_keluaran_issued",
                "faktur_masukan_credited",
                "spt_reported",
                "billing_paid",
                "other",
            )
        )
        rows.append(
            GuruStudentProgress(
                id=s.id,
                full_name=s.full_name,
                identifier=s.username or s.email,
                ebupot_issued=p["ebupot_issued"],
                ebupot_draft=p["ebupot_draft"],
                faktur_keluaran_issued=p["faktur_keluaran_issued"],
                faktur_masukan_credited=p["faktur_masukan_credited"],
                spt_reported=p["spt_reported"],
                spt_ppn=p["spt_ppn"],
                spt_pph_unifikasi=p["spt_pph_unifikasi"],
                spt_pph_21_26=p["spt_pph_21_26"],
                spt_tahunan_op=p.get("spt_tahunan_op", 0),
                spt_tahunan_badan=p.get("spt_tahunan_badan", 0),
                billing_paid=p["billing_paid"],
                pending_grading=pending_by_student.get(s.id, 0),
                last_activity_at=p["last"],
                has_activity=total > 0,
            )
        )
    allowed_doc_types = enabled_assignment_doc_types(effective)
    if "tugas" in effective and allowed_doc_types:
        tugas_pending = session.exec(
            select(func.count())
            .select_from(AssignmentSubmission)
            .join(Assignment, Assignment.id == AssignmentSubmission.assignment_id)
            .where(
                Assignment.class_id == class_id,
                Assignment.doc_type.in_(allowed_doc_types),
                AssignmentSubmission.final_score.is_(None),
            )
        ).one()
    else:
        tugas_pending = 0
    return GuruDashboard(
        classes=options,
        class_id=class_id,
        students=rows,
        grading_total=sum(by_module.values()),
        grading_by_module=[
            GradingModuleCount(module=m, module_label=MODULE_LABELS.get(m, m), count=n)
            for m, n in sorted(by_module.items(), key=lambda kv: -kv[1])
        ],
        grading_items=items[:QUEUE_LIMIT],
        tugas_pending_grading=int(tugas_pending),
        pbk_pending=pbk_pending,
        tagihan_open=tagihan_open,
        angsuran_active=angsuran_active,
    )


# --- Siswa ----------------------------------------------------------------------


def _fetch_siswa_feed(
    session: Session,
    siswa_id: int,
    effective: set[str],
    slip_types: list,
    spt_types: list,
) -> tuple[list[SiswaTodo], list[SiswaDocument], list[SiswaDocument]]:
    """Fetch todos, recent (6), and graded (4) across enabled tables in one UNION ALL query."""
    branches = []

    def _add_branch(stmt):
        branches.append(stmt)

    if slip_types:
        slip_base = select(
            literal("todo_draft").label("bucket"),
            cast(WithholdingSlip.slip_type, String).label("mod"),
            WithholdingSlip.id.label("doc_id"),
            func.coalesce(
                WithholdingSlip.recipient_name,
                WithholdingSlip.withholding_number,
                cast(literal(""), String),
            ).label("title"),
            WithholdingSlip.tax_month.label("tax_month"),
            WithholdingSlip.tax_year.label("tax_year"),
            cast(WithholdingSlip.status, String).label("st"),
            WithholdingSlip.income_tax.label("amount"),
            WithholdingSlip.score.label("score"),
            WithholdingSlip.teacher_feedback.label("feedback"),
            WithholdingSlip.updated_at.label("at"),
        ).where(WithholdingSlip.siswa_id == siswa_id, WithholdingSlip.slip_type.in_(slip_types))
        _add_branch(
            slip_base.where(WithholdingSlip.status == SlipStatus.draft)
            .order_by(WithholdingSlip.updated_at.desc())
            .limit(4)
        )
        _add_branch(
            slip_base.with_only_columns(
                literal("recent").label("bucket"), *slip_base.selected_columns[1:]
            )
            .order_by(WithholdingSlip.updated_at.desc())
            .limit(6)
        )
        _add_branch(
            slip_base.with_only_columns(
                literal("graded").label("bucket"), *slip_base.selected_columns[1:]
            )
            .where(WithholdingSlip.score.is_not(None))
            .order_by(WithholdingSlip.updated_at.desc())
            .limit(4)
        )

    if "faktur_keluaran" in effective:
        kel_base = select(
            literal("todo_draft").label("bucket"),
            literal(MODULE_KELUARAN).label("mod"),
            TaxInvoice.id.label("doc_id"),
            func.coalesce(
                TaxInvoice.buyer_name,
                TaxInvoice.invoice_number,
                cast(literal(""), String),
            ).label("title"),
            TaxInvoice.tax_month.label("tax_month"),
            TaxInvoice.tax_year.label("tax_year"),
            cast(TaxInvoice.status, String).label("st"),
            TaxInvoice.total_ppn.label("amount"),
            TaxInvoice.score.label("score"),
            TaxInvoice.teacher_feedback.label("feedback"),
            TaxInvoice.updated_at.label("at"),
        ).where(TaxInvoice.siswa_id == siswa_id)
        _add_branch(
            kel_base.where(TaxInvoice.status == TaxInvoiceStatus.draft)
            .order_by(TaxInvoice.updated_at.desc())
            .limit(3)
        )
        _add_branch(
            kel_base.with_only_columns(
                literal("recent").label("bucket"), *kel_base.selected_columns[1:]
            )
            .order_by(TaxInvoice.updated_at.desc())
            .limit(6)
        )
        _add_branch(
            kel_base.with_only_columns(
                literal("graded").label("bucket"), *kel_base.selected_columns[1:]
            )
            .where(TaxInvoice.score.is_not(None))
            .order_by(TaxInvoice.updated_at.desc())
            .limit(4)
        )

    if "faktur_masukan" in effective:
        mas_base = select(
            literal("todo_masukan").label("bucket"),
            literal(MODULE_MASUKAN).label("mod"),
            TaxInputInvoice.id.label("doc_id"),
            func.coalesce(
                TaxInputInvoice.seller_name,
                TaxInputInvoice.invoice_number,
                cast(literal(""), String),
            ).label("title"),
            TaxInputInvoice.tax_month.label("tax_month"),
            TaxInputInvoice.tax_year.label("tax_year"),
            cast(TaxInputInvoice.status, String).label("st"),
            TaxInputInvoice.total_ppn.label("amount"),
            TaxInputInvoice.score.label("score"),
            TaxInputInvoice.teacher_feedback.label("feedback"),
            TaxInputInvoice.updated_at.label("at"),
        ).where(TaxInputInvoice.siswa_id == siswa_id)
        _add_branch(
            mas_base.where(
                TaxInputInvoice.credit_status == TaxInputCreditStatus.not_credited,
                TaxInputInvoice.status != TaxInvoiceStatus.invalid,
            )
            .order_by(TaxInputInvoice.updated_at.desc())
            .limit(3)
        )
        _add_branch(
            mas_base.with_only_columns(
                literal("recent").label("bucket"), *mas_base.selected_columns[1:]
            )
            .order_by(TaxInputInvoice.updated_at.desc())
            .limit(6)
        )
        _add_branch(
            mas_base.with_only_columns(
                literal("graded").label("bucket"), *mas_base.selected_columns[1:]
            )
            .where(TaxInputInvoice.score.is_not(None))
            .order_by(TaxInputInvoice.updated_at.desc())
            .limit(4)
        )

    if spt_types:
        spt_base = select(
            literal("todo_spt").label("bucket"),
            cast(TaxReturn.return_type, String).label("mod"),
            TaxReturn.id.label("doc_id"),
            cast(TaxReturn.return_type, String).label("title"),
            TaxReturn.tax_month.label("tax_month"),
            TaxReturn.tax_year.label("tax_year"),
            cast(TaxReturn.status, String).label("st"),
            TaxReturn.amount_due.label("amount"),
            TaxReturn.score.label("score"),
            TaxReturn.teacher_feedback.label("feedback"),
            TaxReturn.updated_at.label("at"),
        ).where(TaxReturn.siswa_id == siswa_id, TaxReturn.return_type.in_(spt_types))
        _add_branch(
            spt_base.where(TaxReturn.status != TaxReturnStatus.reported)
            .order_by(TaxReturn.updated_at.desc())
            .limit(4)
        )
        _add_branch(
            spt_base.with_only_columns(
                literal("recent").label("bucket"), *spt_base.selected_columns[1:]
            )
            .order_by(TaxReturn.updated_at.desc())
            .limit(6)
        )
        _add_branch(
            spt_base.with_only_columns(
                literal("graded").label("bucket"), *spt_base.selected_columns[1:]
            )
            .where(TaxReturn.score.is_not(None))
            .order_by(TaxReturn.updated_at.desc())
            .limit(4)
        )

    _add_branch(
        select(
            literal("todo_billing").label("bucket"),
            literal("billing").label("mod"),
            BillingCode.id.label("doc_id"),
            BillingCode.code.label("title"),
            literal(0).label("tax_month"),
            literal(0).label("tax_year"),
            cast(BillingCode.status, String).label("st"),
            BillingCode.amount.label("amount"),
            cast(literal(None), BillingCode.amount.type).label("score"),
            cast(literal(None), String).label("feedback"),
            BillingCode.updated_at.label("at"),
        )
        .where(BillingCode.siswa_id == siswa_id, BillingCode.status == BillingStatus.unpaid)
        .order_by(BillingCode.updated_at.desc())
        .limit(3)
    )

    todos: list[SiswaTodo] = []
    recent: list[SiswaDocument] = []
    graded: list[SiswaDocument] = []
    rows = session.exec(union_all(*branches)).all()

    for (
        bucket, mod, doc_id, raw_title, tax_month, tax_year, st, amount, score, feedback, at
    ) in rows:
        is_spt = bucket == "todo_spt" or mod in SPT_TYPE_LABELS
        if bucket == "todo_billing":
            todos.append(
                SiswaTodo(
                    kind="billing",
                    module="billing",
                    id=doc_id,
                    title=f"Bayar kode billing {raw_title}",
                    detail=f"Rp {int(amount or 0):,}".replace(",", "."),
                    module_label="Pembayaran",
                    at=at,
                )
            )
            continue

        if is_spt:
            is_annual = mod in ("pph_op_tahunan", "pph_badan_tahunan")
            doc = SiswaDocument(
                module=MODULE_SPT,
                module_label="SPT Tahunan" if is_annual else MODULE_LABELS[MODULE_SPT],
                id=doc_id,
                title=SPT_TYPE_LABELS.get(mod, "SPT"),
                period=f"Tahun {tax_year}" if is_annual else _period(tax_month, tax_year),
                status=st,
                amount=amount,
                score=score,
                teacher_feedback=feedback,
                at=at,
            )
        else:
            fallback = (
                f"Faktur #{doc_id}"
                if mod in (MODULE_KELUARAN, MODULE_MASUKAN)
                else f"Bukti potong #{doc_id}"
            )
            doc = SiswaDocument(
                module=mod,
                module_label=MODULE_LABELS.get(mod, mod),
                id=doc_id,
                title=raw_title or fallback,
                period=_period(tax_month, tax_year),
                status=st,
                amount=amount,
                score=score,
                teacher_feedback=feedback,
                at=at,
            )

        if bucket == "recent":
            recent.append(doc)
        elif bucket == "graded":
            graded.append(doc)
        elif bucket == "todo_draft":
            prefix = (
                "Terbitkan faktur keluaran"
                if doc.module == MODULE_KELUARAN
                else f"Terbitkan {doc.module_label}"
            )
            todos.append(
                SiswaTodo(
                    kind="draft",
                    module=doc.module,
                    id=doc.id,
                    title=f"{prefix}: {doc.title}",
                    detail=doc.period,
                    module_label=doc.module_label,
                    at=doc.at,
                )
            )
        elif bucket == "todo_spt":
            todos.append(
                SiswaTodo(
                    kind="spt",
                    module=doc.module,
                    id=doc.id,
                    title=f"Laporkan {doc.title}",
                    detail=doc.period,
                    module_label=doc.module_label,
                    at=doc.at,
                )
            )
        elif bucket == "todo_masukan":
            todos.append(
                SiswaTodo(
                    kind="masukan",
                    module=doc.module,
                    id=doc.id,
                    title=f"Kreditkan faktur masukan: {doc.title}",
                    detail=doc.period,
                    module_label=doc.module_label,
                    at=doc.at,
                )
            )

    min_dt = datetime.min.replace(tzinfo=None)
    recent.sort(key=lambda d: d.at or min_dt, reverse=True)
    graded.sort(key=lambda d: d.at or min_dt, reverse=True)
    return todos, recent[:6], graded[:4]


def build_siswa_dashboard(session: Session, siswa: User) -> SiswaDashboard:
    from app.core.deps import get_user_effective_modules
    from app.core.modules import enabled_assignment_doc_types, enabled_spt_return_types

    sid = siswa.id
    effective = get_user_effective_modules(session, siswa)
    slip_types = _enabled_slip_types(effective)
    spt_types = enabled_spt_return_types(effective)

    classes_sq = (
        select(func.count())
        .select_from(Enrollment)
        .where(Enrollment.siswa_id == sid)
        .scalar_subquery()
    )
    tagihan_sq = (
        select(func.count())
        .select_from(Tagihan)
        .where(Tagihan.user_id == sid, Tagihan.status != TagihanStatus.lunas)
        .scalar_subquery()
        if "tagihan" in effective
        else literal(0)
    )
    classes, tagihan_open = session.exec(select(classes_sq, tagihan_sq)).one()

    grades = SiswaGradeStats()
    total_score = 0

    ebupot = StatusCounts()
    by_type: dict[str, StatusCounts] = {}
    if slip_types:
        for st_type, st, n, graded_n, graded_sum in session.exec(
            select(
                WithholdingSlip.slip_type,
                WithholdingSlip.status,
                func.count(),
                func.count(WithholdingSlip.score),
                func.coalesce(func.sum(WithholdingSlip.score), 0),
            )
            .where(
                WithholdingSlip.siswa_id == sid,
                WithholdingSlip.slip_type.in_(slip_types),
            )
            .group_by(WithholdingSlip.slip_type, WithholdingSlip.status)
        ).all():
            bucket = by_type.setdefault(_val(st_type), StatusCounts())
            setattr(bucket, _val(st), getattr(bucket, _val(st)) + n)
            setattr(ebupot, _val(st), getattr(ebupot, _val(st)) + n)
            bucket.total += n
            ebupot.total += n
            grades.reviewed += int(graded_n)
            total_score += int(graded_sum)

    keluaran = StatusCounts()
    if "faktur_keluaran" in effective:
        for st, n, graded_n, graded_sum in session.exec(
            select(
                TaxInvoice.status,
                func.count(),
                func.count(TaxInvoice.score),
                func.coalesce(func.sum(TaxInvoice.score), 0),
            )
            .where(TaxInvoice.siswa_id == sid)
            .group_by(TaxInvoice.status)
        ).all():
            setattr(keluaran, _val(st), n)
            keluaran.total += n
            grades.reviewed += int(graded_n)
            total_score += int(graded_sum)

    masukan = SiswaMasukanCounts()
    if "faktur_masukan" in effective:
        for st, cs, n, graded_n, graded_sum in session.exec(
            select(
                TaxInputInvoice.status,
                TaxInputInvoice.credit_status,
                func.count(),
                func.count(TaxInputInvoice.score),
                func.coalesce(func.sum(TaxInputInvoice.score), 0),
            )
            .where(TaxInputInvoice.siswa_id == sid)
            .group_by(TaxInputInvoice.status, TaxInputInvoice.credit_status)
        ).all():
            grades.reviewed += int(graded_n)
            total_score += int(graded_sum)
            if _val(st) == "invalid":
                continue
            setattr(masukan, _val(cs), getattr(masukan, _val(cs)) + n)
            masukan.total += n

    spt = SiswaSptCounts()
    if spt_types:
        for st, n, graded_n, graded_sum in session.exec(
            select(
                TaxReturn.status,
                func.count(),
                func.count(TaxReturn.score),
                func.coalesce(func.sum(TaxReturn.score), 0),
            )
            .where(TaxReturn.siswa_id == sid, TaxReturn.return_type.in_(spt_types))
            .group_by(TaxReturn.status)
        ).all():
            setattr(spt, _val(st), n)
            spt.total += n
            grades.reviewed += int(graded_n)
            total_score += int(graded_sum)
        spt.unreported = spt.draft + spt.awaiting_payment

    billing = SiswaBillingCounts(tagihan_open=int(tagihan_open))
    for st, n, amt in session.exec(
        select(BillingCode.status, func.count(), func.coalesce(func.sum(BillingCode.amount), 0))
        .where(BillingCode.siswa_id == sid)
        .group_by(BillingCode.status)
    ).all():
        if _val(st) == "unpaid":
            billing.unpaid = n
            billing.unpaid_amount = int(amt)
        elif _val(st) == "paid":
            billing.paid = n

    if grades.reviewed:
        grades.average = round(total_score / grades.reviewed, 1)

    todos, recent, graded = _fetch_siswa_feed(session, sid, effective, slip_types, spt_types)

    # Open assignments (top 4 + exact total via window count)
    allowed_doc_types = enabled_assignment_doc_types(effective)
    open_tugas_count = 0
    open_assignments: list[Assignment] = []
    if "tugas" in effective and allowed_doc_types:
        enrolled_cids = select(Enrollment.class_id).where(Enrollment.siswa_id == sid)
        submitted_aids = select(AssignmentSubmission.assignment_id).where(
            AssignmentSubmission.siswa_id == sid
        )
        open_rows = session.exec(
            select(Assignment, func.count().over().label("_total"))
            .where(
                Assignment.class_id.in_(enrolled_cids),
                Assignment.status == AssignmentStatus.published,
                Assignment.doc_type.in_(allowed_doc_types),
                Assignment.id.not_in(submitted_aids),
            )
            .order_by(Assignment.due_at.asc().nulls_last(), Assignment.id.desc())
            .limit(4)
        ).all()
        if open_rows:
            open_tugas_count = int(open_rows[0][1])
            open_assignments = [r[0] for r in open_rows]

    for a in open_assignments:
        due_str = (
            f"Tenggat: {a.due_at.strftime('%d/%m/%Y %H:%M')}"
            if a.due_at
            else "Tanpa tenggat"
        )
        todos.append(
            SiswaTodo(
                kind="tugas",
                module="tugas",
                id=a.id,
                title=f"Kerjakan tugas: {a.title}",
                detail=due_str,
                module_label="Tugas Kelas",
                at=a.updated_at,
            )
        )

    todo_total = (
        ebupot.draft
        + keluaran.draft
        + spt.unreported
        + billing.unpaid
        + masukan.not_credited
        + open_tugas_count
    )

    return SiswaDashboard(
        classes=int(classes),
        ebupot=ebupot,
        ebupot_by_type=by_type,
        faktur_keluaran=keluaran,
        faktur_masukan=masukan,
        spt=spt,
        billing=billing,
        grades=grades,
        todos=todos,
        todo_total=todo_total,
        open_tugas_count=open_tugas_count,
        recent=recent,
        graded=graded,
    )



# --- Tenants --------------------------------------------------------------------


def build_tenant_overviews(session: Session, tenants: list[Tenant]) -> list[TenantOverview]:
    ids = [t.id for t in tenants]
    if not ids:
        return []
    users: dict[tuple[int, str], int] = {}
    for tid, role, n in session.exec(
        select(User.tenant_id, User.role, func.count())
        .where(User.tenant_id.in_(ids))
        .group_by(User.tenant_id, User.role)
    ).all():
        users[(tid, _val(role))] = n
    kelas: dict[int, int] = {}
    active: dict[int, int] = {}
    for tid, archived, n in session.exec(
        select(SchoolClass.tenant_id, SchoolClass.archived, func.count())
        .where(SchoolClass.tenant_id.in_(ids))
        .group_by(SchoolClass.tenant_id, SchoolClass.archived)
    ).all():
        kelas[tid] = kelas.get(tid, 0) + n
        if not archived:
            active[tid] = active.get(tid, 0) + n

    active_enrollment_exists = (
        select(Enrollment.id)
        .join(SchoolClass, SchoolClass.id == Enrollment.class_id)
        .where(
            Enrollment.siswa_id == User.id,
            SchoolClass.tenant_id == User.tenant_id,
            SchoolClass.archived.is_(False),
        )
        .exists()
    )
    unenrolled: dict[int, int] = dict(
        session.exec(
            select(User.tenant_id, func.count())
            .where(
                User.tenant_id.in_(ids),
                User.role == Role.siswa,
                User.is_active.is_(True),
                ~active_enrollment_exists,
            )
            .group_by(User.tenant_id)
        ).all()
    )

    def usage(used: int, limit: int | None) -> QuotaUsage:
        # 0 / NULL = unlimited, same convention as the quota enforcement.
        lim = limit or None
        return QuotaUsage(used=used, limit=lim, full=lim is not None and used >= lim)

    today = date.today()
    out = []
    for t in tenants:
        days = (t.berlaku_sampai - today).days if t.berlaku_sampai else None
        out.append(
            TenantOverview(
                tenant_id=t.id,
                name=t.name,
                slug=t.slug,
                type=_val(t.type),
                is_active=t.is_active,
                berlaku_dari=t.berlaku_dari,
                berlaku_sampai=t.berlaku_sampai,
                days_remaining=days,
                expired=days is not None and days < 0,
                expired_soon=days is not None and days <= 30,
                guru=usage(users.get((t.id, "guru"), 0), t.max_guru),
                siswa=usage(users.get((t.id, "siswa"), 0), t.max_siswa),
                kelas=usage(kelas.get(t.id, 0), t.max_kelas),
                active_classes=active.get(t.id, 0),
                unenrolled_siswa=int(unenrolled.get(t.id, 0)),
            )
        )
    return out


def build_platform_dashboard(session: Session) -> PlatformDashboard:
    tenants = list(session.exec(select(Tenant).order_by(Tenant.name)).all())
    overviews = build_tenant_overviews(session, tenants)
    return PlatformDashboard(
        tenants_total=len(overviews),
        tenants_active=sum(1 for o in overviews if o.is_active and not o.expired),
        tenants_expiring=sum(
            1 for o in overviews if o.is_active and not o.expired and o.expired_soon
        ),
        users=session.exec(select(func.count()).select_from(User)).one(),
        classes=session.exec(select(func.count()).select_from(SchoolClass)).one(),
        tenants=overviews,
    )
