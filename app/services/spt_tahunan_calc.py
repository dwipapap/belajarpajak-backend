"""Server-side calculation engine for SPT Tahunan OP & SPT Tahunan Badan (PER-11/PJ/2025).

Reads PTKP and Pasal 17 progressive tax brackets from the database (``TierPtkp``
and ``TarifProgresifPasal17``) with official UU HPP / PMK 101/2016 fallbacks so
every year calculates deterministically.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlmodel import Session, select

from app.core.money import round_rupiah
from app.models.tarif_pajak import TarifProgresifPasal17, TierPtkp
from app.schemas.spt_tahunan import (
    BadanLabaRugiRow,
    BadanNeracaRow,
    SptBadanPayload,
    SptOpPayload,
    UmkmBulananRow,
)

# Official PMK 101/PMK.010/2016 PTKP table (unchanged under UU HPP)
PTKP_FALLBACK: dict[str, int] = {
    "TK/0": 54_000_000,
    "TK/1": 58_500_000,
    "TK/2": 63_000_000,
    "TK/3": 67_500_000,
    "K/0": 58_500_000,
    "K/1": 63_000_000,
    "K/2": 67_500_000,
    "K/3": 72_000_000,
    "K/I/0": 112_500_000,
    "K/I/1": 117_000_000,
    "K/I/2": 121_500_000,
    "K/I/3": 126_000_000,
}

# Official Pasal 17 ayat (1) huruf a UU PPh (UU HPP): (lower, upper_or_none, basis_points)
PASAL17_FALLBACK: tuple[tuple[int, int | None, int], ...] = (
    (0, 60_000_000, 500),
    (60_000_000, 250_000_000, 1500),
    (250_000_000, 500_000_000, 2500),
    (500_000_000, 5_000_000_000, 3000),
    (5_000_000_000, None, 3500),
)

OP_UMKM_EXEMPT_THRESHOLD = 500_000_000
PASAL_31E_FACILITY_CAP = 4_800_000_000
PASAL_31E_MAX_TURNOVER = 50_000_000_000
BADAN_TARIF_UMUM = Decimal("0.22")
BADAN_TARIF_TBK = Decimal("0.19")
BADAN_TARIF_31E = Decimal("0.11")
UMKM_RATE = Decimal("0.005")

# Official PER-11/PJ/2025 fiscal depreciation annual rates (GL, SM)
DEPRECIATION_RATES: dict[str, tuple[Decimal, Decimal]] = {
    "kel_1": (Decimal("0.25"), Decimal("0.50")),
    "kel_2": (Decimal("0.125"), Decimal("0.25")),
    "kel_3": (Decimal("0.0625"), Decimal("0.125")),
    "kel_4": (Decimal("0.05"), Decimal("0.10")),
    "bangunan_permanen": (Decimal("0.05"), Decimal("0.05")),
    "bangunan_tidak_permanen": (Decimal("0.10"), Decimal("0.10")),
}


def round_down_thousands(amount: int) -> int:
    """Pasal 17 ayat (4) UU PPh: PKP dibulatkan ke bawah dalam ribuan rupiah penuh."""
    if amount <= 0:
        return 0
    return (int(amount) // 1000) * 1000


def get_ptkp_amount(session: Session, status_kode: str, tax_year: int) -> int:
    code = (status_kode or "TK/0").strip().upper()
    row = session.exec(
        select(TierPtkp).where(
            TierPtkp.status_kode == code,
            TierPtkp.tahun_pajak == tax_year,
            TierPtkp.is_active.is_(True),
        )
    ).first()
    if row is not None:
        return int(row.jumlah_ptkp)
    # Try latest active year in DB if exact year not seeded
    latest = session.exec(
        select(TierPtkp)
        .where(TierPtkp.status_kode == code, TierPtkp.is_active.is_(True))
        .order_by(TierPtkp.tahun_pajak.desc())
    ).first()
    if latest is not None:
        return int(latest.jumlah_ptkp)
    return PTKP_FALLBACK.get(code, 54_000_000)


def calculate_progressive_pph17(
    session: Session, pkp: int, tax_year: int
) -> tuple[int, list[dict[str, Any]]]:
    """Compute annual PPh Pasal 17 progressive tax from DB brackets (or UU HPP fallback)."""
    rounded_pkp = round_down_thousands(pkp)
    if rounded_pkp <= 0:
        return 0, []

    rows = list(
        session.exec(
            select(TarifProgresifPasal17)
            .where(
                TarifProgresifPasal17.tahun_pajak == tax_year,
                TarifProgresifPasal17.is_active.is_(True),
            )
            .order_by(TarifProgresifPasal17.batas_bawah)
        ).all()
    )
    if not rows:
        brackets: list[tuple[int, int | None, int]] = list(PASAL17_FALLBACK)
    else:
        brackets = [
            (
                int(r.batas_bawah),
                int(r.batas_atas) if r.batas_atas is not None else None,
                int(r.persentase_basis_points),
            )
            for r in rows
        ]

    total_tax = 0
    breakdown: list[dict[str, Any]] = []
    for lower, upper, bps in brackets:
        if rounded_pkp <= lower:
            break
        slice_top = rounded_pkp if upper is None else min(rounded_pkp, upper)
        taxable_slice = max(0, slice_top - lower)
        if taxable_slice <= 0:
            continue
        slice_tax = round_rupiah(Decimal(taxable_slice) * Decimal(bps) / Decimal(10_000))
        total_tax += slice_tax
        breakdown.append(
            {
                "batas_bawah": lower,
                "batas_atas": upper,
                "tarif_persen": float(Decimal(bps) / Decimal(100)),
                "pkp_lapisan": taxable_slice,
                "pph_lapisan": slice_tax,
            }
        )
    return total_tax, breakdown


def _default_umkm_months() -> list[UmkmBulananRow]:
    return [UmkmBulananRow(bulan=m, peredaran_bruto=0, pph_final_dibayar=0) for m in range(1, 13)]


# ---------------------------------------------------------------------------
# Default COA templates for SPT Badan L-1A..L-1L
# ---------------------------------------------------------------------------


def default_badan_coa(sektor: str) -> tuple[list[BadanLabaRugiRow], list[BadanNeracaRow]]:
    """Standard Coretax-aligned COA starter rows for L-1A..L-1L."""
    if sektor == "L-1B":  # Manufaktur
        lr = [
            BadanLabaRugiRow(
                kode_akun="4001",
                nama_akun="Penjualan Produk Manufaktur Domestik",
                kategori="pendapatan",
            ),
            BadanLabaRugiRow(kode_akun="4002", nama_akun="Penjualan Ekspor", kategori="pendapatan"),
            BadanLabaRugiRow(
                kode_akun="5001", nama_akun="Pemakaian Bahan Baku & Pembantu", kategori="hpp"
            ),
            BadanLabaRugiRow(
                kode_akun="5002", nama_akun="Biaya Tenaga Kerja Langsung", kategori="hpp"
            ),
            BadanLabaRugiRow(
                kode_akun="5003",
                nama_akun="Biaya Overhead Pabrik & Penyusutan Mesin",
                kategori="hpp",
            ),
            BadanLabaRugiRow(
                kode_akun="5301", nama_akun="Beban Gaji, Tunjangan & Bonus", kategori="beban_usaha"
            ),
            BadanLabaRugiRow(
                kode_akun="5302", nama_akun="Beban Penyusutan & Amortisasi", kategori="beban_usaha"
            ),
            BadanLabaRugiRow(
                kode_akun="5303",
                nama_akun="Beban Pemasaran, Promosi & Entertainment",
                kategori="beban_usaha",
            ),
            BadanLabaRugiRow(
                kode_akun="5304",
                nama_akun="Beban Sumbangan, Sanksi Pajak & Lainnya",
                kategori="beban_usaha",
            ),
            BadanLabaRugiRow(
                kode_akun="4501",
                nama_akun="Pendapatan Bunga Deposito / Jasa Giro (Final)",
                kategori="pendapatan_lain",
            ),
            BadanLabaRugiRow(
                kode_akun="5501", nama_akun="Beban Bunga & Administrasi Bank", kategori="beban_lain"
            ),
        ]
    elif sektor == "L-1D":  # Jasa
        lr = [
            BadanLabaRugiRow(
                kode_akun="4001", nama_akun="Pendapatan Jasa Usaha", kategori="pendapatan"
            ),
            BadanLabaRugiRow(
                kode_akun="4002", nama_akun="Pendapatan Jasa Lainnya", kategori="pendapatan"
            ),
            BadanLabaRugiRow(
                kode_akun="5001", nama_akun="Beban Pokok Jasa / Tenaga Ahli", kategori="hpp"
            ),
            BadanLabaRugiRow(
                kode_akun="5301", nama_akun="Beban Gaji, Upah & Tunjangan", kategori="beban_usaha"
            ),
            BadanLabaRugiRow(
                kode_akun="5302", nama_akun="Beban Sewa Kantor & Utilitas", kategori="beban_usaha"
            ),
            BadanLabaRugiRow(
                kode_akun="5303", nama_akun="Beban Penyusutan & Amortisasi", kategori="beban_usaha"
            ),
            BadanLabaRugiRow(
                kode_akun="5304",
                nama_akun="Beban Promosi, Sumbangan & Sanksi Pajak",
                kategori="beban_usaha",
            ),
            BadanLabaRugiRow(
                kode_akun="4501",
                nama_akun="Pendapatan Bunga Deposito / Sewa (Final)",
                kategori="pendapatan_lain",
            ),
            BadanLabaRugiRow(
                kode_akun="5501", nama_akun="Beban Lain-Lain di Luar Usaha", kategori="beban_lain"
            ),
        ]
    elif sektor == "L-1C":  # Dagang
        lr = [
            BadanLabaRugiRow(
                kode_akun="4001",
                nama_akun="Penjualan Barang Dagang Domestik",
                kategori="pendapatan",
            ),
            BadanLabaRugiRow(
                kode_akun="4002",
                nama_akun="Penjualan Ekspor / Retur & Potongan",
                kategori="pendapatan",
            ),
            BadanLabaRugiRow(
                kode_akun="5001", nama_akun="Harga Pokok Penjualan (HPP)", kategori="hpp"
            ),
            BadanLabaRugiRow(
                kode_akun="5301", nama_akun="Beban Gaji, Upah & Tunjangan", kategori="beban_usaha"
            ),
            BadanLabaRugiRow(
                kode_akun="5302",
                nama_akun="Beban Sewa, Listrik, Air & Telepon",
                kategori="beban_usaha",
            ),
            BadanLabaRugiRow(
                kode_akun="5303", nama_akun="Beban Penyusutan & Amortisasi", kategori="beban_usaha"
            ),
            BadanLabaRugiRow(
                kode_akun="5304",
                nama_akun="Beban Promosi, Entertainment & Sumbangan",
                kategori="beban_usaha",
            ),
            BadanLabaRugiRow(
                kode_akun="5305",
                nama_akun="Beban Sanksi Pajak & Biaya Non-Deductible",
                kategori="beban_usaha",
            ),
            BadanLabaRugiRow(
                kode_akun="4501",
                nama_akun="Pendapatan Bunga Deposito / Sewa (Final)",
                kategori="pendapatan_lain",
            ),
            BadanLabaRugiRow(
                kode_akun="5501", nama_akun="Beban Bunga & Lain-Lain", kategori="beban_lain"
            ),
        ]
    else:  # L-1A Umum & sektor khusus L-1E..L-1L
        lr = [
            BadanLabaRugiRow(
                kode_akun="4001", nama_akun="Penjualan dan Pendapatan Usaha", kategori="pendapatan"
            ),
            BadanLabaRugiRow(
                kode_akun="5001", nama_akun="Harga Pokok Penjualan / Beban Pokok", kategori="hpp"
            ),
            BadanLabaRugiRow(
                kode_akun="5301", nama_akun="Beban Gaji & Tunjangan", kategori="beban_usaha"
            ),
            BadanLabaRugiRow(
                kode_akun="5302", nama_akun="Beban Operasional & Umum", kategori="beban_usaha"
            ),
            BadanLabaRugiRow(
                kode_akun="5303", nama_akun="Beban Penyusutan & Amortisasi", kategori="beban_usaha"
            ),
            BadanLabaRugiRow(
                kode_akun="5304",
                nama_akun="Beban Sumbangan, Natura & Sanksi Pajak",
                kategori="beban_usaha",
            ),
            BadanLabaRugiRow(
                kode_akun="4501",
                nama_akun="Pendapatan di Luar Usaha (Bunga/Sewa Final)",
                kategori="pendapatan_lain",
            ),
            BadanLabaRugiRow(
                kode_akun="5501", nama_akun="Beban di Luar Usaha", kategori="beban_lain"
            ),
        ]

    neraca = [
        BadanNeracaRow(kode_akun="1101", nama_akun="Kas dan Setara Kas", kategori="aset_lancar"),
        BadanNeracaRow(kode_akun="1102", nama_akun="Piutang Usaha", kategori="aset_lancar"),
        BadanNeracaRow(kode_akun="1103", nama_akun="Persediaan", kategori="aset_lancar"),
        BadanNeracaRow(
            kode_akun="1201",
            nama_akun="Aset Tetap (Neto setelah Akum. Penyusutan)",
            kategori="aset_tidak_lancar",
        ),
        BadanNeracaRow(
            kode_akun="2101", nama_akun="Utang Usaha & Utang Pajak", kategori="liabilitas_pendek"
        ),
        BadanNeracaRow(
            kode_akun="2201", nama_akun="Utang Bank / Jangka Panjang", kategori="liabilitas_panjang"
        ),
        BadanNeracaRow(kode_akun="3101", nama_akun="Modal Saham Disetor", kategori="ekuitas"),
        BadanNeracaRow(
            kode_akun="3201", nama_akun="Saldo Laba / (Rugi) Ditahan", kategori="ekuitas"
        ),
    ]
    return lr, neraca


def default_op_payload(*, npwp_nik: str = "", nama_wp: str = "") -> dict[str, Any]:
    payload = SptOpPayload(
        header={"npwp_nik": npwp_nik, "nama_wp": nama_wp},
        l3b_umkm=_default_umkm_months(),
    )
    return payload.model_dump()


def default_badan_payload(
    *, npwp_badan: str = "", nama_badan: str = "", sektor: str = "L-1C"
) -> dict[str, Any]:
    lr, neraca = default_badan_coa(sektor)
    payload = SptBadanPayload(
        header={"npwp_badan": npwp_badan, "nama_badan": nama_badan, "sektor_usaha": sektor},
        l1_laba_rugi=lr,
        l1_neraca=neraca,
        l5b_umkm=_default_umkm_months(),
    )
    return payload.model_dump()


# ---------------------------------------------------------------------------
# SPT Tahunan OP Calculator
# ---------------------------------------------------------------------------


def calculate_spt_op(
    session: Session, raw_payload: dict[str, Any] | None, tax_year: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate & compute all derived Induk + Lampiran figures for SPT Tahunan OP."""
    model = SptOpPayload.model_validate(raw_payload or {})
    if not model.l3b_umkm:
        model.l3b_umkm = _default_umkm_months()

    # L-1 Harta, Utang, Pekerjaan, Bukti Potong
    total_harta_perolehan = sum(r.harga_perolehan for r in model.l1_harta)
    total_harta_saat_ini = sum(
        (r.nilai_saat_ini if r.nilai_saat_ini > 0 else r.harga_perolehan) for r in model.l1_harta
    )
    total_utang = sum(r.saldo_akhir for r in model.l1_utang)

    for row in model.l1_pekerjaan:
        if row.penghasilan_neto == 0 and row.penghasilan_bruto > 0:
            row.penghasilan_neto = max(0, row.penghasilan_bruto - row.pengurang)
    neto_pekerjaan = (
        sum(r.penghasilan_neto for r in model.l1_pekerjaan) if model.triggers.ada_pekerjaan else 0
    )

    # L-3 Usaha / Pekerjaan Bebas
    neto_pembukuan = 0
    neto_nppn = 0
    if model.triggers.ada_usaha_bebas:
        if model.triggers.menggunakan_nppn:
            for r in model.l3a_nppn:
                neto_nppn += round_rupiah(
                    Decimal(r.peredaran_bruto) * Decimal(str(r.persen_norma)) / Decimal(100)
                )
        elif not model.triggers.menggunakan_umkm or model.header.metode_pembukuan == "pembukuan":
            for r in model.l3a_pembukuan:
                if r.kategori in ("pendapatan", "pendapatan_lain"):
                    neto_pembukuan += r.nilai_komersial + r.koreksi_positif - r.koreksi_negatif
                else:
                    neto_pembukuan -= r.nilai_komersial - r.koreksi_positif + r.koreksi_negatif

    neto_usaha_bebas = neto_nppn if model.triggers.menggunakan_nppn else neto_pembukuan
    if (
        model.triggers.menggunakan_umkm
        and not model.triggers.menggunakan_nppn
        and not model.l3a_pembukuan
    ):
        neto_usaha_bebas = 0

    # L-3B UMKM PP 55/2022 (WP OP exempt up to Rp500.000.000/year!)
    umkm_total_bruto = sum(r.peredaran_bruto for r in model.l3b_umkm)
    umkm_bruto_kena_pajak = max(0, umkm_total_bruto - OP_UMKM_EXEMPT_THRESHOLD)
    umkm_pph_terutang = (
        round_rupiah(Decimal(umkm_bruto_kena_pajak) * UMKM_RATE)
        if model.triggers.menggunakan_umkm
        else 0
    )
    umkm_pph_dibayar = sum(r.pph_final_dibayar for r in model.l3b_umkm)
    umkm_kurang_bayar = max(0, umkm_pph_terutang - umkm_pph_dibayar)

    neto_dn_lainnya = (
        sum(r.jumlah for r in model.l3a_dn_lainnya)
        if model.triggers.ada_penghasilan_dn_lainnya
        else 0
    )
    neto_luar_negeri = (
        sum(r.penghasilan_neto for r in model.l2_luar_negeri)
        if model.triggers.ada_penghasilan_ln
        else 0
    )

    total_penghasilan_neto = neto_pekerjaan + neto_usaha_bebas + neto_dn_lainnya + neto_luar_negeri

    # L-5 Pengurang Penghasilan Neto & Kompensasi Kerugian
    zakat_total = sum(r.jumlah for r in model.l5_zakat) if model.triggers.ada_zakat else 0
    kompensasi_rugi_raw = (
        sum(r.kompensasi_tahun_ini for r in model.l5_kompensasi_rugi)
        if model.triggers.ada_kompensasi_rugi
        else 0
    )
    neto_setelah_zakat = max(0, total_penghasilan_neto - zakat_total)
    kompensasi_rugi = min(kompensasi_rugi_raw, neto_setelah_zakat)
    neto_setelah_pengurang = max(0, neto_setelah_zakat - kompensasi_rugi)

    # PTKP & PKP (Handle KK/HB vs PH/MT proportional joint tax L-4B)
    ptkp_amount = get_ptkp_amount(session, model.header.ptkp_status, tax_year)
    if model.header.status_suami_istri in ("PH", "MT"):
        neto_pasangan = max(
            0, model.l4b_ph_mt.penghasilan_neto_pasangan - model.l4b_ph_mt.zakat_pasangan
        )
        neto_gabungan = neto_setelah_pengurang + neto_pasangan
        # Combine K/I PTKP if user picked K/*
        ki_code = model.header.ptkp_status
        if ki_code.startswith("K/") and not ki_code.startswith("K/I/"):
            ki_code = ki_code.replace("K/", "K/I/", 1)
        elif ki_code.startswith("TK/"):
            ki_code = ki_code.replace("TK/", "K/I/", 1)
        ptkp_gabungan = get_ptkp_amount(session, ki_code, tax_year)
        pkp_gabungan = round_down_thousands(max(0, neto_gabungan - pkp_offset(ptkp_gabungan)))
        pph_gabungan, bracket_breakdown = calculate_progressive_pph17(
            session, pkp_gabungan, tax_year
        )
        pph_terutang_bruto = (
            round_rupiah(
                Decimal(pph_gabungan) * Decimal(neto_setelah_pengurang) / Decimal(neto_gabungan)
            )
            if neto_gabungan > 0
            else 0
        )
        pkp = round_down_thousands(max(0, neto_setelah_pengurang - ptkp_amount))
    else:
        pkp = round_down_thousands(max(0, neto_setelah_pengurang - ptkp_amount))
        pph_terutang_bruto, bracket_breakdown = calculate_progressive_pph17(session, pkp, tax_year)

    pengurang_pph = (
        sum(r.jumlah for r in model.l5_pengurang_pph) if model.triggers.ada_pengurang_pph else 0
    )
    pph_terutang = max(0, pph_terutang_bruto - pengurang_pph)

    # Kredit Pajak (Bagian D)
    kredit_bukti_potong = sum(r.pph_dipotong for r in model.l1_bukti_potong)
    kredit_pph24 = (
        sum(
            min(r.pph_dibayar_ln, r.kredit_pajak_maks)
            if r.kredit_pajak_maks > 0
            else r.pph_dibayar_ln
            for r in model.l2_luar_negeri
        )
        if model.triggers.ada_penghasilan_ln
        else 0
    )
    kredit_pph25 = model.kredit_pph25.angsuran_pph25_dibayar + model.kredit_pph25.stp_pokok_pph25
    total_kredit_pajak = kredit_bukti_potong + kredit_pph24 + kredit_pph25

    selisih = pph_terutang - total_kredit_pajak - model.pembetulan_pph_sebelumnya
    pph_kurang_bayar = max(selisih, 0)
    pph_lebih_bayar = max(-selisih, 0)

    # L-2 Final & Non-Objek totals
    total_final_dpp = sum(r.dasar_pengenaan for r in model.l2_final) + (
        umkm_total_bruto if model.triggers.menggunakan_umkm else 0
    )
    total_final_pph = sum(r.pph_terutang for r in model.l2_final) + umkm_pph_terutang
    total_non_objek = sum(r.jumlah for r in model.l2_non_objek)

    # Bagian H / L-4A Angsuran PPh 25 Tahun Berikutnya
    if model.triggers.adalah_oppt:
        angsuran_pph25_berikutnya = round_rupiah(
            Decimal(model.l4a_pph25.omzet_oppt_bulanan) * Decimal("0.0075")
        )
    elif model.triggers.hitung_pph25_sendiri:
        base_neto = max(
            0, model.l4a_pph25.penghasilan_neto_teratur - model.l4a_pph25.kompensasi_rugi
        )
        base_pkp = round_down_thousands(max(0, base_neto - ptkp_amount))
        base_tax, _ = calculate_progressive_pph17(session, base_pkp, tax_year)
        angsuran_pph25_berikutnya = max(0, (base_tax - kredit_bukti_potong - kredit_pph24) // 12)
    else:
        angsuran_pph25_berikutnya = (
            max(0, (pph_terutang - kredit_bukti_potong - kredit_pph24) // 12)
            if model.triggers.ada_usaha_bebas and not model.triggers.menggunakan_umkm
            else 0
        )

    calc = {
        "total_harta_perolehan": total_harta_perolehan,
        "total_harta_saat_ini": total_harta_saat_ini,
        "total_utang": total_utang,
        "neto_pekerjaan": neto_pekerjaan,
        "neto_usaha_bebas": neto_usaha_bebas,
        "neto_dn_lainnya": neto_dn_lainnya,
        "neto_luar_negeri": neto_luar_negeri,
        "total_penghasilan_neto": total_penghasilan_neto,
        "zakat_total": zakat_total,
        "kompensasi_rugi": kompensasi_rugi,
        "neto_setelah_pengurang": neto_setelah_pengurang,
        "ptkp": ptkp_amount,
        "pkp": pkp,
        "pph_terutang_bruto": pph_terutang_bruto,
        "pengurang_pph": pengurang_pph,
        "pph_terutang": pph_terutang,
        "bracket_breakdown": bracket_breakdown,
        "kredit_bukti_potong": kredit_bukti_potong,
        "kredit_pph24": kredit_pph24,
        "kredit_pph25": kredit_pph25,
        "total_kredit_pajak": total_kredit_pajak,
        "pph_kurang_bayar": pph_kurang_bayar,
        "pph_lebih_bayar": pph_lebih_bayar,
        "status_akhir": (
            "kurang_bayar"
            if pph_kurang_bayar > 0
            else ("lebih_bayar" if pph_lebih_bayar > 0 else "nihil")
        ),
        "umkm_total_bruto": umkm_total_bruto,
        "umkm_bruto_kena_pajak": umkm_bruto_kena_pajak,
        "umkm_pph_terutang": umkm_pph_terutang,
        "umkm_pph_dibayar": umkm_pph_dibayar,
        "umkm_kurang_bayar": umkm_kurang_bayar,
        "total_final_dpp": total_final_dpp,
        "total_final_pph": total_final_pph,
        "total_non_objek": total_non_objek,
        "angsuran_pph25_berikutnya": angsuran_pph25_berikutnya,
    }
    model.calculated = calc
    return model.model_dump(), calc


def pkp_offset(val: int) -> int:
    return max(0, int(val))


# ---------------------------------------------------------------------------
# SPT Tahunan Badan Calculator
# ---------------------------------------------------------------------------


def compute_depreciation_fiscal(harga_perolehan: int, kelompok: str, metode: str) -> int:
    gl_rate, sm_rate = DEPRECIATION_RATES.get(kelompok, (Decimal("0.25"), Decimal("0.50")))
    rate = sm_rate if metode == "SM" else gl_rate
    return round_rupiah(Decimal(max(0, harga_perolehan)) * rate)


def calculate_spt_badan(
    session: Session, raw_payload: dict[str, Any] | None, tax_year: int
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate & compute all derived Induk + Lampiran figures for SPT Tahunan Badan."""
    _ = (session, tax_year)
    model = SptBadanPayload.model_validate(raw_payload or {})
    if not model.l5b_umkm:
        model.l5b_umkm = _default_umkm_months()

    # L-1 Laba Rugi Reconciliation
    pendapatan_komersial = 0
    hpp_komersial = 0
    beban_usaha_komersial = 0
    pendapatan_lain_komersial = 0
    beban_lain_komersial = 0

    total_tidak_objek = 0
    total_pph_final_lr = 0
    total_koreksi_positif = 0
    total_koreksi_negatif = 0

    pendapatan_fiskal = 0
    beban_fiskal = 0
    lr_rows_calc: list[dict[str, Any]] = []

    for row in model.l1_laba_rugi:
        objek_tidak_final = row.nilai_komersial - row.tidak_objek - row.pph_final
        is_rev = row.kategori in ("pendapatan", "pendapatan_lain")
        if is_rev:
            nilai_fiskal = objek_tidak_final + row.penyesuaian_positif - row.penyesuaian_negatif
            pendapatan_fiskal += nilai_fiskal
            if row.kategori == "pendapatan":
                pendapatan_komersial += row.nilai_komersial
            else:
                pendapatan_lain_komersial += row.nilai_komersial
        else:
            nilai_fiskal = objek_tidak_final - row.penyesuaian_positif + row.penyesuaian_negatif
            beban_fiskal += nilai_fiskal
            if row.kategori == "hpp":
                hpp_komersial += row.nilai_komersial
            elif row.kategori == "beban_usaha":
                beban_usaha_komersial += row.nilai_komersial
            else:
                beban_lain_komersial += row.nilai_komersial

        total_tidak_objek += row.tidak_objek
        total_pph_final_lr += row.pph_final
        total_koreksi_positif += row.penyesuaian_positif
        total_koreksi_negatif += row.penyesuaian_negatif
        lr_rows_calc.append(
            {
                "kode_akun": row.kode_akun,
                "objek_tidak_final": objek_tidak_final,
                "nilai_fiskal": nilai_fiskal,
            }
        )

    laba_kotor_komersial = pendapatan_komersial - hpp_komersial
    laba_usaha_komersial = laba_kotor_komersial - beban_usaha_komersial
    laba_sebelum_pajak_komersial = (
        laba_usaha_komersial + pendapatan_lain_komersial - beban_lain_komersial
    )
    penghasilan_neto_fiskal_dn = pendapatan_fiskal - beban_fiskal

    # L-1 Neraca
    total_aset = sum(
        r.nilai for r in model.l1_neraca if r.kategori in ("aset_lancar", "aset_tidak_lancar")
    )
    total_liabilitas = sum(
        r.nilai
        for r in model.l1_neraca
        if r.kategori in ("liabilitas_pendek", "liabilitas_panjang")
    )
    total_ekuitas = sum(r.nilai for r in model.l1_neraca if r.kategori == "ekuitas")
    neraca_selisih = total_aset - (total_liabilitas + total_ekuitas)

    # L-3A Penghasilan LN
    neto_luar_negeri = (
        sum(r.penghasilan_neto for r in model.l3a_luar_negeri)
        if model.triggers.ada_penghasilan_ln_l3a
        else 0
    )
    penghasilan_neto_fiskal = penghasilan_neto_fiskal_dn + neto_luar_negeri

    # L-5B UMKM Final 0.5% (WP Badan has NO 500jt exemption)
    umkm_total_bruto = sum(r.peredaran_bruto for r in model.l5b_umkm)
    umkm_pph_terutang = (
        round_rupiah(Decimal(umkm_total_bruto) * UMKM_RATE)
        if model.triggers.ada_umkm_l5 or model.header.pilihan_tarif == "umkm_final"
        else 0
    )
    umkm_pph_dibayar = sum(r.pph_final_dibayar for r in model.l5b_umkm)

    # L-7 Kompensasi Kerugian & L-13B Super Deduction
    kompensasi_rugi_raw = (
        sum(r.kompensasi_tahun_ini for r in model.l7_kompensasi_rugi)
        if model.triggers.ada_kompensasi_rugi_l7
        else 0
    )
    kompensasi_rugi = min(kompensasi_rugi_raw, max(0, penghasilan_neto_fiskal))
    super_deduction = (
        model.l13_fasilitas.pengurangan_penghasilan_bruto if model.triggers.ada_fasilitas_l13 else 0
    )

    pkp_sebelum_bulat = max(0, penghasilan_neto_fiskal - kompensasi_rugi - super_deduction)
    pkp = round_down_thousands(pkp_sebelum_bulat)

    # Peredaran Bruto for Pasal 31E (L-8)
    peredaran_bruto_31e = (
        model.l8_pasal_31e.peredaran_bruto_override
        if model.l8_pasal_31e.peredaran_bruto_override is not None
        else max(pendapatan_komersial, umkm_total_bruto)
    )

    # Induk Bagian D — Tarif & L-8 Pasal 31E
    pkp_fasilitas_31e = 0
    pkp_non_fasilitas_31e = 0
    pph_fasilitas_31e = 0
    pph_non_fasilitas_31e = 0

    if model.header.pilihan_tarif == "umkm_final":
        pph_terutang_bruto = 0
    elif model.header.pilihan_tarif == "tbk_19":
        pph_terutang_bruto = round_rupiah(Decimal(pkp) * BADAN_TARIF_TBK)
    elif model.header.pilihan_tarif == "pasal_31e":
        if peredaran_bruto_31e <= 0 or peredaran_bruto_31e <= PASAL_31E_FACILITY_CAP:
            pkp_fasilitas_31e = pkp
            pkp_non_fasilitas_31e = 0
        elif peredaran_bruto_31e <= PASAL_31E_MAX_TURNOVER:
            raw_fas = Decimal(PASAL_31E_FACILITY_CAP) / Decimal(peredaran_bruto_31e) * Decimal(pkp)
            pkp_fasilitas_31e = min(pkp, round_down_thousands(int(raw_fas)))
            pkp_non_fasilitas_31e = max(0, pkp - pkp_fasilitas_31e)
        else:
            pkp_fasilitas_31e = 0
            pkp_non_fasilitas_31e = pkp
        pph_fasilitas_31e = round_rupiah(Decimal(pkp_fasilitas_31e) * BADAN_TARIF_31E)
        pph_non_fasilitas_31e = round_rupiah(Decimal(pkp_non_fasilitas_31e) * BADAN_TARIF_UMUM)
        pph_terutang_bruto = pph_fasilitas_31e + pph_non_fasilitas_31e
    else:
        pph_terutang_bruto = round_rupiah(Decimal(pkp) * BADAN_TARIF_UMUM)

    # Induk Bagian E — Pengurang PPh Terutang & Kredit Pajak
    fasilitas_pengurang_pph = (
        model.l13_fasilitas.pengurangan_pph_badan if model.triggers.ada_fasilitas_l13 else 0
    )
    pph_terutang = max(0, pph_terutang_bruto - fasilitas_pengurang_pph)

    kredit_pph24 = (
        sum(
            min(r.pph_dibayar_ln, r.kredit_pajak_pph24)
            if r.kredit_pajak_pph24 > 0
            else r.pph_dibayar_ln
            for r in model.l3a_luar_negeri
        )
        if model.triggers.ada_penghasilan_ln_l3a
        else 0
    )
    kredit_pph22_23 = (
        sum(r.pph_dipotong for r in model.l3b_kredit_pajak)
        if model.triggers.ada_kredit_pajak_l3b
        else 0
    )
    kredit_pph25 = model.kredit_pph25.angsuran_pph25_dibayar + model.kredit_pph25.stp_pokok_pph25
    total_kredit_pajak = kredit_pph24 + kredit_pph22_23 + kredit_pph25

    selisih = pph_terutang - total_kredit_pajak - model.pembetulan_pph_sebelumnya
    pph_kurang_bayar = max(selisih, 0)
    pph_lebih_bayar = max(-selisih, 0)

    # L-6 Angsuran PPh Pasal 25 Tahun Berikutnya
    if model.triggers.hitung_pph25_l6 and model.header.pilihan_tarif != "umkm_final":
        neto_teratur = max(
            0,
            penghasilan_neto_fiskal
            - model.l6_pph25.penghasilan_tidak_teratur
            - model.l6_pph25.kompensasi_kerugian,
        )
        pkp_teratur = round_down_thousands(neto_teratur)
        if model.header.pilihan_tarif == "tbk_19":
            pph_teratur = round_rupiah(Decimal(pkp_teratur) * BADAN_TARIF_TBK)
        elif model.header.pilihan_tarif == "pasal_31e":
            if peredaran_bruto_31e <= 0 or peredaran_bruto_31e <= PASAL_31E_FACILITY_CAP:
                pph_teratur = round_rupiah(Decimal(pkp_teratur) * BADAN_TARIF_31E)
            elif peredaran_bruto_31e <= PASAL_31E_MAX_TURNOVER:
                fas_t = min(
                    pkp_teratur,
                    round_down_thousands(
                        int(
                            Decimal(PASAL_31E_FACILITY_CAP)
                            / Decimal(peredaran_bruto_31e)
                            * Decimal(pkp_teratur)
                        )
                    ),
                )
                pph_teratur = round_rupiah(
                    Decimal(fas_t) * BADAN_TARIF_31E
                    + Decimal(max(0, pkp_teratur - fas_t)) * BADAN_TARIF_UMUM
                )
            else:
                pph_teratur = round_rupiah(Decimal(pkp_teratur) * BADAN_TARIF_UMUM)
        else:
            pph_teratur = round_rupiah(Decimal(pkp_teratur) * BADAN_TARIF_UMUM)
        dasar_pph25 = max(0, pph_teratur - kredit_pph22_23 - kredit_pph24)
        angsuran_pph25_berikutnya = dasar_pph25 // 12
    else:
        dasar_pph25 = 0
        angsuran_pph25_berikutnya = 0

    # L-9 Penyusutan totals
    total_penyusutan_komersial = sum(r.penyusutan_komersial for r in model.l9_penyusutan)
    total_penyusutan_fiskal = sum(r.penyusutan_fiskal for r in model.l9_penyusutan)
    selisih_penyusutan = total_penyusutan_komersial - total_penyusutan_fiskal

    # L-4 Final & Non-Objek totals
    total_final_dpp = sum(r.dasar_pengenaan for r in model.l4a_final) + (
        umkm_total_bruto if model.triggers.ada_umkm_l5 else 0
    )
    total_final_pph = sum(r.pph_terutang for r in model.l4a_final) + umkm_pph_terutang
    total_non_objek = sum(r.jumlah for r in model.l4b_non_objek)

    # L-2 totals
    total_saham_persen = round(sum(r.persentase for r in model.l2_pemegang_saham), 2)
    total_dividen = sum(r.dividen for r in model.l2_pemegang_saham)

    calc = {
        "pendapatan_komersial": pendapatan_komersial,
        "hpp_komersial": hpp_komersial,
        "laba_kotor_komersial": laba_kotor_komersial,
        "beban_usaha_komersial": beban_usaha_komersial,
        "laba_usaha_komersial": laba_usaha_komersial,
        "pendapatan_lain_komersial": pendapatan_lain_komersial,
        "beban_lain_komersial": beban_lain_komersial,
        "laba_sebelum_pajak_komersial": laba_sebelum_pajak_komersial,
        "total_tidak_objek_lr": total_tidak_objek,
        "total_pph_final_lr": total_pph_final_lr,
        "total_koreksi_positif": total_koreksi_positif,
        "total_koreksi_negatif": total_koreksi_negatif,
        "penghasilan_neto_fiskal_dn": penghasilan_neto_fiskal_dn,
        "neto_luar_negeri": neto_luar_negeri,
        "penghasilan_neto_fiskal": penghasilan_neto_fiskal,
        "lr_rows": lr_rows_calc,
        "total_aset": total_aset,
        "total_liabilitas": total_liabilitas,
        "total_ekuitas": total_ekuitas,
        "neraca_selisih": neraca_selisih,
        "neraca_seimbang": neraca_selisih == 0,
        "kompensasi_rugi": kompensasi_rugi,
        "super_deduction": super_deduction,
        "pkp": pkp,
        "peredaran_bruto_31e": peredaran_bruto_31e,
        "pkp_fasilitas_31e": pkp_fasilitas_31e,
        "pkp_non_fasilitas_31e": pkp_non_fasilitas_31e,
        "pph_fasilitas_31e": pph_fasilitas_31e,
        "pph_non_fasilitas_31e": pph_non_fasilitas_31e,
        "pph_terutang_bruto": pph_terutang_bruto,
        "fasilitas_pengurang_pph": fasilitas_pengurang_pph,
        "pph_terutang": pph_terutang,
        "kredit_pph24": kredit_pph24,
        "kredit_pph22_23": kredit_pph22_23,
        "kredit_pph25": kredit_pph25,
        "total_kredit_pajak": total_kredit_pajak,
        "pph_kurang_bayar": pph_kurang_bayar,
        "pph_lebih_bayar": pph_lebih_bayar,
        "status_akhir": (
            "kurang_bayar"
            if pph_kurang_bayar > 0
            else ("lebih_bayar" if pph_lebih_bayar > 0 else "nihil")
        ),
        "dasar_pph25": dasar_pph25,
        "angsuran_pph25_berikutnya": angsuran_pph25_berikutnya,
        "umkm_total_bruto": umkm_total_bruto,
        "umkm_pph_terutang": umkm_pph_terutang,
        "umkm_pph_dibayar": umkm_pph_dibayar,
        "total_penyusutan_komersial": total_penyusutan_komersial,
        "total_penyusutan_fiskal": total_penyusutan_fiskal,
        "selisih_penyusutan": selisih_penyusutan,
        "total_final_dpp": total_final_dpp,
        "total_final_pph": total_final_pph,
        "total_non_objek": total_non_objek,
        "total_saham_persen": total_saham_persen,
        "total_dividen": total_dividen,
    }
    model.calculated = calc
    return model.model_dump(), calc
