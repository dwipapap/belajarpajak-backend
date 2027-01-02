"""ReportLab PDF renderers for SPT Tahunan PPh Orang Pribadi & PPh Badan (PER-11/PJ/2025).

Uses the shared neutral simulator letterhead and helpers from ``pdf_kit`` and
``spt_pdf_common``.
"""

from __future__ import annotations

from typing import Any

from app.models.tax_return import TaxReturn
from app.services.pdf_kit import BOLD, FONT, INK, fmt_number, or_dash
from app.services.spt_pdf_common import (
    acct,
    checkbox,
    draw_header,
    draw_qr,
    footer,
    gray_bar,
    is_kuasa,
    new_sheet,
    qr_payload,
    sign_date,
    signed_caption,
    signer_npwp,
    status_label,
    strip,
)


def _kv_table(sheet, rows: list[tuple[str, str]], *, row_h: float = 14) -> None:
    for label, value in rows:
        if sheet.y < 90:
            footer(sheet)
            sheet.c.showPage()
            sheet.y = sheet.top
        sheet.c.setStrokeColor(INK)
        sheet.c.setLineWidth(0.3)
        sheet.c.line(sheet.left, sheet.y - row_h, sheet.right, sheet.y - row_h)
        sheet.text(sheet.left + 4, sheet.y - row_h + 4, label[:78], FONT, 7.8)
        sheet.text(sheet.right - 4, sheet.y - row_h + 4, value, BOLD, 8, align="right")
        sheet.y -= row_h
    sheet.y -= 4


def _draw_pernyataan_box(sheet, tax_return: TaxReturn, kind_code: str) -> None:
    if sheet.y < 145:
        footer(sheet)
        sheet.c.showPage()
        sheet.y = sheet.top
    gray_bar(sheet, "PERNYATAAN DAN TANDA TANGAN WAJIB PAJAK / KUASA")
    box_h = 84
    top = sheet.y
    sheet.c.setStrokeColor(INK)
    sheet.c.setLineWidth(0.6)
    sheet.c.rect(sheet.left, top - box_h, sheet.cw, box_h, stroke=1, fill=0)

    sheet.text(
        sheet.left + 6,
        top - 12,
        "Dengan menyadari sepenuhnya akan segala akibatnya termasuk sanksi-sanksi sesuai ketentuan",
        FONT,
        7.3,
    )
    sheet.text(
        sheet.left + 6,
        top - 22,
        "perundang-undangan, saya menyatakan bahwa data yang diberitahukan benar, lengkap, jelas.",
        FONT,
        7.3,
    )
    checkbox(sheet, sheet.left + 8, top - 38, not is_kuasa(tax_return))
    sheet.text(sheet.left + 21, top - 36, "Wajib Pajak / Pengurus", FONT, 7.8)
    checkbox(sheet, sheet.left + 130, top - 38, is_kuasa(tax_return))
    sheet.text(sheet.left + 143, top - 36, "Kuasa Wajib Pajak", FONT, 7.8)

    sheet.text(
        sheet.left + 8,
        top - 52,
        f"Nama Penanda Tangan : {or_dash(tax_return.signer_name)}",
        BOLD,
        8,
    )
    sheet.text(
        sheet.left + 8,
        top - 64,
        f"NPWP / NIK          : {signer_npwp(tax_return)}",
        FONT,
        7.8,
    )
    bpe_str = or_dash(tax_return.bpe_number)
    sheet.text(
        sheet.left + 8,
        top - 76,
        f"Tanggal Lapor       : {sign_date(tax_return)}   |   No. BPE: {bpe_str}",
        FONT,
        7.6,
    )

    draw_qr(sheet, sheet.right - 64, top - 12, 54, qr_payload(tax_return, kind_code))
    signed_caption(sheet, sheet.right - 70, top - 74, 7.2)
    sheet.y = top - box_h - 8


def render_spt_tahunan_op(
    tax_return: TaxReturn,
    tenant_name: str | None = None,
    taxpayer_name: str | None = None,
) -> bytes:
    """Render SPT Tahunan PPh Orang Pribadi (Induk + Ringkasan Lampiran) as PDF."""
    payload: dict[str, Any] = tax_return.payload or {}
    header: dict[str, Any] = payload.get("header") or {}
    calc: dict[str, Any] = payload.get("calculated") or {}

    sheet = new_sheet(f"SPT Tahunan PPh OP {tax_return.tax_year}")
    draw_header(
        sheet,
        [
            ("SURAT PEMBERITAHUAN TAHUNAN", 10),
            ("PAJAK PENGHASILAN WAJIB PAJAK ORANG PRIBADI", 9),
            ("SIMULASI PEMBELAJARAN — PER-11/PJ/2025", 7.5),
        ],
        [("SPT TAHUNAN", 9.5), ("PPh OP", 11)],
        tenant_name,
    )
    strip(
        sheet,
        [
            ("TAHUN PAJAK", str(tax_return.tax_year)),
            ("BATAS PELAPORAN", f"31 Maret {tax_return.tax_year + 1}"),
            ("STATUS SPT", status_label(tax_return)),
            ("METODE", (header.get("metode_pembukuan") or "pencatatan").upper()),
        ],
        [1, 1.3, 1.3, 1],
    )

    gray_bar(sheet, "BAGIAN A — IDENTITAS WAJIB PAJAK")
    _kv_table(
        sheet,
        [
            ("NIK / NPWP 16 Digit", or_dash(header.get("npwp_nik"))),
            ("Nama Wajib Pajak", (header.get("nama_wp") or taxpayer_name or "-").upper()),
            (
                "Sumber Penghasilan",
                str(header.get("sumber_penghasilan") or "pekerjaan").replace("_", " ").title(),
            ),
            (
                "Status Suami-Istri / PTKP",
                f"{header.get('status_suami_istri', 'KK')} / {header.get('ptkp_status', 'TK/0')}",
            ),
        ],
    )

    gray_bar(sheet, "BAGIAN B & C — IKHTISAR PENGHASILAN NETO & PENGHITUNGAN PPh TERUTANG")
    _kv_table(
        sheet,
        [
            (
                "Penghasilan Neto DN dari Pekerjaan (L-1D)",
                f"Rp {acct(calc.get('neto_pekerjaan', 0))}",
            ),
            (
                "Penghasilan Neto DN dari Usaha / Pekerjaan Bebas (L-3)",
                f"Rp {acct(calc.get('neto_usaha_bebas', 0))}",
            ),
            (
                "Penghasilan Neto DN Lainnya & Luar Negeri",
                f"Rp {acct(calc.get('neto_dn_lainnya', 0) + calc.get('neto_luar_negeri', 0))}",
            ),
            ("Jumlah Penghasilan Neto", f"Rp {acct(calc.get('total_penghasilan_neto', 0))}"),
            ("Zakat / Sumbangan Keagamaan Wajib (L-5B)", f"Rp {acct(calc.get('zakat_total', 0))}"),
            ("Kompensasi Kerugian Fiskal (L-5A)", f"Rp {acct(calc.get('kompensasi_rugi', 0))}"),
            ("Penghasilan Tidak Kena Pajak (PTKP)", f"Rp {acct(calc.get('ptkp', 0))}"),
            ("Penghasilan Kena Pajak (PKP — Dibulatkan Ribuan)", f"Rp {acct(calc.get('pkp', 0))}"),
            (
                "PPh Terutang (Tarif Progresif Pasal 17 UU HPP)",
                f"Rp {acct(calc.get('pph_terutang', 0))}",
            ),
        ],
    )

    gray_bar(sheet, "BAGIAN D, E & H — KREDIT PAJAK, PPh KURANG/LEBIH BAYAR & ANGSURAN PPh 25")
    status_akhir = str(calc.get("status_akhir") or "nihil").replace("_", " ").upper()
    _kv_table(
        sheet,
        [
            (
                "Kredit Pajak Dipotong/Dipungut Pihak Lain (L-1E)",
                f"Rp {acct(calc.get('kredit_bukti_potong', 0))}",
            ),
            ("Kredit Pajak Luar Negeri (PPh Pasal 24)", f"Rp {acct(calc.get('kredit_pph24', 0))}"),
            (
                "Angsuran PPh Pasal 25 & STP Pokok Dibayar Sendiri",
                f"Rp {acct(calc.get('kredit_pph25', 0))}",
            ),
            ("Total Kredit Pajak", f"Rp {acct(calc.get('total_kredit_pajak', 0))}"),
            (
                f"Status Akhir ({status_akhir}) — PPh Kurang Bayar (PPh 29)",
                f"Rp {acct(calc.get('pph_kurang_bayar', 0))}",
            ),
            ("PPh Lebih Bayar (PPh 28A)", f"Rp {acct(calc.get('pph_lebih_bayar', 0))}"),
            (
                "Angsuran PPh Pasal 25 Tahun Berikutnya (per bulan)",
                f"Rp {acct(calc.get('angsuran_pph25_berikutnya', 0))}",
            ),
        ],
    )

    gray_bar(sheet, "RINGKASAN LAMPIRAN (L-1 HARTA, UTANG, KELUARGA & L-2 / L-3B UMKM)")
    harta_cnt = len(payload.get("l1_harta") or [])
    harta_val = fmt_number(calc.get("total_harta_saat_ini", 0))
    utang_cnt = len(payload.get("l1_utang") or [])
    utang_val = fmt_number(calc.get("total_utang", 0))
    fin_dpp = fmt_number(calc.get("total_final_dpp", 0))
    fin_pph = fmt_number(calc.get("total_final_pph", 0))
    umkm_bruto = fmt_number(calc.get("umkm_total_bruto", 0))
    umkm_pph = fmt_number(calc.get("umkm_pph_terutang", 0))
    _kv_table(
        sheet,
        [
            ("L-1A Jumlah Item Harta / Nilai Saat Ini", f"{harta_cnt} item / Rp {harta_val}"),
            ("L-1B Jumlah Utang pada Akhir Tahun", f"{utang_cnt} item / Rp {utang_val}"),
            (
                "L-1C Jumlah Anggota Keluarga Tanggungan",
                f"{len(payload.get('l1_keluarga') or [])} orang",
            ),
            ("L-2A Penghasilan PPh Final / PPh Final Terutang", f"Rp {fin_dpp} / Rp {fin_pph}"),
            (
                "L-2B Penghasilan Tidak Termasuk Objek Pajak",
                f"Rp {fmt_number(calc.get('total_non_objek', 0))}",
            ),
            (
                "L-3B Omzet UMKM / PPh Final 0,5% (Bebas s.d. 500jt)",
                f"Rp {umkm_bruto} / Rp {umkm_pph}",
            ),
        ],
    )

    _draw_pernyataan_box(sheet, tax_return, "SPT-OP")
    footer(sheet)
    return sheet.finish()


def render_spt_tahunan_badan(
    tax_return: TaxReturn,
    tenant_name: str | None = None,
    taxpayer_name: str | None = None,
) -> bytes:
    """Render SPT Tahunan PPh Badan (Induk 10 Bagian + Ringkasan Lampiran) as PDF."""
    payload: dict[str, Any] = tax_return.payload or {}
    header: dict[str, Any] = payload.get("header") or {}
    calc: dict[str, Any] = payload.get("calculated") or {}

    tarif_labels = {
        "umum_22": "Tarif Umum Pasal 17(1)b (22%)",
        "tbk_19": "Tarif Fasilitas Tbk Pasal 17(2b) (19%)",
        "pasal_31e": "Fasilitas Pasal 31E Ayat (1) (L-8)",
        "umkm_final": "UMKM PPh Final 0,5% PP 55/2022 (L-5B)",
    }

    sheet = new_sheet(f"SPT Tahunan PPh Badan {tax_return.tax_year}")
    draw_header(
        sheet,
        [
            ("SURAT PEMBERITAHUAN TAHUNAN", 10),
            ("PAJAK PENGHASILAN WAJIB PAJAK BADAN", 9.5),
            ("SIMULASI PEMBELAJARAN — PER-11/PJ/2025", 7.5),
        ],
        [("SPT TAHUNAN", 9.5), ("PPh BADAN", 10.5)],
        tenant_name,
    )
    strip(
        sheet,
        [
            ("TAHUN PAJAK", str(tax_return.tax_year)),
            ("BATAS PELAPORAN", f"30 April {tax_return.tax_year + 1}"),
            ("STATUS SPT", status_label(tax_return)),
            ("SEKTOR LAPKEU", str(header.get("sektor_usaha") or "L-1C")),
        ],
        [1, 1.3, 1.3, 1],
    )

    gray_bar(sheet, "BAGIAN A & B — IDENTITAS WAJIB PAJAK BADAN & INFORMASI LAPORAN KEUANGAN")
    tb_mulai = header.get("tahun_buku_mulai", "01")
    tb_akhir = header.get("tahun_buku_akhir", "12")
    metode_str = str(header.get("metode_pembukuan", "akrual")).upper()
    audit_str = (
        f"Diaudit ({header.get('opini_auditor') or '-'})"
        if header.get("diaudit")
        else "Tidak Diaudit"
    )
    periode_str = f"{tb_mulai}/{tax_return.tax_year} - {tb_akhir}/{tax_return.tax_year}"
    _kv_table(
        sheet,
        [
            ("NPWP Badan 16 Digit", or_dash(header.get("npwp_badan"))),
            ("Nama Wajib Pajak Badan", (header.get("nama_badan") or taxpayer_name or "-").upper()),
            ("Periode Pembukuan / Metode", f"{periode_str} ({metode_str})"),
            ("Status Audit Laporan Keuangan", audit_str),
            (
                "Pilihan Tarif PPh Badan (Angka 11)",
                tarif_labels.get(str(header.get("pilihan_tarif")), "Tarif Umum 22%"),
            ),
        ],
    )

    gray_bar(sheet, "BAGIAN C & D — REKONSILIASI FISKAL (L-1) & PENGHITUNGAN PPh BADAN")
    _kv_table(
        sheet,
        [
            (
                "Peredaran Usaha / Pendapatan Komersial (L-1)",
                f"Rp {acct(calc.get('pendapatan_komersial', 0))}",
            ),
            (
                "Laba / (Rugi) Sebelum Pajak Komersial (L-1)",
                f"Rp {acct(calc.get('laba_sebelum_pajak_komersial', 0))}",
            ),
            (
                "Total Penyesuaian Fiskal Positif (FPO)",
                f"Rp {acct(calc.get('total_koreksi_positif', 0))}",
            ),
            (
                "Total Penyesuaian Fiskal Negatif (FNE)",
                f"Rp {acct(calc.get('total_koreksi_negatif', 0))}",
            ),
            (
                "Penghasilan Neto Fiskal (DN + LN)",
                f"Rp {acct(calc.get('penghasilan_neto_fiskal', 0))}",
            ),
            ("Kompensasi Kerugian Fiskal (L-7)", f"Rp {acct(calc.get('kompensasi_rugi', 0))}"),
            ("Penghasilan Kena Pajak (PKP — Dibulatkan Ribuan)", f"Rp {acct(calc.get('pkp', 0))}"),
            (
                "PKP Fasilitas Pasal 31E (11%) / Non-Fasilitas (22%)",
                f"Rp {fmt_number(calc.get('pkp_fasilitas_31e', 0))} / "
                f"Rp {fmt_number(calc.get('pkp_non_fasilitas_31e', 0))}",
            ),
            ("PPh Badan Terutang", f"Rp {acct(calc.get('pph_terutang', 0))}"),
        ],
    )

    gray_bar(sheet, "BAGIAN E, F & G — KREDIT PAJAK, PPh 29 / 28A & ANGSURAN PPh 25")
    status_akhir = str(calc.get("status_akhir") or "nihil").replace("_", " ").upper()
    _kv_table(
        sheet,
        [
            ("Kredit Pajak PPh 22 & PPh 23 (L-3B)", f"Rp {acct(calc.get('kredit_pph22_23', 0))}"),
            ("Kredit Pajak Luar Negeri PPh 24 (L-3A)", f"Rp {acct(calc.get('kredit_pph24', 0))}"),
            (
                "Angsuran PPh Pasal 25 & STP Pokok Dibayar Sendiri",
                f"Rp {acct(calc.get('kredit_pph25', 0))}",
            ),
            ("Total Kredit Pajak", f"Rp {acct(calc.get('total_kredit_pajak', 0))}"),
            (
                f"Status Akhir ({status_akhir}) — PPh Kurang Bayar (PPh 29)",
                f"Rp {acct(calc.get('pph_kurang_bayar', 0))}",
            ),
            ("PPh Lebih Bayar (PPh 28A)", f"Rp {acct(calc.get('pph_lebih_bayar', 0))}"),
            (
                "Angsuran PPh Pasal 25 Tahun Berikutnya (L-6, per bulan)",
                f"Rp {acct(calc.get('angsuran_pph25_berikutnya', 0))}",
            ),
        ],
    )

    gray_bar(sheet, "RINGKASAN NERACA (L-1), KEPEMILIKAN (L-2) & LAMPIRAN PENDUKUNG")
    aset_s = fmt_number(calc.get("total_aset", 0))
    liab_ek_s = fmt_number(calc.get("total_liabilitas", 0) + calc.get("total_ekuitas", 0))
    saham_cnt = len(payload.get("l2_pemegang_saham") or [])
    saham_pct = calc.get("total_saham_persen", 0)
    pengurus_cnt = len(payload.get("l2_pengurus") or [])
    b_fin_dpp = fmt_number(calc.get("total_final_dpp", 0))
    b_fin_pph = fmt_number(calc.get("total_final_pph", 0))
    b_umkm_bruto = fmt_number(calc.get("umkm_total_bruto", 0))
    b_umkm_pph = fmt_number(calc.get("umkm_pph_terutang", 0))
    peny_kom = fmt_number(calc.get("total_penyusutan_komersial", 0))
    peny_fis = fmt_number(calc.get("total_penyusutan_fiskal", 0))
    _kv_table(
        sheet,
        [
            ("Neraca: Total Aset / Liabilitas + Ekuitas", f"Rp {aset_s} / Rp {liab_ek_s}"),
            (
                "L-2A Pemegang Saham / Pengurus",
                f"{saham_cnt} pemegang saham ({saham_pct}%) / {pengurus_cnt} pengurus",
            ),
            ("L-4A Penghasilan Final / PPh Final", f"Rp {b_fin_dpp} / Rp {b_fin_pph}"),
            ("L-5B Omzet UMKM Badan / PPh Final 0,5%", f"Rp {b_umkm_bruto} / Rp {b_umkm_pph}"),
            ("L-9 Penyusutan Komersial / Fiskal", f"Rp {peny_kom} / Rp {peny_fis}"),
        ],
    )

    _draw_pernyataan_box(sheet, tax_return, "SPT-BADAN")
    footer(sheet)
    return sheet.finish()
