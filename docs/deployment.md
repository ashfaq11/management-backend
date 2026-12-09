# Production checklist

The README's free-hosting recipes get a trial running. For a front desk that relies on it daily:

1. **Use your own domain, not `<ip>.sslip.io`.** Point an `A` record (for example `api.yourspa.example`) at the server and start the box with
   `API_DOMAIN=api.yourspa.example` (see `deploy/aws/bootstrap.sh`) or use `deploy/Caddyfile.example`. Caddy obtains and renews the certificate;
   the API sends `Strict-Transport-Security` when it is reached over HTTPS. In the UI's `vercel.json` change the `/api/:path*` destination to
   `https://api.yourspa.example/api/:path*` (or set `apiBase` in `config.json` and add the site to `SPA_CORS_ORIGINS`).
2. **Keep the API behind the proxy only.** Bind it to `127.0.0.1` (the AWS script already does), open only 80/443 in the firewall, and leave
   `SPA_TRUSTED_PROXIES=1`. If the UI is on Vercel and rewrites `/api`, the proxy sees Vercel's address rather than the visitor's, so per-address
   limits are shared by all users of that deployment; the per-username limit still protects accounts. Point the UI at the API directly
   (`apiBase` + CORS) if you want per-visitor addresses.
3. **Secrets**: set `ADMIN_PASSWORD` / `SUPERADMIN_PASSWORD` to long random values, then remove them from the environment after the first start.
   The per-spa Gemini key is stored in `spa_ai_settings` as text; restrict who can read database backups.
4. **Backups**: `deploy/aws/backup.sh` runs nightly; test `deploy/aws/restore.sh` into a scratch database now and then.
5. **Updates**: Dependabot opens PRs for the pinned dependencies and base image; CI runs the tests against Postgres and `pip-audit`.
