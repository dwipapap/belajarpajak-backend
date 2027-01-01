import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient

from tests.conftest import auth_headers
from tests.test_faktur_keluaran import SISWA, _create, _issue

URL = "/api/v1/faktur-keluaran"
needs_pdftotext = pytest.mark.skipif(shutil.which("pdftotext") is None, reason="no pdftotext")


def _text(pdf: bytes) -> str:
    out = subprocess.run(
        ["pdftotext", "-layout", "-", "-"], input=pdf, capture_output=True, check=True
    )
    return out.stdout.decode()


def test_facility_codes_saved_updated_and_cleared(client: TestClient):
    headers = auth_headers(client, SISWA)

    # 1. Create with transaction_code 07 persists both codes
    inv07 = _create(
        client,
        headers,
        transaction_code="07",
        additional_info_code="TD.00501",
        facility_stamp_code="TD.01101",
    )
    assert inv07["additional_info_code"] == "TD.00501"
    assert inv07["facility_stamp_code"] == "TD.01101"

    # 2. Update to transaction_code 08 with new facility codes
    res = client.patch(
        f"{URL}/{inv07['id']}",
        json={
            "transaction_code": "08",
            "additional_info_code": "TD.00502",
            "facility_stamp_code": "TD.01105",
        },
        headers=headers,
    )
    assert res.status_code == 200, res.text
    updated = res.json()
    assert updated["transaction_code"] == "08"
    assert updated["additional_info_code"] == "TD.00502"
    assert updated["facility_stamp_code"] == "TD.01105"

    # 3. Switching back to non-facility code (01) clears both codes to None
    res = client.patch(
        f"{URL}/{inv07['id']}",
        json={"transaction_code": "01"},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    cleared = res.json()
    assert cleared["transaction_code"] == "01"
    assert cleared["additional_info_code"] is None
    assert cleared["facility_stamp_code"] is None

    # 4. Creating with non-facility code (01) strips facility codes server-side
    inv01 = _create(
        client,
        headers,
        transaction_code="01",
        additional_info_code="TD.00501",
        facility_stamp_code="TD.01101",
    )
    assert inv01["additional_info_code"] is None
    assert inv01["facility_stamp_code"] is None


@needs_pdftotext
def test_facility_codes_rendered_on_pdf(client: TestClient):
    headers = auth_headers(client, SISWA)
    inv = _create(
        client,
        headers,
        transaction_code="07",
        additional_info_code="TD.00501",
        facility_stamp_code="TD.01101",
    )
    _issue(client, inv["id"], headers)

    res = client.get(f"{URL}/{inv['id']}/pdf", headers=headers)
    assert res.status_code == 200, res.text
    text = _text(res.content)
    assert "Informasi Tambahan" in text
    assert "TD.00501" in text
    assert "Kawasan Bebas" in text
    assert "Cap Fasilitas" in text
    assert "TD.01101" in text
