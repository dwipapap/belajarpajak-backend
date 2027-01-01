"""Hypothesis property tests for module algebra, JSONB guard, faktur_status SQL parity,
signing, period/identity validation, date helpers, rate limiting, and case-insensitive login.

Covers commits: a2621fb, 8460ea1, d7fde86, 410ba35, f8e800e, d628a62, 6c4b34e, f048d37.
"""

from __future__ import annotations

import itertools
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import String, cast, literal, select
from sqlmodel import Session

from app.core.config import settings as app_settings
from app.core.helpers import add_months
from app.core.modules import (
    ALL_MODULE_KEYS,
    ALL_MODULE_SET,
    DEFAULT_SETTINGS,
    resolve_allowed_modules,
    resolve_effective_modules,
    resolve_enabled_modules,
    resolve_tenant_settings,
)
from app.core.rate_limit import FailedLoginLimiter
from app.db import engine
from app.models.enums import (
    BuyerIdentityType,
    SlipSptFlag,
    TaxInputCreditStatus,
    TaxInvoiceKind,
    TaxInvoiceStatus,
)
from app.models.tenant import Tenant
from app.seed import SUPERADMIN_EMAIL
from app.services.faktur_common import validate_identity, validate_tax_period
from app.services.faktur_status import (
    StatusFaktur,
    keluaran_status_condition,
    keluaran_status_faktur,
    masukan_status_condition,
    masukan_status_faktur,
)
from app.services.signing import require_kode_otorisasi

REPO_ROOT = Path(__file__).resolve().parents[2]
_module_list_strategy = st.one_of(
    st.none(),
    st.lists(
        st.one_of(st.sampled_from(list(ALL_MODULE_KEYS)), st.text(max_size=12)),
        max_size=30,
    ),
)


# ---------------------------------------------------------------------------
# 1. Module resolution algebra & JSONB guard (a2621fb)
# ---------------------------------------------------------------------------


@settings(max_examples=120, deadline=None)
@given(
    allowed=_module_list_strategy,
    enabled=_module_list_strategy,
)
def test_module_resolution_algebra(
    allowed: list[str] | None, enabled: list[str] | None
) -> None:
    tenant = SimpleNamespace(allowed_modules=allowed, enabled_modules=enabled)
    res_allowed = resolve_allowed_modules(tenant)
    res_enabled = resolve_enabled_modules(tenant)
    res_effective = resolve_effective_modules(tenant)

    # All outputs are subsets of ALL_MODULE_SET, deduplicated, in catalog order
    for lst in (res_allowed, res_enabled, res_effective):
        assert set(lst).issubset(ALL_MODULE_SET)
        assert len(lst) == len(set(lst))
        assert lst == [k for k in ALL_MODULE_KEYS if k in set(lst)]

    # Effective == allowed ∩ enabled
    assert set(res_effective) == set(res_allowed) & set(res_enabled)
    if allowed is None:
        assert res_allowed == list(ALL_MODULE_KEYS)
    if enabled is None:
        assert res_enabled == res_allowed
        assert res_effective == res_allowed


@settings(max_examples=80, deadline=None)
@given(
    raw_settings=st.one_of(
        st.none(),
        st.text(max_size=10),
        st.lists(st.integers(), max_size=5),
        st.dictionaries(
            st.one_of(st.sampled_from(list(DEFAULT_SETTINGS.keys())), st.text(max_size=10)),
            st.one_of(st.booleans(), st.text(max_size=5), st.integers(), st.none()),
            max_size=8,
        ),
    )
)
def test_resolve_tenant_settings_never_crashes(raw_settings) -> None:
    tenant = SimpleNamespace(settings=raw_settings)
    merged = resolve_tenant_settings(tenant)
    assert set(merged.keys()) == set(DEFAULT_SETTINGS.keys())
    for k, v in merged.items():
        assert isinstance(v, bool)
        if (
            isinstance(raw_settings, dict)
            and k in raw_settings
            and isinstance(raw_settings[k], bool)
        ):
            assert v is raw_settings[k]
        else:
            assert v is DEFAULT_SETTINGS[k]


def test_tenant_jsonb_none_as_null_and_migration_guard() -> None:
    for col_name in ("allowed_modules", "enabled_modules", "settings"):
        col = Tenant.__table__.c[col_name]
        assert col.type.none_as_null is True, f"Tenant.{col_name} must set none_as_null=True"

    migration = REPO_ROOT / "backend/alembic/versions/e017spt_tahunan.py"
    assert "jsonb_typeof" in migration.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 2. faktur_status Python ↔ SQL equivalence (8460ea1)
# ---------------------------------------------------------------------------


def test_faktur_status_python_sql_equivalence() -> None:
    spt_flags = [None, SlipSptFlag.reported_in_spt]
    all_statuses = list(StatusFaktur)

    with Session(engine) as session:
        # Keluaran full Cartesian product
        for doc_status, spt_flag, kind in itertools.product(
            TaxInvoiceStatus, spt_flags, TaxInvoiceKind
        ):
            row = SimpleNamespace(status=doc_status, spt_flag=spt_flag, invoice_kind=kind)
            py_status = keluaran_status_faktur(row)

            model_stub = SimpleNamespace(
                status=cast(literal(doc_status.value), String),
                spt_flag=cast(literal(spt_flag.value if spt_flag else None), String),
                invoice_kind=cast(literal(kind.value), String),
            )
            matched = []
            for candidate in all_statuses:
                expr = keluaran_status_condition(model_stub, [candidate])
                sql_match = bool(session.connection().execute(select(expr)).scalar_one())
                assert sql_match == (py_status == candidate), (
                    f"Keluaran mismatch for {(doc_status, spt_flag, kind)} vs {candidate}: "
                    f"py={py_status}, sql={sql_match}"
                )
                if sql_match:
                    matched.append(candidate)
            assert matched == [py_status]

        # Masukan full Cartesian product
        for doc_status, credit_status, spt_flag in itertools.product(
            TaxInvoiceStatus, TaxInputCreditStatus, spt_flags
        ):
            row = SimpleNamespace(
                status=doc_status, credit_status=credit_status, spt_flag=spt_flag
            )
            py_status = masukan_status_faktur(row)

            model_stub = SimpleNamespace(
                status=cast(literal(doc_status.value), String),
                credit_status=cast(literal(credit_status.value), String),
                spt_flag=cast(literal(spt_flag.value if spt_flag else None), String),
            )
            matched = []
            for candidate in all_statuses:
                expr = masukan_status_condition(model_stub, [candidate])
                sql_match = bool(session.connection().execute(select(expr)).scalar_one())
                assert sql_match == (py_status == candidate), (
                    f"Masukan mismatch for {(doc_status, credit_status, spt_flag)} vs {candidate}: "
                    f"py={py_status}, sql={sql_match}"
                )
                if sql_match:
                    matched.append(candidate)
            assert matched == [py_status]


# ---------------------------------------------------------------------------
# 3. Signing, period, identity, add_months, rate limiter
# ---------------------------------------------------------------------------


@settings(max_examples=120, deadline=None)
@given(code=st.one_of(st.none(), st.text(max_size=20)))
def test_require_kode_otorisasi_threshold(code: str | None) -> None:
    if code is None or len(code.strip()) < 6:
        with pytest.raises(HTTPException):
            require_kode_otorisasi(code)
    else:
        require_kode_otorisasi(code)


@settings(max_examples=120, deadline=None)
@given(
    d=st.dates(min_value=date(2020, 1, 1), max_value=date(2100, 12, 31)),
    tax_month=st.integers(min_value=1, max_value=12),
    tax_year=st.integers(min_value=2020, max_value=2100),
)
def test_validate_tax_period(d: date, tax_month: int, tax_year: int) -> None:
    if d.month == tax_month and d.year == tax_year:
        validate_tax_period(d, tax_month, tax_year)
    else:
        with pytest.raises(HTTPException):
            validate_tax_period(d, tax_month, tax_year)


@settings(max_examples=120, deadline=None)
@given(
    id_type=st.sampled_from(list(BuyerIdentityType)),
    number=st.one_of(st.none(), st.text(alphabet="0123456789.- ab", max_size=24)),
    doc=st.one_of(st.none(), st.text(alphabet="0123456789AB- ", max_size=12)),
)
def test_validate_identity(
    id_type: BuyerIdentityType, number: str | None, doc: str | None
) -> None:
    stripped = (number or "").strip()
    doc_stripped = (doc or "").strip()
    if id_type == BuyerIdentityType.nik:
        should_pass = stripped.isdigit() and len(stripped) == 16
    elif id_type == BuyerIdentityType.npwp:
        cleaned = stripped.replace(".", "").replace("-", "")
        should_pass = bool(cleaned) and cleaned.isdigit() and 15 <= len(cleaned) <= 16
    else:
        should_pass = bool(stripped) and bool(doc_stripped)

    if should_pass:
        validate_identity(id_type, number, doc)
    else:
        with pytest.raises(HTTPException):
            validate_identity(id_type, number, doc)


@settings(max_examples=120, deadline=None)
@given(
    base=st.dates(min_value=date(2000, 1, 1), max_value=date(2090, 12, 31)),
    months=st.integers(min_value=-24, max_value=60),
)
def test_add_months_always_valid_and_clamps_month_end(base: date, months: int) -> None:
    result = add_months(base, months)
    assert isinstance(result, date)
    total_months_diff = (result.year - base.year) * 12 + (result.month - base.month)
    assert total_months_diff == months
    assert result.day <= base.day


def test_add_months_jan31_leap_and_common_years() -> None:
    assert add_months(date(2024, 1, 31), 1) == date(2024, 2, 29)
    assert add_months(date(2025, 1, 31), 1) == date(2025, 2, 28)


@settings(max_examples=60, deadline=None)
@given(
    max_fail=st.integers(min_value=1, max_value=5),
    user_a=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=10),
    user_b=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=10),
)
def test_rate_limiter_threshold_isolation_and_reset(
    max_fail: int, user_a: str, user_b: str
) -> None:
    if user_a == user_b:
        user_b = user_b + "z"
    limiter = FailedLoginLimiter(max_per_identifier=max_fail, max_per_ip=100, window_seconds=60)
    for _ in range(max_fail - 1):
        limiter.record_failure(user_a, "10.0.0.1")
        assert limiter.retry_after(user_a, "10.0.0.1") is None

    limiter.record_failure(user_a, "10.0.0.1")
    assert limiter.retry_after(user_a, "10.0.0.1") is not None
    # Key isolation: user_b is unaffected
    assert limiter.retry_after(user_b, "10.0.0.1") is None

    # Reset immediately restores access
    limiter.reset_identifier(user_a)
    assert limiter.retry_after(user_a, "10.0.0.1") is None


# ---------------------------------------------------------------------------
# 4. Case-insensitive login API (lightweight max_examples=10)
# ---------------------------------------------------------------------------


@settings(
    max_examples=10,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    flip_mask=st.integers(min_value=0, max_value=(1 << 20) - 1),
)
def test_login_case_insensitive_email(client, flip_mask: int) -> None:
    base = SUPERADMIN_EMAIL
    permuted = "".join(
        ch.upper() if ch.isalpha() and ((flip_mask >> (idx % 20)) & 1) else ch
        for idx, ch in enumerate(base)
    )
    resp = client.post(
        "/api/v1/auth/login",
        json={"identifier": permuted, "password": app_settings.SEED_PASSWORD},
    )
    assert resp.status_code == 200, f"Failed for {permuted}: {resp.text}"
    assert "access_token" in resp.json()
