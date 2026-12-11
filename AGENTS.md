# SteamNest — Agent Guide

## Layout

- `backend/app/`: FastAPI entry (`main.py`). `core/` = config/db/ORM/schemas/security,
  `infra/` = Redis/mail/avatar/maintenance, `integrations/` = Alipay/Steam, `domains/` = business rules,
  `routers/` = HTTP, `framework/` = shared infrastructure, `cli/` = worker/ops commands; `backend/tests/` = unittest.
- `frontend/`: admin console static pages only; the user SPA lives in the separate `SteamNestFrontEnd` repo.
- `deploy/`: JD Cloud scripts and configs; root `docker-compose.yml` is the full local stack.

## Commands

- Tests: `.venv/Scripts/python.exe -m unittest discover -s backend/tests -p "test_*.py"`
- Local run: `cd backend && uvicorn app.main:app --reload` (auto-loads the repo-root `.env`)
- Full stack: `docker compose up -d --build`; health: `curl localhost:8080/health`
- Migrations: `cd backend && python -m alembic upgrade head`; new revision:
  `python -m alembic revision --autogenerate -m "..."`.
- Release / hot update / rollback: follow `docs/jdcloud-release-runbook.md` only.

## Invariants (non-obvious; do not regress)

- SQLite deployments are single-process; startup rejects `WEB_CONCURRENCY` / `UVICORN_WORKERS` > 1.
- `backend/app/core/config.py` is the SSOT for backend settings and defaults; a few deployment-level vars
  (`AVATAR_*`, `WEB_CONCURRENCY`) are read by `avatar_store` / `database` or injected by Compose.
- Steam sessions need a domain-scoped `CookieJar`; flat `Cookie` headers break `jwt/refresh` and loop on 302.
- Default proxy policy is `steamcommunity.com` only; the JD Cloud Beijing deployment additionally routes
  `store.steampowered.com` / `login.steampowered.com` through `http://proxy:7890` (see the release runbook).
  Checkout / api / Alipay stay direct.
- `finalizetransaction` is non-idempotent: any unknown result means "verify against the Steam account
  billing history first"; never auto-retry a charge. Default `STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS=1`.
- An order with a persisted `transid` / `purchase_reference` must never auto-purchase again.
- Sandbox Alipay + real delivery is refused at startup unless `STEAM_ALLOW_SANDBOX_REAL_DELIVERY=true`.
- Order, refund and delivery transitions use conditional `UPDATE ... WHERE status=...` plus `rowcount`;
  do not reintroduce check-then-write.
- Persist idempotent keys before external money calls (`transid`, `out_request_no`); refund/fulfillment
  must stay mutually exclusive through `refunding` / lease tokens.
- Secrets: `.env`, `backend/config/ServiceAccount.json`, `.env.jdcloud.local` — never commit or log them.
- 生产 CORS 默认同源：`CORS_ALLOWED_ORIGINS` 留空；扩展来源只能走环境变量，禁止 `*`。
- Alembic baseline is `0001_baseline`; existing DBs without `alembic_version` are stamped, never replay the
  baseline. New schema changes require a reviewed migration revision, not edits to `ensure_schema_updates()`.

## Verification

- Any change: run the unittest command above (includes docs contract, payments and migration regression).
- Static gates: `python -m ruff check backend/app` and
  `python -m vulture backend/app --min-confidence 80` (high-confidence dead code only;
  config in `pyproject.toml`, CI in `.github/workflows/ci.yml`).
- Schema change: edit `backend/app/core/models.py`, then `cd backend && python -m alembic revision --autogenerate -m "..."`;
  review the generated file (SQLite batch mode, partial indexes, defaults) and test `upgrade head` on a temp DB.
  Startup applies `upgrade_database_schema()` automatically.
- API change: `/docs` (OpenAPI) is the contract SSOT; keep `SteamNestFrontEnd` in sync.

## Documentation & comment hygiene

- Code over prose: if a rule can be enforced by ruff / vulture / tests, enforce it there instead of markdown.
- Comments explain **why** — business edge case, external API quirk, concurrency or money invariant — never **what**.
- Completed plans and archived research are deleted, not kept; git history is the archive.
- Update architecture docs only for a verified code or CI change; delete stale statements immediately.
- Keep this file under 100 lines. Prefer links to `docs/` and `design/` over duplicating their content.
