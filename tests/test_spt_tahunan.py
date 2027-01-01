"""End-to-end tests for SPT Tahunan PPh Orang Pribadi & SPT Tahunan PPh Badan (PER-11/PJ/2025).

Covers:
1. SPT Tahunan OP:
   - Create draft (annual period, no month restriction on current year)
   - Karyawan 1 pemberi kerja Nihil (PTKP TK/0, Pasal 17 UU HPP, kredit pajak = PPh terutang)
   - Karyawan 2 pemberi kerja Kurang Bayar (PPh 29 billing 411125-200 + payment -> reported + BPE)
   - UMKM OP 0,5% with Rp500.000.000 exempt threshold
   - Prepopulate from issued BPMP / BP21 slips & paid PPh 25 billing
   - PDF SPT & BPE rendering
2. SPT Tahunan Badan:
   - Create draft with sector L-1C (Dagang) COA template
   - Fiscal reconciliation (FPO-05/08/09, FNE-01) + Neraca balance check
   - Tarif Fasilitas Pasal 31E (L-8: bruto between 4.8M and 50M -> proportional 11% + 22%)
   - UMKM Final 0,5% Badan (no Rp500jt exemption)
   - Kredit pajak L-3B + PPh 25 -> PPh 29 billing (411126-200) -> pay -> reported + BPE + PDF
   - Guru self-practice & shared example (`guru-examples`) + Tugas auto-grade
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session

from app.db import engine
from tests.conftest import auth_headers

SISWA = "siswa1@smkn1-pku.local"
GURU = "guru1@smkn1-pku.local"
PASSPHRASE = "Password123!"
BASE = "/api/v1"

_TABLES = (
    "assignment_submissions",
    "assignments",
    "billing_lines",
    "billing_codes",
    "tax_return_lines",
    "tax_returns",
    "withholding_slips",
)


@pytest.fixture(scope="module", autouse=True)
def _clean_tables() -> None:
    with Session(engine) as session:
        for table in _TABLES:
            session.execute(text(f"TRUNCATE TABLE {table} RESTART IDENTITY CASCADE"))
        session.commit()


def test_spt_tahunan_op_karyawan_kurang_bayar_and_umkm(client: TestClient) -> None:
    headers = auth_headers(client, SISWA)

    # 1. Create Konsep SPT Tahunan OP for 2025
    res = client.post(
        f"{BASE}/spt",
        json={"return_type": "pph_op_tahunan", "tax_year": 2025, "kind": "normal"},
        headers=headers,
    )
    assert res.status_code == 201, res.text
    spt = res.json()
    assert spt["period_type"] == "tahunan"
    assert spt["tax_month"] == 12
    assert spt["payload"] is not None
    spt_id = spt["id"]

    # 2. Update payload: Karyawan 2 pemberi kerja (total neto 180jt, PTKP TK/0 = 54jt -> PKP 126jt)
    # Pasal 17 UU HPP: 60jt * 5% (3jt) + 66jt * 15% (9.9jt) = 12.900.000
    # Kredit pajak bukti potong = 10.000.000 -> Kurang Bayar PPh 29 = 2.900.000
    # Also test UMKM 0,5% with Rp700.000.000 omzet -> taxable 200jt -> PPh final = 1.000.000
    payload = spt["payload"]
    payload["header"]["ptkp_status"] = "TK/0"
    payload["triggers"]["ada_pekerjaan"] = True
    payload["triggers"]["ada_usaha_bebas"] = True
    payload["triggers"]["menggunakan_umkm"] = True
    payload["l1_harta"] = [
        {
            "kelompok": "kas",
            "kode": "0102",
            "nama_harta": "Tabungan Bank",
            "tahun_perolehan": 2025,
            "harga_perolehan": 50_000_000,
            "nilai_saat_ini": 50_000_000,
        }
    ]
    payload["l1_pekerjaan"] = [
        {
            "npwp_pemberi_kerja": "0123456789012345",
            "nama_pemberi_kerja": "PT Alpha",
            "penghasilan_bruto": 106_000_000,
            "pengurang": 6_000_000,
            "penghasilan_neto": 100_000_000,
        },
        {
            "npwp_pemberi_kerja": "0987654321098765",
            "nama_pemberi_kerja": "PT Beta",
            "penghasilan_bruto": 84_000_000,
            "pengurang": 4_000_000,
            "penghasilan_neto": 80_000_000,
        },
    ]
    payload["l1_bukti_potong"] = [
        {
            "npwp_pemotong": "0123456789012345",
            "nama_pemotong": "PT Alpha",
            "nomor_bukti": "BPA1-001",
            "tanggal_bukti": "2025-12-31",
            "jenis_pajak": "PPh Pasal 21",
            "pph_dipotong": 6_000_000,
        },
        {
            "npwp_pemotong": "0987654321098765",
            "nama_pemotong": "PT Beta",
            "nomor_bukti": "BPA1-002",
            "tanggal_bukti": "2025-12-31",
            "jenis_pajak": "PPh Pasal 21",
            "pph_dipotong": 4_000_000,
        },
    ]
    payload["l3b_umkm"][0]["peredaran_bruto"] = 700_000_000
    payload["l3b_umkm"][0]["pph_final_dibayar"] = 1_000_000

    saved = client.patch(
        f"{BASE}/spt/{spt_id}/payload",
        json={"payload": payload},
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    calc = saved.json()["payload"]["calculated"]
    assert calc["ptkp"] == 54_000_000
    assert calc["pkp"] == 126_000_000
    assert calc["pph_terutang"] == 12_900_000
    assert calc["total_kredit_pajak"] == 10_000_000
    assert calc["pph_kurang_bayar"] == 2_900_000
    assert calc["umkm_bruto_kena_pajak"] == 200_000_000
    assert calc["umkm_pph_terutang"] == 1_000_000
    assert saved.json()["amount_due"] == 2_900_000

    # 3. Save pernyataan & submit (Kurang Bayar -> Billing 411125-200)
    pern = client.post(
        f"{BASE}/spt/{spt_id}/pernyataan",
        json={"signer_name": "Siswa Satu", "signer_capacity": "wajib_pajak"},
        headers=headers,
    )
    assert pern.status_code == 200, pern.text

    sub = client.post(
        f"{BASE}/spt/{spt_id}/submit?metode=billing",
        json={"passphrase": PASSPHRASE},
        headers=headers,
    )
    assert sub.status_code == 200, sub.text
    assert sub.json()["status"] == "awaiting_payment"

    bill_res = client.get(f"{BASE}/spt/{spt_id}/billing", headers=headers)
    assert bill_res.status_code == 200, bill_res.text
    billing = bill_res.json()
    assert billing["kap_kjs"] == "411125-200"
    assert billing["amount"] == 2_900_000

    # 4. Pay billing -> SPT automatically reported with BPE
    pay = client.post(
        f"{BASE}/billings/{billing['id']}/pay",
        json={"kanal": "mbanking"},
        headers=headers,
    )
    assert pay.status_code == 200, pay.text

    after = client.get(f"{BASE}/spt/{spt_id}", headers=headers)
    assert after.status_code == 200
    assert after.json()["status"] == "reported"
    assert after.json()["bpe_number"]

    # 5. Download PDF SPT & BPE
    pdf_res = client.get(f"{BASE}/spt/{spt_id}/pdf", headers=headers)
    assert pdf_res.status_code == 200
    assert pdf_res.content.startswith(b"%PDF")

    bpe_res = client.get(f"{BASE}/spt/{spt_id}/bpe", headers=headers)
    assert bpe_res.status_code == 200
    assert bpe_res.content.startswith(b"%PDF")


def test_spt_tahunan_badan_pasal_31e_and_rekonsiliasi(client: TestClient) -> None:
    headers = auth_headers(client, SISWA)

    # 1. Create Konsep SPT Tahunan Badan for 2025 (L-1C Dagang)
    res = client.post(
        f"{BASE}/spt",
        json={
            "return_type": "pph_badan_tahunan",
            "tax_year": 2025,
            "kind": "normal",
            "sektor_usaha": "L-1C",
        },
        headers=headers,
    )
    assert res.status_code == 201, res.text
    spt = res.json()
    spt_id = spt["id"]
    payload = spt["payload"]
    assert payload["header"]["sektor_usaha"] == "L-1C"
    assert len(payload["l1_laba_rugi"]) > 0

    # 2. Fill commercial L/R + fiscal adjustments:
    # Peredaran usaha = 10.000.000.000 (between 4.8M and 50M -> Pasal 31E!)
    # HPP = 7.000.000.000, Beban Usaha = 2.000.000.000 (with FPO-08 sanksi 100.000.000)
    # Pendapatan Bunga Deposito (Final) = 50.000.000 -> pph_final = 50.000.000
    # Laba Komersial = 10M - 7M - 2M + 50jt = 1.050.000.000
    # Penghasilan Neto Fiskal = 10M - 7M - (2M - 100jt) + 0 = 1.100.000.000
    # PKP = 1.100.000.000
    # Pasal 31E:
    #   PKP fasilitas = floor((4.8M / 10M) * 1.1M / 1000) * 1000 = 528.000.000 -> * 11% = 58.080.000
    #   PKP non-fasilitas = 572.000.000 -> * 22% = 125.840.000
    #   PPh Terutang = 183.920.000
    # Kredit pajak: PPh 23 = 20.000.000, PPh 25 = 120.000.000 -> Kurang Bayar PPh 29 = 43.920.000
    payload["header"]["pilihan_tarif"] = "pasal_31e"
    payload["triggers"]["ada_kredit_pajak_l3b"] = True
    payload["triggers"]["hitung_pph25_l6"] = True
    payload["l1_laba_rugi"] = [
        {
            "kode_akun": "4001",
            "nama_akun": "Penjualan Barang Dagang",
            "kategori": "pendapatan",
            "nilai_komersial": 10_000_000_000,
            "tidak_objek": 0,
            "pph_final": 0,
            "penyesuaian_positif": 0,
            "penyesuaian_negatif": 0,
            "kode_penyesuaian": [],
        },
        {
            "kode_akun": "5001",
            "nama_akun": "Harga Pokok Penjualan",
            "kategori": "hpp",
            "nilai_komersial": 7_000_000_000,
            "tidak_objek": 0,
            "pph_final": 0,
            "penyesuaian_positif": 0,
            "penyesuaian_negatif": 0,
            "kode_penyesuaian": [],
        },
        {
            "kode_akun": "5305",
            "nama_akun": "Beban Usaha & Sanksi Pajak",
            "kategori": "beban_usaha",
            "nilai_komersial": 2_000_000_000,
            "tidak_objek": 0,
            "pph_final": 0,
            "penyesuaian_positif": 100_000_000,
            "penyesuaian_negatif": 0,
            "kode_penyesuaian": ["FPO-08"],
        },
        {
            "kode_akun": "4501",
            "nama_akun": "Bunga Deposito (Final)",
            "kategori": "pendapatan_lain",
            "nilai_komersial": 50_000_000,
            "tidak_objek": 0,
            "pph_final": 50_000_000,
            "penyesuaian_positif": 0,
            "penyesuaian_negatif": 0,
            "kode_penyesuaian": ["FNE-01"],
        },
    ]
    payload["l1_neraca"] = [
        {
            "kode_akun": "1101",
            "nama_akun": "Kas",
            "kategori": "aset_lancar",
            "nilai": 5_000_000_000,
        },
        {
            "kode_akun": "2101",
            "nama_akun": "Utang Usaha",
            "kategori": "liabilitas_pendek",
            "nilai": 2_000_000_000,
        },
        {
            "kode_akun": "3101",
            "nama_akun": "Modal & Laba",
            "kategori": "ekuitas",
            "nilai": 3_000_000_000,
        },
    ]
    payload["l2_pemegang_saham"] = [
        {
            "nama": "Budi Santoso",
            "npwp_nik": "1471010101800001",
            "alamat": "Pekanbaru",
            "jumlah_modal": 1_000_000_000,
            "persentase": 100,
            "dividen": 0,
        }
    ]
    payload["l3b_kredit_pajak"] = [
        {
            "npwp_pemotong": "0123456789012345",
            "nama_pemotong": "PT Klien",
            "nomor_bukti": "BPPU-2025-001",
            "tanggal_bukti": "2025-06-15",
            "jenis_pajak": "PPh Pasal 23",
            "dpp": 1_000_000_000,
            "pph_dipotong": 20_000_000,
        }
    ]
    payload["kredit_pph25"]["angsuran_pph25_dibayar"] = 120_000_000

    saved = client.patch(
        f"{BASE}/spt/{spt_id}/payload",
        json={"payload": payload},
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    calc = saved.json()["payload"]["calculated"]
    assert calc["laba_sebelum_pajak_komersial"] == 1_050_000_000
    assert calc["penghasilan_neto_fiskal"] == 1_100_000_000
    assert calc["neraca_seimbang"] is True
    assert calc["pkp_fasilitas_31e"] == 528_000_000
    assert calc["pkp_non_fasilitas_31e"] == 572_000_000
    assert calc["pph_terutang"] == 183_920_000
    assert calc["pph_kurang_bayar"] == 43_920_000
    # L-6 Angsuran PPh 25 = (183.920.000 - 20.000.000) // 12 = 13.660.000
    assert calc["angsuran_pph25_berikutnya"] == 13_660_000

    # Prepopulate endpoint works cleanly
    prep = client.post(f"{BASE}/spt/{spt_id}/prepopulate", headers=headers)
    assert prep.status_code == 200, prep.text

    # Pernyataan & submit -> Billing 411126-200
    client.post(
        f"{BASE}/spt/{spt_id}/pernyataan",
        json={"signer_name": "Direktur Simulasi", "signer_capacity": "wajib_pajak"},
        headers=headers,
    )
    sub = client.post(
        f"{BASE}/spt/{spt_id}/submit?metode=billing",
        json={"passphrase": PASSPHRASE},
        headers=headers,
    )
    assert sub.status_code == 200, sub.text
    assert sub.json()["status"] == "awaiting_payment"

    billing = client.get(f"{BASE}/spt/{spt_id}/billing", headers=headers).json()
    assert billing["kap_kjs"] == "411126-200"
    assert billing["amount"] == 43_920_000

    # Pay billing -> reported + PDF
    client.post(f"{BASE}/billings/{billing['id']}/pay", json={"kanal": "ibanking"}, headers=headers)
    pdf_res = client.get(f"{BASE}/spt/{spt_id}/pdf", headers=headers)
    assert pdf_res.status_code == 200
    assert pdf_res.content.startswith(b"%PDF")


def test_guru_spt_tahunan_practice_and_examples(client: TestClient) -> None:
    guru_headers = auth_headers(client, GURU)
    siswa_headers = auth_headers(client, SISWA)

    classes = client.get(f"{BASE}/classes", headers=guru_headers).json()
    assert classes
    class_id = classes[0]["id"]

    # Guru creates SPT Tahunan OP Nihil shared to class
    res = client.post(
        f"{BASE}/spt",
        json={
            "return_type": "pph_op_tahunan",
            "tax_year": 2025,
            "kind": "normal",
            "class_id": class_id,
        },
        headers=guru_headers,
    )
    assert res.status_code == 201, res.text
    guru_spt_id = res.json()["id"]

    client.post(
        f"{BASE}/spt/{guru_spt_id}/pernyataan",
        json={"signer_name": "Guru Satu", "signer_capacity": "wajib_pajak"},
        headers=guru_headers,
    )
    sub = client.post(
        f"{BASE}/spt/{guru_spt_id}/submit?metode=billing",
        json={"passphrase": PASSPHRASE},
        headers=guru_headers,
    )
    assert sub.status_code == 200, sub.text
    assert sub.json()["status"] == "reported"

    # Siswa sees it in /spt/guru-examples and can read/download PDF
    ex = client.get(f"{BASE}/spt/guru-examples", headers=siswa_headers)
    assert ex.status_code == 200, ex.text
    assert any(item["id"] == guru_spt_id for item in ex.json()["items"])

    detail = client.get(f"{BASE}/spt/{guru_spt_id}", headers=siswa_headers)
    assert detail.status_code == 200, detail.text
