#!/usr/bin/env bash
# Run inside the HomeBase container (as root). Installs Docker, writes .env with
# generated secrets, lays out /srv/homebase and starts the base stack.
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT="${HOMEBASE_ROOT:-/srv/homebase}"
cd "$APP_DIR"

if ! command -v docker >/dev/null; then
  apt-get update
  apt-get install -y ca-certificates curl gnupg openssl
  curl -fsSL https://get.docker.com | sh
fi

# Pi-hole (and anything else wanting port 53) needs the host stub resolver off.
if systemctl is-active --quiet systemd-resolved 2>/dev/null; then
  mkdir -p /etc/systemd/resolved.conf.d
  printf '[Resolve]\nDNSStubListener=no\n' > /etc/systemd/resolved.conf.d/homebase.conf
  systemctl restart systemd-resolved
fi

mkdir -p "$ROOT"/{modules,data,secrets,state,backups}
chmod 700 "$ROOT/secrets"
# The bundled modules are the catalog; installing one copies it into $ROOT/modules.
rm -rf "$ROOT/catalog" && cp -r "$APP_DIR/modules" "$ROOT/catalog"

if [[ ! -f .env ]]; then
  DOMAIN="${HOMEBASE_DOMAIN:-}"
  if [[ -z "$DOMAIN" ]]; then
    if [[ -t 0 ]]; then
      read -r -p "Home domain (modules appear at <name>.<domain>) [home.lan]: " DOMAIN
    fi
    DOMAIN="${DOMAIN:-home.lan}"
  fi
  cp .env.example .env
  set_var() { sed -i "s|^$1=.*|$1=$2|" .env; }
  set_var HOME_DOMAIN "$DOMAIN"
  set_var HOMEBASE_ROOT "$ROOT"
  set_var PG_PASS "$(openssl rand -hex 24)"
  set_var AUTHENTIK_SECRET_KEY "$(openssl rand -base64 60 | tr -d '\n')"
  set_var AUTHENTIK_BOOTSTRAP_PASSWORD "$(openssl rand -hex 16)"
  set_var AUTHENTIK_BOOTSTRAP_TOKEN "$(openssl rand -hex 32)"
  chmod 600 .env
  (umask 077; {
    echo "HomeBase"
    echo "  App:               https://homebase.$DOMAIN/"
    echo "  Sign-in (Authentik): https://auth.$DOMAIN/"
    echo "  Username:          akadmin"
    echo "  Password:          $(grep ^AUTHENTIK_BOOTSTRAP_PASSWORD= .env | cut -d= -f2)"
  } > /root/homebase-credentials.txt)
  echo "Credentials saved to /root/homebase-credentials.txt"
fi

docker compose up -d --build

# Authentik needs a few minutes on first start. Keep trying to create the role groups.
echo "Waiting for Authentik to finish its first start (this can take a few minutes)..."
ready=0
for _ in $(seq 1 60); do
  if docker compose exec -T core homebase init >/dev/null 2>&1; then ready=1; break; fi
  sleep 10
done
if [[ $ready -eq 1 ]]; then
  echo "Role groups created."
else
  echo "Authentik is not ready yet. Run later: docker compose exec core homebase init" >&2
fi

DOMAIN_NOW="$(grep ^HOME_DOMAIN= .env | cut -d= -f2)"
echo
echo "HomeBase is up. Point DNS for *.$DOMAIN_NOW at this container's IP, then open"
echo "  https://homebase.$DOMAIN_NOW/"
