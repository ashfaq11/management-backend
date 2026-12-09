#!/usr/bin/env bash
# Runs once as root on a fresh Amazon Linux 2023 instance (pass as EC2 user-data).
# Installs Docker, starts Postgres 16 (or uses your own: set PG_DSN), builds the API from GitHub, and puts
# Caddy in front for HTTPS.  Env set by the launcher: REPO_URL, CORS_ORIGINS, MANAGEMENT_NAME, optional PG_DSN.
set -euxo pipefail
dnf install -y docker git
systemctl enable --now docker

mkdir -p /opt/management /var/lib/management/backups
git clone --depth 1 "${REPO_URL:-https://github.com/ashfaq11/management-backend}" /opt/management/src
docker network create management 2>/dev/null || true

# Secrets are generated on the box and never leave it; read them with `sudo cat /opt/management/env`.
if [ ! -f /opt/management/env ]; then
  umask 077
  rand() { head -c 48 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c "$1"; }
  PGPW=$(rand 24)
  cat > /opt/management/env <<EOF
ADMIN_USER=admin
ADMIN_PASSWORD=$(rand 20)
SUPERADMIN_USER=superadmin
SUPERADMIN_PASSWORD=$(rand 20)
MANAGEMENT_NAME=${MANAGEMENT_NAME:-Serenity Management}
MANAGEMENT_CORS_ORIGINS=${CORS_ORIGINS:-http://localhost:4200}
PG_DSN=${PG_DSN:-postgresql://management:${PGPW}@management-pg:5432/management}
EOF
  echo "$PGPW" > /opt/management/pg-password
fi

# Local Postgres, unless an external database was given. Data lives in the docker volume management-pgdata.
if [ -z "${PG_DSN:-}" ]; then
  docker rm -f management-pg 2>/dev/null || true
  docker run -d --name management-pg --network management --restart unless-stopped \
    -e POSTGRES_USER=management -e POSTGRES_DB=management -e POSTGRES_PASSWORD="$(cat /opt/management/pg-password)" \
    -v management-pgdata:/var/lib/postgresql/data postgres:16
  for _ in $(seq 1 30); do docker exec management-pg pg_isready -U management -d management && break; sleep 2; done
fi

docker build -t management-api /opt/management/src
docker rm -f management-api 2>/dev/null || true
# The API applies its own migrations on start (schema "management").
docker run -d --name management-api --network management --restart unless-stopped --env-file /opt/management/env \
  -p 127.0.0.1:8080:8080 management-api

# HTTPS: set API_DOMAIN (e.g. api.example.com, an A record pointing at this box) for a real domain; without it
# <public-ip>.sslip.io resolves to the IP and Caddy gets a free Let's Encrypt cert for it (fine for a trial).
TOKEN=$(curl -sX PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 60')
IP=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/public-ipv4)
mkdir -p /opt/management/caddy
cat > /opt/management/caddy/Caddyfile <<EOF
${API_DOMAIN:-${IP}.sslip.io} {
  encode gzip
  # the API trusts exactly one proxy hop (MANAGEMENT_TRUSTED_PROXIES=1) and reads the client address Caddy appends
  reverse_proxy 127.0.0.1:8080
  header -Server
}
EOF
docker rm -f management-caddy 2>/dev/null || true
docker run -d --name management-caddy --restart unless-stopped --network host \
  -v /opt/management/caddy/Caddyfile:/etc/caddy/Caddyfile:ro -v /opt/management/caddy/data:/data caddy:2

# nightly backup at 02:30
echo "30 2 * * * root /opt/management/src/deploy/aws/backup.sh >> /var/log/management-backup.log 2>&1" > /etc/cron.d/management-backup
echo "API: https://${API_DOMAIN:-${IP}.sslip.io}/api/health" > /opt/management/URL
