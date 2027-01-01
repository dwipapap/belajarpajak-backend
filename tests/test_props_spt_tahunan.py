"""Hypothesis property tests for SPT Tahunan OP & Badan calculation engine.

Covers commit d1ff0a6 and Pasal 31E / fiscal depreciation invariants.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import MagicMock

from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.money import round_rupiah
from app.services.spt_tahunan_calc import (
    BADAN_TARIF_31E,
    BADAN_TARIF_UMUM,
    DEPRECIATION_RATES,
    OP_UMKM_EXEMPT_THRESHOLD,
    PASAL_31E_FACILITY_CAP,
    PASAL_31E_MAX_TURNOVER,
    PTKP_FALLBACK,
    calculate_spt_badan,
    calculate_spt_op,
    compute_depreciation_fiscal,
    round_down_thousands,
)


def _empty_session() -> MagicMock:
    session = MagicMock()
    exec_result = MagicMock()
    exec_result.first.return_value = None
    exec_result.all.return_value = []
    session.exec.return_value = exec_result
    return session


# ---------------------------------------------------------------------------
# 1. SPT Tahunan OP invariants
# ---------------------------------------------------------------------------


@settings(max_examples=120, deadline=None)
@given(
    bruto_kerja=st.integers(min_value=0, max_value=20_000_000_000),
    pengurang_kerja=st.integers(min_value=0, max_value=5_000_000_000),
    ptkp_status=st.sampled_from(list(PTKP_FALLBACK.keys())),
    zakat=st.integers(min_value=0, max_value=1_000_000_000),
    kompensasi_rugi=st.integers(min_value=0, max_value=1_000_000_000),
    pengurang_pph=st.integers(min_value=0, max_value=500_000_000),
    kredit_bupot=st.integers(min_value=0, max_value=5_000_000_000),
    kredit_pph25=st.integers(min_value=0, max_value=5_000_000_000),
    umkm_omzet=st.integers(min_value=0, max_value=5_000_000_000),
    use_umkm=st.booleans(),
)
def test_spt_op_accounting_and_sign_invariants(
    bruto_kerja: int,
    pengurang_kerja: int,
    ptkp_status: str,
    zakat: int,
    kompensasi_rugi: int,
    pengurang_pph: int,
    kredit_bupot: int,
    kredit_pph25: int,
    umkm_omzet: int,
    use_umkm: bool,
) -> None:
    payload = {
        "header": {
            "ptkp_status": ptkp_status,
            "status_suami_istri": "KK",
        },
        "triggers": {
            "ada_pekerjaan": True,
            "ada_zakat": zakat > 0,
            "ada_kompensasi_rugi": kompensasi_rugi > 0,
            "ada_pengurang_pph": pengurang_pph > 0,
            "menggunakan_umkm": use_umkm,
        },
        "l1_pekerjaan": [
            {
                "penghasilan_bruto": bruto_kerja,
                "pengurang": pengurang_kerja,
                "penghasilan_neto": 0,
            }
        ],
        "l5_zakat": [{"jumlah": zakat}] if zakat > 0 else [],
        "l5_kompensasi_rugi": (
            [{"tahun_rugi": 2024, "kompensasi_tahun_ini": kompensasi_rugi}]
            if kompensasi_rugi > 0
            else []
        ),
        "l5_pengurang_pph": [{"jumlah": pengurang_pph}] if pengurang_pph > 0 else [],
        "l1_bukti_potong": [{"pph_dipotong": kredit_bupot}] if kredit_bupot > 0 else [],
        "kredit_pph25": {"angsuran_pph25_dibayar": kredit_pph25, "stp_pokok_pph25": 0},
        "l3b_umkm": [{"bulan": 1, "peredaran_bruto": umkm_omzet, "pph_final_dibayar": 0}],
    }
    _, calc = calculate_spt_op(_empty_session(), payload, 2025)

    # PKP = round_down_thousands(max(0, neto_setelah_pengurang - ptkp))
    assert calc["pkp"] == round_down_thousands(
        max(0, calc["neto_setelah_pengurang"] - calc["ptkp"])
    )
    assert calc["pkp"] % 1000 == 0

    # KB - LB == pph_terutang - total_kredit_pajak
    kb_lb = calc["pph_kurang_bayar"] - calc["pph_lebih_bayar"]
    assert kb_lb == calc["pph_terutang"] - calc["total_kredit_pajak"]

    # Sign consistency
    if calc["status_akhir"] == "kurang_bayar":
        assert calc["pph_kurang_bayar"] > 0
        assert calc["pph_lebih_bayar"] == 0
    elif calc["status_akhir"] == "lebih_bayar":
        assert calc["pph_lebih_bayar"] > 0
        assert calc["pph_kurang_bayar"] == 0
    else:
        assert calc["pph_kurang_bayar"] == 0
        assert calc["pph_lebih_bayar"] == 0

    # OP UMKM Rp500jt exemption
    if use_umkm:
        expected_taxable = max(0, umkm_omzet - OP_UMKM_EXEMPT_THRESHOLD)
        assert calc["umkm_bruto_kena_pajak"] == expected_taxable
        assert calc["umkm_pph_terutang"] == round_rupiah(
            Decimal(expected_taxable) * Decimal("0.005")
        )
    else:
        assert calc["umkm_pph_terutang"] == 0


# ---------------------------------------------------------------------------
# 2. SPT Tahunan Badan & Pasal 31E invariants
# ---------------------------------------------------------------------------


def _run_badan_31e(turnover: int, laba_neto: int, pengurang_pph: int = 0) -> dict:
    payload = {
        "header": {"pilihan_tarif": "pasal_31e"},
        "triggers": {"ada_fasilitas_l13": pengurang_pph > 0},
        "l1_laba_rugi": [
            {
                "kode_akun": "4001",
                "nama_akun": "Pendapatan",
                "kategori": "pendapatan",
                "nilai_komersial": laba_neto,
            }
        ],
        "l8_pasal_31e": {"peredaran_bruto_override": turnover},
        "l13_fasilitas": {"pengurangan_pph_badan": pengurang_pph},
    }
    _, calc = calculate_spt_badan(_empty_session(), payload, 2025)
    return calc


@settings(max_examples=150, deadline=None)
@given(
    turnover=st.integers(min_value=0, max_value=100_000_000_000),
    laba_neto=st.integers(min_value=0, max_value=10_000_000_000),
    pengurang_pph=st.integers(min_value=0, max_value=2_000_000_000),
)
def test_spt_badan_pasal_31e_invariants(
    turnover: int, laba_neto: int, pengurang_pph: int
) -> None:
    calc = _run_badan_31e(turnover, laba_neto, pengurang_pph)
    pkp = calc["pkp"]
    assert pkp == round_down_thousands(laba_neto)

    # Exact partition of PKP
    assert calc["pkp_fasilitas_31e"] + calc["pkp_non_fasilitas_31e"] == pkp
    assert calc["pph_fasilitas_31e"] + calc["pph_non_fasilitas_31e"] == calc["pph_terutang_bruto"]

    if turnover <= PASAL_31E_FACILITY_CAP:
        # 0 <= turnover <= 4.8B -> full 50% discount (11% effective rate)
        assert calc["pkp_fasilitas_31e"] == pkp
        assert calc["pkp_non_fasilitas_31e"] == 0
        assert calc["pph_terutang_bruto"] == round_rupiah(Decimal(pkp) * BADAN_TARIF_31E)
    elif turnover <= PASAL_31E_MAX_TURNOVER:
        if pkp > 0:
            eff_rate = calc["pph_terutang_bruto"] / pkp
            # Allow 1 rupiah rounding wiggle room on small PKP
            assert 0.11 - 1e-6 <= eff_rate <= 0.22 + 1e-6
    else:
        # turnover > 50B -> 22% full rate
        assert calc["pkp_fasilitas_31e"] == 0
        assert calc["pkp_non_fasilitas_31e"] == pkp
        assert calc["pph_terutang_bruto"] == round_rupiah(Decimal(pkp) * BADAN_TARIF_UMUM)

    assert calc["pph_terutang"] == max(0, calc["pph_terutang_bruto"] - pengurang_pph)


@settings(max_examples=100, deadline=None)
@given(
    t1=st.integers(min_value=1, max_value=100_000_000_000),
    t2=st.integers(min_value=1, max_value=100_000_000_000),
    pkp=st.integers(min_value=1_000_000, max_value=10_000_000_000),
)
def test_spt_badan_pasal_31e_tax_non_decreasing_with_turnover(
    t1: int, t2: int, pkp: int
) -> None:
    lo, hi = min(t1, t2), max(t1, t2)
    c_lo = _run_badan_31e(lo, pkp)
    c_hi = _run_badan_31e(hi, pkp)
    assert c_lo["pph_terutang_bruto"] <= c_hi["pph_terutang_bruto"]


@settings(max_examples=100, deadline=None)
@given(
    harga=st.integers(min_value=-1_000_000, max_value=100_000_000_000),
    kelompok=st.sampled_from(list(DEPRECIATION_RATES.keys()) + ["unknown"]),
    metode=st.sampled_from(["GL", "SM"]),
)
def test_compute_depreciation_fiscal_bounds(
    harga: int, kelompok: str, metode: str
) -> None:
    dep = compute_depreciation_fiscal(harga, kelompok, metode)
    if harga <= 0:
        assert dep == 0
    else:
        assert 0 <= dep <= harga
