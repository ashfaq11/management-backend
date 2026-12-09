# Production checklist

The README's free-hosting recipes get a trial running. For a front desk that relies on it daily:

1. **Use your own domain, not `<ip>.sslip.io`.** Point an `A` record (for example `api.yourspa.example`) at the server and start the box with
   `API_DOMAIN=api.yourspa.example` (see `deploy/aws/bootstrap.sh`) or use `deploy/Caddyfile.example`. Caddy obtains and renews the certificate;
   the API sends `Strict-Transport-Security` when it is reached over HTTPS. In the UI's `vercel.json` change the `/api/:path*` destination to
   `https://api.yourspa.example/api/:path*` (or set `apiBase` in `config.json` and add the site to `MANAGEMENT_CORS_ORIGINS`).
2. **Keep the API behind the proxy only.** Bind it to `127.0.0.1` (the AWS script already does), open only 80/443 in the firewall, and leave
   `MANAGEMENT_TRUSTED_PROXIES=1`. If the UI is on Vercel and rewrites `/api`, the proxy sees Vercel's address rather than the visitor's, so per-address
   limits are shared by all users of that deployment; the per-username limit still protects accounts. Point the UI at the API directly
   (`apiBase` + CORS) if you want per-visitor addresses.
3. **Secrets**: set `ADMIN_PASSWORD` / `SUPERADMIN_PASSWORD` to long random values, then remove them from the environment after the first start.
   The per-management Gemini key is stored in `management_ai_settings` as text; restrict who can read database backups.
4. **Backups**: `deploy/aws/backup.sh` runs nightly; test `deploy/aws/restore.sh` into a scratch database now and then.
5. **Updates**: Dependabot opens PRs for the pinned dependencies and base image; CI runs the tests against Postgres and `pip-audit`.

## Upgrading a server that still uses the old "spa" names

The product, database schema, tables, columns, environment variables and deploy paths were renamed from `spa` to `management`.

- **Database**: nothing to do. On start the API renames the `spa` schema to `management` in place and migration `1001_rename_spa_to_management.sql`
  renames the tables, columns, indexes, constraints, triggers and function bodies. Take a backup first (`deploy/aws/backup.sh`).
- **Environment variables**: `SPA_*` became `MANAGEMENT_*` (`MANAGEMENT_CORS_ORIGINS`, `MANAGEMENT_TRUSTED_PROXIES`, `MANAGEMENT_PG_SCHEMA`,
  `MANAGEMENT_SESSION_IDLE_MINUTES`, `MANAGEMENT_STRICT_MIGRATIONS`, `MANAGEMENT_TZ`, `MANAGEMENT_NAME`). The old names are no longer read: rename them in `/opt/management/env`.
- **API**: routes moved from `/api/spa/*` and `/api/spas` to `/api/management/*` and `/api/managements`, JSON fields `spa_id`/`spa_name` became
  `management_id`/`management_name`, and the header `X-Spa-Id` is now `X-Management-Id`. Deploy the matching UI together with this API.
- **AWS box**: stop the containers, then `mv /opt/spa /opt/management; mv /var/lib/spa /var/lib/management`, recreate the containers
  (`management-api`, `management-pg`, `management-caddy`) and the Docker volume/network names used by `bootstrap.sh`/`update.sh`. The Postgres
  role and database named `spa` on an existing server can stay as they are: only `PG_DSN` references them.
