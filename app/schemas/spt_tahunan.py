"""Structured Pydantic schemas for SPT Tahunan OP & SPT Tahunan Badan (PER-11/PJ/2025).

Payloads live in ``TaxReturn.payload`` (JSONB) and are validated & recalculated
server-side on every draft save, prepopulate, posting, and submit.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

# =============================================================================
# Shared building blocks
# =============================================================================


class KreditPph25Section(BaseModel):
    angsuran_pph25_dibayar: int = Field(default=0, ge=0)
    stp_pokok_pph25: int = Field(default=0, ge=0)


class LebihBayarSection(BaseModel):
    opsi_restitusi: Literal["pemeriksaan", "pengembalian_pendahuluan"] = "pengembalian_pendahuluan"
    nama_bank: str = ""
    nomor_rekening: str = ""
    nama_pemilik_rekening: str = ""


class KompensasiRugiRow(BaseModel):
    tahun_rugi: int = Field(default=2024, ge=2015, le=2100)
    jumlah_rugi: int = Field(default=0, ge=0)
    sudah_dikompensasi: int = Field(default=0, ge=0)
    kompensasi_tahun_ini: int = Field(default=0, ge=0)


class UmkmBulananRow(BaseModel):
    bulan: int = Field(ge=1, le=12)
    peredaran_bruto: int = Field(default=0, ge=0)
    pph_final_dibayar: int = Field(default=0, ge=0)


# =============================================================================
# SPT Tahunan PPh Orang Pribadi (PER-11/PJ/2025 Lampiran Huruf G)
# =============================================================================


class OpHeader(BaseModel):
    jenis_periode: Literal["tahunan", "bagian_tahun"] = "tahunan"
    npwp_nik: str = ""
    nama_wp: str = ""
    sumber_penghasilan: Literal["pekerjaan", "kegiatan_usaha", "pekerjaan_bebas", "kombinasi"] = (
        "pekerjaan"
    )
    metode_pembukuan: Literal["pencatatan", "pembukuan"] = "pencatatan"
    status_suami_istri: Literal["KK", "HB", "PH", "MT"] = "KK"
    ptkp_status: str = "TK/0"
    npwp_pasangan: str = ""


class OpTriggers(BaseModel):
    ada_pekerjaan: bool = True
    ada_usaha_bebas: bool = False
    menggunakan_umkm: bool = False
    menggunakan_nppn: bool = False
    sektor_pembukuan: Literal["dagang", "jasa", "industri"] = "dagang"
    ada_penghasilan_dn_lainnya: bool = False
    ada_penghasilan_ln: bool = False
    ada_pph_final: bool = False
    ada_non_objek: bool = False
    ada_penyusutan: bool = False
    ada_biaya_tertentu: bool = False
    ada_kompensasi_rugi: bool = False
    ada_zakat: bool = False
    ada_pengurang_pph: bool = False
    hitung_pph25_sendiri: bool = False
    adalah_oppt: bool = False


class OpHartaRow(BaseModel):
    kelompok: Literal["kas", "piutang", "investasi", "bergerak", "tidak_bergerak", "lainnya"] = (
        "kas"
    )
    kode: str = "0102"
    nama_harta: str = ""
    tahun_perolehan: int = Field(default=2025, ge=1950, le=2100)
    harga_perolehan: int = Field(default=0, ge=0)
    nilai_saat_ini: int = Field(default=0, ge=0)
    nomor_akun: str = ""
    nama_institusi: str = ""
    keterangan: str = ""


class OpUtangRow(BaseModel):
    kode: str = "101"
    nik_npwp_kreditur: str = ""
    nama_kreditur: str = ""
    negara: str = "Indonesia"
    tahun_pinjam: int = Field(default=2025, ge=1950, le=2100)
    saldo_akhir: int = Field(default=0, ge=0)
    keterangan: str = ""


class OpKeluargaRow(BaseModel):
    nik: str = ""
    nama: str = ""
    hubungan: str = ""
    pekerjaan: str = "-"


class OpPekerjaanRow(BaseModel):
    npwp_pemberi_kerja: str = ""
    nama_pemberi_kerja: str = ""
    penghasilan_bruto: int = Field(default=0, ge=0)
    pengurang: int = Field(default=0, ge=0)
    penghasilan_neto: int = Field(default=0, ge=0)
    source_slip_id: int | None = None


class OpBuktiPotongRow(BaseModel):
    npwp_pemotong: str = ""
    nama_pemotong: str = ""
    nomor_bukti: str = ""
    tanggal_bukti: str = ""
    jenis_pajak: str = "PPh Pasal 21"
    pph_dipotong: int = Field(default=0, ge=0)
    source_slip_id: int | None = None


class OpFinalRow(BaseModel):
    jenis_penghasilan: str = ""
    dasar_pengenaan: int = Field(default=0, ge=0)
    pph_terutang: int = Field(default=0, ge=0)
    keterangan: str = ""
    source_slip_id: int | None = None


class OpNonObjekRow(BaseModel):
    jenis_penghasilan: str = ""
    jumlah: int = Field(default=0, ge=0)
    keterangan: str = ""


class OpLuarNegeriRow(BaseModel):
    negara: str = ""
    jenis_penghasilan: str = ""
    penghasilan_neto: int = Field(default=0, ge=0)
    pph_dibayar_ln: int = Field(default=0, ge=0)
    kredit_pajak_maks: int = Field(default=0, ge=0)


class OpPembukuanRow(BaseModel):
    kode_akun: str = ""
    nama_akun: str = ""
    kategori: Literal["pendapatan", "hpp", "beban_usaha", "pendapatan_lain", "beban_lain"] = (
        "pendapatan"
    )
    nilai_komersial: int = 0
    koreksi_positif: int = Field(default=0, ge=0)
    koreksi_negatif: int = Field(default=0, ge=0)
    kode_koreksi: str = ""


class OpNppnRow(BaseModel):
    nama_usaha: str = ""
    klu: str = ""
    peredaran_bruto: int = Field(default=0, ge=0)
    persen_norma: float = Field(default=50.0, ge=0, le=100)


class OpDnLainnyaRow(BaseModel):
    jenis: str = ""
    jumlah: int = Field(default=0, ge=0)
    keterangan: str = ""


class OpPenyusutanRow(BaseModel):
    nama_harta: str = ""
    kelompok: str = "kel_1"
    tahun_perolehan: int = Field(default=2025, ge=1950, le=2100)
    harga_perolehan: int = Field(default=0, ge=0)
    metode: Literal["GL", "SM"] = "GL"
    penyusutan_fiskal: int = Field(default=0, ge=0)
    nilai_sisa_buku: int = Field(default=0, ge=0)


class OpBiayaTertentu(BaseModel):
    biaya_entertainment: int = Field(default=0, ge=0)
    biaya_promosi: int = Field(default=0, ge=0)
    piutang_tak_tertagih: int = Field(default=0, ge=0)
    catatan: str = ""


class OpL4aPph25(BaseModel):
    penghasilan_neto_teratur: int = Field(default=0, ge=0)
    kompensasi_rugi: int = Field(default=0, ge=0)
    omzet_oppt_bulanan: int = Field(default=0, ge=0)


class OpL4bPhMt(BaseModel):
    penghasilan_neto_pasangan: int = Field(default=0, ge=0)
    zakat_pasangan: int = Field(default=0, ge=0)


class OpZakatRow(BaseModel):
    nama_lembaga: str = ""
    npwp_lembaga: str = ""
    tanggal: str = ""
    jumlah: int = Field(default=0, ge=0)


class OpPengurangPphRow(BaseModel):
    uraian: str = ""
    jumlah: int = Field(default=0, ge=0)


class OpPernyataanTransaksi(BaseModel):
    ada_hubungan_istimewa: bool = False
    ada_utang_luar_negeri: bool = False
    catatan: str = ""


class OpLampiranTambahan(BaseModel):
    checklist: list[str] = Field(default_factory=list)
    catatan: str = ""


class SptOpPayload(BaseModel):
    header: OpHeader = Field(default_factory=OpHeader)
    triggers: OpTriggers = Field(default_factory=OpTriggers)
    l1_harta: list[OpHartaRow] = Field(default_factory=list)
    l1_utang: list[OpUtangRow] = Field(default_factory=list)
    l1_keluarga: list[OpKeluargaRow] = Field(default_factory=list)
    l1_pekerjaan: list[OpPekerjaanRow] = Field(default_factory=list)
    l1_bukti_potong: list[OpBuktiPotongRow] = Field(default_factory=list)
    l2_final: list[OpFinalRow] = Field(default_factory=list)
    l2_non_objek: list[OpNonObjekRow] = Field(default_factory=list)
    l2_luar_negeri: list[OpLuarNegeriRow] = Field(default_factory=list)
    l3a_pembukuan: list[OpPembukuanRow] = Field(default_factory=list)
    l3a_nppn: list[OpNppnRow] = Field(default_factory=list)
    l3a_dn_lainnya: list[OpDnLainnyaRow] = Field(default_factory=list)
    l3b_umkm: list[UmkmBulananRow] = Field(default_factory=list)
    l3c_penyusutan: list[OpPenyusutanRow] = Field(default_factory=list)
    l3d_biaya_tertentu: OpBiayaTertentu = Field(default_factory=OpBiayaTertentu)
    l4a_pph25: OpL4aPph25 = Field(default_factory=OpL4aPph25)
    l4b_ph_mt: OpL4bPhMt = Field(default_factory=OpL4bPhMt)
    l5_kompensasi_rugi: list[KompensasiRugiRow] = Field(default_factory=list)
    l5_zakat: list[OpZakatRow] = Field(default_factory=list)
    l5_pengurang_pph: list[OpPengurangPphRow] = Field(default_factory=list)
    kredit_pph25: KreditPph25Section = Field(default_factory=KreditPph25Section)
    lebih_bayar: LebihBayarSection = Field(default_factory=LebihBayarSection)
    pembetulan_pph_sebelumnya: int = Field(default=0, ge=0)
    pernyataan_transaksi: OpPernyataanTransaksi = Field(default_factory=OpPernyataanTransaksi)
    lampiran_tambahan: OpLampiranTambahan = Field(default_factory=OpLampiranTambahan)
    calculated: dict[str, Any] = Field(default_factory=dict)


# =============================================================================
# SPT Tahunan PPh Badan (PER-11/PJ/2025 — 10 Bagian Induk + L-1A..L-14)
# =============================================================================


class BadanHeader(BaseModel):
    npwp_badan: str = ""
    nama_badan: str = ""
    alamat: str = ""
    email: str = ""
    telepon: str = ""
    tahun_buku_mulai: str = "01"
    tahun_buku_akhir: str = "12"
    metode_pembukuan: Literal["akrual", "kas"] = "akrual"
    sektor_usaha: Literal[
        "L-1A",
        "L-1B",
        "L-1C",
        "L-1D",
        "L-1E",
        "L-1F",
        "L-1G",
        "L-1H",
        "L-1I",
        "L-1J",
        "L-1K",
        "L-1L",
    ] = "L-1C"
    diaudit: bool = False
    opini_auditor: Literal["", "WTP", "WTP_PENJELASAN", "WDP", "TIDAK_WAJAR", "DISCLAIMER"] = ""
    nama_kap: str = ""
    npwp_kap: str = ""
    nama_akuntan_publik: str = ""
    npwp_akuntan_publik: str = ""
    pilihan_tarif: Literal["umum_22", "tbk_19", "pasal_31e", "umkm_final"] = "pasal_31e"


class BadanTriggers(BaseModel):
    ada_afiliasi_l2b: bool = False
    ada_penghasilan_ln_l3a: bool = False
    ada_kredit_pajak_l3b: bool = True
    ada_pph_final_l4a: bool = False
    ada_non_objek_l4b: bool = False
    ada_umkm_l5: bool = False
    hitung_pph25_l6: bool = True
    ada_kompensasi_rugi_l7: bool = False
    ada_penyusutan_l9: bool = False
    ada_tp_l10: bool = False
    ada_biaya_tertentu_l11a: bool = False
    ada_biaya_pinjaman_l11b: bool = False
    ada_utang_ln_l11c: bool = False
    adalah_but_l12: bool = False
    ada_fasilitas_l13: bool = False
    ada_sisa_lebih_l14: bool = False


class BadanLabaRugiRow(BaseModel):
    kode_akun: str = ""
    nama_akun: str = ""
    kategori: Literal["pendapatan", "hpp", "beban_usaha", "pendapatan_lain", "beban_lain"] = (
        "pendapatan"
    )
    nilai_komersial: int = 0
    tidak_objek: int = Field(default=0, ge=0)
    pph_final: int = Field(default=0, ge=0)
    penyesuaian_positif: int = Field(default=0, ge=0)
    penyesuaian_negatif: int = Field(default=0, ge=0)
    kode_penyesuaian: list[str] = Field(default_factory=list)


class BadanNeracaRow(BaseModel):
    kode_akun: str = ""
    nama_akun: str = ""
    kategori: Literal[
        "aset_lancar",
        "aset_tidak_lancar",
        "liabilitas_pendek",
        "liabilitas_panjang",
        "ekuitas",
    ] = "aset_lancar"
    nilai: int = 0


class BadanPemegangSahamRow(BaseModel):
    nama: str = ""
    npwp_nik: str = ""
    alamat: str = ""
    jumlah_modal: int = Field(default=0, ge=0)
    persentase: float = Field(default=0.0, ge=0, le=100)
    dividen: int = Field(default=0, ge=0)


class BadanPengurusRow(BaseModel):
    nama: str = ""
    npwp_nik: str = ""
    jabatan: str = ""
    alamat: str = ""


class BadanAfiliasiRow(BaseModel):
    nama_perusahaan: str = ""
    npwp: str = ""
    negara: str = "Indonesia"
    penyertaan_modal: int = Field(default=0, ge=0)
    utang_afiliasi: int = Field(default=0, ge=0)
    piutang_afiliasi: int = Field(default=0, ge=0)


class BadanLuarNegeriRow(BaseModel):
    negara: str = ""
    jenis_penghasilan: str = ""
    penghasilan_neto: int = Field(default=0, ge=0)
    pph_dibayar_ln: int = Field(default=0, ge=0)
    kredit_pajak_pph24: int = Field(default=0, ge=0)


class BadanKreditPajakRow(BaseModel):
    npwp_pemotong: str = ""
    nama_pemotong: str = ""
    nomor_bukti: str = ""
    tanggal_bukti: str = ""
    jenis_pajak: str = "PPh Pasal 23"
    dpp: int = Field(default=0, ge=0)
    pph_dipotong: int = Field(default=0, ge=0)
    source_slip_id: int | None = None


class BadanFinalRow(BaseModel):
    jenis_penghasilan: str = ""
    dasar_pengenaan: int = Field(default=0, ge=0)
    tarif_persen: float = Field(default=0.0, ge=0, le=100)
    pph_terutang: int = Field(default=0, ge=0)
    source_slip_id: int | None = None


class BadanNonObjekRow(BaseModel):
    jenis_penghasilan: str = ""
    jumlah: int = Field(default=0, ge=0)
    keterangan: str = ""


class BadanTkuRow(BaseModel):
    nitku: str = ""
    nama_tku: str = ""
    alamat: str = ""
    status: str = "Pusat"


class BadanL6Pph25(BaseModel):
    penghasilan_tidak_teratur: int = Field(default=0, ge=0)
    kompensasi_kerugian: int = Field(default=0, ge=0)


class BadanL8Pasal31e(BaseModel):
    peredaran_bruto_override: int | None = Field(default=None, ge=0)


class BadanPenyusutanRow(BaseModel):
    nama_harta: str = ""
    jenis: Literal["berwujud", "tak_berwujud"] = "berwujud"
    kelompok: Literal[
        "kel_1",
        "kel_2",
        "kel_3",
        "kel_4",
        "bangunan_permanen",
        "bangunan_tidak_permanen",
    ] = "kel_1"
    tahun_perolehan: int = Field(default=2025, ge=1950, le=2100)
    harga_perolehan: int = Field(default=0, ge=0)
    metode: Literal["GL", "SM"] = "GL"
    penyusutan_komersial: int = Field(default=0, ge=0)
    penyusutan_fiskal: int = Field(default=0, ge=0)
    nilai_sisa_buku_fiskal: int = Field(default=0, ge=0)


class BadanL10Tp(BaseModel):
    ada_transaksi_afiliasi: bool = False
    nilai_transaksi_afiliasi: int = Field(default=0, ge=0)
    ada_tax_haven: bool = False
    wajib_tp_doc: bool = False
    catatan: str = ""


class BadanL11BiayaPinjaman(BaseModel):
    biaya_promosi: int = Field(default=0, ge=0)
    biaya_entertainment: int = Field(default=0, ge=0)
    piutang_tak_tertagih: int = Field(default=0, ge=0)
    total_utang_rata: int = Field(default=0, ge=0)
    total_modal_rata: int = Field(default=0, ge=0)
    ebitda: int = Field(default=0, ge=0)
    biaya_pinjaman: int = Field(default=0, ge=0)
    utang_luar_negeri: int = Field(default=0, ge=0)
    catatan: str = ""


class BadanL12But(BaseModel):
    tarif_pph26_4_persen: float = Field(default=20.0, ge=0, le=100)
    ditanamkan_kembali: bool = False
    catatan: str = ""


class BadanL13Fasilitas(BaseModel):
    jenis_fasilitas: str = ""
    pengurangan_penghasilan_bruto: int = Field(default=0, ge=0)
    pengurangan_pph_badan: int = Field(default=0, ge=0)
    nomor_sk: str = ""
    catatan: str = ""


class BadanL14SisaLebih(BaseModel):
    jumlah_sisa_lebih: int = Field(default=0, ge=0)
    digunakan_sarana_prasarana: int = Field(default=0, ge=0)
    catatan: str = ""


class BadanLampiranLainnya(BaseModel):
    nama_file_lapkeu: str = ""
    checklist: list[str] = Field(default_factory=list)
    catatan: str = ""


class SptBadanPayload(BaseModel):
    header: BadanHeader = Field(default_factory=BadanHeader)
    triggers: BadanTriggers = Field(default_factory=BadanTriggers)
    l1_laba_rugi: list[BadanLabaRugiRow] = Field(default_factory=list)
    l1_neraca: list[BadanNeracaRow] = Field(default_factory=list)
    l2_pemegang_saham: list[BadanPemegangSahamRow] = Field(default_factory=list)
    l2_pengurus: list[BadanPengurusRow] = Field(default_factory=list)
    l2_afiliasi: list[BadanAfiliasiRow] = Field(default_factory=list)
    l3a_luar_negeri: list[BadanLuarNegeriRow] = Field(default_factory=list)
    l3b_kredit_pajak: list[BadanKreditPajakRow] = Field(default_factory=list)
    l4a_final: list[BadanFinalRow] = Field(default_factory=list)
    l4b_non_objek: list[BadanNonObjekRow] = Field(default_factory=list)
    l5a_tku: list[BadanTkuRow] = Field(default_factory=list)
    l5b_umkm: list[UmkmBulananRow] = Field(default_factory=list)
    l6_pph25: BadanL6Pph25 = Field(default_factory=BadanL6Pph25)
    l7_kompensasi_rugi: list[KompensasiRugiRow] = Field(default_factory=list)
    l8_pasal_31e: BadanL8Pasal31e = Field(default_factory=BadanL8Pasal31e)
    l9_penyusutan: list[BadanPenyusutanRow] = Field(default_factory=list)
    l10_tp: BadanL10Tp = Field(default_factory=BadanL10Tp)
    l11_biaya_pinjaman: BadanL11BiayaPinjaman = Field(default_factory=BadanL11BiayaPinjaman)
    l12_but: BadanL12But = Field(default_factory=BadanL12But)
    l13_fasilitas: BadanL13Fasilitas = Field(default_factory=BadanL13Fasilitas)
    l14_sisa_lebih: BadanL14SisaLebih = Field(default_factory=BadanL14SisaLebih)
    kredit_pph25: KreditPph25Section = Field(default_factory=KreditPph25Section)
    lebih_bayar: LebihBayarSection = Field(default_factory=LebihBayarSection)
    pembetulan_pph_sebelumnya: int = Field(default=0, ge=0)
    lampiran_lainnya: BadanLampiranLainnya = Field(default_factory=BadanLampiranLainnya)
    calculated: dict[str, Any] = Field(default_factory=dict)


class SptPayloadUpdate(BaseModel):
    """Wrapper for PATCH /api/v1/spt/{id}/payload."""

    payload: dict[str, Any]


class SptPrepopulateResult(BaseModel):
    """Summary returned by POST /api/v1/spt/{id}/prepopulate."""

    imported_slips: int = 0
    imported_billings: int = 0
    reference_faktur_omzet: int = 0
    notes: list[str] = Field(default_factory=list)
    tax_return: dict[str, Any] = Field(default_factory=dict)
