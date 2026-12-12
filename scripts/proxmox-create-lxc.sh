#!/usr/bin/env bash
# Run on a Proxmox node as root. Creates the single HomeBase container.
# Usage: CTID=200 STORAGE=local-lvm DATA_STORAGE=local-lvm IP=192.168.1.50/24 GW=192.168.1.1 ./proxmox-create-lxc.sh
set -euo pipefail

CTID="${CTID:?set CTID, e.g. 200}"
HOSTNAME="${HOSTNAME_CT:-homebase}"
STORAGE="${STORAGE:-local-lvm}"          # root disk
DATA_STORAGE="${DATA_STORAGE:-$STORAGE}"  # /srv/homebase volume
IP="${IP:?set IP in CIDR form, e.g. 192.168.1.50/24}"
GW="${GW:?set GW, e.g. 192.168.1.1}"
BRIDGE="${BRIDGE:-vmbr0}"
CORES="${CORES:-4}"
MEMORY="${MEMORY:-6144}"
ROOT_GB="${ROOT_GB:-40}"
DATA_GB="${DATA_GB:-100}"
TEMPLATE="${TEMPLATE:-}"                  # e.g. local:vztmpl/debian-12-standard_12.7-1_amd64.tar.zst

if [[ -z "$TEMPLATE" ]]; then
  pveam update >/dev/null
  NAME="$(pveam available --section system | awk '/debian-12-standard/ {print $2}' | sort -V | tail -1)"
  [[ -n "$NAME" ]] || { echo "No Debian 12 template found; set TEMPLATE" >&2; exit 1; }
  pveam download local "$NAME"
  TEMPLATE="local:vztmpl/$NAME"
fi

# Unprivileged container; nesting + keyctl are what Docker needs inside LXC.
pct create "$CTID" "$TEMPLATE" \
  --hostname "$HOSTNAME" \
  --cores "$CORES" --memory "$MEMORY" --swap 512 \
  --rootfs "$STORAGE:$ROOT_GB" \
  --mp0 "$DATA_STORAGE:$DATA_GB,mp=/srv/homebase" \
  --net0 "name=eth0,bridge=$BRIDGE,ip=$IP,gw=$GW" \
  --nameserver "${DNS:-1.1.1.1}" \
  --features nesting=1,keyctl=1 \
  --unprivileged 1 \
  --onboot 1 --startup order=1 \
  --ostype debian

pct start "$CTID"
echo "Container $CTID started. Next:"
echo "  pct push $CTID <path>/homebase.tar.gz /root/homebase.tar.gz"
echo "  pct exec $CTID -- bash -c 'mkdir -p /opt && tar -xzf /root/homebase.tar.gz -C /opt && /opt/homebase/scripts/bootstrap.sh'"
