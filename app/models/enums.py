"""Shared enumerations used across models and schemas."""

from __future__ import annotations

from enum import StrEnum


class TenantType(StrEnum):
    smk = "smk"
    kampus = "kampus"
    lembaga = "lembaga"
    pt = "pt"


class Role(StrEnum):
    superadmin = "superadmin"
    admin = "admin"
    guru = "guru"
    siswa = "siswa"


class SlipType(StrEnum):
    """e-Bupot form type. All types share one table, lifecycle, and feature set."""

    bp21 = "bp21"
    bp23 = "bp23"
    bp26 = "bp26"
    bppu = "bppu"
    bpmp = "bpmp"
    bpnr = "bpnr"
    sp = "sp"
    cy = "cy"


class SlipStatus(StrEnum):
    draft = "draft"
    issued = "issued"
    invalid = "invalid"


class SlipTaxNature(StrEnum):
    final = "final"
    non_final = "non_final"


class SlipTaxFacility(StrEnum):
    none = "none"
    dtp = "dtp"
    skb = "skb"
    #: SKD WPLN / P3B (kode fasilitas 7); treaty data lives on the slip.
    treaty = "treaty"
    #: Fasilitas Lainnya (kode fasilitas 8): rate entered manually.
    lainnya = "lainnya"
    rate_0 = "rate_0"


class TaxInvoiceStatus(StrEnum):
    """Faktur pajak lifecycle.

    Deliberately the same three values as ``SlipStatus`` so the frontend reuses
    one status label/colour map across every document module.
    """

    draft = "draft"
    issued = "issued"
    invalid = "invalid"


class TaxInvoiceKind(StrEnum):
    """Jenis Faktur."""

    normal = "normal"
    pengganti = "pengganti"
    dibatalkan = "dibatalkan"


class TaxInvoiceLineType(StrEnum):
    """Tipe Transaksi on a Detail Transaksi line."""

    barang = "barang"
    jasa = "jasa"


class BuyerIdentityType(StrEnum):
    """Which identity document the buyer is identified by."""

    npwp = "npwp"
    nik = "nik"
    paspor = "paspor"
    identitas_lain = "identitas_lain"


class SlipSptFlag(StrEnum):
    """Issued-only lifecycle flags for the 'Telah Terbit' filters."""

    reported_in_spt = "reported_in_spt"
    objection_in_progress = "objection_in_progress"
    objection_completed = "objection_completed"
    objection_rejected_formal = "objection_rejected_formal"
    objection_withdrawal_review = "objection_withdrawal_review"
    objection_withdrawal_accepted = "objection_withdrawal_accepted"
    spt_audited = "spt_audited"
    spt_legal_process = "spt_legal_process"


class TaxInputCreditStatus(StrEnum):
    """Whether a Pajak Masukan invoice has been credited (dikreditkan).

    ``not_credited`` means Approved — no decision yet. ``uncredited`` is the
    explicit "tidak dikreditkan" decision; ``credited`` is "dikreditkan".
    """

    not_credited = "not_credited"
    credited = "credited"
    uncredited = "uncredited"


class TaxInputOrigin(StrEnum):
    """How a Pajak Masukan invoice came to exist."""

    prepopulated = "prepopulated"
    manual = "manual"


class TaxReturnType(StrEnum):
    """Which SPT form a tax return represents (SPT Masa & SPT Tahunan)."""

    ppn = "ppn"
    pph_unifikasi = "pph_unifikasi"
    # SPT PPh 21/26: both spellings accepted (local ``pph_21_26`` + Fase
    # ``pph21_26``). Service helpers treat them equivalently; migrations add
    # both enum values so either stored value validates.
    pph_21_26 = "pph_21_26"
    pph21_26 = "pph21_26"
    # SPT Tahunan (PER-11/PJ/2025)
    pph_op_tahunan = "pph_op_tahunan"
    pph_badan_tahunan = "pph_badan_tahunan"


class TaxReturnKind(StrEnum):
    """Normal = first filing for a period; pembetulan = correction of a filed one."""

    normal = "normal"
    pembetulan = "pembetulan"


class TaxReturnStatus(StrEnum):
    """SPT Masa lifecycle.

    ``draft`` is the Konsep bucket, ``awaiting_payment`` is the Menunggu
    Pembayaran bucket, ``reported`` is Dilaporkan — the same three buckets the
    real portal sidebar shows.
    """

    draft = "draft"
    awaiting_payment = "awaiting_payment"
    reported = "reported"


class SignerCapacity(StrEnum):
    """Who signs the SPT statement (pernyataan)."""

    wajib_pajak = "wajib_pajak"
    kuasa_wajib_pajak = "kuasa_wajib_pajak"


class BillingStatus(StrEnum):
    """Kode billing payment state."""

    unpaid = "unpaid"
    paid = "paid"
    #: SPT went back from awaiting payment to draft; the code can never be paid.
    cancelled = "cancelled"


class LbTreatment(StrEnum):
    """Perlakuan lebih bayar PPN: dikompensasikan atau dikembalikan (restitusi)."""

    kompensasi = "kompensasi"
    restitusi = "restitusi"


class AssignmentStatus(StrEnum):
    """Lifecycle status of a class assignment (Tugas)."""

    draft = "draft"
    published = "published"
    closed = "closed"


class AssignmentDocType(StrEnum):
    """Gradable document types supported by Tugas."""

    bp21 = "bp21"
    bp26 = "bp26"
    bppu = "bppu"
    bpmp = "bpmp"
    bpnr = "bpnr"
    sp = "sp"
    cy = "cy"
    faktur_keluaran = "faktur_keluaran"
    faktur_masukan = "faktur_masukan"
    spt_ppn = "spt_ppn"
    spt_pph_unifikasi = "spt_pph_unifikasi"
    spt_pph_21_26 = "spt_pph_21_26"
    spt_pph21_26 = "spt_pph21_26"
    spt_tahunan_op = "spt_tahunan_op"
    spt_tahunan_badan = "spt_tahunan_badan"

