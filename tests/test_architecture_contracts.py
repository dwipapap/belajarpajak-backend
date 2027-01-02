"""Executable architecture, security, schema, branding, and parity contracts.

These tests replace static prose checklists in developer docs by inspecting the
live FastAPI route table, SQLModel metadata, Alembic graph, AST, settings
guards, and PDF renderers.
"""

from __future__ import annotations

import ast
import importlib
import pkgutil
import re
import shutil
import subprocess
import tempfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from sqlmodel import Session, SQLModel

import app.models as models_pkg
from app.core.config import (
    DEFAULT_SECRET_KEY,
    DEFAULT_SEED_PASSWORD,
    Settings,
)
from app.core.modules import (
    ALL_MODULE_SET,
    assignment_doc_type_to_module,
    spt_return_type_to_module,
)
from app.db import engine
from app.main import app
from app.models.billing import BillingCode
from app.models.enums import (
    AssignmentDocType,
    BillingStatus,
    Role,
    SlipStatus,
    SlipType,
    TaxInvoiceKind,
    TaxInvoiceStatus,
    TaxReturnStatus,
    TaxReturnType,
)
from app.models.slip import WithholdingSlip
from app.models.tax_invoice import TaxInvoice, TaxInvoiceLine
from app.models.tax_return import TaxReturn
from app.schemas.tax_invoice_common import DPP_OTHER_CODES, TRANSACTION_CODES
from app.services.billing_pdf import render_billing_pdf
from app.services.faktur_pdf import render_faktur_pdf
from app.services.pdf_kit import WATERMARK_MAIN, WATERMARK_SUB
from app.services.slip_pdf import render_slip_pdf
from app.services.spt_bpe_pdf import render_spt_bpe_pdf
from app.services.spt_pdf_pph import render_pph21_26, render_unifikasi
from app.services.spt_pdf_ppn import render_ppn
from app.services.spt_pdf_tahunan import render_spt_tahunan_badan, render_spt_tahunan_op

BACKEND_DIR = Path(__file__).resolve().parents[1]
APP_DIR = BACKEND_DIR / "app"

ACTIVE_SLIP_TYPES: tuple[str, ...] = ("bp21", "bp26", "bppu", "bpmp", "bpnr", "sp", "cy")

PUBLIC_API_ALLOWLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("/api/v1/auth/login", "POST"),
        ("/api/v1/auth/refresh", "POST"),
    }
)

DOCUMENT_ROUTER_PREFIXES: tuple[str, ...] = (
    "/api/v1/bppu",
    "/api/v1/bp21",
    "/api/v1/bp26",
    "/api/v1/bpmp",
    "/api/v1/bpnr",
    "/api/v1/sp",
    "/api/v1/cy",
    "/api/v1/a1",
    "/api/v1/a2",
    "/api/v1/faktur-keluaran",
    "/api/v1/faktur-masukan",
    "/api/v1/retur-pajak-masukan",
    "/api/v1/retur-pajak-keluaran",
    "/api/v1/spt",
    "/api/v1/billing",
    "/api/v1/tugas",
)

SUPERADMIN_MUTATING_ALLOWLIST_PREFIXES: tuple[str, ...] = (
    "/api/v1/auth/",
    "/api/v1/tenants",
    "/api/v1/pengaturan",
    "/api/v1/users",
    "/api/v1/classes",
    "/api/v1/tarif-pajak/",
    "/api/v1/deposit/sinkron",
    "/api/v1/pbk",
    "/api/v1/tagihan/",
    "/api/v1/angsuran/",
)

MUTATING_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})

BANNED_BRANDING_RE = re.compile(r"\b(coretax|djp|kemenkeu)\b", re.IGNORECASE)


def _iter_effective_routes() -> list[Any]:
    """Flatten FastAPI routes across both plain APIRoute and _IncludedRouter."""
    out: list[Any] = []
    for route in app.routes:
        if isinstance(route, APIRoute):
            out.append(route)
        elif hasattr(route, "effective_route_contexts"):
            out.extend(route.effective_route_contexts())
        elif hasattr(route, "effective_candidates"):
            for cand in route.effective_candidates():
                out.append(cand.route)
    return out


def _walk_dependant_calls(dep: Dependant | None) -> list[Any]:
    if dep is None:
        return []
    calls = [dep.call] if dep.call is not None else []
    for sub in dep.dependencies:
        calls.extend(_walk_dependant_calls(sub))
    return calls


def _route_calls_and_role_guards(route: Any) -> tuple[list[Any], list[set[Role]]]:
    """Return all dependency callables and extracted require_roles() sets."""
    calls = _walk_dependant_calls(getattr(route, "dependant", None))
    for dep in getattr(route, "dependencies", ()) or ():
        dep_call = getattr(dep, "dependency", None)
        if dep_call is not None:
            calls.append(dep_call)

    role_sets: list[set[Role]] = []
    for call in calls:
        if getattr(call, "__name__", "") == "_guard" and getattr(call, "__closure__", None):
            for cell in call.__closure__:
                try:
                    value = cell.cell_contents
                except ValueError:
                    continue
                if isinstance(value, set) and value and all(isinstance(v, Role) for v in value):
                    role_sets.append(value)
    return calls, role_sets


def _has_auth_dependency(route: Any) -> bool:
    calls, _ = _route_calls_and_role_guards(route)
    for call in calls:
        qual = getattr(call, "__qualname__", "")
        if "get_current_user" in qual or "require_roles" in qual or "require_module" in qual:
            return True
    return False


def _matches_prefix(path: str, prefix: str) -> bool:
    if prefix.endswith("/"):
        return path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


# ---------------------------------------------------------------------------
# 1. Auth coverage & slip router parity
# ---------------------------------------------------------------------------


def test_every_api_v1_route_declares_auth_except_allowlist() -> None:
    unprotected: set[tuple[str, str]] = set()
    for route in _iter_effective_routes():
        if not route.path.startswith("/api/v1/"):
            continue
        for method in route.methods or ():
            if method in ("HEAD", "OPTIONS"):
                continue
            if not _has_auth_dependency(route):
                unprotected.add((route.path, method))

    assert unprotected == PUBLIC_API_ALLOWLIST, (
        f"Unexpected unprotected /api/v1/ routes: {sorted(unprotected - PUBLIC_API_ALLOWLIST)}; "
        f"stale allowlist entries: {sorted(PUBLIC_API_ALLOWLIST - unprotected)}"
    )


def test_legacy_bp23_has_zero_mounted_routes() -> None:
    bp23_routes = [
        (sorted(route.methods or ()), route.path)
        for route in _iter_effective_routes()
        if _matches_prefix(route.path, "/api/v1/bp23")
    ]
    assert bp23_routes == []


def test_all_seven_active_slip_routers_mount_identical_subpaths() -> None:
    routes = _iter_effective_routes()
    by_type: dict[str, set[tuple[tuple[str, ...], str]]] = {}
    for slip_type in ACTIVE_SLIP_TYPES:
        prefix = f"/api/v1/{slip_type}"
        subpaths = {
            (tuple(sorted(route.methods or ())), route.path[len(prefix) :])
            for route in routes
            if _matches_prefix(route.path, prefix)
        }
        assert subpaths, f"No routes mounted for {prefix}"
        by_type[slip_type] = subpaths

    reference = by_type[ACTIVE_SLIP_TYPES[0]]
    for slip_type in ACTIVE_SLIP_TYPES[1:]:
        assert by_type[slip_type] == reference, (
            f"Slip router {slip_type} diverges from {ACTIVE_SLIP_TYPES[0]}: "
            f"extra={by_type[slip_type] - reference}, missing={reference - by_type[slip_type]}"
        )


# ---------------------------------------------------------------------------
# 2. Superadmin read-only document contract
# ---------------------------------------------------------------------------


def test_superadmin_excluded_from_document_mutations() -> None:
    violations: list[str] = []
    for route in _iter_effective_routes():
        muts = set(route.methods or ()) & MUTATING_METHODS
        if not muts:
            continue
        if not any(_matches_prefix(route.path, p) for p in DOCUMENT_ROUTER_PREFIXES):
            continue
        _, role_sets = _route_calls_and_role_guards(route)
        if not role_sets:
            violations.append(f"{sorted(muts)} {route.path}: missing require_roles() guard")
            continue
        if any(Role.superadmin in roles for roles in role_sets):
            violations.append(f"{sorted(muts)} {route.path}: permits Role.superadmin")

    assert not violations, "Document mutation superadmin violations:\n" + "\n".join(violations)


def test_superadmin_mutating_routes_stay_within_allowlist() -> None:
    unexpected: list[str] = []
    for route in _iter_effective_routes():
        muts = set(route.methods or ()) & MUTATING_METHODS
        if not muts or not route.path.startswith("/api/v1/"):
            continue
        if (route.path, next(iter(muts))) in PUBLIC_API_ALLOWLIST and len(muts) == 1:
            continue
        _, role_sets = _route_calls_and_role_guards(route)
        allows_superadmin = (not role_sets) or any(Role.superadmin in roles for roles in role_sets)
        if not allows_superadmin:
            continue
        if not any(_matches_prefix(route.path, p) for p in SUPERADMIN_MUTATING_ALLOWLIST_PREFIXES):
            unexpected.append(f"{sorted(muts)} {route.path}")

    assert not unexpected, (
        "Mutating routes unexpectedly permitting superadmin (or lacking role guard):\n"
        + "\n".join(unexpected)
    )


# ---------------------------------------------------------------------------
# 3. Schema & Alembic integrity
# ---------------------------------------------------------------------------


def test_alembic_has_single_head() -> None:
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert len(heads) == 1, f"Expected 1 Alembic head, found {len(heads)}: {heads}"


def test_all_sqlmodel_tables_imported_in_models_init() -> None:
    registered_via_init = set(SQLModel.metadata.tables.keys())
    for info in pkgutil.iter_modules(models_pkg.__path__):
        importlib.import_module(f"app.models.{info.name}")
    registered_after_scan = set(SQLModel.metadata.tables.keys())
    missing = registered_after_scan - registered_via_init
    assert not missing, (
        f"Table models missing from app/models/__init__.py (Alembic will miss them): "
        f"{sorted(missing)}"
    )


def test_users_table_has_global_unique_email_and_username() -> None:
    users_table = SQLModel.metadata.tables["users"]
    unique_names = {c.name for c in users_table.constraints if c.name} | {
        i.name for i in users_table.indexes if i.unique and i.name
    }
    assert "uq_users_email" in unique_names
    assert "uq_users_username" in unique_names


def test_every_tenant_id_column_has_fk_to_tenants_id() -> None:
    missing_fk: list[str] = []
    for table_name, table in sorted(SQLModel.metadata.tables.items()):
        if "tenant_id" not in table.c:
            continue
        targets = {fk.target_fullname for fk in table.c["tenant_id"].foreign_keys}
        if "tenants.id" not in targets:
            missing_fk.append(f"{table_name}.tenant_id -> {sorted(targets)}")
    assert not missing_fk, f"tenant_id columns missing FK to tenants.id: {missing_fk}"


# ---------------------------------------------------------------------------
# 4. Settings.validate_runtime_safety()
# ---------------------------------------------------------------------------


def test_runtime_safety_production_rejects_default_secret_and_auto_seed() -> None:
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        Settings(
            _env_file=None,
            APP_ENV="production",
            SECRET_KEY=DEFAULT_SECRET_KEY,
            AUTO_SEED=False,
            SEED_PASSWORD="StrongCustomPassword!99",
        ).validate_runtime_safety()

    with pytest.raises(RuntimeError, match="AUTO_SEED"):
        Settings(
            _env_file=None,
            APP_ENV="production",
            SECRET_KEY="a-very-strong-random-production-secret-key",
            AUTO_SEED=True,
            SEED_PASSWORD="StrongCustomPassword!99",
        ).validate_runtime_safety()

    Settings(
        _env_file=None,
        APP_ENV="production",
        SECRET_KEY="a-very-strong-random-production-secret-key",
        AUTO_SEED=False,
        SEED_PASSWORD="StrongCustomPassword!99",
    ).validate_runtime_safety()


def test_runtime_safety_demo_rejects_default_secret_and_seed_password() -> None:
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        Settings(
            _env_file=None,
            APP_ENV="demo",
            SECRET_KEY=DEFAULT_SECRET_KEY,
            AUTO_SEED=True,
            SEED_PASSWORD="StrongCustomPassword!99",
        ).validate_runtime_safety()

    with pytest.raises(RuntimeError, match="SEED_PASSWORD"):
        Settings(
            _env_file=None,
            APP_ENV="demo",
            SECRET_KEY="a-very-strong-random-demo-secret-key",
            AUTO_SEED=True,
            SEED_PASSWORD=DEFAULT_SEED_PASSWORD,
        ).validate_runtime_safety()

    Settings(
        _env_file=None,
        APP_ENV="demo",
        SECRET_KEY="a-very-strong-random-demo-secret-key",
        AUTO_SEED=True,
        SEED_PASSWORD="StrongCustomPassword!99",
    ).validate_runtime_safety()


@pytest.mark.parametrize("env", ["development", "test"])
def test_runtime_safety_local_envs_allow_defaults(env: str) -> None:
    Settings(
        _env_file=None,
        APP_ENV=env,
        SECRET_KEY=DEFAULT_SECRET_KEY,
        AUTO_SEED=True,
        SEED_PASSWORD=DEFAULT_SEED_PASSWORD,
    ).validate_runtime_safety()


# ---------------------------------------------------------------------------
# 5. Single-writer invariant for TaxReturnStatus.reported
# ---------------------------------------------------------------------------


def _is_reported_attr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "reported"
        and isinstance(node.value, ast.Name)
        and node.value.id == "TaxReturnStatus"
    )


def test_tax_return_status_reported_single_writer() -> None:
    writers: list[str] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self, rel: str) -> None:
            self.rel = rel
            self.current_func: str | None = None

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            prev, self.current_func = self.current_func, node.name
            self.generic_visit(node)
            self.current_func = prev

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            prev, self.current_func = self.current_func, node.name
            self.generic_visit(node)
            self.current_func = prev

        def visit_Assign(self, node: ast.Assign) -> None:
            if _is_reported_attr(node.value):
                for target in node.targets:
                    if isinstance(target, ast.Attribute) and target.attr == "status":
                        writers.append(f"{self.rel}:{node.lineno} ({self.current_func})")
                    elif isinstance(target, ast.Subscript):
                        writers.append(f"{self.rel}:{node.lineno} ({self.current_func})")
            self.generic_visit(node)

        def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
            if node.value is not None and _is_reported_attr(node.value):
                if isinstance(node.target, ast.Attribute) and node.target.attr == "status":
                    writers.append(f"{self.rel}:{node.lineno} ({self.current_func})")
            self.generic_visit(node)

        def visit_keyword(self, node: ast.keyword) -> None:
            if node.arg == "status" and _is_reported_attr(node.value):
                writers.append(f"{self.rel}:{node.lineno} ({self.current_func})")
            self.generic_visit(node)

    for path in sorted(APP_DIR.rglob("*.py")):
        rel = path.relative_to(BACKEND_DIR).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        _Visitor(rel).visit(tree)

    assert len(writers) == 1, f"Expected single TaxReturnStatus.reported writer, found: {writers}"
    assert writers[0].startswith("app/services/spt.py:")
    assert writers[0].endswith("(mark_reported)")


# ---------------------------------------------------------------------------
# 6. Neutral branding & PDF watermark across all 9 renderers
# ---------------------------------------------------------------------------


def test_no_banned_branding_in_app_string_literals() -> None:
    leaks: list[str] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        rel = path.relative_to(BACKEND_DIR).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                match = BANNED_BRANDING_RE.search(node.value)
                if match:
                    snippet = node.value.strip().splitlines()[0][:80]
                    leaks.append(f"{rel}:{node.lineno} [{match.group(0)}]: {snippet!r}")
    assert not leaks, "Banned branding strings found in backend/app/:\n" + "\n".join(leaks)


def _extract_pdf_text(data: bytes) -> str:
    assert data[:5] == b"%PDF-"
    if not shutil.which("pdftotext"):
        pytest.skip("pdftotext not available")
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
        tmp.write(data)
        path = Path(tmp.name)
    try:
        proc = subprocess.run(
            ["pdftotext", "-raw", str(path), "-"],
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout
    finally:
        path.unlink(missing_ok=True)


def _sample_spt(return_type: TaxReturnType) -> TaxReturn:
    return TaxReturn(
        id=1,
        tenant_id=1,
        siswa_id=1,
        return_type=return_type,
        tax_month=5 if return_type not in (
            TaxReturnType.pph_op_tahunan,
            TaxReturnType.pph_badan_tahunan,
        ) else 12,
        tax_year=2025,
        revision_number=0,
        status=TaxReturnStatus.reported,
        bpe_number="BPE-SIM-00001/2025",
        submitted_at=datetime(2025, 5, 25, 11, 0, tzinfo=UTC),
        signer_name="Siswa Simulasi",
        payload={},
    )


def test_all_nine_pdf_renderers_contain_learning_watermark() -> None:
    slip = WithholdingSlip(
        id=1,
        tenant_id=1,
        siswa_id=1,
        slip_type="bp21",
        slip_number="SIM-BP21-2025-05-00001",
        status=SlipStatus.issued,
        tax_month=5,
        tax_year=2025,
        recipient_name="Budi Simulasi",
        recipient_npwp="0123456789012345",
        tax_object_code="21-100-01",
        tax_object_name="Pegawai Tetap",
        kap_kjs="411121-100",
        gross_amount=10_000_000,
        tax_base_amount=10_000_000,
        tax_rate_percent=Decimal("2"),
        income_tax_amount=200_000,
        document_date=date(2025, 5, 15),
        electronic_signature_status="signed",
        signer_name="Penandatangan Simulasi",
        issued_at=datetime(2025, 5, 15, 10, 0, tzinfo=UTC),
    )
    invoice = TaxInvoice(
        id=10,
        tenant_id=1,
        siswa_id=1,
        invoice_number="01002500000000001",
        transaction_code="01",
        status=TaxInvoiceStatus.issued,
        kind=TaxInvoiceKind.normal,
        tax_month=5,
        tax_year=2025,
        invoice_date=date(2025, 5, 10),
        seller_name="PT Penjual Simulasi",
        seller_npwp="0123456789012345",
        buyer_name="PT Pembeli Simulasi",
        buyer_npwp="9876543210987654",
        total_dpp=5_000_000,
        total_dpp_other=5_000_000,
        total_ppn=600_000,
        total_ppnbm=0,
        signer_name="Penandatangan Simulasi",
        electronic_signature_status="signed",
    )
    inv_lines = [
        TaxInvoiceLine(
            id=1,
            invoice_id=10,
            line_no=1,
            item_kind="barang",
            item_code="BRG-01",
            item_name="Laptop Pembelajaran",
            unit="Unit",
            unit_price=5_000_000,
            quantity=Decimal("1"),
            discount=0,
            dpp=5_000_000,
            dpp_other=5_000_000,
            ppn_rate=Decimal("12"),
            ppn=600_000,
            ppnbm_rate=Decimal("0"),
            ppnbm=0,
        )
    ]
    billing = BillingCode(
        id=999999,
        tenant_id=1,
        siswa_id=1,
        code="091234567890123",
        kap_kjs="411124-100",
        masa_pajak="052025",
        amount=200_000,
        status=BillingStatus.paid,
        ntpn="A1B2C3D4E5F6G7H8",
        paid_at=datetime(2025, 5, 20, 9, 0, tzinfo=UTC),
    )

    with Session(engine) as session:
        billing_pdf = render_billing_pdf(session, billing)

    renderers: dict[str, bytes] = {
        "slip_pdf": render_slip_pdf(slip, "BP21", tenant_name="SMK Simulasi"),
        "faktur_pdf": render_faktur_pdf(invoice, inv_lines),
        "billing_pdf": billing_pdf,
        "spt_bpe_pdf": render_spt_bpe_pdf(_sample_spt(TaxReturnType.ppn)),
        "spt_pdf_ppn": render_ppn(_sample_spt(TaxReturnType.ppn), [], "SMK Simulasi", "Siswa"),
        "spt_pdf_pph21_26": render_pph21_26(
            _sample_spt(TaxReturnType.pph_21_26), [], "SMK Simulasi", "Siswa"
        ),
        "spt_pdf_unifikasi": render_unifikasi(
            _sample_spt(TaxReturnType.pph_unifikasi), [], "SMK Simulasi", "Siswa"
        ),
        "spt_pdf_tahunan_op": render_spt_tahunan_op(
            _sample_spt(TaxReturnType.pph_op_tahunan), "SMK Simulasi", "Siswa"
        ),
        "spt_pdf_tahunan_badan": render_spt_tahunan_badan(
            _sample_spt(TaxReturnType.pph_badan_tahunan), "SMK Simulasi", "Siswa"
        ),
    }

    assert len(renderers) == 9
    for name, pdf_bytes in renderers.items():
        text = _extract_pdf_text(pdf_bytes)
        assert WATERMARK_MAIN in text, f"{name} missing WATERMARK_MAIN"
        assert WATERMARK_SUB in text, f"{name} missing WATERMARK_SUB"


# ---------------------------------------------------------------------------
# 7. Enum <-> Module <-> DPP_OTHER_CODES parity
# ---------------------------------------------------------------------------


def test_every_tax_return_type_maps_to_known_module() -> None:
    for rtype in TaxReturnType:
        module_key = spt_return_type_to_module(rtype)
        assert module_key in ALL_MODULE_SET, f"{rtype} mapped to unknown module {module_key!r}"
        if rtype != TaxReturnType.ppn:
            assert module_key != "spt_ppn", f"{rtype} fell through to default spt_ppn"


def test_every_assignment_doc_type_maps_to_known_module() -> None:
    for dtype in AssignmentDocType:
        module_key = assignment_doc_type_to_module(dtype)
        assert module_key in ALL_MODULE_SET, f"{dtype} mapped to unknown module {module_key!r}"


def test_slip_type_minus_legacy_bp23_matches_mounted_routers() -> None:
    enum_types = {st.value for st in SlipType} - {"bp23"}
    assert enum_types == set(ACTIVE_SLIP_TYPES)

    mounted_slip_types = {
        slip_type
        for slip_type in enum_types
        if any(_matches_prefix(r.path, f"/api/v1/{slip_type}") for r in _iter_effective_routes())
    }
    assert mounted_slip_types == enum_types


def test_dpp_other_codes_transaction_code_matrix() -> None:
    expected_codes = tuple(f"{i:02d}" for i in range(1, 11))
    assert TRANSACTION_CODES == expected_codes
    for code in TRANSACTION_CODES:
        assert (code in DPP_OTHER_CODES) == (code in {"04", "05"}), (
            f"Unexpected DPP_OTHER_CODES membership for transaction_code={code!r}"
        )
