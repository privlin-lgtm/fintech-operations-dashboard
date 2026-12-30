Fintech operations desk: FastAPI and Postgres in `backend/`, React and Vite in `frontend/`.

## Before reporting done

- Backend, from `backend/` with its virtual environment active (`.venv\Scripts\activate` on Windows, `source .venv/bin/activate` elsewhere): `ruff check app/ alembic/ tests/ scripts/`, then `pytest -q`.
- Backend tests need a running Postgres. Create the database `fintech_ops_test`, set `DATABASE_URL` to it, and run `alembic upgrade head` before `pytest`. Without `DATABASE_URL`, alembic migrates the development database instead. See `backend/README.md`.
- Frontend, from `frontend/`: `npm run lint`, `npm run build` (includes the type check), `npm run test`.
- Browser tests, from `frontend/`: `npm run test:e2e`. They need the database `fintech_ops_e2e` and the backend's `.venv`. They start their own backend, so stop anything on port 8000 first.

## Change together

- A migration in `backend/alembic/versions/` and `db/schema.sql`, in the same commit. CI compares them.
- `backend/app/api/v1/endpoints/auth.py` and `frontend/src/lib/api.ts`.
- Response schemas in `backend/app/schemas/` and the matching types in `frontend/src/types/`. No check compares them.

## Rules

- Never edit an applied migration. Add a new one.
- Keep access tokens in memory and the refresh token in its httpOnly cookie. Never use localStorage for either.
- `backend/scripts/seed_demo.py` wipes its database. Never set `DEMO_SEED_ALLOW_ANY_DB`.
- Never read `.env` files.
- Merging is Paul's call: never merge a pull request or turn on auto-merge.
- Never push to the default branch. Merge commits only, no force-push or rebase.
