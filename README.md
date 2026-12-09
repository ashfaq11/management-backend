# StudioDesk - backend

FastAPI + PostgreSQL REST service: login, customers, onboarding, appointments, incentive reports and PDF payslips.
The web UI lives in the separate `management-ui` (Angular) repo.

## Run locally
```bash
docker compose up --build            # Postgres 16 + API on http://localhost:8080  (docs at /docs)
# or, with your own Postgres:
pip install -r requirements.txt
PG_DSN=postgresql://management:management@localhost:5432/management ADMIN_PASSWORD='choose-one' SUPERADMIN_PASSWORD='choose-another' python -m app
# tests (each test gets a throw-away schema; without TEST_PG_DSN they are skipped)
TEST_PG_DSN=postgresql://management:management@localhost:5432/management python -m unittest discover -s tests -t .
```

| Env | Default | Meaning |
|---|---|---|
| `PG_DSN` | *(required)* | e.g. `postgresql://management:secret@host:5432/management` |
| `MANAGEMENT_PG_SCHEMA` | `management` | schema that holds every table, so the app can share a database with others |
| `MANAGEMENT_TZ` | `Asia/Kolkata` | the management's time zone: timestamps are shown in it and "this month" follows it |
| `PG_POOL_MAX` | `10` | max pooled connections |
| `ADMIN_USER` / `ADMIN_PASSWORD` | `admin` / *(required on an empty database)* | first management admin, seeded when there are no users; the API will not start on an empty database without it |
| `SUPERADMIN_USER` / `SUPERADMIN_PASSWORD` | `superadmin` / *(optional)* | platform owner (managements, plans, support desk), seeded when no superadmin exists; without a password the API starts and logs a warning instead |
| `MANAGEMENT_NAME` | `Serenity Management` | business name on payslips |
| `MANAGEMENT_CORS_ORIGINS` | `http://localhost:4200` | comma-separated UI origins allowed to call the API |
| `HOST` / `PORT` | `0.0.0.0` / `8080` | listen address |
| `MANAGEMENT_TRUSTED_PROXIES` | `1` | reverse proxies in front of the API that append to `X-Forwarded-For` (Caddy/nginx = `1`; the API exposed directly = `0`). Sign-in throttling and the audit log use the client address this yields, so a forged header cannot dodge them |
| `MANAGEMENT_SESSION_IDLE_MINUTES` | `120` | a session unused for this long is signed out (it also ends 12 h after sign-in) |
| `MANAGEMENT_STRICT_MIGRATIONS` | *(off)* | `1` = refuse to start if an already-applied migration file was edited (otherwise it is logged as a warning) |

## Database
Forward-only migrations in `migrations/NNN_name.sql`, applied automatically (once each, under an advisory lock) when the
API starts, and recorded in `<schema>.schema_migrations`. To change the schema add the next numbered file; never edit an applied one (each file's checksum is recorded, and an edit is
logged on start). Files apply in **numeric** order, so after the legacy `999_ask_ai.sql` the next number is `1001` (`1000_missing_comments.sql` is the last one
used). Two `034_*` files already exist from before this was checked; they were applied in production under those names, so they are
kept, and `tests/test_security.py` allows that one duplicate and no others.

`migrations/001_init.sql`: `users`, `sessions`, `customers`, `therapists`, `services`, `appointments`.
- Money is `NUMERIC(12,2)`, percent `NUMERIC(5,2)`, ids are identity columns, flags are `BOOLEAN`, dates are `DATE`.
- `CHECK` constraints back the API rules (roles, statuses, price >= 0, percent 0-100, duration > 0).
- Usernames and service names are unique **ignoring case**; phone numbers are unique.
- **No double booking is enforced by the database** (`appointments_no_overlap`, an exclusion constraint on the therapist and
  the time range, via `btree_gist`): two simultaneous requests cannot both win, even across several API processes.
  Back-to-back is fine; cancelled and no-show appointments do not block a slot.
- `appointments.start_at` is the management's local wall-clock time; `end_at` is generated from the duration; the price is the amount
  agreed at booking and is never changed by later price edits.
- Onboarding creates the customer and the first appointment in one transaction.

Details: [`docs/schema.md`](docs/schema.md) (every table, column, constraint, index and a relationship diagram - generated from the live
catalog) and [`sql/schema.sql`](sql/schema.sql) (the whole DDL in one file, with descriptions as `COMMENT`s so `psql \d+` shows them).
Both are generated, and `tests/test_schema_files.py` fails if they drift from `migrations/` or if a table/column has no description:
after changing a migration run `python tools/build_schema.py` and `PG_DSN=... python tools/schema_doc.py`.

## Project layout
- `app/main.py`: app factory (bootstrap accounts, middleware, router registration). Endpoints are in `app/routes/<area>.py`, each exposing `build(ctx) -> APIRouter`; shared request models are in `app/schemas.py`.
- `app/security.py` (scrypt hashes), `app/throttle.py` (sign-in rate limits, stored in Postgres), `app/netutil.py` (client address), `app/headers.py` (security headers), `app/migrate.py`.
- Development: `pip install -r requirements-dev.txt`, then `ruff check .` and the unit tests above. Runtime pins are in `requirements.txt`, generated from `requirements.in` with `uv pip compile requirements.in -o requirements.txt --python-version 3.13` (Dependabot proposes updates; CI runs `pip-audit`).

## Roles
- **admin**: everything, incl. therapists/services, reports, payroll and user management (`GET/POST /api/users`, `PUT /api/users/{id}` role/active, `POST /api/users/{id}/password` reset).
- **staff**: customers, onboarding, appointments.

## Rules
- Passwords are hashed with scrypt; an older PBKDF2 hash is upgraded the next time that user signs in. Sign-in is rate limited: 5 wrong passwords for one username from one address lock that pair for 15 minutes (`429` + `Retry-After`), with looser caps per username and per address, and the same for wrong "current password" guesses and public sign-up.
- Opaque bearer token (12 h, stored hashed, revoked on logout, and signed out after `MANAGEMENT_SESSION_IDLE_MINUTES` of inactivity). Users can change their own password (`POST /api/auth/password`); other devices are signed out. Deactivating a user or resetting their password signs them out at once. You cannot deactivate/demote yourself or the last active admin.
- `PUT /api/appointments/{id}` reschedules or changes a booking, only while it is `booked` (completed ones feed payroll). Price: explicit value wins; a changed service takes its list price; otherwise the agreed price is kept. Re-opening a cancelled slot that has since been taken returns 409.
- **Payslip = fixed salary + incentive**; incentive = incentive % x price of the therapist's *completed* appointments in the month (half-open range, management time zone).
- Payslip PDF: `GET /api/payroll/{therapist_id}/{YYYY-MM}/pdf`.

## Free hosting (no card needed for the first two)
UI on **Cloudflare Pages** (see `management-ui`), database on **Neon** (free Postgres), API on **Render** (free web service, `render.yaml`).
1. **Neon**: create a project, copy the *direct* connection string (the host **without** `-pooler`; the pooler cannot hold the
   advisory lock and `search_path` this app uses) ending in `?sslmode=require`. The free database pauses after 5 idle minutes and
   resumes on the next query; the connection pool re-tests connections, so that costs a second, not an error.
2. **Render**: New -> Blueprint -> this repo. Set `PG_DSN` to the Neon string and `MANAGEMENT_CORS_ORIGINS` to the Pages address. The free
   service sleeps after ~15 minutes without traffic and the first request after that takes about a minute - fine for a trial,
   not for a front desk; the paid instance, or the AWS box below, does not sleep.
3. Put the service's `https://<name>.onrender.com/api` into the UI's `config.json` (`apiBase`).
Free-tier limits change; check each provider's pricing page before relying on them.

## Deploy on AWS (one EC2 box, Postgres in Docker)
`deploy/aws/bootstrap.sh` is EC2 user-data for Amazon Linux 2023: it installs Docker, starts Postgres 16 (data in the `management-pgdata`
volume), builds this repo, generates random admin and database passwords into `/opt/management/env` (`sudo cat /opt/management/env`), and
fronts the API with Caddy on `https://<public-ip>.sslip.io` (free Let's Encrypt cert). To use an existing/managed Postgres
(RDS, or another server) pass `PG_DSN` to the bootstrap instead and no local database is started. Open ports 80 and 443 only;
SSH via SSM Session Manager.

- Redeploy: `sudo bash /opt/management/src/deploy/aws/update.sh` (new migrations apply on start)
- Backup: `backup.sh` runs nightly at 02:30 from cron, keeping 14 compressed dumps in `/var/lib/management/backups`
- Restore: `sudo bash deploy/aws/restore.sh <dump.sql.gz>` into a database without the `management` schema. It reinstalls the
  `btree_gist` extension (a schema-only dump omits it - without it the no-double-booking constraint would be lost) and
  aborts and rolls back on any error.
