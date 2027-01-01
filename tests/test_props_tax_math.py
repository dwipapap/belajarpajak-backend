"""Hypothesis property tests for core tax math, rounding, TER, Pasal 17, and slip resolution.

Covers regressions from historical commits: d7fde86, 1fd5495, f048d37, c8343bc,
0d8174f, 2743948, 08cc3f8, bc68473, d1ff0a6, 6e7f56c.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from app.core.money import (
    apply_basis_points,
    basis_points_to_percent,
    percent_to_basis_points,
)
from app.models.enums import SlipTaxFacility, SlipTaxNature, SlipType
from app.models.tax_input_invoice import TaxInputLine
from app.models.tax_invoice import TaxInvoiceLine
from app.routers.slips import _resolve_income_tax
from app.schemas.tax_invoice_common import BaseTaxInvoiceLineBase
from app.services import ter as ter_service
from app.services.faktur_common import (
    build_invoice_line,
    calculate_line,
    dpp_nilai_lain,
    milli_to_quantity,
    quantity_to_milli,
)
from app.services.faktur_retur import compute_return_line
from app.services.spt_tahunan_calc import (
    PASAL17_FALLBACK,
    calculate_progressive_pph17,
    round_down_thousands,
)


def _empty_session() -> MagicMock:
    """Session stub whose queries return empty results so official fallbacks apply."""
    session = MagicMock()
    exec_result = MagicMock()
    exec_result.first.return_value = None
    exec_result.all.return_value = []
    session.exec.return_value = exec_result
    return session


def _round_half_up(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------------------
# 1. Faktur line math & rounding (d7fde86, 1fd5495, f048d37)
# ---------------------------------------------------------------------------


@settings(max_examples=150, deadline=None)
@given(
    unit_price=st.integers(min_value=0, max_value=10_000_000_000),
    quantity_milli=st.integers(min_value=0, max_value=100_000_000),
    discount=st.integers(min_value=0, max_value=10_000_000_000),
    use_dpp_other=st.booleans(),
    ppn_bp=st.integers(min_value=0, max_value=2000),
    ppnbm_bp=st.integers(min_value=0, max_value=20000),
)
def test_faktur_calculate_line_invariants(
    unit_price: int,
    quantity_milli: int,
    discount: int,
    use_dpp_other: bool,
    ppn_bp: int,
    ppnbm_bp: int,
) -> None:
    line = SimpleNamespace(
        unit_price=unit_price,
        quantity_milli=quantity_milli,
        discount=discount,
        use_dpp_other=use_dpp_other,
        ppn_rate_basis_points=ppn_bp,
        ppnbm_rate_basis_points=ppnbm_bp,
    )
    calculate_line(line)

    expected_total = _round_half_up(Decimal(unit_price) * Decimal(quantity_milli) / Decimal("1000"))
    expected_dpp = max(expected_total - discount, 0)
    assert line.total_price == expected_total
    assert line.dpp == expected_dpp
    assert line.dpp >= 0

    if use_dpp_other:
        expected_other = _round_half_up(Decimal(expected_dpp) * Decimal("11") / Decimal("12"))
        assert line.dpp_other == dpp_nilai_lain(expected_dpp) == expected_other
        assert line.ppn == apply_basis_points(expected_other, ppn_bp)
    else:
        assert line.dpp_other == 0
        assert line.ppn == apply_basis_points(expected_dpp, ppn_bp)

    # PPnBM is always computed on DPP, never DPP Nilai Lain.
    assert line.ppnbm == apply_basis_points(expected_dpp, ppnbm_bp)


@settings(max_examples=100, deadline=None)
@given(qty_milli=st.integers(min_value=0, max_value=1_000_000_000))
def test_quantity_milli_roundtrip(qty_milli: int) -> None:
    qty_float = milli_to_quantity(qty_milli)
    assert quantity_to_milli(Decimal(str(qty_float))) == qty_milli


@settings(max_examples=100, deadline=None)
@given(
    int_part=st.integers(min_value=0, max_value=1_000_000),
    frac_digits=st.integers(min_value=4, max_value=8),
    extra=st.integers(min_value=1, max_value=9),
)
def test_faktur_line_schema_rejects_quantity_beyond_3_decimals(
    int_part: int, frac_digits: int, extra: int
) -> None:
    qty_str = f"{int_part}." + ("0" * (frac_digits - 1)) + str(extra)
    with pytest.raises(ValidationError):
        BaseTaxInvoiceLineBase(
            item_name="Barang",
            unit="PCS",
            unit_price=1000,
            quantity=Decimal(qty_str),
        )


@settings(max_examples=100, deadline=None)
@given(
    unit_price=st.integers(min_value=0, max_value=1_000_000_000),
    qty_milli=st.integers(min_value=0, max_value=10_000_000),
    discount=st.integers(min_value=0, max_value=1_000_000_000),
    manual_dpp=st.integers(min_value=0, max_value=1_000_000_000),
    manual_dpp_other=st.integers(min_value=0, max_value=1_000_000_000),
    manual_ppn=st.integers(min_value=0, max_value=1_000_000_000),
    manual_ppnbm=st.integers(min_value=0, max_value=1_000_000_000),
    forced_dpp_other=st.booleans(),
)
def test_build_invoice_line_preserves_manual_overrides(
    unit_price: int,
    qty_milli: int,
    discount: int,
    manual_dpp: int,
    manual_dpp_other: int,
    manual_ppn: int,
    manual_ppnbm: int,
    forced_dpp_other: bool,
) -> None:
    qty = Decimal(qty_milli) / Decimal("1000")
    data = BaseTaxInvoiceLineBase(
        item_name="Item",
        unit="PCS",
        unit_price=unit_price,
        quantity=qty,
        discount=discount,
        dpp=manual_dpp,
        use_dpp_other=False,
        dpp_other=manual_dpp_other,
        ppn_rate_percent=12,
        ppn=manual_ppn,
        ppnbm_rate_percent=10,
        ppnbm=manual_ppnbm,
    )
    line = build_invoice_line(
        TaxInvoiceLine,
        data,
        invoice_id=1,
        line_order=0,
        forced_dpp_other=forced_dpp_other,
    )
    assert line.dpp == manual_dpp
    assert line.ppn == manual_ppn
    assert line.ppnbm == manual_ppnbm
    if forced_dpp_other:
        assert line.use_dpp_other is True
        assert line.dpp_other == manual_dpp_other
    else:
        assert line.use_dpp_other is False
        assert line.dpp_other == 0


# ---------------------------------------------------------------------------
# 2. Retur Pajak Masukan line math (c8343bc)
# ---------------------------------------------------------------------------


@settings(max_examples=120, deadline=None)
@given(
    unit_price=st.integers(min_value=0, max_value=10_000_000_000),
    quantity_milli=st.integers(min_value=0, max_value=100_000_000),
    discount=st.integers(min_value=0, max_value=10_000_000_000),
    use_dpp_other=st.booleans(),
    ppn_bp=st.integers(min_value=0, max_value=2000),
    ppnbm_bp=st.integers(min_value=0, max_value=20000),
)
def test_retur_line_matches_calculate_line(
    unit_price: int,
    quantity_milli: int,
    discount: int,
    use_dpp_other: bool,
    ppn_bp: int,
    ppnbm_bp: int,
) -> None:
    original = TaxInputLine(
        invoice_id=1,
        line_order=0,
        item_name="Barang",
        unit="PCS",
        unit_price=unit_price,
        quantity_milli=quantity_milli,
        discount=discount,
        use_dpp_other=use_dpp_other,
        ppn_rate_basis_points=ppn_bp,
        ppnbm_rate_basis_points=ppnbm_bp,
    )
    ret = compute_return_line(original, quantity_milli=quantity_milli, discount=discount)

    ref = SimpleNamespace(
        unit_price=unit_price,
        quantity_milli=quantity_milli,
        discount=discount,
        use_dpp_other=use_dpp_other,
        ppn_rate_basis_points=ppn_bp,
        ppnbm_rate_basis_points=ppnbm_bp,
    )
    calculate_line(ref)

    assert ret["return_total_price"] == ref.total_price
    assert ret["dpp"] == ref.dpp >= 0
    assert ret["dpp_other"] == ref.dpp_other
    assert ret["ppn"] == ref.ppn
    assert ret["ppnbm"] == ref.ppnbm


@settings(max_examples=80, deadline=None)
@given(
    unit_price=st.integers(min_value=0, max_value=10_000_000_000),
    discount=st.integers(min_value=0, max_value=10_000_000_000),
    use_dpp_other=st.booleans(),
    ppn_bp=st.integers(min_value=0, max_value=2000),
)
def test_retur_line_zero_quantity_has_zero_ppn(
    unit_price: int, discount: int, use_dpp_other: bool, ppn_bp: int
) -> None:
    original = TaxInputLine(
        invoice_id=1,
        line_order=0,
        item_name="Barang",
        unit="PCS",
        unit_price=unit_price,
        quantity_milli=1000,
        discount=discount,
        use_dpp_other=use_dpp_other,
        ppn_rate_basis_points=ppn_bp,
        ppnbm_rate_basis_points=0,
    )
    ret = compute_return_line(original, quantity_milli=0, discount=discount)
    assert ret["return_total_price"] == 0
    assert ret["dpp"] == 0
    assert ret["dpp_other"] == 0
    assert ret["ppn"] == 0


# ---------------------------------------------------------------------------
# 3. TER PMK 168/2023 (0d8174f, 2743948, f048d37)
# ---------------------------------------------------------------------------


def test_ter_table_structural_invariants() -> None:
    for cat in ("A", "B", "C"):
        brackets = ter_service.TER_TABLE[cat]
        assert len(brackets) > 0
        # Final bracket is open-ended (None) at 3400 bp (34%).
        assert brackets[-1] == (None, 3400)
        prev_upper = 0
        prev_rate = -1
        for upper, rate in brackets:
            assert 0 <= rate <= 3400
            assert rate >= prev_rate
            prev_rate = rate
            if upper is not None:
                assert upper > prev_upper
                prev_upper = upper


@settings(max_examples=120, deadline=None)
@given(
    cat=st.sampled_from(["A", "B", "C"]),
    g1=st.integers(min_value=0, max_value=2_000_000_000),
    g2=st.integers(min_value=0, max_value=2_000_000_000),
)
def test_ter_lookup_and_monthly_tax_monotone(cat: str, g1: int, g2: int) -> None:
    lo, hi = min(g1, g2), max(g1, g2)
    r_lo = ter_service.lookup_rate(cat, lo)
    r_hi = ter_service.lookup_rate(cat, hi)
    assert r_lo is not None and r_hi is not None
    assert 0 <= r_lo <= r_hi <= 3400
    assert ter_service.monthly_tax(lo, r_lo) <= ter_service.monthly_tax(hi, r_hi)


@settings(max_examples=100, deadline=None)
@given(
    annual=st.integers(min_value=-1_000_000_000, max_value=10_000_000_000),
    jan_nov=st.integers(min_value=-1_000_000_000, max_value=10_000_000_000),
)
def test_ter_december_tax_identity(annual: int, jan_nov: int) -> None:
    assert ter_service.december_tax(annual, jan_nov) == annual - jan_nov


@settings(max_examples=80, deadline=None)
@given(
    gross=st.integers(min_value=-10_000_000, max_value=10_000_000),
    rate=st.integers(min_value=-5000, max_value=5000),
)
def test_ter_monthly_tax_rejects_negative_inputs(gross: int, rate: int) -> None:
    if gross < 0 or rate < 0:
        with pytest.raises(ValueError):
            ter_service.monthly_tax(gross, rate)
    else:
        assert ter_service.monthly_tax(gross, rate) >= 0


@settings(max_examples=100, deadline=None)
@given(
    code=st.sampled_from(list(ter_service.TER_CATEGORY_BY_PTKP.keys())),
    lead=st.text(alphabet=" \t\n", max_size=3),
    trail=st.text(alphabet=" \t\n", max_size=3),
    lower=st.booleans(),
)
def test_ter_category_for_ptkp_case_and_whitespace_insensitive(
    code: str, lead: str, trail: str, lower: bool
) -> None:
    variant = f"{lead}{code.lower() if lower else code.upper()}{trail}"
    assert ter_service.ter_category_for_ptkp(variant) == ter_service.TER_CATEGORY_BY_PTKP[code]


@settings(max_examples=80, deadline=None)
@given(
    s=st.text(max_size=12).filter(
        lambda x: x.strip().upper() not in ter_service.TER_CATEGORY_BY_PTKP
    )
)
def test_ter_category_for_ptkp_invalid_returns_none(s: str) -> None:
    assert ter_service.ter_category_for_ptkp(s) is None


# ---------------------------------------------------------------------------
# 4. Pasal 17 Progressive & PKP Rounding (08cc3f8, bc68473, d1ff0a6)
# ---------------------------------------------------------------------------


@settings(max_examples=150, deadline=None)
@given(amount=st.integers(min_value=-10**12, max_value=10**15))
def test_round_down_thousands_properties(amount: int) -> None:
    r = round_down_thousands(amount)
    if amount <= 0:
        assert r == 0
    else:
        assert 0 <= r <= amount
        assert r % 1000 == 0
        assert amount - r < 1000
    # Idempotent
    assert round_down_thousands(r) == r


@settings(max_examples=150, deadline=None)
@given(pkp=st.integers(min_value=0, max_value=10**15))
def test_progressive_pph17_sum_and_bigint_safety(pkp: int) -> None:
    session = _empty_session()
    tax, breakdown = calculate_progressive_pph17(session, pkp, 2025)
    rounded = round_down_thousands(pkp)

    assert tax >= 0
    assert sum(row["pkp_lapisan"] for row in breakdown) == rounded
    assert sum(row["pph_lapisan"] for row in breakdown) == tax

    # Invariant within the same Rp1.000 bucket
    bucket_base = rounded
    tax_base, _ = calculate_progressive_pph17(session, bucket_base, 2025)
    tax_top, _ = calculate_progressive_pph17(session, bucket_base + 999, 2025)
    assert tax == tax_base == tax_top


@settings(max_examples=100, deadline=None)
@given(
    p1=st.integers(min_value=0, max_value=10**15),
    p2=st.integers(min_value=0, max_value=10**15),
)
def test_progressive_pph17_monotone(p1: int, p2: int) -> None:
    session = _empty_session()
    lo, hi = min(p1, p2), max(p1, p2)
    t_lo, _ = calculate_progressive_pph17(session, lo, 2025)
    t_hi, _ = calculate_progressive_pph17(session, hi, 2025)
    assert t_lo <= t_hi


def test_progressive_pph17_fallback_brackets_ordered() -> None:
    assert PASAL17_FALLBACK[-1][1] is None
    for idx in range(len(PASAL17_FALLBACK) - 1):
        assert PASAL17_FALLBACK[idx][1] == PASAL17_FALLBACK[idx + 1][0]
        assert PASAL17_FALLBACK[idx][2] < PASAL17_FALLBACK[idx + 1][2]


# ---------------------------------------------------------------------------
# 5. Money math & Slip tax resolution (2743948, 6e7f56c, f048d37)
# ---------------------------------------------------------------------------


@settings(max_examples=150, deadline=None)
@given(bp=st.integers(min_value=0, max_value=10_000))
def test_basis_points_percent_roundtrip(bp: int) -> None:
    pct = basis_points_to_percent(bp)
    assert percent_to_basis_points(pct) == bp


@settings(max_examples=120, deadline=None)
@given(
    a1=st.integers(min_value=0, max_value=10**12),
    a2=st.integers(min_value=0, max_value=10**12),
    bp=st.integers(min_value=0, max_value=10_000),
)
def test_apply_basis_points_boundaries_and_monotonicity(a1: int, a2: int, bp: int) -> None:
    lo, hi = min(a1, a2), max(a1, a2)
    assert apply_basis_points(lo, 0) == 0
    assert apply_basis_points(lo, 10_000) == lo
    assert apply_basis_points(lo, bp) <= apply_basis_points(hi, bp)


@settings(max_examples=100, deadline=None)
@given(
    slip_type=st.sampled_from(list(SlipType)),
    facility=st.sampled_from([SlipTaxFacility.skb, SlipTaxFacility.rate_0]),
    gross=st.integers(min_value=0, max_value=10**11),
    rate_bp=st.integers(min_value=0, max_value=5000),
    manual_tax=st.one_of(st.none(), st.integers(min_value=0, max_value=10**10)),
)
def test_resolve_income_tax_skb_and_rate0_always_zero(
    slip_type: SlipType,
    facility: SlipTaxFacility,
    gross: int,
    rate_bp: int,
    manual_tax: int | None,
) -> None:
    tax, method = _resolve_income_tax(
        _empty_session(),
        slip_type=slip_type,
        tax_nature=SlipTaxNature.non_final,
        tax_facility=facility,
        gross_income=gross,
        dpp=gross,
        rate_basis_points=rate_bp,
        ptkp_status="TK/0",
        tax_year=2025,
        negara_treaty=None,
        tarif_treaty_basis_points=None,
        recipient_identity_number="0000000000000000",
        manual_income_tax=manual_tax,
    )
    assert (tax, method) == (0, "nol_skb")


@settings(max_examples=100, deadline=None)
@given(
    slip_type=st.sampled_from([SlipType.sp, SlipType.cy]),
    gross=st.integers(min_value=0, max_value=10**11),
    rate_bp=st.integers(min_value=0, max_value=3500),
    ident=st.sampled_from([None, "", "0000000000000000"]),
)
def test_resolve_income_tax_sp_cy_never_double_for_missing_npwp(
    slip_type: SlipType, gross: int, rate_bp: int, ident: str | None
) -> None:
    tax, method = _resolve_income_tax(
        _empty_session(),
        slip_type=slip_type,
        tax_nature=SlipTaxNature.final,
        tax_facility=SlipTaxFacility.none,
        gross_income=gross,
        dpp=gross,
        rate_basis_points=rate_bp,
        ptkp_status=None,
        tax_year=2025,
        negara_treaty=None,
        tarif_treaty_basis_points=None,
        recipient_identity_number=ident,
    )
    assert method == "flat"
    assert tax == apply_basis_points(gross, rate_bp)


@settings(max_examples=100, deadline=None)
@given(
    gross=st.integers(min_value=0, max_value=10**11),
    rate_bp=st.integers(min_value=1, max_value=2000),
    ident=st.sampled_from([None, "", "0000000000000000"]),
)
def test_resolve_income_tax_bppu_pasal23_missing_npwp_doubles(
    gross: int, rate_bp: int, ident: str | None
) -> None:
    tax, method = _resolve_income_tax(
        _empty_session(),
        slip_type=SlipType.bppu,
        tax_nature=SlipTaxNature.non_final,
        tax_facility=SlipTaxFacility.none,
        gross_income=gross,
        dpp=gross,
        rate_basis_points=rate_bp,
        ptkp_status=None,
        tax_year=2025,
        negara_treaty=None,
        tarif_treaty_basis_points=None,
        recipient_identity_number=ident,
        tax_object_code="24-100-01",
    )
    assert method == "flat_x2"
    assert tax == apply_basis_points(gross, rate_bp * 2)


@settings(max_examples=100, deadline=None)
@given(
    gross=st.integers(min_value=0, max_value=10**11),
    manual_tax=st.integers(min_value=0, max_value=10**10),
    ptkp=st.sampled_from(list(ter_service.TER_CATEGORY_BY_PTKP.keys())),
    rate_bp=st.integers(min_value=0, max_value=3500),
)
def test_resolve_income_tax_bpmp_manual_never_overwritten_by_ter(
    gross: int, manual_tax: int, ptkp: str, rate_bp: int
) -> None:
    tax, method = _resolve_income_tax(
        _empty_session(),
        slip_type=SlipType.bpmp,
        tax_nature=SlipTaxNature.non_final,
        tax_facility=SlipTaxFacility.none,
        gross_income=gross,
        dpp=gross,
        rate_basis_points=rate_bp,
        ptkp_status=ptkp,
        tax_year=2025,
        negara_treaty=None,
        tarif_treaty_basis_points=None,
        recipient_identity_number="1234567890123456",
        manual_income_tax=manual_tax,
    )
    assert (tax, method) == (manual_tax, "manual")


@settings(max_examples=100, deadline=None)
@given(
    gross=st.integers(min_value=0, max_value=10**11),
    dpp=st.integers(min_value=0, max_value=10**11),
    rate_bp=st.integers(min_value=0, max_value=3500),
    tax_month=st.sampled_from([1, 6, 11, 12]),
)
def test_resolve_income_tax_bp21_without_ter_category_never_overwritten_by_ter(
    gross: int, dpp: int, rate_bp: int, tax_month: int
) -> None:
    tax, method = _resolve_income_tax(
        _empty_session(),
        slip_type=SlipType.bp21,
        tax_nature=SlipTaxNature.non_final,
        tax_facility=SlipTaxFacility.none,
        gross_income=gross,
        dpp=dpp,
        rate_basis_points=rate_bp,
        ptkp_status="TK/0",
        tax_year=2025,
        negara_treaty=None,
        tarif_treaty_basis_points=None,
        recipient_identity_number="1234567890123456",
        ter_category=None,
        tax_month=tax_month,
    )
    assert method == "manual"
    assert tax == apply_basis_points(dpp, rate_bp)
