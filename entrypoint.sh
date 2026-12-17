#!/bin/bash
set -e

# ── ANSI Colors ──
RST="\033[0m"
DIM="\033[2m"
BOLD="\033[1m"
GREEN="\033[32m"
CYAN="\033[36m"
YELLOW="\033[33m"
RED="\033[31m"
GRAY="\033[38;5;244m"

log()  { echo -e "${DIM}$(date +%H:%M:%S)${RST} ${BOLD}${GREEN}INFO    ${RST} ${GRAY}entrypoint${RST}               $*"; }
warn() { echo -e "${DIM}$(date +%H:%M:%S)${RST} ${BOLD}${YELLOW}WARNING ${RST} ${GRAY}entrypoint${RST}               $*"; }
err()  { echo -e "${DIM}$(date +%H:%M:%S)${RST} ${BOLD}${RED}ERROR   ${RST} ${GRAY}entrypoint${RST}               $*"; }
head() { echo -e "\n${BOLD}${CYAN}━━ $* ━━${RST}"; }

head "NFS-MergerFS Manager - Starting Up"

# ── Detect host iptables backend ──
head "Firewall Backend"
if nsenter -t 1 -m -n -- iptables-nft -S >/dev/null 2>&1; then
    if update-alternatives --set iptables /usr/sbin/iptables-nft 2>/dev/null && \
       update-alternatives --set ip6tables /usr/sbin/ip6tables-nft 2>/dev/null; then
        log "Host uses ${CYAN}nf_tables${RST} — container iptables set to nft ${GREEN}✓${RST}"
    else
        log "Host uses ${CYAN}nf_tables${RST} — nft is already the default ${GREEN}✓${RST}"
    fi
else
    if update-alternatives --set iptables /usr/sbin/iptables-legacy 2>/dev/null && \
       update-alternatives --set ip6tables /usr/sbin/ip6tables-legacy 2>/dev/null; then
        log "Host uses ${CYAN}legacy${RST} iptables — container set to legacy ${GREEN}✓${RST}"
    else
        log "Host uses ${CYAN}legacy${RST} iptables — legacy is already the default ${GREEN}✓${RST}"
    fi
fi

# ── Network Interface & Link Speed ──
head "Network Detection"

is_virtual_iface() {
    case "$1" in
        lo|docker*|br-*|veth*|wg*|virbr*|tun*|tap*|tailscale*|zt*|vnet*|cni*|flannel*|cali*) return 0 ;;
    esac
    return 1
}

# Order: NETWORK_INTERFACE override -> interface routing to the internet ->
# default routes by metric -> first physical NIC that is UP.
detect_interface() {
    local iface dev p
    if [ -n "${NETWORK_INTERFACE:-}" ]; then
        if [ -d "/sys/class/net/$NETWORK_INTERFACE" ]; then
            echo "$NETWORK_INTERFACE"
            return 0
        fi
        warn "NETWORK_INTERFACE=$NETWORK_INTERFACE does not exist — auto-detecting" >&2
    fi

    iface=$(ip -o route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}')
    if [ -n "$iface" ] && ! is_virtual_iface "$iface" && [ -d "/sys/class/net/$iface" ]; then
        echo "$iface"
        return 0
    fi

    while read -r dev; do
        if [ -n "$dev" ] && ! is_virtual_iface "$dev" && [ -d "/sys/class/net/$dev" ]; then
            echo "$dev"
            return 0
        fi
    done < <(ip -4 -o route show default 2>/dev/null | awk '{m=0; d=""; for(i=1;i<=NF;i++){if($i=="dev")d=$(i+1); if($i=="metric")m=$(i+1)} if(d!="") print m, d}' | sort -n | awk '{print $2}')

    for p in /sys/class/net/*; do
        dev=$(basename "$p")
        is_virtual_iface "$dev" && continue
        [ -e "$p/device" ] || continue
        if [ "$(cat "$p/operstate" 2>/dev/null)" = "up" ]; then
            echo "$dev"
            return 0
        fi
    done
    return 1
}

# "10G", "2.5G", "1000" (Mbit/s) -> Mbit/s; prints nothing for auto/invalid
parse_speed_mbps() {
    local v
    v=$(echo "$1" | tr 'A-Z' 'a-z' | tr -d ' ' | sed -E 's/(bps|bit|b)$//')
    if [[ "$v" =~ ^([0-9]+(\.[0-9]+)?)g$ ]]; then
        awk -v n="${BASH_REMATCH[1]}" 'BEGIN{printf "%d", n*1000}'
    elif [[ "$v" =~ ^([0-9]+)m?$ ]]; then
        echo "${BASH_REMATCH[1]}"
    fi
}

IFACE=$(detect_interface) || IFACE=""

SYS_SPEED=""
if [ -n "$IFACE" ] && [ -r "/sys/class/net/$IFACE/speed" ]; then
    SYS_SPEED=$(cat "/sys/class/net/$IFACE/speed" 2>/dev/null || true)
fi
if ! [[ "$SYS_SPEED" =~ ^[0-9]+$ ]] || [ "$SYS_SPEED" -le 0 ]; then
    SYS_SPEED=""
fi

FORCED_SPEED=$(parse_speed_mbps "${NETWORK_SPEED:-auto}")
if [ -n "$FORCED_SPEED" ] && [ "$FORCED_SPEED" -gt 0 ]; then
    LINK_SPEED=$FORCED_SPEED
    SPEED_SRC="NETWORK_SPEED=${NETWORK_SPEED}"
    if [ -n "$SYS_SPEED" ] && [ "$SYS_SPEED" != "$FORCED_SPEED" ]; then
        warn "NETWORK_SPEED=${NETWORK_SPEED} overrides the detected ${SYS_SPEED} Mbit/s on ${IFACE} — set NETWORK_SPEED=auto to use detection"
    fi
else
    if [ -n "${NETWORK_SPEED:-}" ] && [ "${NETWORK_SPEED,,}" != "auto" ]; then
        warn "Invalid NETWORK_SPEED='${NETWORK_SPEED}' — using auto-detection"
    fi
    if [ -n "$SYS_SPEED" ]; then
        LINK_SPEED=$SYS_SPEED
        SPEED_SRC="detected"
    else
        LINK_SPEED=1000
        SPEED_SRC="fallback, link speed not readable"
    fi
fi

if [ -n "$IFACE" ]; then
    log "Primary interface: ${CYAN}$IFACE${RST} — link speed ${CYAN}${LINK_SPEED} Mbit/s${RST} (${SPEED_SRC})"
else
    warn "No active network interface found — assuming ${LINK_SPEED} Mbit/s, skipping NIC tuning"
fi

# ── Kernel Tuning (Socket-Buffer nach Link-Speed) ──
head "Kernel Tuning"

if [ "$LINK_SPEED" -ge 10000 ]; then
    log "Applying kernel parameters for ${CYAN}10 Gbps+${RST} high-throughput streaming..."
    TCP_MAX=134217728
    NET_BUDGET=600
    NET_BUDGET_USECS=8000
    SOMAX=65535
    OPTMEM=262144
else
    log "Applying kernel parameters for ${CYAN}1 Gbps${RST} class network..."
    TCP_MAX=16777216
    NET_BUDGET=300
    NET_BUDGET_USECS=4000
    SOMAX=16384
    OPTMEM=65536
fi

# NFS/SUNRPC Slots (Verhindert RPC-Queue Drops)
modprobe sunrpc 2>/dev/null || true
if [ ! -d /proc/sys/sunrpc ]; then
    warn "sunrpc sysctl tree not available yet — the manager re-applies the RPC slot table at startup"
fi
sysctl -qw sunrpc.tcp_max_slot_table_entries=128 2>/dev/null || true
sysctl -qw sunrpc.tcp_slot_table_entries=128 2>/dev/null || true
sysctl -qw sunrpc.udp_slot_table_entries=128 2>/dev/null || true

# Network buffers
sysctl -qw net.core.rmem_max=$TCP_MAX 2>/dev/null || true
sysctl -qw net.core.wmem_max=$TCP_MAX 2>/dev/null || true
sysctl -qw net.core.rmem_default=262144 2>/dev/null || true
sysctl -qw net.core.wmem_default=262144 2>/dev/null || true
sysctl -qw net.ipv4.tcp_rmem="4096 87380 $TCP_MAX" 2>/dev/null || true
sysctl -qw net.ipv4.tcp_wmem="4096 65536 $TCP_MAX" 2>/dev/null || true

# Queues & Budget
sysctl -qw net.core.somaxconn=$SOMAX 2>/dev/null || true
sysctl -qw net.core.netdev_max_backlog=$SOMAX 2>/dev/null || true
sysctl -qw net.core.netdev_budget=$NET_BUDGET 2>/dev/null || true
sysctl -qw net.core.netdev_budget_usecs=$NET_BUDGET_USECS 2>/dev/null || true
sysctl -qw net.core.optmem_max=$OPTMEM 2>/dev/null || true

# TCP Optimierungen & BBR
sysctl -qw net.core.default_qdisc=fq 2>/dev/null || true
sysctl -qw net.ipv4.tcp_congestion_control=bbr 2>/dev/null || true
sysctl -qw net.ipv4.tcp_window_scaling=1 2>/dev/null || true
sysctl -qw net.ipv4.tcp_timestamps=1 2>/dev/null || true
sysctl -qw net.ipv4.tcp_sack=1 2>/dev/null || true
sysctl -qw net.ipv4.tcp_no_metrics_save=1 2>/dev/null || true
sysctl -qw net.ipv4.tcp_slow_start_after_idle=0 2>/dev/null || true

# Dirty Page Tuning (5/15 gegen I/O Stalls)
sysctl -qw vm.dirty_background_ratio=5 2>/dev/null || true
sysctl -qw vm.dirty_ratio=15 2>/dev/null || true
sysctl -qw vm.vfs_cache_pressure=50 2>/dev/null || true
# Auf ZFS-Hosts hält der ARC viel RAM — swappiness=1 verhindert unnötiges Swapping
if [ -d /sys/module/zfs ]; then
    SWAPPINESS=1
    log "ZFS detected — vm.swappiness=${CYAN}1${RST}"
else
    SWAPPINESS=10
fi
sysctl -qw vm.swappiness=$SWAPPINESS 2>/dev/null || true

# Connection tracking
sysctl -qw net.netfilter.nf_conntrack_max=524288 2>/dev/null || true
sysctl -qw net.netfilter.nf_conntrack_tcp_timeout_established=86400 2>/dev/null || true

log "Kernel parameters applied ${GREEN}✓${RST}"

# ── CPU Load Balancing (RPS/XPS), Qdisc & Ring-Buffer ──
head "CPU Load Balancing"

# CPU bitmask as comma-separated 32-bit hex words, e.g. 24 -> ffffff, 64 -> ffffffff,ffffffff
build_cpu_mask() {
    local n=$1 full rem mask="" i
    full=$((n / 32))
    rem=$((n % 32))
    if [ "$rem" -gt 0 ]; then
        mask=$(printf '%x' $(( (1 << rem) - 1 )))
    fi
    for ((i = 0; i < full; i++)); do
        [ -n "$mask" ] && mask+=","
        mask+="ffffffff"
    done
    echo "$mask"
}

# Returns 0 if fq was applied, 2 if a suitable qdisc (fq/fq_codel/cake) was already there, 1 on failure
apply_fq() {
    local dev=$1 txq
    command -v tc >/dev/null 2>&1 || return 1
    # Never replace fq_codel/cake that was set deliberately (see scripts/tune-nic-eno1.sh)
    if tc qdisc show dev "$dev" 2>/dev/null | grep -Eq 'qdisc (fq|fq_codel|cake) '; then
        return 2
    fi
    txq=$(ls -d /sys/class/net/"$dev"/queues/tx-* 2>/dev/null | wc -l)
    # Multi-queue NICs keep one qdisc per queue (children use default_qdisc=fq)
    if [ "$txq" -gt 1 ]; then
        tc qdisc replace dev "$dev" root mq 2>/dev/null || true
        tc qdisc show dev "$dev" 2>/dev/null | grep -Eq 'qdisc fq ' && return 0
    fi
    tc qdisc replace dev "$dev" root fq 2>/dev/null
}

# Sets RING_MSG. Returns 0 if changed, 2 if already at maximum, 1 on failure, 3 if unsupported
apply_ring_buffers() {
    local dev=$1 out max_rx max_tx cur_rx cur_tx
    local args=()
    command -v ethtool >/dev/null 2>&1 || return 3
    out=$(ethtool -g "$dev" 2>/dev/null) || return 3
    max_rx=$(awk '/^Pre-set maximums:/{f=1;next} /^Current hardware settings:/{f=0} f&&/^RX:/{print $2;exit}' <<<"$out")
    max_tx=$(awk '/^Pre-set maximums:/{f=1;next} /^Current hardware settings:/{f=0} f&&/^TX:/{print $2;exit}' <<<"$out")
    cur_rx=$(awk '/^Current hardware settings:/{f=1;next} f&&/^RX:/{print $2;exit}' <<<"$out")
    cur_tx=$(awk '/^Current hardware settings:/{f=1;next} f&&/^TX:/{print $2;exit}' <<<"$out")

    if [[ "$max_rx" =~ ^[0-9]+$ ]] && [ "$max_rx" -gt 0 ] && [ "$max_rx" != "$cur_rx" ]; then
        args+=(rx "$max_rx")
    fi
    if [[ "$max_tx" =~ ^[0-9]+$ ]] && [ "$max_tx" -gt 0 ] && [ "$max_tx" != "$cur_tx" ]; then
        args+=(tx "$max_tx")
    fi
    [ "${#args[@]}" -eq 0 ] && return 2
    RING_MSG="${args[*]}"
    ethtool -G "$dev" "${args[@]}" >/dev/null 2>&1
}

if [ -n "$IFACE" ]; then
    log "Optimizing ${CYAN}$IFACE${RST} (${LINK_SPEED} Mbit/s)..."
    NCPU=$(nproc --all 2>/dev/null || echo 1)
    if ! [[ "$NCPU" =~ ^[0-9]+$ ]] || [ "$NCPU" -lt 1 ]; then
        NCPU=1
    fi
    MASK=$(build_cpu_mask "$NCPU")

    RPS_TOTAL=0
    RPS_OK=0
    for rx in /sys/class/net/$IFACE/queues/rx-*/rps_cpus; do
        [ -f "$rx" ] || continue
        RPS_TOTAL=$((RPS_TOTAL + 1))
        if echo "$MASK" > "$rx" 2>/dev/null; then RPS_OK=$((RPS_OK + 1)); fi
    done
    XPS_TOTAL=0
    XPS_OK=0
    for tx in /sys/class/net/$IFACE/queues/tx-*/xps_cpus; do
        [ -f "$tx" ] || continue
        XPS_TOTAL=$((XPS_TOTAL + 1))
        if echo "$MASK" > "$tx" 2>/dev/null; then XPS_OK=$((XPS_OK + 1)); fi
    done
    if [ "$RPS_TOTAL" -eq 0 ] && [ "$XPS_TOTAL" -eq 0 ]; then
        warn "$IFACE exposes no RPS/XPS queues — skipped"
    elif [ "$RPS_OK" -eq "$RPS_TOTAL" ] && [ "$XPS_OK" -eq "$XPS_TOTAL" ]; then
        log "RPS ${RPS_OK}/${RPS_TOTAL} · XPS ${XPS_OK}/${XPS_TOTAL} queues set for ${NCPU} CPUs (mask=${CYAN}$MASK${RST}) ${GREEN}✓${RST}"
    else
        warn "RPS ${RPS_OK}/${RPS_TOTAL} · XPS ${XPS_OK}/${XPS_TOTAL} queues set (mask=$MASK) — /sys may be read-only"
    fi

    rc=0; apply_fq "$IFACE" || rc=$?
    case "$rc" in
        0) log "Qdisc on ${CYAN}$IFACE${RST} set to fq ${GREEN}✓${RST}" ;;
        2) log "Qdisc on ${CYAN}$IFACE${RST} already fq/fq_codel/cake — kept ${GREEN}✓${RST}" ;;
        *) warn "Could not set fq qdisc on $IFACE (tc missing or not permitted)" ;;
    esac

    RING_MSG=""
    rc=0; apply_ring_buffers "$IFACE" || rc=$?
    case "$rc" in
        0) log "Ring buffer on ${CYAN}$IFACE${RST} raised (${RING_MSG}) ${GREEN}✓${RST}" ;;
        2) log "Ring buffer on ${CYAN}$IFACE${RST} already at maximum ${GREEN}✓${RST}" ;;
        3) log "Ring buffer tuning not available for $IFACE (ethtool missing or unsupported)" ;;
        *) warn "Could not raise ring buffer on $IFACE" ;;
    esac
else
    warn "No primary network interface found — skipping RPS/XPS, qdisc and ring buffer"
fi

# ── WireGuard VPN ──
head "VPN"
if [ -f /config/wg0.conf ]; then
    log "Starting WireGuard tunnel..."
    mkdir -p /etc/wireguard
    cp /config/wg0.conf /etc/wireguard/wg0.conf
    chmod 600 /etc/wireguard/wg0.conf
    wg-quick up wg0 && log "WireGuard tunnel active ${GREEN}✓${RST}" || err "WireGuard startup failed!"
else
    log "No WireGuard config at /config/wg0.conf — skipping"
fi

# ── NFS Server Subsystem (NUR aktivieren wenn ENABLE_NFS_SERVER=true) ──
if [ "${ENABLE_NFS_SERVER:-false}" = "true" ]; then
    head "NFS Server"
    log "Pinning NFS services to fixed ports..."
    MOUNTD_PORT=32767
    NLOCKMGR_PORT=32768
    STATD_PORT=32769

    mkdir -p /var/lib/nfs/sm /var/lib/nfs/sm.bak /var/run/rpc_pipefs 2>/dev/null || true
    cat > /etc/default/nfs-common 2>/dev/null <<EOF
STATDOPTS="--port $STATD_PORT"
EOF
    echo "options lockd nlm_udpport=$NLOCKMGR_PORT nlm_tcpport=$NLOCKMGR_PORT" > /etc/modprobe.d/lockd.conf 2>/dev/null || true
    sysctl -qw fs.nfs.nlm_tcpport=$NLOCKMGR_PORT 2>/dev/null || true
    sysctl -qw fs.nfs.nlm_udpport=$NLOCKMGR_PORT 2>/dev/null || true

    NFS_THREADS=${NFS_THREADS:-512}
    cat > /etc/default/nfs-kernel-server 2>/dev/null <<EOF
RPCMOUNTDOPTS="--port $MOUNTD_PORT"
RPCNFSDCOUNT=$NFS_THREADS
EOF

    if [ ! -d /proc/fs/nfsd ] || ! mountpoint -q /proc/fs/nfsd 2>/dev/null; then
        modprobe nfsd 2>/dev/null || true
        mkdir -p /proc/fs/nfsd 2>/dev/null || true
        mount -t nfsd nfsd /proc/fs/nfsd 2>/dev/null || true
    fi

    if [ ! -d /var/lib/nfs/rpc_pipefs ] || ! mountpoint -q /var/lib/nfs/rpc_pipefs 2>/dev/null; then
        mkdir -p /var/lib/nfs/rpc_pipefs 2>/dev/null || true
        mount -t rpc_pipefs rpc_pipefs /var/lib/nfs/rpc_pipefs 2>/dev/null || true
    fi
    log "NFS Server Mode aktiv mit ${CYAN}$NFS_THREADS${RST} Threads ${GREEN}✓${RST}"
else
    head "NFS Mode"
    log "Running in ${GREEN}NFS Client Mode${RST} (Kein nfsd Daemon erforderlich) ${GREEN}✓${RST}"
fi

# ── Clean stale mounts & ensure directories ──
for mp in /mnt/storage /mnt/storage2 /mnt/unionfs; do
    if mountpoint -q "$mp" 2>/dev/null; then
        log "Active mountpoint found at ${CYAN}$mp${RST} ${GREEN}✓${RST}"
    elif [ -e "$mp" ] && ! stat "$mp" >/dev/null 2>&1; then
        log "Stale transport at ${CYAN}$mp${RST}, force unmounting..."
        umount -l "$mp" 2>/dev/null || fusermount -u -z "$mp" 2>/dev/null || true
    fi
    mkdir -p "$mp" 2>/dev/null || true
done

# ── Start Application ──
head "Application"
log "Starting NFS-MergerFS Manager API on port ${CYAN}8080${RST}..."
exec uvicorn backend.app.main:app --host 0.0.0.0 --port 8080 --workers 1 --log-level warning