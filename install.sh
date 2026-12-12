#!/usr/bin/env bash
# HomeBase installer. Run this in the Proxmox node's shell (as root):
#
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/baelinc/HomeBase/main/install.sh)"
#
# It creates one LXC container, installs Docker and HomeBase inside it, and prints
# how to open the app. To update an existing install later:
#
#   bash -c "$(curl -fsSL https://raw.githubusercontent.com/baelinc/HomeBase/main/install.sh)" -- update
#
# Unattended: HB_YES=1 plus any HB_* variable below (HB_DOMAIN, HB_CTID, HB_STORAGE, ...).
set -Eeuo pipefail

REPO="${HB_REPO:-https://github.com/baelinc/HomeBase}"
REF="${HB_REF:-main}"
LOG="/var/log/homebase-install.log"
TITLE="HomeBase"

# ---- output helpers --------------------------------------------------------------
if [[ -t 1 ]]; then
  B=$'\e[1m'; G=$'\e[32m'; R=$'\e[31m'; Y=$'\e[33m'; N=$'\e[0m'
else
  B=""; G=""; R=""; Y=""; N=""
fi
info() { printf '%s•%s %s\n' "$Y" "$N" "$*"; }
ok()   { printf '%s✓%s %s\n' "$G" "$N" "$*"; }
warn() { printf '%s!%s %s\n' "$Y" "$N" "$*" >&2; }
die()  { printf '%s✗ %s%s\n' "$R" "$*" "$N" >&2; exit 1; }

CTID=""; CREATED=0; DONE=0
cleanup() {
  local rc=$?
  if [[ $rc -ne 0 && $CREATED -eq 1 && $DONE -eq 0 ]]; then
    if [[ "${HB_KEEP_ON_FAIL:-0}" == "1" ]]; then
      warn "Install failed. Container $CTID kept for inspection (HB_KEEP_ON_FAIL=1). Log: $LOG"
    else
      warn "Install failed. Removing container $CTID. Log: $LOG"
      pct stop "$CTID" >/dev/null 2>&1 || true
      pct destroy "$CTID" --purge >/dev/null 2>&1 || true
    fi
  fi
  exit $rc
}
trap cleanup EXIT
trap 'exit 130' INT TERM
trap 'die "Stopped (line $LINENO). See $LOG for details."' ERR

: > "$LOG" 2>/dev/null || LOG="/tmp/homebase-install.log"

# ---- checks ------------------------------------------------------------------------
preflight() {
  [[ $EUID -eq 0 ]] || die "Run this as root on the Proxmox node."
  for c in pct pveam pvesm pvesh pveversion; do
    command -v "$c" >/dev/null || die "'$c' not found. Run this on a Proxmox VE node, not inside a container or VM."
  done
  [[ -d /etc/pve ]] || die "This does not look like a Proxmox VE node."
  local major
  major="$(pveversion | sed -n 's#^pve-manager/\([0-9]*\)\..*#\1#p')"
  [[ -n "$major" && "$major" -ge 8 ]] || die "Proxmox VE 8 or newer is required (found: $(pveversion))."
  command -v curl >/dev/null || die "curl is required."
}

# ---- prompts ------------------------------------------------------------------------
INTERACTIVE=1
if [[ "${HB_YES:-0}" == "1" || ! -t 0 || ! -t 1 ]] || ! command -v whiptail >/dev/null; then INTERACTIVE=0; fi

ask() {  # ask VAR "label" "default"
  local var="$1" label="$2" def="$3" val
  if [[ $INTERACTIVE -eq 1 ]]; then
    val="$(whiptail --title "$TITLE" --inputbox "$label" 10 64 "$def" 3>&1 1>&2 2>&3)" || die "Cancelled."
  else
    val="$def"
  fi
  printf -v "$var" '%s' "$val"
}

pick_storage() {  # pick_storage VAR content "label" "preferred"
  local var="$1" content="$2" label="$3" pref="${4:-}" names=() items=() n
  mapfile -t names < <(pvesm status --content "$content" 2>/dev/null | awk 'NR>1 && $3=="active"{print $1}')
  [[ ${#names[@]} -gt 0 ]] || die "No active storage that supports '$content'."
  if [[ -n "$pref" ]]; then
    printf '%s\n' "${names[@]}" | grep -qx "$pref" || die "Storage '$pref' does not support '$content' or is not active."
    printf -v "$var" '%s' "$pref"; return
  fi
  if [[ ${#names[@]} -eq 1 || $INTERACTIVE -eq 0 ]]; then
    printf -v "$var" '%s' "${names[0]}"; return
  fi
  for n in "${names[@]}"; do items+=("$n" ""); done
  local sel
  sel="$(whiptail --title "$TITLE" --menu "$label" 16 64 6 "${items[@]}" 3>&1 1>&2 2>&3)" || die "Cancelled."
  printf -v "$var" '%s' "$sel"
}

valid_num() { [[ "$1" =~ ^[0-9]+$ ]]; }

gather_settings() {
  local mode="default"
  if [[ $INTERACTIVE -eq 1 ]]; then
    mode="$(whiptail --title "$TITLE" --menu "Install HomeBase in a new container.\nChoose how to set it up." 14 64 3 \
      default "Default settings (recommended)" advanced "Advanced settings" 3>&1 1>&2 2>&3)" || die "Cancelled."
  fi

  CTID="${HB_CTID:-$(pvesh get /cluster/nextid)}"
  HOSTNAME_CT="${HB_HOSTNAME:-homebase}"
  CORES="${HB_CORES:-4}"; RAM="${HB_RAM:-6144}"; SWAP="${HB_SWAP:-512}"
  ROOT_GB="${HB_ROOT_GB:-40}"; DATA_GB="${HB_DATA_GB:-100}"
  BRIDGE="${HB_BRIDGE:-vmbr0}"; NETMODE="${HB_IP:-dhcp}"; GW="${HB_GW:-}"
  VLAN="${HB_VLAN:-}"; DNS="${HB_DNS:-}"
  DOMAIN="${HB_DOMAIN:-home.lan}"

  ask DOMAIN "Home domain. Modules will appear at <name>.<domain>, for example homebox.home.lan." "$DOMAIN"

  if [[ "$mode" == "advanced" ]]; then
    ask CTID "Container ID" "$CTID"
    ask HOSTNAME_CT "Container hostname" "$HOSTNAME_CT"
    ask CORES "CPU cores" "$CORES"
    ask RAM "Memory (MB)" "$RAM"
    ask ROOT_GB "System disk (GB)" "$ROOT_GB"
    ask DATA_GB "Data disk for modules and backups (GB)" "$DATA_GB"
    ask BRIDGE "Network bridge" "$BRIDGE"
    ask NETMODE "IP address: dhcp, or a static address like 192.168.1.50/24" "$NETMODE"
    if [[ "$NETMODE" != "dhcp" ]]; then ask GW "Gateway" "$GW"; fi
    ask VLAN "VLAN tag (leave empty for none)" "$VLAN"
    ask DNS "DNS server (leave empty to use the host's)" "$DNS"
  fi

  # validate
  [[ "$DOMAIN" =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ && "$DOMAIN" == *.* ]] || die "Home domain must look like home.lan (lowercase letters, digits, dots, dashes)."
  [[ "$HOSTNAME_CT" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] || die "Invalid hostname."
  for v in CTID CORES RAM SWAP ROOT_GB DATA_GB; do valid_num "${!v}" || die "$v must be a number."; done
  [[ "$CORES" -ge 2 && "$RAM" -ge 2048 && "$ROOT_GB" -ge 16 && "$DATA_GB" -ge 5 ]] || die "Minimum is 2 cores, 2048 MB memory, 16 GB system disk and 5 GB data disk."
  if [[ "$NETMODE" != "dhcp" ]]; then
    [[ "$NETMODE" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+/[0-9]+$ ]] || die "Static address must look like 192.168.1.50/24."
    [[ "$GW" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "A gateway is required for a static address."
  fi
  [[ -z "$VLAN" ]] || valid_num "$VLAN" || die "VLAN must be a number."
  if pct status "$CTID" >/dev/null 2>&1 || qm status "$CTID" >/dev/null 2>&1; then die "ID $CTID is already in use."; fi

  pick_storage STORAGE rootdir "Where should the container's system disk go?" "${HB_STORAGE:-}"
  pick_storage DATA_STORAGE rootdir "Where should the data disk go?" "${HB_DATA_STORAGE:-$STORAGE}"
  pick_storage TMPL_STORAGE vztmpl "Where are container templates stored?" "${HB_TMPL_STORAGE:-}"

  PASSWORD="${HB_PASSWORD:-$(openssl rand -base64 18 | tr -d '/+=' | cut -c1-20)}"
}

# ---- container ----------------------------------------------------------------------
create_container() {
  info "Preparing the Debian template"
  pveam update >>"$LOG" 2>&1 || warn "Could not refresh the template list; using what is available."
  local tmpl
  tmpl="$(pveam available --section system 2>>"$LOG" | awk '/debian-12-standard/{print $2}' | sort -V | tail -1)"
  [[ -n "$tmpl" ]] || die "No Debian 12 template found. Check the node's internet access."
  if ! pveam list "$TMPL_STORAGE" 2>/dev/null | grep -q "$tmpl"; then
    pveam download "$TMPL_STORAGE" "$tmpl" >>"$LOG" 2>&1 || die "Template download failed."
  fi
  ok "Template ready: $tmpl"

  local net="name=eth0,bridge=${BRIDGE},firewall=0"
  if [[ "$NETMODE" == "dhcp" ]]; then net+=",ip=dhcp"; else net+=",ip=${NETMODE},gw=${GW}"; fi
  [[ -z "$VLAN" ]] || net+=",tag=${VLAN}"

  local args=(
    --hostname "$HOSTNAME_CT" --cores "$CORES" --memory "$RAM" --swap "$SWAP"
    --rootfs "${STORAGE}:${ROOT_GB}"
    --mp0 "${DATA_STORAGE}:${DATA_GB},mp=/srv/homebase,backup=1"
    --net0 "$net"
    # Docker inside LXC needs nesting and keyctl
    --features "nesting=1,keyctl=1" --unprivileged 1
    --onboot 1 --startup order=1 --tags homebase --ostype debian
    --password "$PASSWORD"
    --description "HomeBase. Open https://homebase.${DOMAIN}/ after pointing DNS here."
  )
  [[ -z "$DNS" ]] || args+=(--nameserver "$DNS")

  info "Creating container $CTID"
  pct create "$CTID" "${TMPL_STORAGE}:vztmpl/${tmpl}" "${args[@]}" >>"$LOG" 2>&1 || die "Could not create the container."
  CREATED=1
  pct start "$CTID" >>"$LOG" 2>&1 || die "Could not start the container."
  ok "Container $CTID started"

  info "Waiting for the network"
  local ip=""
  for _ in $(seq 1 45); do
    ip="$(pct exec "$CTID" -- sh -c "hostname -I 2>/dev/null | awk '{print \$1}'" 2>/dev/null | tr -d '\r' || true)"
    if [[ -n "$ip" ]] && pct exec "$CTID" -- getent hosts deb.debian.org >/dev/null 2>&1; then break; fi
    ip=""; sleep 2
  done
  [[ -n "$ip" ]] || die "The container has no network or DNS. Check the bridge, VLAN and DNS settings."
  CT_IP="$ip"
  ok "Container IP: $CT_IP"
}

ct() { pct exec "$CTID" -- "$@"; }

step() {  # step "message" cmd...   (runs inside the container, output goes to the log)
  local msg="$1"; shift
  info "$msg"
  if ! ct "$@" >>"$LOG" 2>&1; then
    printf '\n--- last log lines ---\n' >&2; tail -n 15 "$LOG" >&2
    die "Failed: $msg"
  fi
  ok "$msg"
}

provision() {
  step "Installing base packages" bash -c \
    'export DEBIAN_FRONTEND=noninteractive; apt-get update && apt-get install -y ca-certificates curl git openssl'
  step "Installing Docker" bash -c 'curl -fsSL https://get.docker.com | sh'
  info "Checking that Docker works inside the container"
  if ! ct docker run --rm hello-world >>"$LOG" 2>&1; then
    printf '\n--- last log lines ---\n' >&2; tail -n 15 "$LOG" >&2
    die "Docker could not start a test container. On Proxmox this is usually fixed by updating the node (apt update && apt full-upgrade) and rebooting it. Details: $LOG"
  fi
  ok "Docker works"
  step "Downloading HomeBase" git clone --depth 1 --branch "$REF" "$REPO" /opt/homebase
  info "Starting HomeBase. The first start downloads images and can take several minutes"
  if ! ct env "HOMEBASE_DOMAIN=$DOMAIN" bash /opt/homebase/scripts/bootstrap.sh >>"$LOG" 2>&1; then
    printf '\n--- last log lines ---\n' >&2; tail -n 20 "$LOG" >&2
    die "HomeBase setup failed."
  fi
  ok "HomeBase is running"
}

summary() {
  DONE=1
  local pw
  pw="$(ct sh -c "sed -n 's/^  Password: *//p' /root/homebase-credentials.txt" 2>/dev/null | tr -d '\r' || true)"
  cat <<EOF

${B}HomeBase is installed.${N}

  Container:  $CTID ($HOSTNAME_CT) at ${B}$CT_IP${N}
  Open:       https://homebase.${DOMAIN}/
  Sign in:    https://auth.${DOMAIN}/   user ${B}akadmin${N}   password ${B}${pw:-see /root/homebase-credentials.txt in the container}${N}
  Container root password: ${B}$PASSWORD${N}  (or use: pct enter $CTID)

${B}One step left: point DNS at it.${N} Make every name under ${DOMAIN} resolve to $CT_IP.
  Router or Pi-hole (dnsmasq):   address=/${DOMAIN}/${CT_IP}
  Or, on each computer, add to its hosts file:
    $CT_IP  homebase.${DOMAIN} auth.${DOMAIN} homebox.${DOMAIN} ntfy.${DOMAIN}

Browsers will warn about the certificate until you add a real one. That is expected for now.
Then sign in, open ${B}Add${N} in the app to install modules.

Update later:  bash -c "\$(curl -fsSL ${REPO/github.com/raw.githubusercontent.com}/${REF}/install.sh)" -- update
Install log:   $LOG
EOF
}

# ---- update ---------------------------------------------------------------------------
find_homebase_ct() {
  local id found=()
  for id in $(pct list | awk 'NR>1{print $1}'); do
    pct config "$id" 2>/dev/null | grep -q '^tags:.*homebase' && found+=("$id")
  done
  [[ ${#found[@]} -gt 0 ]] || die "No HomeBase container found (looked for the 'homebase' tag). Pass its ID: ... -- update <ID>"
  [[ ${#found[@]} -eq 1 ]] || die "Several HomeBase containers found (${found[*]}). Pass the one to update: ... -- update <ID>"
  echo "${found[0]}"
}

do_update() {
  preflight
  CTID="${1:-$(find_homebase_ct)}"
  pct status "$CTID" 2>/dev/null | grep -q running || die "Container $CTID is not running."
  info "Taking a snapshot of container $CTID first"
  if pct snapshot "$CTID" "pre-update-$(date +%Y%m%d%H%M)" >>"$LOG" 2>&1; then ok "Snapshot taken"
  else warn "Could not snapshot (this storage may not support it). Continuing."; fi
  step "Fetching the latest HomeBase" bash -c 'cd /opt/homebase && git pull --ff-only'
  info "Rebuilding and restarting"
  ct bash /opt/homebase/scripts/bootstrap.sh >>"$LOG" 2>&1 || die "Update failed. See $LOG. Roll back with: pct rollback $CTID <snapshot>"
  ok "HomeBase updated"
}

# ---- main -------------------------------------------------------------------------------
main() {
  if [[ "${1:-}" == "update" ]]; then do_update "${2:-}"; exit 0; fi
  preflight
  printf '%s\n' "${B}HomeBase installer${N}"
  gather_settings
  create_container
  provision
  summary
}

main "$@"
