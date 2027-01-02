# Simulator Pajak — Backend

FastAPI + SQLModel + PostgreSQL tax learning simulator API.
Live API truth: `/docs` (in `development`/`test` or `API_DOCS_ENABLED=true`).
Invariants: [`docs/DEVELOPER_GUIDE.md`](docs/DEVELOPER_GUIDE.md), `tests/test_architecture_contracts.py`.

## Prerequisites
Python 3.12+, [uv](https://docs.astral.sh/uv/), PostgreSQL ≥ 14 (Docker Compose on Linux/WSL, or Laragon/local on Windows).

## Quick Start
- **Linux/WSL (Docker):** `docker compose up -d`
- **Windows (local Postgres):**
  ```sql
  CREATE ROLE pajaksim WITH LOGIN PASSWORD 'pajaksim_dev';
  CREATE DATABASE pajaksim OWNER pajaksim;
  ```
- **Run:**
  ```bash
  cp .env.example .env
  uv sync && uv run alembic upgrade head
  uv run python -m app.seed        # optional; AUTO_SEED=true seeds empty DB
  uv run uvicorn app.main:app --reload
  ```
Ports: frontend `3000`, backend `8000` (`/docs`, `/health`), Postgres `5432`.

## Runtime Safety
- `APP_ENV=production`: rejects default `SECRET_KEY` and `AUTO_SEED=true`.
- Non-local envs (e.g. `APP_ENV=demo`): reject default `SECRET_KEY` and default `SEED_PASSWORD` when `AUTO_SEED=true`.
- `bcrypt` pinned `<4.1` for `passlib 1.7.4`.

## Tests & Lint
`DATABASE_URL` must contain `"test"` (otherwise suite skips). `conftest.py` sets `PAJAKSIM_BCRYPT_ROUNDS=4`.
```bash
docker compose exec -T db psql -U pajaksim -c "CREATE DATABASE pajaksim_test OWNER pajaksim;"
DATABASE_URL="postgresql+psycopg://pajaksim:pajaksim_dev@localhost:5432/pajaksim_test" uv run alembic upgrade head
DATABASE_URL="postgresql+psycopg://pajaksim:pajaksim_dev@localhost:5432/pajaksim_test" uv run pytest
uv run ruff check app tests
```

## Seed Logins
Password: `Password123!` (override via `SEED_PASSWORD` on shared servers).
- Superadmin: `super@pajaksim.local`
- Tenants `smkn1-pku`, `pcr`: `admin@<tenant>.local`, `guru1..2@<tenant>.local`, `siswa1..6@<tenant>.local`

## Legacy Note
`SlipType.bp23` remains as a DB enum only (migrated into `bppu` by `e012leburbp23`); `/api/v1/bp23` has 0 routes.
