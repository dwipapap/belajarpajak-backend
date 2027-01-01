"""Hypothesis fuzz tests for all PDF renderers.

Covers historical regressions: bdef87a, ba79990, aa05263, 0cacef1, d1ff0a6, 8460ea1, 6e7f56c.
Uses compact max_examples (25-35) so the entire PDF fuzz suite finishes quickly.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from unittest.mock import MagicMock

from hypothesis import given, settings
from hypothesis import strategies as st

from app.models.billing import BillingCode
from app.models.enums import (
    BillingStatus,
    BuyerIdentityType,
    SignerCapacity,
    SlipStatus,
    SlipTaxFacility,
    SlipTaxNature,
    SlipType,
    TaxInvoiceKind,
    TaxInvoiceStatus,
    TaxReturnKind,
    TaxReturnStatus,
    TaxReturnType,
)
from app.models.slip import WithholdingSlip
from app.models.tax_invoice import TaxInvoice, TaxInvoiceLine
from app.models.tax_return import TaxReturn, TaxReturnLine
from app.services.billing_pdf import render_billing_pdf
from app.services.faktur_pdf import render_faktur_pdf
from app.services.slip_pdf import render_slip_pdf
from app.services.spt_bpe_pdf import render_spt_bpe_pdf
from app.services.spt_pdf_pph import render_pph21_26, render_unifikasi
from app.services.spt_pdf_ppn import render_ppn
from app.services.spt_pdf_tahunan import render_spt_tahunan_badan, render_spt_tahunan_op

_ALPHABET = (
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 "
    "<>&\"'.,-/()@!?:;éèêàáâíóúüñ"
)
_text = st.text(alphabet=_ALPHABET, min_size=0, max_size=60)
_long_text = st.text(alphabet=_ALPHABET, min_size=0, max_size=140)
_rupiah = st.integers(min_value=0, max_value=10**14)

_FAC_07_ADD = [f"TD.005{i:02d}" for i in range(1, 28)]
_FAC_07_STAMP = [f"TD.011{i:02d}" for i in range(1, 28)]
_FAC_08_ADD = [f"TD.005{i:02d}" for i in range(1, 11)]
_FAC_08_STAMP = [f"TD.011{i:02d}" for i in range(1, 11)]


def _assert_valid_pdf(data: bytes) -> None:
    assert isinstance(data, bytes)
    assert data.startswith(b"%PDF")
    assert len(data) > 500


@settings(max_examples=30, deadline=None)
@given(
    slip_type=st.sampled_from(list(SlipType)),
    facility=st.sampled_from(list(SlipTaxFacility)),
    nature=st.sampled_from(list(SlipTaxNature)),
    status=st.sampled_from(list(SlipStatus)),
    name=_text,
    obj_name=_long_text,
    gross=_rupiah,
    tax=_rupiah,
    tenant_name=st.one_of(st.none(), _text),
)
def test_fuzz_render_slip_pdf(
    slip_type: SlipType,
    facility: SlipTaxFacility,
    nature: SlipTaxNature,
    status: SlipStatus,
    name: str,
    obj_name: str,
    gross: int,
    tax: int,
    tenant_name: str | None,
) -> None:
    slip = WithholdingSlip(
        id=1,
        slip_type=slip_type,
        tenant_id=1,
        siswa_id=1,
        created_by_id=1,
        status=status,
        withholding_number="SIM-0001/2025",
        issued_at=datetime(2025, 3, 15, tzinfo=UTC),
        tax_month=3,
        tax_year=2025,
        electronic_signature_status="signed" if status == SlipStatus.issued else "not_signed",
        withholder_npwp="0123456789012345",
        withholder_name=name or "PT Pemotong",
        recipient_identity_number="1234567890123456",
        recipient_name=name or "Penerima",
        recipient_address=obj_name,
        tax_object_code="21-100-01",
        tax_object_name=obj_name,
        tax_nature=nature,
        tax_facility=facility,
        gross_income=gross,
        dpp_rate_basis_points=10000,
        dpp=gross,
        rate_basis_points=200,
        income_tax=tax,
        signer_name=name or "Penandatangan",
        negara_treaty="SG" if facility == SlipTaxFacility.treaty else None,
        nomor_skd="SKD-001" if facility == SlipTaxFacility.treaty else None,
        document_number=(
            "DOC-001" if facility in (SlipTaxFacility.skb, SlipTaxFacility.lainnya) else None
        ),
    )
    _assert_valid_pdf(render_slip_pdf(slip, slip_type.value.upper(), tenant_name))


@settings(max_examples=30, deadline=None)
@given(
    tx_code=st.sampled_from(["01", "04", "07", "08", "09"]),
    buyer_type=st.sampled_from(list(BuyerIdentityType)),
    status=st.sampled_from([TaxInvoiceStatus.issued, TaxInvoiceStatus.invalid]),
    kind=st.sampled_from([TaxInvoiceKind.normal, TaxInvoiceKind.dibatalkan]),
    buyer_name=_text,
    item_name=_long_text,
    amount=_rupiah,
    fac_idx=st.integers(min_value=0, max_value=26),
)
def test_fuzz_render_faktur_pdf(
    tx_code: str,
    buyer_type: BuyerIdentityType,
    status: TaxInvoiceStatus,
    kind: TaxInvoiceKind,
    buyer_name: str,
    item_name: str,
    amount: int,
    fac_idx: int,
) -> None:
    add_code = None
    stamp_code = None
    if tx_code == "07":
        add_code = _FAC_07_ADD[fac_idx % len(_FAC_07_ADD)]
        stamp_code = _FAC_07_STAMP[fac_idx % len(_FAC_07_STAMP)]
    elif tx_code == "08":
        add_code = _FAC_08_ADD[fac_idx % len(_FAC_08_ADD)]
        stamp_code = _FAC_08_STAMP[fac_idx % len(_FAC_08_STAMP)]

    invoice = TaxInvoice(
        id=1,
        tenant_id=1,
        siswa_id=1,
        created_by_id=1,
        status=status,
        invoice_number="04002500000000001",
        issued_at=datetime(2025, 3, 20, tzinfo=UTC),
        electronic_signature_status="signed",
        signer_name=buyer_name or "Penandatangan",
        transaction_code=tx_code,
        invoice_date=date(2025, 3, 20),
        invoice_kind=kind,
        tax_month=3,
        tax_year=2025,
        additional_info_code=add_code,
        facility_stamp_code=stamp_code,
        seller_npwp="0123456789012345",
        seller_name=buyer_name or "PT Penjual",
        seller_address="Jl. Sudirman No. 1, KOTA JAKARTA SELATAN",
        buyer_identity_type=buyer_type,
        buyer_identity_number="1234567890123456",
        buyer_name=buyer_name or "PT Pembeli",
        buyer_address=item_name,
        total_price=amount,
        total_dpp=amount,
        total_dpp_other=amount,
        total_ppn=amount // 10,
        total_ppnbm=0,
    )
    lines = [
        TaxInvoiceLine(
            invoice_id=1,
            line_order=0,
            item_name=item_name or "Barang",
            unit="PCS",
            unit_price=amount,
            quantity_milli=1000,
            total_price=amount,
            discount=0,
            dpp=amount,
            use_dpp_other=tx_code in ("04", "05"),
            dpp_other=amount if tx_code in ("04", "05") else 0,
            ppn_rate_basis_points=1200,
            ppn=amount // 10,
            ppnbm_rate_basis_points=0,
            ppnbm=0,
        )
    ]
    _assert_valid_pdf(render_faktur_pdf(invoice, lines, buyer_name or "Tenant"))


def _make_tax_return(
    return_type: TaxReturnType,
    status: TaxReturnStatus,
    signer_name: str,
    amount: int,
    payload: dict | None = None,
) -> TaxReturn:
    return TaxReturn(
        id=1,
        tenant_id=1,
        siswa_id=1,
        created_by_id=1,
        return_type=return_type,
        kind=TaxReturnKind.normal,
        correction_no=0,
        status=status,
        tax_month=3,
        tax_year=2025,
        period_type=(
            "tahunan"
            if return_type in (TaxReturnType.pph_op_tahunan, TaxReturnType.pph_badan_tahunan)
            else "masa"
        ),
        payload=payload,
        signer_npwp="0123456789012345",
        signer_name=signer_name or "WP",
        signer_capacity=SignerCapacity.wajib_pajak,
        submitted_at=datetime(2025, 4, 1, tzinfo=UTC),
        received_at=datetime(2025, 4, 1, tzinfo=UTC),
        bpe_number="BPE-SIM-00001/2025",
        penyerahan_dpp=amount,
        penyerahan_ppn=amount // 10,
        masukan_dpp=amount // 2,
        masukan_ppn=amount // 20,
        ppn_kurang_bayar=amount // 20,
        total_income_tax=amount // 10,
        amount_due=amount // 10,
    )


@settings(max_examples=25, deadline=None)
@given(
    return_type=st.sampled_from(list(TaxReturnType)),
    status=st.sampled_from(list(TaxReturnStatus)),
    signer_name=_text,
    amount=_rupiah,
)
def test_fuzz_render_spt_bpe_pdf(
    return_type: TaxReturnType, status: TaxReturnStatus, signer_name: str, amount: int
) -> None:
    tr = _make_tax_return(return_type, status, signer_name, amount)
    _assert_valid_pdf(render_spt_bpe_pdf(tr))


@settings(max_examples=25, deadline=None)
@given(
    status=st.sampled_from(list(TaxReturnStatus)),
    name=_text,
    amount=_rupiah,
    pilihan_tarif=st.sampled_from(["umum_22", "tbk_19", "pasal_31e", "umkm_final"]),
)
def test_fuzz_render_spt_tahunan_pdfs(
    status: TaxReturnStatus, name: str, amount: int, pilihan_tarif: str
) -> None:
    op_payload = {
        "header": {"npwp_nik": "1234567890123456", "nama_wp": name, "ptkp_status": "TK/0"},
        "calculated": {
            "total_penghasilan_neto": amount,
            "pkp": amount,
            "pph_terutang": amount // 10,
            "total_kredit_pajak": amount // 20,
            "pph_kurang_bayar": amount // 20,
            "pph_lebih_bayar": 0,
            "status_akhir": "kurang_bayar",
        },
    }
    tr_op = _make_tax_return(TaxReturnType.pph_op_tahunan, status, name, amount, op_payload)
    _assert_valid_pdf(render_spt_tahunan_op(tr_op, name, name))

    badan_payload = {
        "header": {
            "npwp_badan": "0123456789012345",
            "nama_badan": name,
            "pilihan_tarif": pilihan_tarif,
        },
        "calculated": {
            "pkp": amount,
            "pph_terutang": amount // 5,
            "total_kredit_pajak": amount // 10,
            "pph_kurang_bayar": amount // 10,
            "pph_lebih_bayar": 0,
            "status_akhir": "kurang_bayar",
        },
    }
    tr_badan = _make_tax_return(
        TaxReturnType.pph_badan_tahunan, status, name, amount, badan_payload
    )
    _assert_valid_pdf(render_spt_tahunan_badan(tr_badan, name, name))


@settings(max_examples=25, deadline=None)
@given(
    status=st.sampled_from(list(TaxReturnStatus)),
    name=_text,
    amount=_rupiah,
)
def test_fuzz_render_spt_masa_pdfs(
    status: TaxReturnStatus, name: str, amount: int
) -> None:
    tr_ppn = _make_tax_return(TaxReturnType.ppn, status, name, amount)
    ppn_lines = [
        TaxReturnLine(
            return_id=1,
            section="I_A2",
            code="04",
            description="Penyerahan",
            dpp=amount,
            dpp_nilai_lain=amount,
            ppn=amount // 10,
            ppnbm=0,
        )
    ]
    _assert_valid_pdf(render_ppn(tr_ppn, ppn_lines, name, name or "WP"))

    tr_p21 = _make_tax_return(TaxReturnType.pph_21_26, status, name, amount)
    p21_lines = [
        TaxReturnLine(
            return_id=1,
            section="pasal_21",
            code="411121-100",
            description="PPh 21",
            pemotongan=amount // 10,
        )
    ]
    _assert_valid_pdf(render_pph21_26(tr_p21, p21_lines, name, name or "WP"))

    tr_unif = _make_tax_return(TaxReturnType.pph_unifikasi, status, name, amount)
    unif_lines = [
        TaxReturnLine(
            return_id=1,
            section="pasal_23",
            code="411124-100",
            description="PPh 23",
            pemotongan=amount // 20,
        )
    ]
    _assert_valid_pdf(render_unifikasi(tr_unif, unif_lines, name, name or "WP"))


@settings(max_examples=25, deadline=None)
@given(
    amount=_rupiah,
    uraian=_long_text,
    status=st.sampled_from(list(BillingStatus)),
    kanal=st.sampled_from(["teller", "atm", "mbanking", "ibanking", "pos"]),
)
def test_fuzz_render_billing_pdf(
    amount: int, uraian: str, status: BillingStatus, kanal: str
) -> None:
    session = MagicMock()
    exec_res = MagicMock()
    exec_res.all.return_value = []
    session.exec.return_value = exec_res
    session.get.return_value = None

    billing = BillingCode(
        id=1,
        tenant_id=1,
        siswa_id=1,
        spt_id=None,
        code="411211032500001",
        status=status,
        amount=amount,
        kap_kjs="411211-100",
        masa_pajak="032025",
        uraian=uraian,
        kanal=kanal,
    )
    _assert_valid_pdf(render_billing_pdf(session, billing))
