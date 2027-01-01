"""SPT Masa posting service — recompute header totals and detail lines.

Posting is pure and idempotent: it aggregates the tenant's source documents for
the SPT's period, replaces the stored detail lines, and rewrites the header
amounts. It has no side effects on the source documents — the ``spt_flag``
"is now reported" marking happens only at submit time, so a student may re-post
freely while the SPT is still a draft.
"""

from __future__ import annotations

from datetime import datetime

from sqlmodel import Session, or_, select

from app.models.billing import BillingCode, BillingLine
from app.models.enums import (
    BillingStatus,
    LbTreatment,
    SlipSptFlag,
    SlipStatus,
    SlipType,
    TaxInputCreditStatus,
    TaxInvoiceStatus,
    TaxReturnStatus,
    TaxReturnType,
)
from app.models.slip import WithholdingSlip
from app.models.tax_input_invoice import TaxInputInvoice
from app.models.tax_invoice import TaxInvoice
from app.models.tax_return import TaxReturn, TaxReturnLine
from app.schemas.tax_return import SptLampiranRow
from app.services import kjs
from app.services.faktur_retur import select_retur_keluaran, select_retur_masukan

#: Faktur Pajak codes that belong to the A-1 export table (subset of A-2).
EXPORT_CODES = frozenset({"09", "10"})

#: Lampiran codes served per SPT type: PPN tabs vs PPh tabs.
PPN_LAMPIRAN_CODES = ("a1", "a2", "b1", "b2", "b3", "c")
PPH_LAMPIRAN_CODES = ("daftar1", "daftar2", "lampiran1")
TAHUNAN_TYPES = frozenset({TaxReturnType.pph_op_tahunan, TaxReturnType.pph_badan_tahunan})


def is_tahunan(return_type: TaxReturnType | str) -> bool:
    """Whether ``return_type`` is an annual return (SPT Tahunan OP or Badan)."""
    val = getattr(return_type, "value", str(return_type))
    return val in ("pph_op_tahunan", "pph_badan_tahunan")


def lampiran_rows(
    session: Session, tax_return: TaxReturn, kode: str
) -> list[SptLampiranRow]:
    """Detail rows behind one SPT lampiran tab, from the posting source sets.

    Every document-returning tab reuses the ``select_*`` selectors that feed
    :func:`posting`, so lampiran totals always match the Induk aggregates.
    Empty tabs (``b1``/``b3``/``c``/``daftar2``) have no source module yet.
    """
    normalized = kode.lower()
    if tax_return.return_type == TaxReturnType.ppn:
        if normalized not in PPN_LAMPIRAN_CODES:
            raise ValueError(f"Lampiran {kode} tidak berlaku untuk SPT Masa PPN")
        if normalized == "a1":
            invoices = [
                inv
                for inv in select_ppn_keluaran(session, tax_return)
                if inv.transaction_code in EXPORT_CODES
            ]
            return [
                SptLampiranRow(
                    nama=inv.buyer_name,
                    identitas=inv.buyer_identity_number,
                    nomor_dokumen=inv.invoice_number,
                    tanggal_dokumen=inv.invoice_date,
                    dpp=inv.total_dpp,
                    ppn=inv.total_ppn,
                    ppnbm=inv.total_ppnbm,
                    source_type="tax_invoice",
                    source_id=inv.id,
                )
                for inv in invoices
            ]
        if normalized == "a2":
            return [
                SptLampiranRow(
                    nama=inv.buyer_name,
                    identitas=inv.buyer_identity_number,
                    nomor_dokumen=inv.invoice_number,
                    tanggal_dokumen=inv.invoice_date,
                    dpp=inv.total_dpp,
                    ppn=inv.total_ppn,
                    ppnbm=inv.total_ppnbm,
                    source_type="tax_invoice",
                    source_id=inv.id,
                )
                for inv in select_ppn_keluaran(session, tax_return)
            ]
        if normalized == "b2":
            return [
                SptLampiranRow(
                    nama=inv.seller_name or "-",
                    identitas=inv.seller_npwp,
                    nomor_dokumen=inv.invoice_number,
                    tanggal_dokumen=inv.invoice_date,
                    dpp=inv.total_dpp,
                    ppn=inv.total_ppn,
                    ppnbm=inv.total_ppnbm,
                    source_type="tax_input_invoice",
                    source_id=inv.id,
                )
                for inv in select_ppn_masukan(session, tax_return)
            ]
        # b1 (impor/PIB), b3 (masukan tak dapat dikreditkan — menunggu plan
        # 008), c (retur): belum ada modul sumber.
        return []
    if normalized not in PPH_LAMPIRAN_CODES:
        raise ValueError(f"Lampiran {kode} tidak berlaku untuk SPT Masa PPh")
    if normalized == "daftar1":
        return [_slip_row(session, slip) for slip in select_sp_slips(session, tax_return)]
    if normalized == "lampiran1":
        return [_slip_row(session, slip) for slip in select_pph_slips(session, tax_return)]
    # daftar2 (dokumen yang dipersamakan): menu masih Segera hadir.
    return []


def _slip_row(session: Session, slip: WithholdingSlip) -> SptLampiranRow:
    tanggal = slip.document_date
    if tanggal is None and slip.issued_at is not None:
        tanggal = slip.issued_at.date()
    return SptLampiranRow(
        # SP (setor sendiri) has no counterparty: the depositor is the row.
        nama=slip.recipient_name or slip.withholder_name or "-",
        identitas=slip.recipient_identity_number or slip.withholder_npwp,
        nomor_dokumen=slip.withholding_number,
        tanggal_dokumen=tanggal,
        kjs=_slip_kjs(slip),
        pph=slip.income_tax,
        source_type="withholding_slip",
        source_id=slip.id,
    )
#: Faktur Pajak kode → (Bagian I section, label) mapping, as the real form
#: groups penyerahan rows by FP kode.
PENYERAHAN_SECTIONS: dict[str, tuple[str, str]] = {
    "09": ("I_A1", "Ekspor BKP/BKP Tidak Berwujud/JKP"),
    "10": ("I_A1", "Ekspor BKP/BKP Tidak Berwujud/JKP"),
    "04": ("I_A2", "Penyerahan dengan DPP Nilai Lain (FP Kode 04 dan 05)"),
    "05": ("I_A2", "Penyerahan dengan DPP Nilai Lain (FP Kode 04 dan 05)"),
    "06": ("I_A3", "Penyerahan kepada Turis sesuai Pasal 16E (FP Kode 06)"),
    "01": ("I_A4", "Penyerahan lainnya (FP Kode 01)"),
    "02": ("I_A6", "Penyerahan yang dipungut oleh Pemungut PPN (FP Kode 02 dan 03)"),
    "03": ("I_A6", "Penyerahan yang dipungut oleh Pemungut PPN (FP Kode 02 dan 03)"),
    "07": ("I_A7", "Penyerahan mendapat fasilitas PPN/PPnBM Tidak Dipungut (FP Kode 07)"),
    "08": ("I_A8", "Penyerahan mendapat fasilitas PPN/PPnBM Dibebaskan (FP Kode 08)"),
}

#: Faktur Pajak kode → (Bagian II section, label) for credited Pajak Masukan.
MASUKAN_SECTIONS: dict[str, tuple[str, str]] = {
    "04": ("II_B", "Perolehan dengan DPP Nilai Lain (FP Kode 04 dan 05)"),
    "05": ("II_B", "Perolehan dengan DPP Nilai Lain (FP Kode 04 dan 05)"),
    "02": ("II_D", "Perolehan sebagai Pemungut PPN (FP Kode 02 dan 03)"),
    "03": ("II_D", "Perolehan sebagai Pemungut PPN (FP Kode 02 dan 03)"),
}

KOMPENSASI_CODE = "-"
KOMPENSASI_DESCRIPTION = "Kompensasi kelebihan Pajak Masukan"


def compute_available_overpayment(session: Session, tax_return: TaxReturn) -> int:
    """Sisa lebih bayar PPN dari semua SPT PPN yang sudah dilaporkan sebelum periode ini.

    Sisa = Σ lebih bayar tercatat − Σ kompensasi yang sudah dipakai. A carryover
    survives until a later SPT consumes it through its own II.E row.
    SPT yang lebih bayarnya direstitusi tidak ikut: saldonya keluar dari rantai.
    """
    earlier = session.exec(
        select(TaxReturn).where(
            TaxReturn.tenant_id == tax_return.tenant_id,
            TaxReturn.siswa_id == tax_return.siswa_id,
            TaxReturn.return_type == TaxReturnType.ppn,
            TaxReturn.status == TaxReturnStatus.reported,
            TaxReturn.id != tax_return.id,
            or_(
                TaxReturn.lb_treatment.is_(None),
                TaxReturn.lb_treatment != LbTreatment.restitusi,
            ),
            (
                (TaxReturn.tax_year < tax_return.tax_year)
                | (
                    (TaxReturn.tax_year == tax_return.tax_year)
                    & (TaxReturn.tax_month < tax_return.tax_month)
                )
            ),
        )
    ).all()
    lebih = sum(r.ppn_lebih_bayar for r in earlier)
    dipakai = sum(r.kompensasi_lebih_bayar for r in earlier)
    return max(lebih - dipakai, 0)


def select_ppn_keluaran(session: Session, tax_return: TaxReturn) -> list[TaxInvoice]:
    """Issued faktur keluaran of the SPT period — the Bagian I source set."""
    return list(
        session.exec(
            select(TaxInvoice).where(
                TaxInvoice.tenant_id == tax_return.tenant_id,
                TaxInvoice.siswa_id == tax_return.siswa_id,
                TaxInvoice.tax_year == tax_return.tax_year,
                TaxInvoice.tax_month == tax_return.tax_month,
                TaxInvoice.status == TaxInvoiceStatus.issued,
            )
        ).all()
    )


def select_ppn_masukan(session: Session, tax_return: TaxReturn) -> list[TaxInputInvoice]:
    """Credited faktur masukan of the SPT period — the Bagian II source set."""
    return list(
        session.exec(
            select(TaxInputInvoice).where(
                TaxInputInvoice.tenant_id == tax_return.tenant_id,
                TaxInputInvoice.siswa_id == tax_return.siswa_id,
                TaxInputInvoice.tax_year == tax_return.tax_year,
                TaxInputInvoice.tax_month == tax_return.tax_month,
                TaxInputInvoice.credit_status == TaxInputCreditStatus.credited,
            )
        ).all()
    )


def select_pph_slips(session: Session, tax_return: TaxReturn) -> list[WithholdingSlip]:
    """Issued withholding slips of the SPT period — the Induk B source set.

    PPh unifikasi aggregates BPPU/BP26; SPT PPh 21/26 aggregates the
    monthly-slip set (BPMP/BP26/BP21).
    """
    if _is_pph21_26(tax_return.return_type):
        source_types = PPh_21_26_SOURCE_TYPES
    else:
        source_types = (SlipType.bppu, SlipType.bp26, SlipType.bp23)  # bp23: legacy rows only
    return list(
        session.exec(
            select(WithholdingSlip).where(
                WithholdingSlip.tenant_id == tax_return.tenant_id,
                WithholdingSlip.siswa_id == tax_return.siswa_id,
                WithholdingSlip.tax_year == tax_return.tax_year,
                WithholdingSlip.tax_month == tax_return.tax_month,
                WithholdingSlip.status == SlipStatus.issued,
                WithholdingSlip.slip_type.in_(source_types),
            )
        ).all()
    )


def select_sp_slips(session: Session, tax_return: TaxReturn) -> list[WithholdingSlip]:
    """Issued setor-sendiri (SP) slips of the SPT period — the DAFTAR-I source."""
    return list(
        session.exec(
            select(WithholdingSlip).where(
                WithholdingSlip.tenant_id == tax_return.tenant_id,
                WithholdingSlip.siswa_id == tax_return.siswa_id,
                WithholdingSlip.tax_year == tax_return.tax_year,
                WithholdingSlip.tax_month == tax_return.tax_month,
                WithholdingSlip.status == SlipStatus.issued,
                WithholdingSlip.slip_type == SlipType.sp,
            )
        ).all()
    )


def _net_retur(aggregated: dict, key: tuple[str, str], ret) -> None:
    row = aggregated.setdefault(key, {"dpp": 0, "dpp_nilai_lain": 0, "ppn": 0, "ppnbm": 0})
    row["dpp"] -= ret.total_dpp
    row["dpp_nilai_lain"] -= ret.total_dpp_other
    row["ppn"] -= ret.total_ppn
    row["ppnbm"] -= ret.total_ppnbm


def _ppn_lines(session: Session, tax_return: TaxReturn) -> list[TaxReturnLine]:
    """Aggregate Bagian I (issued faktur keluaran) and Bagian II (credited masukan)."""
    aggregated: dict[tuple[str, str], dict[str, int]] = {}

    for invoice in select_ppn_keluaran(session, tax_return):
        section, _label = PENYERAHAN_SECTIONS.get(
            invoice.transaction_code, ("I_A4", "Penyerahan lainnya")
        )
        row = aggregated.setdefault(
            (section, invoice.transaction_code),
            {"dpp": 0, "dpp_nilai_lain": 0, "ppn": 0, "ppnbm": 0},
        )
        row["dpp"] += invoice.total_dpp
        row["dpp_nilai_lain"] += invoice.total_dpp_other
        row["ppn"] += invoice.total_ppn
        row["ppnbm"] += invoice.total_ppnbm

    for invoice in select_ppn_masukan(session, tax_return):
        section, _label = MASUKAN_SECTIONS.get(
            invoice.transaction_code, ("II_C", "Perolehan lainnya (FP Kode 01, 09 dan 10)")
        )
        row = aggregated.setdefault(
            (section, invoice.transaction_code),
            {"dpp": 0, "dpp_nilai_lain": 0, "ppn": 0, "ppnbm": 0},
        )
        row["dpp"] += invoice.total_dpp
        row["dpp_nilai_lain"] += invoice.total_dpp_other
        row["ppn"] += invoice.total_ppn
        row["ppnbm"] += invoice.total_ppnbm

    # Retur Pajak: issued returns of the period net down the original kode's row
    # (retur Pajak Keluaran reduce output tax, creditable retur Pajak Masukan reduce
    # credited input tax). A row may go negative when the retur outweighs the period.
    returns_keluaran = select_retur_keluaran(
        session,
        tenant_id=tax_return.tenant_id,
        siswa_id=tax_return.siswa_id,
        tax_year=tax_return.tax_year,
        tax_month=tax_return.tax_month,
    )
    for ret, original in returns_keluaran:
        section, _label = PENYERAHAN_SECTIONS.get(
            original.transaction_code, ("I_A4", "Penyerahan lainnya")
        )
        _net_retur(aggregated, (section, original.transaction_code), ret)
    returns_masukan = select_retur_masukan(
        session,
        tenant_id=tax_return.tenant_id,
        siswa_id=tax_return.siswa_id,
        tax_year=tax_return.tax_year,
        tax_month=tax_return.tax_month,
    )
    for ret, original in returns_masukan:
        section, _label = MASUKAN_SECTIONS.get(
            original.transaction_code, ("II_C", "Perolehan lainnya (FP Kode 01, 09 dan 10)")
        )
        _net_retur(aggregated, (section, original.transaction_code), ret)

    lines = [
        TaxReturnLine(
            return_id=tax_return.id,
            section=section,
            code=code,
            description=_label_for(section),
            dpp=amounts["dpp"],
            dpp_nilai_lain=amounts["dpp_nilai_lain"],
            ppn=amounts["ppn"],
            ppnbm=amounts["ppnbm"],
        )
        for (section, code), amounts in aggregated.items()
    ]
    # The II.E compensation row appears whenever a carryover is consumed.
    masukan_for_kompensasi = select_ppn_masukan(session, tax_return)
    kompensasi = min(
        compute_available_overpayment(session, tax_return),
        sum(invoice.total_ppn for invoice in masukan_for_kompensasi),
    )
    if kompensasi > 0:
        lines.append(
            TaxReturnLine(
                return_id=tax_return.id,
                section="II_E",
                code=KOMPENSASI_CODE,
                description=KOMPENSASI_DESCRIPTION,
                ppn=kompensasi,
            )
        )
    return lines


#: Source slips for an SPT PPh 21/26 period: monthly employee slips plus the
#: article-26 and one-off article-21 slips of the same month.
PPh_21_26_SOURCE_TYPES: tuple[SlipType, ...] = (SlipType.bpmp, SlipType.bp26, SlipType.bp21)


def _pph21_lines(session: Session, tax_return: TaxReturn) -> list[TaxReturnLine]:
    """Induk rows for SPT PPh 21/26: one zero row per known KJS + aggregation.

    Mirrors :func:`_pph_lines` but scoped to the monthly-slip source set and
    grouped by the PPh 21/26 KJS catalog.
    """
    aggregated: dict[str, dict[str, int]] = {}
    for slip in select_pph_slips(session, tax_return):
        row = aggregated.setdefault(
            _slip_kjs(slip), {"setor_sendiri": 0, "pemotongan": 0, "ditanggung_pemerintah": 0}
        )
        row["pemotongan"] += slip.income_tax

    lines = []
    for pasal, kjs_codes in kjs.KJS_PPH_21_26.items():
        for kjs_code in kjs_codes:
            amounts = aggregated.get(
                kjs_code,
                {"setor_sendiri": 0, "pemotongan": 0, "ditanggung_pemerintah": 0},
            )
            lines.append(
                TaxReturnLine(
                    return_id=tax_return.id,
                    section=pasal,
                    code=kjs_code,
                    description=f"KJS:{kjs_code}",
                    setor_sendiri=amounts["setor_sendiri"],
                    pemotongan=amounts["pemotongan"],
                    ditanggung_pemerintah=amounts["ditanggung_pemerintah"],
                )
            )
    lines.extend(
        _unlisted_kjs_lines(
            tax_return, aggregated, kjs.KJS_PPH_21_26, fallback_section="pasal_26"
        )
    )
    return lines


def _unlisted_kjs_lines(
    tax_return: TaxReturn,
    aggregated: dict[str, dict[str, int]],
    known: dict[str, list[str]],
    *,
    fallback_section: str,
) -> list[TaxReturnLine]:
    """Rows for slip KJS codes missing from the catalog lists, so their amounts
    are never silently dropped from the Induk."""
    listed = {code for codes in known.values() for code in codes}
    lines = []
    for kjs_code in sorted(set(aggregated) - listed):
        section = kjs.pasal_for_kjs(kjs_code)
        if section not in known:
            section = fallback_section
        amounts = aggregated[kjs_code]
        lines.append(
            TaxReturnLine(
                return_id=tax_return.id,
                section=section,
                code=kjs_code,
                description=f"KJS:{kjs_code}",
                setor_sendiri=amounts["setor_sendiri"],
                pemotongan=amounts["pemotongan"],
                ditanggung_pemerintah=amounts["ditanggung_pemerintah"],
            )
        )
    return lines


def _slip_pasal(slip: WithholdingSlip) -> str:
    mapped = kjs.pasal_for_kjs(slip.kap_kjs or "")
    if mapped:
        return mapped
    if slip.slip_type in (SlipType.bppu, SlipType.bp23):
        return "pasal_23"
    if slip.slip_type == SlipType.bpmp:
        return "pasal_21"
    return "pasal_26"


def _slip_kjs(slip: WithholdingSlip) -> str:
    if slip.kap_kjs:
        return slip.kap_kjs
    if slip.slip_type == SlipType.bpmp:
        return kjs.KJS_BPMP_DEFAULT
    return kjs.KJS_BP26_DEFAULT if slip.slip_type == SlipType.bp26 else kjs.KJS_BP23_DEFAULT


def _is_pph21_26(return_type: TaxReturnType) -> bool:
    """Either spelling (local ``pph_21_26`` + Fase ``pph21_26``) selects SPT 21/26."""
    return return_type in (TaxReturnType.pph_21_26, TaxReturnType.pph21_26)


def _pph_lines(session: Session, tax_return: TaxReturn) -> list[TaxReturnLine]:
    """Induk B rows: one zero row per known KJS, plus aggregation of issued slips.

    pph_unifikasi aggregates BP23/BP26/BPPU. SPT PPh 21/26 under either
    spelling is served by :func:`_pph21_lines` via :func:`posting`.
    """
    aggregated: dict[str, dict[str, int]] = {}
    for slip in select_pph_slips(session, tax_return):
        row = aggregated.setdefault(
            _slip_kjs(slip), {"setor_sendiri": 0, "pemotongan": 0, "ditanggung_pemerintah": 0}
        )
        row["pemotongan"] += slip.income_tax

    lines = []
    for pasal, kjs_codes in kjs.KJS_PPH_UNIFIKASI.items():
        for kjs_code in kjs_codes:
            amounts = aggregated.get(
                kjs_code,
                {"setor_sendiri": 0, "pemotongan": 0, "ditanggung_pemerintah": 0},
            )
            lines.append(
                TaxReturnLine(
                    return_id=tax_return.id,
                    section=pasal,
                    code=kjs_code,
                    description=f"KJS:{kjs_code}",
                    setor_sendiri=amounts["setor_sendiri"],
                    pemotongan=amounts["pemotongan"],
                    ditanggung_pemerintah=amounts["ditanggung_pemerintah"],
                )
            )
    lines.extend(
        _unlisted_kjs_lines(
            tax_return, aggregated, kjs.KJS_PPH_UNIFIKASI, fallback_section="pasal_4_2"
        )
    )
    return lines


def _label_for(section: str) -> str:
    for _code, (sec, label) in PENYERAHAN_SECTIONS.items():
        if sec == section:
            return label
    for _code, (sec, label) in MASUKAN_SECTIONS.items():
        if sec == section:
            return label
    return section


def posting(session: Session, tax_return: TaxReturn) -> TaxReturn:
    """Recompute header amounts and replace the detail lines. Idempotent."""
    if is_tahunan(tax_return.return_type):
        from app.services.spt_tahunan_calc import calculate_spt_badan, calculate_spt_op

        if tax_return.return_type == TaxReturnType.pph_op_tahunan:
            updated_payload, calc = calculate_spt_op(
                session, tax_return.payload, tax_return.tax_year
            )
            kap = kjs.KJS_PPH_29_OP
            desc = f"PPh Pasal 29 Orang Pribadi Tahun Pajak {tax_return.tax_year}"
        else:
            updated_payload, calc = calculate_spt_badan(
                session, tax_return.payload, tax_return.tax_year
            )
            kap = kjs.KJS_PPH_29_BADAN
            desc = f"PPh Pasal 29 Badan Tahun Pajak {tax_return.tax_year}"

        tax_return.payload = updated_payload
        tax_return.period_type = "tahunan"
        tax_return.total_income_tax = int(calc.get("pph_terutang", 0))
        tax_return.amount_due = int(calc.get("pph_kurang_bayar", 0))
        tax_return.penyerahan_dpp = tax_return.penyerahan_dpp_nilai_lain = 0
        tax_return.penyerahan_ppn = tax_return.penyerahan_ppnbm = 0
        tax_return.masukan_dpp = tax_return.masukan_dpp_nilai_lain = 0
        tax_return.masukan_ppn = tax_return.kompensasi_lebih_bayar = 0
        tax_return.ppn_kurang_bayar = tax_return.ppn_lebih_bayar = 0
        lines = [
            TaxReturnLine(
                return_id=tax_return.id,
                section="pph_tahunan",
                code=kap,
                description=desc,
                setor_sendiri=tax_return.amount_due,
                pemotongan=tax_return.amount_due,
            )
        ]
    elif tax_return.return_type == TaxReturnType.ppn:
        lines = _ppn_lines(session, tax_return)
        keluaran_lines = [line for line in lines if line.section.startswith("I_")]
        masukan_lines = [
            line for line in lines if line.section.startswith("II_") and line.section != "II_E"
        ]
        tax_return.penyerahan_dpp = sum(line.dpp for line in keluaran_lines)
        tax_return.penyerahan_dpp_nilai_lain = sum(
            line.dpp_nilai_lain for line in keluaran_lines
        )
        tax_return.penyerahan_ppn = sum(line.ppn for line in keluaran_lines)
        tax_return.penyerahan_ppnbm = sum(line.ppnbm for line in keluaran_lines)
        kompensasi = next((line.ppn for line in lines if line.section == "II_E"), 0)
        tax_return.masukan_dpp = sum(line.dpp for line in masukan_lines)
        tax_return.masukan_dpp_nilai_lain = sum(line.dpp_nilai_lain for line in masukan_lines)
        tax_return.masukan_ppn = sum(line.ppn for line in masukan_lines)
        tax_return.kompensasi_lebih_bayar = kompensasi
        sisa = tax_return.penyerahan_ppn - tax_return.masukan_ppn - kompensasi
        tax_return.ppn_kurang_bayar = max(sisa, 0)
        tax_return.ppn_lebih_bayar = max(-sisa, 0)
        tax_return.total_income_tax = 0
        tax_return.amount_due = tax_return.ppn_kurang_bayar
    else:
        if _is_pph21_26(tax_return.return_type):
            lines = _pph21_lines(session, tax_return)
        else:
            lines = _pph_lines(session, tax_return)
        tax_return.total_income_tax = sum(line.pemotongan for line in lines)
        tax_return.amount_due = tax_return.total_income_tax
        tax_return.penyerahan_dpp = tax_return.penyerahan_dpp_nilai_lain = 0
        tax_return.penyerahan_ppn = tax_return.penyerahan_ppnbm = 0
        tax_return.masukan_dpp = tax_return.masukan_dpp_nilai_lain = 0
        tax_return.masukan_ppn = tax_return.kompensasi_lebih_bayar = 0
        tax_return.ppn_kurang_bayar = tax_return.ppn_lebih_bayar = 0

    # Replace the snapshot wholesale — delete-then-insert keeps posting re-runnable.
    for existing in session.exec(
        select(TaxReturnLine).where(TaxReturnLine.return_id == tax_return.id)
    ).all():
        session.delete(existing)
    session.add(tax_return)
    session.flush()
    for line in lines:
        line.id = None
        session.add(line)
    session.flush()
    return tax_return


def generate_billing_code(session: Session, tax_return: TaxReturn, kap_kjs: str) -> str:
    """15-digit kode billing: {KAP-KJS digits:6}{MM:2}{YY:2}{serial:5}.

    Serial runs per tenant per year; the advisory lock serialises concurrent
    generations exactly like NSFP numbering does.
    """
    return generate_code(
        session,
        tenant_id=tax_return.tenant_id,
        tax_month=tax_return.tax_month,
        tax_year=tax_return.tax_year,
        kap_kjs=kap_kjs,
    )


def generate_code(
    session: Session, *, tenant_id: int, tax_month: int, tax_year: int, kap_kjs: str
) -> str:
    """Shared serial allocator for SPT and self-service billing (no duplicates).

    Serial counts every 15-digit code of the tenant, so SPT and mandiri codes
    never collide even though they serve different obligations.
    """
    from sqlalchemy import text as sa_text
    from sqlmodel import func

    session.execute(
        sa_text("SELECT pg_advisory_xact_lock(:key1, :key2)"),
        {"key1": tenant_id, "key2": 20_000_000 + tax_year},
    )
    used = session.exec(
        select(BillingCode.code).where(
            BillingCode.tenant_id == tenant_id,
            func.length(BillingCode.code) == 15,
        )
    ).all()
    serials = [int(c[-5:]) for c in used if c[-5:].isdigit()]
    serial = max(serials, default=0) + 1
    if serial > 99_999:
        raise ValueError("Serial kode billing melebihi kapasitas tahun berjalan")
    digits = kap_kjs.replace("-", "")[:6].ljust(6, "0")
    return f"{digits}{tax_month:02d}{tax_year % 100:02d}{serial:05d}"


def billing_line_rows_for_spt(
    session: Session, tax_return: TaxReturn
) -> list[tuple[str, str, int]]:
    """(kap_kjs, masa_pajak, amount) rows for one billing: 1 row per KJS terutang."""
    masa = f"{tax_return.tax_month:02d}{tax_return.tax_year}"
    if tax_return.return_type == TaxReturnType.ppn:
        return [(kjs.KJS_PPN_MASA, masa, tax_return.amount_due)]
    if tax_return.return_type == TaxReturnType.pph_op_tahunan:
        return [(kjs.KJS_PPH_29_OP, masa, tax_return.amount_due)]
    if tax_return.return_type == TaxReturnType.pph_badan_tahunan:
        return [(kjs.KJS_PPH_29_BADAN, masa, tax_return.amount_due)]
    lines = session.exec(
        select(TaxReturnLine).where(TaxReturnLine.return_id == tax_return.id)
    ).all()
    per_kjs: dict[str, int] = {}
    for line in lines:
        if line.pemotongan > 0:
            per_kjs[line.code] = per_kjs.get(line.code, 0) + line.pemotongan
    if not per_kjs:
        top = max(lines, key=lambda line: line.pemotongan, default=None)
        kap = top.code if top is not None and top.pemotongan > 0 else "-"
        return [(kap, masa, tax_return.amount_due)]
    return [(code, masa, amount) for code, amount in sorted(per_kjs.items())]


def sync_billing_lines(
    session: Session, billing: BillingCode, rows: list[tuple[str, str, int]]
) -> None:
    """Replace a billing's lines wholesale; total = sum(lines)."""
    for existing in session.exec(
        select(BillingLine).where(BillingLine.billing_id == billing.id)
    ).all():
        session.delete(existing)
    session.flush()
    for kap_kjs, masa_pajak, amount in rows:
        session.add(
            BillingLine(
                billing_id=billing.id,
                kap_kjs=kap_kjs,
                masa_pajak=masa_pajak,
                amount=amount,
            )
        )
    billing.amount = sum(amount for _, _, amount in rows)
    session.add(billing)
    session.flush()


def ensure_billing(session: Session, tax_return: TaxReturn) -> BillingCode:
    """Return the SPT's active unpaid billing, creating one only if needed.

    Re-submitting an awaiting-payment SPT never doubles the billing — the same
    code stays valid until it is paid, as in the real portal.
    """

    existing = session.exec(
        select(BillingCode).where(
            BillingCode.spt_id == tax_return.id,
            BillingCode.status == BillingStatus.unpaid,
        )
    ).first()
    if existing is not None:
        return existing

    uraian: str | None = None
    if tax_return.return_type == TaxReturnType.ppn:
        kap_kjs = kjs.KJS_PPN_MASA
    elif tax_return.return_type == TaxReturnType.pph_op_tahunan:
        kap_kjs = kjs.KJS_PPH_29_OP
        uraian = f"PPh Pasal 29 Orang Pribadi Tahun Pajak {tax_return.tax_year}"
    elif tax_return.return_type == TaxReturnType.pph_badan_tahunan:
        kap_kjs = kjs.KJS_PPH_29_BADAN
        uraian = f"PPh Pasal 29 Badan Tahun Pajak {tax_return.tax_year}"
    else:
        lines = session.exec(
            select(TaxReturnLine).where(TaxReturnLine.return_id == tax_return.id)
        ).all()
        top = max(lines, key=lambda line: line.pemotongan, default=None)
        kap_kjs = top.code if top is not None and top.pemotongan > 0 else "-"
    billing = BillingCode(
        tenant_id=tax_return.tenant_id,
        siswa_id=tax_return.siswa_id,
        spt_id=tax_return.id,
        code=generate_billing_code(session, tax_return, kap_kjs),
        amount=tax_return.amount_due,
        kap_kjs=kap_kjs,
        masa_pajak=f"{tax_return.tax_month:02d}{tax_return.tax_year}",
        uraian=uraian,
    )
    session.add(billing)
    session.flush()
    sync_billing_lines(
        session, billing, billing_line_rows_for_spt(session, tax_return)
    )
    return billing


def generate_bpe_number(session: Session, tax_return: TaxReturn) -> str:
    """BPE number ``BPE-SIM-{urut:05d}/{YYYY}``, sequential per tenant per year.

    Same advisory-lock pattern as NSFP and billing numbering: the
    transaction-level lock serialises concurrent reports of the same tenant +
    year, so ``MAX(serial) + 1`` cannot race. The SIM prefix marks the number
    as a learning-simulator artefact (never the real ``BPE-…/CT/KPP.`` shape).
    """
    from sqlalchemy import text as sa_text

    session.execute(
        sa_text("SELECT pg_advisory_xact_lock(:key1, :key2)"),
        {"key1": tax_return.tenant_id, "key2": 30_000_000 + tax_return.tax_year},
    )
    prefix = f"BPE-SIM-%/{tax_return.tax_year}"
    existing = session.exec(
        select(TaxReturn.bpe_number).where(
            TaxReturn.tenant_id == tax_return.tenant_id,
            TaxReturn.bpe_number.is_not(None),
            TaxReturn.bpe_number.like(prefix),
        )
    ).all()
    serials = [
        int(number[8:13])
        for number in existing
        if len(number) == 18 and number[8:13].isdigit()
    ]
    serial = max(serials, default=0) + 1
    if serial > 99_999:
        raise ValueError("Serial BPE melebihi kapasitas tahun berjalan")
    return f"BPE-SIM-{serial:05d}/{tax_return.tax_year}"


def mark_reported(session: Session, tax_return: TaxReturn, *, now: datetime) -> TaxReturn:
    """Single place that turns an SPT into ``reported``.

    Fills ``status``, ``received_at``/``submitted_at`` and ``bpe_number``,
    then flags the source documents via :func:`mark_sources_reported`.
    """
    mark_sources_reported(session, tax_return)
    tax_return.status = TaxReturnStatus.reported
    tax_return.received_at = now
    tax_return.submitted_at = now
    if not tax_return.bpe_number:
        tax_return.bpe_number = generate_bpe_number(session, tax_return)
    session.add(tax_return)
    return tax_return


def mark_sources_reported(session: Session, tax_return: TaxReturn) -> None:
    """Set ``spt_flag = reported_in_spt`` on every source document of the period.

    This is the "posting SPT" effect visible in the source-document modules: a
    faktur/bupot that made it into a filed SPT carries the flag thereafter.
    Annual SPTs do NOT mutate monthly ``spt_flag`` on source slips.
    """
    if is_tahunan(tax_return.return_type):
        return
    if tax_return.return_type == TaxReturnType.ppn:
        for invoice in select_ppn_keluaran(session, tax_return):
            invoice.spt_flag = SlipSptFlag.reported_in_spt
            session.add(invoice)
        for invoice in select_ppn_masukan(session, tax_return):
            invoice.spt_flag = SlipSptFlag.reported_in_spt
            session.add(invoice)
    else:
        for slip in select_pph_slips(session, tax_return):
            slip.spt_flag = SlipSptFlag.reported_in_spt
            session.add(slip)
