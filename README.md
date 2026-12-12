# HomeBase

One Proxmox container that runs a small core plus installable home-lab modules, behind a
single login (Authentik) with one role set. See the architecture doc for the design.

## What is here

| Path | Purpose |
| --- | --- |
| `docker-compose.yml` | Base stack: socket proxy, Traefik, Authentik (+ PostgreSQL), module manager |
| `core/` | Module manager: manifest parser, compose renderer, Authentik client, CLI, API and the web app (`core/homebase/static`) |
| `modules/` | The catalog: module folders (`module.yaml` + `compose.yaml`): `homebox`, `ntfy`. Installing one copies it to `/srv/homebase/modules`. |
| `install.sh` | Run on the Proxmox node: creates the LXC, installs everything, supports `update` |
| `scripts/bootstrap.sh` | Run in the container: installs Docker, writes `.env`, starts the stack, creates the role groups |

## Install

In the Proxmox node's shell (as root):

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/baelinc/HomeBase/main/install.sh)"
```

A menu offers default or advanced settings. The installer creates one unprivileged LXC
container (Debian 12, nesting and keyctl on, a separate data disk mounted at `/srv/homebase`),
installs Docker and HomeBase inside it, checks that Docker works, creates the role groups in
Authentik, and prints the address, the `akadmin` password and the DNS step. If anything fails
before it finishes, it removes the container it just made (set `HB_KEEP_ON_FAIL=1` to keep it);
the log is `/var/log/homebase-install.log`.

Unattended: `HB_YES=1 HB_DOMAIN=home.lan bash install.sh`. Optional settings: `HB_CTID`,
`HB_HOSTNAME`, `HB_CORES`, `HB_RAM`, `HB_ROOT_GB`, `HB_DATA_GB`, `HB_STORAGE`,
`HB_DATA_STORAGE`, `HB_TMPL_STORAGE`, `HB_BRIDGE`, `HB_IP` (`dhcp` or `10.0.0.5/24` with
`HB_GW`), `HB_VLAN`, `HB_DNS`, `HB_PASSWORD`, `HB_REF` (branch or tag).

Update later (takes a snapshot first):

```bash
bash -c "$(curl -fsSL https://raw.githubusercontent.com/baelinc/HomeBase/main/install.sh)" -- update
```

Then point DNS for `*.<home-domain>` at the container's IP (router, or Pi-hole later).

Manual install inside an existing Debian or Ubuntu host: copy this folder to `/opt/homebase` and
run `scripts/bootstrap.sh`.

Sign in at `https://auth.<domain>/` as `akadmin` (password: `AUTHENTIK_BOOTSTRAP_PASSWORD`
in `.env`), create users, and add them to `homebase-admins`, `homebase-adults`,
`homebase-kids` or `homebase-guests`. The module manager UI is at `https://homebase.<domain>/`
(admins only).

TLS is Traefik's built-in self-signed certificate until you add a certificate resolver
(Let's Encrypt DNS challenge, or your own CA). Browsers will warn until then.

ntfy: after activating, create the first user inside the container:
`docker exec -it homebase-ntfy-ntfy-1 ntfy user add --role=admin <name>`.

## The app

HomeBase is a mobile-first web app that can be installed to a phone's home screen. Everyone
who signs in sees **Apps**: tiles for every module they are allowed to open. Admins also get:

- **Modules**: a panel of switches to turn modules on and off, with live status. Tap a row for
  Open, Restart, Update (pull images), Back up now, logs, backups, and Remove.
- **Add**: install from the catalog, or upload a zip containing `module.yaml` and `compose.yaml`.

Who sees what comes from the Authentik group: `homebase-admins`, `-adults`, `-kids`, `-guests`.
A module's `auth.access` lists the roles that may open it (default: admins and adults).
Uploaded modules run containers on your server, so only install ones you trust. Fonts are
bundled, so the app works without internet access.

## Writing a module

Create `modules/<id>/module.yaml` and `compose.yaml`, then `homebase validate modules/<id>`.

```yaml
id: demo                    # must match the folder name
name: Demo
version: 1.0.0
routes:
  - {host: demo, service: demo, port: 8080}   # demo.<home-domain> -> compose service "demo"
auth:
  mode: oidc                # oidc | forward-auth | native-with-token | none
  access: [admin, adult]    # HomeBase roles allowed in (oidc / forward-auth)
env:                        # applied to the first route's service
  SOME_ISSUER: "{{issuer}}"
secrets: [DB_PASSWORD]      # generated once, available as {{secret.DB_PASSWORD}}
depends_on: []
```

Placeholders: `{{domain}}`, `{{host}}`, `{{data}}`, `{{issuer}}`, `{{oidc.client_id}}`,
`{{oidc.client_secret}}`, `{{secret.NAME}}`. In `compose.yaml` use `${DATA_DIR}` for the
module's data folder. Do not add Traefik labels or networks; the core adds them.

## Development

```bash
cd core && python -m venv .venv && .venv/bin/pip install -e '.[test]' && .venv/bin/pytest
```

## Status: what is and is not verified

- Verified: `install.sh` against stubbed Proxmox commands (happy path, static IP and VLAN, bad inputs, Docker failure cleanup, update) and shellcheck, but **not on a real Proxmox node**; unit tests (29) for manifest validation, rendering, lifecycle, dependencies,
  catalog and zip install (including unsafe archives), maintenance actions, role-based
  visibility, idempotent Authentik calls (against a fake API) and the admin-only web API; the
  app was exercised in a real browser (Chromium) at phone and desktop sizes, light and dark,
  against fake data; `docker compose
  config` accepts the base stack and the rendered Homebox and ntfy overrides.
- **Not verified:** anything against a live Docker daemon, Proxmox or a live Authentik. The
  Authentik API calls (`core/homebase/authentik.py`) were written from documentation and
  must be checked on a real instance; the first thing to try is `homebase init` and
  `activate homebox`.
- Image tags: Authentik uses the tag from its current compose file and Traefik is pinned to
  v3.8 (latest release found: v3.8.2). Homebox (latest release v0.27.1), ntfy (v2.38.4) and the
  socket proxy still use `latest` because I could not confirm their registry tag format; pin
  them to those versions after checking the tag exists on the registry.
- Not built yet: Vaultwarden, Pi-hole and nginx modules, restoring a backup from the app,
  update with rollback, alerts, the Let's Encrypt overlay, ntfy header login. The phone
  install prompt and sign-in redirects behind Authentik have not been tried on a real device.
