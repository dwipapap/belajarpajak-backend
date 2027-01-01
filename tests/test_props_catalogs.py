"""Hypothesis property tests for KAP/KJS, Objek Pajak, and e-Faktur reference catalogs.

Covers commits: 2743948, d1ff0a6, 48404f1, 4b077b1, 775b1d8.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.models.enums import SlipTaxFacility, SlipType
from app.services import kjs
from app.services import objek_pajak as objek_service

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_FASILITAS = REPO_ROOT / "backend/app/data/kode_fasilitas_faktur.json"
FRONTEND_FASILITAS = REPO_ROOT / "frontend/app/utils/kodeFasilitasFaktur.json"
FRONTEND_BARANG_JASA = REPO_ROOT / "frontend/app/utils/kodeBarangJasa.json"


# ---------------------------------------------------------------------------
# 1. KAP/KJS & Masa Pajak invariants
# ---------------------------------------------------------------------------


def test_kjs_ppn_masa_prefix() -> None:
    assert kjs.KJS_PPN_MASA.startswith("411211-")
    assert not kjs.KJS_PPN_MASA.startswith("411121-")


def test_mandiri_kjs_withholding_codes_map_to_pasal() -> None:
    non_withholding = {
        "411211-100",  # PPN Masa
        "411125-100",  # Angsuran PPh 25 OP
        "411126-100",  # Angsuran PPh 25 Badan
        "411618-100",  # Deposit (Top-up)
    }
    for code in kjs.MANDIRI_KJS:
        assert code in kjs.MANDIRI_KJS_LABELS
        if code not in non_withholding:
            assert kjs.pasal_for_kjs(code) is not None, f"{code} has no pasal mapping"


@settings(max_examples=120, deadline=None)
@given(
    month=st.integers(min_value=1, max_value=12),
    year=st.integers(min_value=2020, max_value=2100),
)
def test_parse_masa_pajak_roundtrip(month: int, year: int) -> None:
    masa = f"{month:02d}{year:04d}"
    assert kjs.parse_masa_pajak(masa) == (month, year)


@settings(max_examples=120, deadline=None)
@given(
    bad=st.one_of(
        st.text(max_size=10).filter(
            lambda s: not (
                len(s) == 6
                and s.isdigit()
                and 1 <= int(s[:2]) <= 12
                and 2020 <= int(s[2:]) <= 2100
            )
        ),
        st.sampled_from(["002025", "132025", "012019", "012101", "12025", "0120250", "ab2025"]),
    )
)
def test_parse_masa_pajak_rejects_invalid(bad: str) -> None:
    with pytest.raises(ValueError):
        kjs.parse_masa_pajak(bad)


# ---------------------------------------------------------------------------
# 2. Objek Pajak catalog invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slip_type", list(SlipType))
def test_objek_pajak_list_resolves_via_get_object(slip_type: SlipType) -> None:
    rows = objek_service.list_objects(slip_type.value)
    assert len(rows) > 0
    seen_codes: set[str] = set()
    for row in rows:
        code = row["kode"]
        assert code not in seen_codes
        seen_codes.add(code)
        obj = objek_service.get_object(slip_type.value, code)
        assert obj is not None
        for facility in SlipTaxFacility:
            fac_code = objek_service.facility_code_for(facility)
            assert isinstance(fac_code, str) and len(fac_code) > 0
            rate1 = objek_service.expected_rate(obj, fac_code)
            rate2 = objek_service.expected_rate(obj, fac_code)
            assert rate1 == rate2
            assert rate1 is None or rate1 >= 0


def test_objek_pajak_bppu_includes_pasal_23_ranges() -> None:
    codes = {r["kode"] for r in objek_service.list_objects(SlipType.bppu.value)}
    for prefix in ("24-100-", "24-101-", "24-102-", "24-103-", "24-104-"):
        assert any(c.startswith(prefix) for c in codes), f"Missing BPPU prefix {prefix}"


# ---------------------------------------------------------------------------
# 3. e-Faktur 07/08 facility catalog parity (d1ff0a6 / 775b1d8)
# ---------------------------------------------------------------------------


def test_kode_fasilitas_faktur_parity_and_structure() -> None:
    backend_text = BACKEND_FASILITAS.read_text(encoding="utf-8")
    backend_data = json.loads(backend_text)
    if FRONTEND_FASILITAS.is_file():
        frontend_text = FRONTEND_FASILITAS.read_text(encoding="utf-8")
        frontend_data = json.loads(frontend_text)
        assert backend_data == frontend_data
        assert backend_text == frontend_text

    expected_counts = {"07": 27, "08": 10}
    assert set(backend_data.keys()) == set(expected_counts.keys())
    for tx_code, count in expected_counts.items():
        for group in ("additional_info", "facility_stamp"):
            items = backend_data[tx_code][group]
            assert len(items) == count
            values = [i["value"] for i in items]
            labels = [i["label"] for i in items]
            assert all(isinstance(v, str) and v.strip() for v in values)
            assert all(isinstance(lbl, str) and lbl.strip() for lbl in labels)
            assert len(values) == len(set(values))
            assert len(labels) == len(set(labels))


# ---------------------------------------------------------------------------
# 4. Barang/Jasa catalog hygiene (775b1d8)
# ---------------------------------------------------------------------------


def test_kode_barang_jasa_catalog_hygiene() -> None:
    if not FRONTEND_BARANG_JASA.is_file():
        pytest.skip("frontend/app/utils/kodeBarangJasa.json not present")
    data = json.loads(FRONTEND_BARANG_JASA.read_text(encoding="utf-8"))
    assert isinstance(data, list)
    assert len(data) == 1967
    ctrl_re = re.compile(r"[\x00-\x1f\x7f]")
    mojibake_markers = ("Ã", "â€", "\ufffd")
    for entry in data:
        assert isinstance(entry, list) and len(entry) == 3
        kind, code, name = entry
        assert kind in ("b", "j")
        assert isinstance(code, str) and code.isdigit() and len(code) == 6
        assert isinstance(name, str) and name.strip()
        assert "..." not in name
        assert not ctrl_re.search(name)
        for marker in mojibake_markers:
            assert marker not in name
