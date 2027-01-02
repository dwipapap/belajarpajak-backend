# Developer Guide — Invariants

Executable rules live in `tests/test_architecture_contracts.py` (auth, superadmin read-only docs, single Alembic head, `tenant_id` FKs, single `reported` writer, branding, PDF watermarks, enum↔module parity) and `tests/test_props_*.py` (tax math). Live routes/schemas: `/docs`.

## Tenancy & Auth
- **Superadmin (`tenant_id IS NULL`)**: platform/user/class/tariff/package admin only; excluded from tenant document creation, mutation, and review.
- **404-over-403**: foreign tenant or unrelated student records return `404` (never `403`) to prevent enumeration.

## Language & Data
- **Language split**: English code/comments; Indonesian `HTTPException.detail` and canonical tax fields (`npwp`, `masa_pajak`, `dpp`, `pph`, `ppn`, `pkp`, `ptkp`).
- **Money & rates**: Rupiah as `int`/`BIGINT`; rates as integer basis points (`10000 = 100%`, `tarif_treaty_basis_points <= 2000`). Use `Decimal` + `ROUND_HALF_UP` (`app/core/money.py`), never `float`.

## Alembic / PostgreSQL Gotchas
- Manual migrations required for: `ALTER TYPE ... ADD VALUE IF NOT EXISTS`, partial unique indexes, JSONB `none_as_null=True` (`None` → SQL `NULL`, not JSON `'null'`), data backfills, and FK `ON DELETE`.
- Export every `table=True` model from `app/models/__init__.py` for autogenerate.

## Subtle Behaviors & Tech Debt
- `SlipTaxFacility.dtp` is label-only (`skb`/`rate_0` zero the tax).
- `POST /{slip}/import-xml`: stdlib `ElementTree`, commits per row (partial success persists).
- No refresh-token denylist; revoke via expiry, tenant expiry, or `user.is_active=false`.
- No `DELETE /users/{id}` — deactivate via `is_active=false`.
- Document numbers use `SIM-` / `BPE-SIM-` prefixes; never use real tax-agency names/crests (`pdf_kit.py` watermarks every PDF page).
