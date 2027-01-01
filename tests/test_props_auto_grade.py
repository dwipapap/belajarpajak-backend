"""Hypothesis property tests for auto-grading score algebra and export sanitization.

Covers commits: f2aada6, f048d37, d1ff0a6, 34a3d62, e2634c3, 41be69c.
"""

from __future__ import annotations

import random
from datetime import date

from hypothesis import given, settings
from hypothesis import strategies as st

from app.routers.assignments import _cell, _safe_filename
from app.services.auto_grade import _date_in_period, compute_score

_check_strategy = st.fixed_dictionaries(
    {
        "code": st.text(min_size=1, max_size=12),
        "label": st.text(max_size=20),
        "passed": st.booleans(),
        "message": st.text(max_size=20),
        "weight": st.integers(min_value=0, max_value=100),
    }
)


# ---------------------------------------------------------------------------
# 1. compute_score invariants
# ---------------------------------------------------------------------------


@settings(max_examples=150, deadline=None)
@given(checks=st.lists(_check_strategy, max_size=30))
def test_compute_score_range_and_boundaries(checks: list[dict]) -> None:
    score = compute_score(checks)
    assert isinstance(score, int)
    assert 0 <= score <= 100

    total_w = sum(c["weight"] for c in checks)
    if not checks or total_w == 0:
        assert score == 0
    elif all(c["passed"] for c in checks):
        assert score == 100
    elif all(not c["passed"] for c in checks):
        assert score == 0


@settings(max_examples=120, deadline=None)
@given(
    checks=st.lists(_check_strategy, min_size=1, max_size=25),
    idx_raw=st.integers(min_value=0, max_value=100),
)
def test_compute_score_monotone_when_flipping_false_to_true(
    checks: list[dict], idx_raw: int
) -> None:
    before = compute_score(checks)
    idx = idx_raw % len(checks)
    if not checks[idx]["passed"]:
        updated = [dict(c) for c in checks]
        updated[idx]["passed"] = True
        assert compute_score(updated) >= before


@settings(max_examples=120, deadline=None)
@given(
    checks=st.lists(_check_strategy, max_size=25),
    seed=st.integers(min_value=0, max_value=10_000),
)
def test_compute_score_permutation_invariant(checks: list[dict], seed: int) -> None:
    shuffled = list(checks)
    random.Random(seed).shuffle(shuffled)
    assert compute_score(checks) == compute_score(shuffled)


# ---------------------------------------------------------------------------
# 2. _date_in_period invariants
# ---------------------------------------------------------------------------


@settings(max_examples=120, deadline=None)
@given(
    doc_date=st.one_of(
        st.none(),
        st.dates(min_value=date(2019, 1, 1), max_value=date(2102, 12, 31)),
    ),
    tax_month=st.one_of(st.none(), st.integers(min_value=-2, max_value=15)),
    tax_year=st.one_of(st.none(), st.integers(min_value=2015, max_value=2105)),
)
def test_date_in_period_invariants(
    doc_date: date | None, tax_month: int | None, tax_year: int | None
) -> None:
    result = _date_in_period(doc_date, tax_month, tax_year)
    valid_period = (
        tax_month is not None
        and tax_year is not None
        and 1 <= tax_month <= 12
        and 2020 <= tax_year <= 2100
    )
    expected = (
        doc_date is not None
        and valid_period
        and doc_date.month == tax_month
        and doc_date.year == tax_year
    )
    assert result is expected


# ---------------------------------------------------------------------------
# 3. _cell formula neutralization (34a3d62, e2634c3, 41be69c, '=' fix)
# ---------------------------------------------------------------------------

FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")


@settings(max_examples=150, deadline=None)
@given(
    trigger=st.sampled_from(list(FORMULA_TRIGGERS)),
    suffix=st.text(max_size=40),
)
def test_cell_neutralizes_all_formula_prefixes(trigger: str, suffix: str) -> None:
    raw = trigger + suffix
    result = _cell(raw)
    if raw == "-":
        assert result == "-"
    else:
        assert result == "'" + raw


@settings(max_examples=100, deadline=None)
@given(
    value=st.one_of(
        st.none(),
        st.integers(),
        st.floats(allow_nan=False, allow_infinity=False),
        st.booleans(),
        st.text(max_size=40).filter(lambda s: not s or s[0] not in FORMULA_TRIGGERS),
    )
)
def test_cell_preserves_safe_strings_and_non_strings(value) -> None:
    assert _cell(value) == value


# ---------------------------------------------------------------------------
# 4. _safe_filename invariants
# ---------------------------------------------------------------------------


@settings(max_examples=120, deadline=None)
@given(text=st.text(max_size=80))
def test_safe_filename_never_empty_or_path_traversal(text: str) -> None:
    out = _safe_filename(text)
    assert len(out) > 0
    assert "/" not in out
    assert "\\" not in out
    assert "\x00" not in out
