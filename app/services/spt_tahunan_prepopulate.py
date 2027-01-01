"""Prepopulation service for SPT Tahunan OP & Badan.

Pulls annual issued withholding slips (BPMP→A1/A2, BP21, BPPU), paid PPh 25 /
UMKM billing codes, and optional e-Faktur annual turnover reference without
mutating monthly ``WithholdingSlip.spt_flag`` state.
"""

from __future__ import annotations

from sqlmodel import Session, select

from app.models.billing import BillingCode
from app.models.enums import (
    BillingStatus,
    SlipStatus,
    SlipTaxNature,
    SlipType,
    TaxInvoiceStatus,
    TaxReturnType,
)
from app.models.slip import WithholdingSlip
from app.models.tax_invoice import TaxInvoice
from app.models.tax_return import TaxReturn
from app.schemas.spt_tahunan import (
    BadanFinalRow,
    BadanKreditPajakRow,
    OpBuktiPotongRow,
    OpFinalRow,
    OpPekerjaanRow,
    SptBadanPayload,
    SptOpPayload,
)
from app.services import kjs
from app.services.spt_tahunan_calc import (
    calculate_spt_badan,
    calculate_spt_op,
    default_badan_payload,
    default_op_payload,
)


def _year_slips(
    session: Session, tax_return: TaxReturn, slip_types: tuple[SlipType, ...]
) -> list[WithholdingSlip]:
    return list(
        session.exec(
            select(WithholdingSlip)
            .where(
                WithholdingSlip.tenant_id == tax_return.tenant_id,
                WithholdingSlip.siswa_id == tax_return.siswa_id,
                WithholdingSlip.tax_year == tax_return.tax_year,
                WithholdingSlip.status == SlipStatus.issued,
                WithholdingSlip.slip_type.in_(slip_types),
            )
            .order_by(WithholdingSlip.tax_month, WithholdingSlip.id)
        ).all()
    )


def _year_paid_billings(session: Session, tax_return: TaxReturn) -> list[BillingCode]:
    year_suffix = str(tax_return.tax_year)
    rows = list(
        session.exec(
            select(BillingCode).where(
                BillingCode.tenant_id == tax_return.tenant_id,
                BillingCode.siswa_id == tax_return.siswa_id,
                BillingCode.status == BillingStatus.paid,
            )
        ).all()
    )
    return [b for b in rows if b.masa_pajak.endswith(year_suffix)]


def _year_faktur_omzet(session: Session, tax_return: TaxReturn) -> int:
    invoices = session.exec(
        select(TaxInvoice).where(
            TaxInvoice.tenant_id == tax_return.tenant_id,
            TaxInvoice.siswa_id == tax_return.siswa_id,
            TaxInvoice.tax_year == tax_return.tax_year,
            TaxInvoice.status == TaxInvoiceStatus.issued,
        )
    ).all()
    return sum(int(inv.total_dpp) for inv in invoices)


def prepopulate_spt_tahunan(
    session: Session, tax_return: TaxReturn
) -> tuple[dict, int, int, int, list[str]]:
    """Populate annual SPT payload from issued slips & paid billings.

    Returns ``(updated_payload, imported_slips, imported_billings, ref_omzet, notes)``.
    """
    notes: list[str] = []
    imported_slips = 0
    imported_billings = 0
    ref_omzet = _year_faktur_omzet(session, tax_return)

    if tax_return.return_type == TaxReturnType.pph_op_tahunan:
        base = tax_return.payload or default_op_payload()
        model = SptOpPayload.model_validate(base)

        existing_bupot_ids = {
            r.source_slip_id for r in model.l1_bukti_potong if r.source_slip_id is not None
        }
        existing_work_ids = {
            r.source_slip_id for r in model.l1_pekerjaan if r.source_slip_id is not None
        }
        existing_final_ids = {
            r.source_slip_id for r in model.l2_final if r.source_slip_id is not None
        }

        slips = _year_slips(session, tax_return, (SlipType.bpmp, SlipType.bp21, SlipType.bppu))
        # Group BPMP by employer (withholder_npwp + withholder_name) to mirror BPA1/BPA2
        bpmp_groups: dict[tuple[str, str], list[WithholdingSlip]] = {}
        for s in slips:
            if s.slip_type == SlipType.bpmp:
                key = (s.withholder_npwp or "-", s.withholder_name or "Pemberi Kerja")
                bpmp_groups.setdefault(key, []).append(s)

        for (npwp, nama), group in bpmp_groups.items():
            anchor_id = group[0].id
            if anchor_id in existing_work_ids and anchor_id in existing_bupot_ids:
                continue
            annual_gross = sum(int(x.gross_income) for x in group)
            annual_tax = sum(int(x.income_tax) for x in group)
            # Biaya jabatan simulasi 5% maks Rp6.000.000
            biaya_jabatan = min(6_000_000, int(annual_gross * 0.05))
            annual_neto = max(0, annual_gross - biaya_jabatan)
            if anchor_id not in existing_work_ids:
                model.l1_pekerjaan.append(
                    OpPekerjaanRow(
                        npwp_pemberi_kerja=npwp,
                        nama_pemberi_kerja=nama,
                        penghasilan_bruto=annual_gross,
                        pengurang=biaya_jabatan,
                        penghasilan_neto=annual_neto,
                        source_slip_id=anchor_id,
                    )
                )
            if anchor_id not in existing_bupot_ids:
                model.l1_bukti_potong.append(
                    OpBuktiPotongRow(
                        npwp_pemotong=npwp,
                        nama_pemotong=nama,
                        nomor_bukti=f"BPA1-AGG-{tax_return.tax_year}-{anchor_id}",
                        tanggal_bukti=f"{tax_return.tax_year}-12-31",
                        jenis_pajak="PPh Pasal 21 (BPA1/BPMP)",
                        pph_dipotong=annual_tax,
                        source_slip_id=anchor_id,
                    )
                )
            imported_slips += len(group)

        for s in slips:
            if s.slip_type == SlipType.bpmp:
                continue
            if s.tax_nature == SlipTaxNature.final:
                if s.id not in existing_final_ids:
                    model.l2_final.append(
                        OpFinalRow(
                            jenis_penghasilan=s.tax_object_name or s.tax_object_code,
                            dasar_pengenaan=int(s.dpp or s.gross_income),
                            pph_terutang=int(s.income_tax),
                            keterangan=s.withholding_number or "",
                            source_slip_id=s.id,
                        )
                    )
                    model.triggers.ada_pph_final = True
                    imported_slips += 1
            else:
                if s.id not in existing_bupot_ids:
                    model.l1_bukti_potong.append(
                        OpBuktiPotongRow(
                            npwp_pemotong=s.withholder_npwp or "-",
                            nama_pemotong=s.withholder_name or "-",
                            nomor_bukti=s.withholding_number
                            or f"{s.slip_type.value.upper()}-{s.id}",
                            tanggal_bukti=(
                                s.document_date.isoformat()
                                if s.document_date
                                else f"{s.tax_year}-{s.tax_month:02d}-28"
                            ),
                            jenis_pajak=(
                                "PPh Pasal 21 (BP21)"
                                if s.slip_type == SlipType.bp21
                                else "PPh Pasal 22/23 (BPPU)"
                            ),
                            pph_dipotong=int(s.income_tax),
                            source_slip_id=s.id,
                        )
                    )
                    imported_slips += 1

        # Paid PPh 25 OP & UMKM billings
        paid_billings = _year_paid_billings(session, tax_return)
        pph25_paid = 0
        umkm_by_month: dict[int, int] = {}
        for b in paid_billings:
            if b.kap_kjs == kjs.KJS_PPH_25_OP:
                pph25_paid += int(b.amount)
                imported_billings += 1
            elif b.kap_kjs == kjs.KJS_PPH_FINAL_UMKM:
                try:
                    m = int(b.masa_pajak[:2])
                    if 1 <= m <= 12:
                        umkm_by_month[m] = umkm_by_month.get(m, 0) + int(b.amount)
                        imported_billings += 1
                except ValueError:
                    pass
        if pph25_paid > 0:
            model.kredit_pph25.angsuran_pph25_dibayar = max(
                model.kredit_pph25.angsuran_pph25_dibayar, pph25_paid
            )
        if umkm_by_month:
            for row in model.l3b_umkm:
                if row.bulan in umkm_by_month:
                    row.pph_final_dibayar = max(row.pph_final_dibayar, umkm_by_month[row.bulan])

        if imported_slips == 0 and imported_billings == 0:
            notes.append(
                "Belum ada bukti potong terbit atau setoran PPh 25/UMKM lunas untuk "
                f"tahun {tax_return.tax_year}. Anda tetap dapat mengisi manual di Induk & Lampiran."
            )
        else:
            notes.append(
                f"Berhasil menarik {imported_slips} bukti potong dan "
                f"{imported_billings} setoran billing tahun {tax_return.tax_year}."
            )
        updated, _calc = calculate_spt_op(session, model.model_dump(), tax_return.tax_year)
        return updated, imported_slips, imported_billings, ref_omzet, notes

    # SPT Tahunan Badan
    base = tax_return.payload or default_badan_payload()
    model = SptBadanPayload.model_validate(base)
    existing_credit_ids = {
        r.source_slip_id for r in model.l3b_kredit_pajak if r.source_slip_id is not None
    }
    existing_final_ids = {r.source_slip_id for r in model.l4a_final if r.source_slip_id is not None}

    slips = _year_slips(session, tax_return, (SlipType.bppu, SlipType.sp))
    for s in slips:
        if s.tax_nature == SlipTaxNature.final:
            if s.id not in existing_final_ids:
                model.l4a_final.append(
                    BadanFinalRow(
                        jenis_penghasilan=s.tax_object_name or s.tax_object_code,
                        dasar_pengenaan=int(s.dpp or s.gross_income),
                        tarif_persen=float(s.rate_percent),
                        pph_terutang=int(s.income_tax),
                        source_slip_id=s.id,
                    )
                )
                model.triggers.ada_pph_final_l4a = True
                imported_slips += 1
        else:
            if s.id not in existing_credit_ids:
                model.l3b_kredit_pajak.append(
                    BadanKreditPajakRow(
                        npwp_pemotong=s.withholder_npwp or "-",
                        nama_pemotong=s.withholder_name or "-",
                        nomor_bukti=s.withholding_number or f"{s.slip_type.value.upper()}-{s.id}",
                        tanggal_bukti=(
                            s.document_date.isoformat()
                            if s.document_date
                            else f"{s.tax_year}-{s.tax_month:02d}-28"
                        ),
                        jenis_pajak="PPh Pasal 22/23 (BPPU)",
                        dpp=int(s.dpp or s.gross_income),
                        pph_dipotong=int(s.income_tax),
                        source_slip_id=s.id,
                    )
                )
                model.triggers.ada_kredit_pajak_l3b = True
                imported_slips += 1

    paid_billings = _year_paid_billings(session, tax_return)
    pph25_paid = 0
    umkm_by_month_b: dict[int, int] = {}
    for b in paid_billings:
        if b.kap_kjs == kjs.KJS_PPH_25_BADAN:
            pph25_paid += int(b.amount)
            imported_billings += 1
        elif b.kap_kjs == kjs.KJS_PPH_FINAL_UMKM:
            try:
                m = int(b.masa_pajak[:2])
                if 1 <= m <= 12:
                    umkm_by_month_b[m] = umkm_by_month_b.get(m, 0) + int(b.amount)
                    imported_billings += 1
            except ValueError:
                pass
    if pph25_paid > 0:
        model.kredit_pph25.angsuran_pph25_dibayar = max(
            model.kredit_pph25.angsuran_pph25_dibayar, pph25_paid
        )
    if umkm_by_month_b:
        for row in model.l5b_umkm:
            if row.bulan in umkm_by_month_b:
                row.pph_final_dibayar = max(row.pph_final_dibayar, umkm_by_month_b[row.bulan])

    if imported_slips == 0 and imported_billings == 0:
        notes.append(
            "Belum ada bukti potong BPPU/SP terbit atau setoran PPh 25 Badan lunas "
            f"untuk tahun {tax_return.tax_year}."
        )
    else:
        notes.append(
            f"Berhasil menarik {imported_slips} bukti potong kredit pajak dan "
            f"{imported_billings} setoran billing tahun {tax_return.tax_year}."
        )
    if ref_omzet > 0:
        omzet_fmt = f"Rp{ref_omzet:,}".replace(",", ".")
        notes.append(
            f"Referensi total DPP e-Faktur Keluaran terbit tahun {tax_return.tax_year}: "
            f"{omzet_fmt}."
        )

    updated, _calc = calculate_spt_badan(session, model.model_dump(), tax_return.tax_year)
    return updated, imported_slips, imported_billings, ref_omzet, notes
