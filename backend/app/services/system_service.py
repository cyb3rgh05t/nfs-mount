import asyncio
import glob
import os
import re
import subprocess
import logging
import threading
import time

import psutil
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.system_setting import SystemSetting
from ..logging_config import set_log_level
from .cache import cached

logger = logging.getLogger("nfs-manager.service.system")

# Background CPU sampler — updates every 2s, never blocks a request
_cpu_percent: float = 0.0
_cpu_lock = threading.Lock()


def _cpu_sampler() -> None:
    """Background thread that samples CPU usage every 2 seconds."""
    global _cpu_percent
    # Prime the counter (first call always returns 0.0)
    psutil.cpu_percent(interval=None)
    import time

    while True:
        time.sleep(2)
        val = psutil.cpu_percent(interval=None)
        with _cpu_lock:
            _cpu_percent = val


# Start background sampler once on import
_cpu_thread = threading.Thread(target=_cpu_sampler, daemon=True, name="cpu-sampler")
_cpu_thread.start()


def _get_cpu() -> float:
    with _cpu_lock:
        return _cpu_percent


# Filesystem types to exclude from disk stats (network, virtual, pseudo)
_REMOTE_FSTYPES = frozenset(
    {
        "nfs",
        "nfs4",
        "cifs",
        "smb",
        "smbfs",
        "fuse.mergerfs",
        "fuse.sshfs",
        "fuse.rclone",
        "fuse",
        "9p",
        "afs",
        "ncpfs",
        "lustre",
        "glusterfs",
    }
)


async def _run(cmd: list[str], timeout: int = 10) -> subprocess.CompletedProcess:
    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(
            None,
            lambda: subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout
            ),
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            cmd, returncode=127, stdout="", stderr=f"Command not found: {cmd[0]}"
        )


def get_system_stats() -> dict:
    """Get current system resource statistics (cached 5s)."""
    return cached("system_stats", 5.0, _compute_system_stats)


def _compute_system_stats() -> dict:
    """Actually compute system stats."""
    mem = psutil.virtual_memory()

    try:
        load = list(os.getloadavg())  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        cpu = _get_cpu()
        load = [cpu, cpu, cpu]

    disks = []
    for part in psutil.disk_partitions():
        # Skip remote/virtual filesystems
        if part.fstype.lower() in _REMOTE_FSTYPES:
            continue
        try:
            usage = psutil.disk_usage(part.mountpoint)
            disks.append(
                {
                    "device": part.device,
                    "mountpoint": part.mountpoint,
                    "fstype": part.fstype,
                    "total": usage.total,
                    "used": usage.used,
                    "free": usage.free,
                    "percent": usage.percent,
                }
            )
        except PermissionError:
            continue

    net = psutil.net_io_counters()

    return {
        "cpu_percent": _get_cpu(),
        "memory_total": mem.total,
        "memory_used": mem.used,
        "memory_percent": mem.percent,
        "disk_stats": disks,
        "network_io": {
            "bytes_sent": net.bytes_sent,
            "bytes_recv": net.bytes_recv,
            "packets_sent": net.packets_sent,
            "packets_recv": net.packets_recv,
        },
        "load_avg": load,
    }


async def get_vpn_status() -> dict:
    """Get WireGuard VPN status."""
    try:
        result = await _run(["wg", "show", "wg0"])
    except Exception:
        return {
            "active": False,
            "interface": "wg0",
            "peers": [],
            "transfer": {},
        }
    if result.returncode != 0:
        return {
            "active": False,
            "interface": "wg0",
            "peers": [],
            "transfer": {},
        }

    # Parse wg show output
    lines = result.stdout.strip().split("\n")
    peers = []
    transfer = {}
    current_peer = {}

    for line in lines:
        line = line.strip()
        if line.startswith("peer:"):
            if current_peer:
                peers.append(current_peer)
            current_peer = {"public_key": line.split(": ", 1)[1]}
        elif line.startswith("endpoint:"):
            current_peer["endpoint"] = line.split(": ", 1)[1]
        elif line.startswith("transfer:"):
            parts = line.split(": ", 1)[1]
            transfer["raw"] = parts
        elif line.startswith("latest handshake:"):
            current_peer["latest_handshake"] = line.split(": ", 1)[1]

    if current_peer:
        peers.append(current_peer)

    return {
        "active": True,
        "interface": "wg0",
        "peers": peers,
        "transfer": transfer,
    }


def get_kernel_params() -> list[dict]:
    """Read current kernel tuning parameters relevant to NFS."""
    params = [
        "sunrpc.tcp_max_slot_table_entries",
        "sunrpc.udp_slot_table_entries",
        "net.core.rmem_max",
        "net.core.wmem_max",
        "net.core.rmem_default",
        "net.core.wmem_default",
        "net.core.default_qdisc",
        "net.core.netdev_budget",
        "net.core.optmem_max",
        "net.ipv4.tcp_congestion_control",
        "net.ipv4.tcp_rmem",
        "net.ipv4.tcp_wmem",
        "net.netfilter.nf_conntrack_max",
        "net.netfilter.nf_conntrack_tcp_timeout_established",
        "vm.dirty_ratio",
        "vm.dirty_background_ratio",
        "vm.swappiness",
        "vm.vfs_cache_pressure",
    ]
    result = []
    for param in params:
        try:
            val = subprocess.run(
                ["sysctl", "-n", param], capture_output=True, text=True, timeout=5
            )
            result.append({"name": param, "value": val.stdout.strip()})
        except Exception:
            result.append({"name": param, "value": "N/A"})
    return result


async def apply_kernel_tuning(
    params: list[dict], db: AsyncSession | None = None
) -> list[dict]:
    """Apply kernel tuning parameters and optionally save to DB."""
    results = []
    # The sunrpc sysctl tree only exists once the module is loaded
    if any(p["name"].startswith("sunrpc.") for p in params) and not os.path.isdir(
        "/proc/sys/sunrpc"
    ):
        await _run(["modprobe", "sunrpc"], timeout=10)
    additionally_allowed = {
        "fs.file-max",
        "fs.nr_open",
        "net.ipv6.neigh.default.gc_thresh1",
        "net.ipv6.neigh.default.gc_thresh2",
        "net.ipv6.neigh.default.gc_thresh3",
    }
    for p in params:
        name = p["name"]
        value = p["value"]
        # Basic validation – only allow known sysctl paths
        allowed_prefixes = (
            "sunrpc.",
            "net.core.",
            "net.ipv4.",
            "net.netfilter.",
            "vm.",
        )
        if name not in additionally_allowed and not any(
            name.startswith(pfx) for pfx in allowed_prefixes
        ):
            results.append(
                {"name": name, "success": False, "error": "Parameter not allowed"}
            )
            continue

        result = await _run(["sysctl", "-w", f"{name}={value}"])
        success = result.returncode == 0
        results.append(
            {
                "name": name,
                "success": success,
                "error": result.stderr.strip() if not success else None,
            }
        )

        # Save to DB if apply succeeded
        if success and db is not None:
            await _save_setting(db, "kernel", name, value)

    if db is not None:
        await db.commit()
    return results


def get_logs(lines: int = 100, level: str | None = None) -> list[dict]:
    """Read last N lines from the log file with proper parsing."""
    log_file = "/data/logs/nfs-manager.log"
    entries: list[dict] = []
    if not os.path.isfile(log_file):
        return entries

    try:
        with open(log_file, "r") as f:
            all_lines = f.readlines()

        # Parse structured log lines: "2025-04-11 10:30:00 | INFO     | logger.name | message"
        for raw in all_lines:
            raw = raw.strip()
            if not raw:
                continue
            parts = raw.split(" | ", 3)
            if len(parts) >= 4:
                timestamp = parts[0].strip()
                entry_level = parts[1].strip()
                source = parts[2].strip()
                message = parts[3].strip()
            elif len(parts) == 3:
                timestamp = parts[0].strip()
                entry_level = parts[1].strip()
                source = ""
                message = parts[2].strip()
            else:
                timestamp = ""
                entry_level = "INFO"
                source = ""
                message = raw

            if level and entry_level != level.upper():
                continue

            entries.append(
                {
                    "timestamp": timestamp,
                    "level": entry_level,
                    "source": source,
                    "message": message,
                }
            )

        # Return last N entries
        return entries[-lines:]
    except Exception:
        return entries


def count_active_mounts(mount_type: str = "nfs") -> int:
    """Count active mounts of a given type."""
    count = 0
    try:
        with open("/proc/mounts", "r") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                fs_type = parts[2]
                if mount_type == "nfs" and fs_type in ("nfs", "nfs4"):
                    count += 1
                elif mount_type == "mergerfs" and fs_type == "fuse.mergerfs":
                    count += 1
    except Exception:
        pass
    return count


def get_docker_info() -> dict:
    """Get Docker version and container info."""
    info: dict = {
        "docker_version": "N/A",
        "container_id": "N/A",
        "image": "N/A",
        "os": "N/A",
        "arch": "N/A",
        "running_in_docker": False,
    }

    # Check if running inside Docker
    info["running_in_docker"] = os.path.isfile("/.dockerenv") or os.path.isfile(
        "/run/.containerenv"
    )

    # Docker version — try docker CLI, fallback to Docker API via socket
    try:
        result = subprocess.run(
            ["docker", "--version"], capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0:
            info["docker_version"] = result.stdout.strip()
    except Exception:
        # Fallback: read via Docker socket if mounted
        try:
            import urllib.request
            import json as _json

            req = urllib.request.Request("http://localhost/version")
            opener = urllib.request.build_opener(urllib.request.HTTPHandler())
            # Try Unix socket via curl
            r = subprocess.run(
                [
                    "curl",
                    "-s",
                    "--unix-socket",
                    "/var/run/docker.sock",
                    "http://localhost/version",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if r.returncode == 0:
                data = _json.loads(r.stdout)
                info["docker_version"] = f"Docker {data.get('Version', 'N/A')}"
        except Exception:
            pass

    # OS info
    try:
        import platform

        info["os"] = f"{platform.system()} {platform.release()}"
        info["arch"] = platform.machine()
    except Exception:
        pass

    # Container ID — try multiple methods
    # Method 1: /proc/self/cgroup (cgroup v1)
    try:
        with open("/proc/self/cgroup", "r") as f:
            for line in f:
                if "docker" in line or "containerd" in line:
                    parts = line.strip().split("/")
                    if parts:
                        cid = parts[-1][:12]
                        if len(cid) == 12:
                            info["container_id"] = cid
                    break
    except Exception:
        pass

    # Method 2: /proc/self/mountinfo (works with cgroup v2)
    if info["container_id"] == "N/A":
        try:
            with open("/proc/self/mountinfo", "r") as f:
                for line in f:
                    if "/docker/containers/" in line:
                        idx = line.index("/docker/containers/") + len(
                            "/docker/containers/"
                        )
                        cid = line[idx : idx + 12]
                        if len(cid) == 12:
                            info["container_id"] = cid
                        break
        except Exception:
            pass

    # Method 3: HOSTNAME env (Docker sets it to short container ID)
    if info["container_id"] == "N/A":
        try:
            hostname = os.environ.get("HOSTNAME", "")
            if hostname:
                info["container_id"] = hostname[:12]
        except Exception:
            pass

    # Image from env (set in Dockerfile via ENV or docker-compose)
    info["image"] = os.environ.get("DOCKER_IMAGE", "N/A")

    # Fallback: try Docker socket for image name
    if info["image"] == "N/A" and info["container_id"] != "N/A":
        try:
            r = subprocess.run(
                [
                    "curl",
                    "-s",
                    "--unix-socket",
                    "/var/run/docker.sock",
                    f"http://localhost/containers/{info['container_id']}/json",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if r.returncode == 0:
                import json as _json

                data = _json.loads(r.stdout)
                img = data.get("Config", {}).get("Image", "")
                if img:
                    info["image"] = img
        except Exception:
            pass

    return info


def get_nfs_threads() -> dict:
    """Get current NFS server thread count."""
    current = 0
    try:
        with open("/proc/fs/nfsd/threads", "r") as f:
            current = int(f.read().strip())
    except Exception:
        pass
    return {"current": current}


async def set_nfs_threads(count: int) -> dict:
    """Set NFS server thread count at runtime."""
    if count < 1 or count > 4096:
        return {"success": False, "error": "Thread count must be between 1 and 4096"}
    try:
        with open("/proc/fs/nfsd/threads", "w") as f:
            f.write(str(count))
        logger.info(f"NFS threads set to {count}")
        return {"success": True, "threads": count}
    except Exception as e:
        logger.error(f"Failed to set NFS threads: {e}")
        return {"success": False, "error": str(e)}


# ── ZFS Tuning ───────────────────────────────────────────────────────────────

# Parameters exposed in the UI (path under /sys/module/zfs/parameters/)
_ZFS_PARAMS = [
    "zfs_arc_max",
    "zfs_arc_min",
    "zfetch_max_streams",
    "zfetch_max_distance",
    "zfs_vdev_async_read_max_active",
    "zfs_vdev_async_write_max_active",
    "zfs_txg_timeout",
]

# Applied at startup on ZFS hosts unless the user saved a value in the UI.
_ZFS_STREAMING_DEFAULTS: dict[str, str] = {
    "zfetch_max_streams": "64",
    "zfetch_max_distance": "268435456",  # 256 MB
    "zfs_vdev_async_read_max_active": "8",
}

ZFS_PARAMS_DIR = "/sys/module/zfs/parameters"


def is_zfs_available() -> bool:
    return os.path.isdir(ZFS_PARAMS_DIR)


def _env_gb_to_bytes(var: str) -> int | None:
    raw = os.environ.get(var, "").strip()
    if not raw:
        return None
    try:
        gb = float(raw)
        if gb <= 0:
            raise ValueError
        return int(gb * 1024**3)
    except ValueError:
        logger.warning("Ignoring invalid %s=%r (expected a positive number of GB)", var, raw)
        return None


async def apply_zfs_auto_defaults(db: AsyncSession) -> None:
    """Apply streaming-friendly ZFS defaults on hosts with the ZFS module.

    Values saved through the UI always win. zfs_arc_max/min are only touched
    when ZFS_ARC_MAX_GB / ZFS_ARC_MIN_GB are set.
    """
    if not is_zfs_available():
        return

    saved = {p["name"] for p in await load_saved_zfs_params(db)}
    wanted = dict(_ZFS_STREAMING_DEFAULTS)

    arc_max = _env_gb_to_bytes("ZFS_ARC_MAX_GB")
    arc_min = _env_gb_to_bytes("ZFS_ARC_MIN_GB")
    if arc_max and arc_min and arc_min > arc_max:
        logger.warning("ZFS_ARC_MIN_GB is larger than ZFS_ARC_MAX_GB — ignoring ARC min")
        arc_min = None
    # Set max before min so raising both never violates min <= max
    if arc_max:
        wanted["zfs_arc_max"] = str(arc_max)
    if arc_min:
        wanted["zfs_arc_min"] = str(arc_min)

    params = [{"name": n, "value": v} for n, v in wanted.items() if n not in saved]
    if not params:
        return

    results = await apply_zfs_tuning(params, persist=False)
    ok = sum(1 for r in results if r.get("success"))
    logger.info("ZFS streaming defaults: %d/%d applied", ok, len(results))
    for r in results:
        if not r.get("success"):
            logger.warning("ZFS default %s not applied: %s", r["name"], r.get("error"))


def get_zfs_params() -> dict:
    """Read current ZFS module parameters from sysfs."""
    base = ZFS_PARAMS_DIR
    if not os.path.isdir(base):
        return {"available": False, "params": [], "arc_stats": {}}

    params = []
    for name in _ZFS_PARAMS:
        path = os.path.join(base, name)
        try:
            with open(path, "r") as f:
                params.append({"name": name, "value": f.read().strip()})
        except Exception:
            params.append({"name": name, "value": "N/A"})

    # Read ARC stats from /proc/spl/kstat/zfs/arcstats
    arc_stats = {}
    try:
        with open("/proc/spl/kstat/zfs/arcstats", "r") as f:
            for line in f:
                parts = line.strip().split()
                if len(parts) == 3 and parts[0] in (
                    "size",
                    "c_max",
                    "c_min",
                    "hits",
                    "misses",
                ):
                    arc_stats[parts[0]] = int(parts[2])
    except Exception:
        pass

    return {"available": True, "params": params, "arc_stats": arc_stats}


async def apply_zfs_tuning(
    params: list[dict], persist: bool = True, db: AsyncSession | None = None
) -> list[dict]:
    """Apply ZFS tuning parameters and optionally persist to /etc/modprobe.d/zfs.conf."""
    base = ZFS_PARAMS_DIR
    if not os.path.isdir(base):
        return [{"name": "zfs", "success": False, "error": "ZFS module not loaded"}]

    allowed = set(_ZFS_PARAMS)
    results = []

    for p in params:
        name = p["name"]
        value = str(p["value"]).strip()

        if name not in allowed:
            results.append(
                {"name": name, "success": False, "error": "Parameter not allowed"}
            )
            continue

        # Validate: must be a non-negative integer
        try:
            int_val = int(value)
            if int_val < 0:
                raise ValueError
        except (ValueError, TypeError):
            results.append(
                {
                    "name": name,
                    "success": False,
                    "error": "Must be a non-negative integer",
                }
            )
            continue

        path = os.path.join(base, name)
        try:
            with open(path, "w") as f:
                f.write(value)
            results.append({"name": name, "success": True})
            logger.info("ZFS param %s set to %s", name, value)
        except Exception as e:
            results.append({"name": name, "success": False, "error": str(e)})

        # Save to DB
        if db is not None:
            await _save_setting(db, "zfs", name, value)

    if db is not None:
        await db.commit()

    # Persist to /etc/modprobe.d/zfs.conf so values survive reboot
    if persist:
        await _persist_zfs_modprobe(params, allowed)

    return results


async def _persist_zfs_modprobe(params: list[dict], allowed: set[str]):
    """Write ZFS module options to /etc/modprobe.d/zfs.conf."""
    try:
        # Read current values from sysfs (includes just-applied ones)
        base = ZFS_PARAMS_DIR
        current = {}
        for name in _ZFS_PARAMS:
            try:
                with open(os.path.join(base, name), "r") as f:
                    val = f.read().strip()
                    if val and val != "0":
                        current[name] = val
            except Exception:
                pass

        # Build modprobe options line
        if current:
            opts = " ".join(f"{k}={v}" for k, v in current.items())
            content = f"# ZFS tuning — managed by NFS Manager\noptions zfs {opts}\n"
            with open("/etc/modprobe.d/zfs.conf", "w") as f:
                f.write(content)
            logger.info("Persisted ZFS params to /etc/modprobe.d/zfs.conf")

            # Try to update initramfs
            await _run(["update-initramfs", "-u", "-k", "all"], timeout=120)
    except Exception as e:
        logger.warning("Could not persist ZFS modprobe config: %s", e)


async def load_saved_zfs_params(db: AsyncSession) -> list[dict]:
    """Load ZFS params saved in DB."""
    result = await db.execute(
        select(SystemSetting).where(SystemSetting.category == "zfs")
    )
    return [{"name": s.key, "value": s.value} for s in result.scalars().all()]


# ── Persistent Settings helpers ──────────────────────────────────────────────


async def _save_setting(db: AsyncSession, category: str, key: str, value: str):
    """Upsert a single system setting."""
    result = await db.execute(select(SystemSetting).where(SystemSetting.key == key))
    setting = result.scalar_one_or_none()
    if setting:
        setting.value = value
        setting.category = category
    else:
        db.add(SystemSetting(category=category, key=key, value=value))


async def load_saved_kernel_params(db: AsyncSession) -> list[dict]:
    """Load kernel params saved in DB."""
    result = await db.execute(
        select(SystemSetting).where(SystemSetting.category == "kernel")
    )
    return [{"name": s.key, "value": s.value} for s in result.scalars().all()]


# Recommended NFS-tuned kernel defaults. Applied at container startup for any
# parameter the user has NOT explicitly customised through the UI (saved to
# the system_settings table under category="kernel"). Once applied, each
# parameter is persisted to the DB so it appears in the Kernel Tuning page
# and survives subsequent restarts. User customisations always win.
RECOMMENDED_KERNEL_DEFAULTS: list[tuple[str, str]] = [
    ("fs.file-max", "2097152"),
    ("fs.nr_open", "2097152"),
    ("net.core.default_qdisc", "fq"),
    ("net.core.netdev_max_backlog", "65535"),
    ("net.core.rmem_default", "262144"),
    ("net.core.rmem_max", "134217728"),
    ("net.core.somaxconn", "65535"),
    ("net.core.wmem_default", "262144"),
    ("net.core.wmem_max", "134217728"),
    ("net.ipv4.ip_local_port_range", "1024 65000"),
    ("net.ipv4.neigh.default.gc_thresh1", "1024"),
    ("net.ipv4.neigh.default.gc_thresh2", "4096"),
    ("net.ipv4.neigh.default.gc_thresh3", "8192"),
    ("net.ipv4.tcp_congestion_control", "bbr"),
    ("net.ipv4.tcp_fin_timeout", "15"),
    ("net.ipv4.tcp_keepalive_time", "300"),
    ("net.ipv4.tcp_mtu_probing", "1"),
    ("net.ipv4.tcp_rmem", "4096 87380 134217728"),
    ("net.ipv4.tcp_slow_start_after_idle", "0"),
    ("net.ipv4.tcp_timestamps", "1"),
    ("net.ipv4.tcp_window_scaling", "1"),
    ("net.ipv4.tcp_wmem", "4096 65536 134217728"),
    ("net.ipv4.udp_rmem_min", "16384"),
    ("net.ipv4.udp_wmem_min", "16384"),
    ("net.ipv6.neigh.default.gc_thresh1", "1024"),
    ("net.ipv6.neigh.default.gc_thresh2", "4096"),
    ("net.ipv6.neigh.default.gc_thresh3", "8192"),
    ("sunrpc.tcp_max_slot_table_entries", "128"),
    ("sunrpc.tcp_slot_table_entries", "128"),
    ("sunrpc.udp_slot_table_entries", "128"),
    ("vm.dirty_background_ratio", "5"),
    ("vm.dirty_ratio", "15"),
    ("vm.max_map_count", "262144"),
    ("vm.swappiness", "10"),
    ("vm.vfs_cache_pressure", "50"),
]

# Values seeded by earlier versions (always 10G-sized buffers, swappiness 10).
# Only used to recognise untouched defaults during the one-time migration.
_LEGACY_SEEDED_DEFAULTS: dict[str, str] = {
    "net.core.rmem_max": "134217728",
    "net.core.wmem_max": "134217728",
    "net.ipv4.tcp_rmem": "4096 87380 134217728",
    "net.ipv4.tcp_wmem": "4096 65536 134217728",
    "net.core.somaxconn": "65535",
    "net.core.netdev_max_backlog": "65535",
    "vm.swappiness": "10",
}

HIGH_SPEED_MBPS = 10000


def _parse_speed_mbps(value: str) -> int | None:
    """Parse NETWORK_SPEED ('10G', '2.5G', '1000', 'auto') into Mbit/s."""
    v = re.sub(r"(bps|bit|b)$", "", value.strip().lower().replace(" ", ""))
    if v in ("", "auto"):
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([gm]?)", v)
    if not m:
        logger.warning("Ignoring invalid NETWORK_SPEED=%r", value)
        return None
    mbps = float(m.group(1)) * (1000 if m.group(2) == "g" else 1)
    return int(mbps) if mbps > 0 else None


def get_network_profile() -> dict:
    """Link speed of the primary NIC. `source` is env, sysfs or fallback."""
    iface = _detect_primary_interface()
    forced = _parse_speed_mbps(os.environ.get("NETWORK_SPEED", ""))
    if forced:
        return {"interface": iface, "speed_mbps": forced, "source": "env"}
    if iface:
        try:
            with open(f"/sys/class/net/{iface}/speed") as f:
                speed = int(f.read().strip())
            if speed > 0:
                return {"interface": iface, "speed_mbps": speed, "source": "sysfs"}
        except (OSError, ValueError):
            pass
    return {"interface": iface, "speed_mbps": 1000, "source": "fallback"}


def get_recommended_kernel_defaults() -> list[tuple[str, str]]:
    """Recommended defaults adapted to link speed and ZFS presence."""
    high = get_network_profile()["speed_mbps"] >= HIGH_SPEED_MBPS
    tcp_max = "134217728" if high else "16777216"
    backlog = "65535" if high else "16384"
    overrides = {
        "net.core.rmem_max": tcp_max,
        "net.core.wmem_max": tcp_max,
        "net.ipv4.tcp_rmem": f"4096 87380 {tcp_max}",
        "net.ipv4.tcp_wmem": f"4096 65536 {tcp_max}",
        "net.core.somaxconn": backlog,
        "net.core.netdev_max_backlog": backlog,
        "vm.swappiness": "1" if is_zfs_available() else "10",
    }
    return [(n, overrides.get(n, v)) for n, v in RECOMMENDED_KERNEL_DEFAULTS]


async def _migration_done(db: AsyncSession, name: str) -> bool:
    result = await db.execute(
        select(SystemSetting).where(SystemSetting.key == f"migration.{name}")
    )
    return result.scalar_one_or_none() is not None


async def _mark_migration(db: AsyncSession, name: str) -> None:
    await _save_setting(db, "migrations", f"migration.{name}", "done")


async def migrate_legacy_defaults(db: AsyncSession) -> None:
    """One-time upgrade of defaults seeded by older versions.

    Only values that still equal the old seeded default are rewritten; anything
    the user changed is left untouched. Each step runs once.
    """
    try:
        profile = get_network_profile()
        saved = {s["name"]: s["value"] for s in await load_saved_kernel_params(db)}
        recommended = dict(get_recommended_kernel_defaults())

        def _rewrite(names: list[str]) -> list[str]:
            changed = []
            for name in names:
                legacy = _LEGACY_SEEDED_DEFAULTS[name]
                current = " ".join(saved.get(name, "").split())
                new = recommended[name]
                if current == legacy and new != legacy:
                    saved[name] = new
                    changed.append(name)
            return changed

        steps = [
            (
                "socket_buffers_by_link_speed",
                [n for n in _LEGACY_SEEDED_DEFAULTS if n != "vm.swappiness"],
                # An unknown link speed must never shrink buffers
                profile["source"] != "fallback",
            ),
            ("swappiness_zfs", ["vm.swappiness"], is_zfs_available()),
        ]
        for name, keys, applicable in steps:
            if not applicable or await _migration_done(db, name):
                continue
            for key in _rewrite(keys):
                await _save_setting(db, "kernel", key, saved[key])
                logger.info("Migrated kernel default %s -> %s", key, saved[key])
            await _mark_migration(db, name)

        if not await _migration_done(db, "mergerfs_no_direct_io"):
            from sqlalchemy import update

            from ..config import (
                DEFAULT_MERGERFS_OPTIONS,
                LEGACY_MERGERFS_OPTIONS,
            )
            from ..models.mergerfs_config import MergerFSConfig

            res = await db.execute(
                update(MergerFSConfig)
                .where(MergerFSConfig.options == LEGACY_MERGERFS_OPTIONS)
                .values(options=DEFAULT_MERGERFS_OPTIONS)
            )
            if res.rowcount:
                logger.info(
                    "Migrated %d MergerFS config(s): removed direct_io from "
                    "untouched default options (applies on next mount)",
                    res.rowcount,
                )
            await _mark_migration(db, "mergerfs_no_direct_io")

        await db.commit()
    except Exception:
        await db.rollback()
        logger.exception("Legacy default migration failed (continuing)")


async def apply_recommended_kernel_defaults(db: AsyncSession) -> dict:
    """Apply recommended NFS-tuned kernel defaults for parameters the user
    has not customised yet. Persists applied values so they show up in the
    Kernel Tuning UI and survive restarts.
    """
    saved = await load_saved_kernel_params(db)
    saved_keys = {s["name"] for s in saved}
    recommended = get_recommended_kernel_defaults()

    missing = [
        {"name": n, "value": v} for n, v in recommended if n not in saved_keys
    ]
    if not missing:
        return {
            "applied": 0,
            "skipped": len(recommended),
            "failed": 0,
        }

    logger.info(
        "Applying %d recommended kernel defaults (user customisations preserved)",
        len(missing),
    )
    results = await apply_kernel_tuning(missing, db=db)
    ok = sum(1 for r in results if r["success"])
    fail = sum(1 for r in results if not r["success"])
    if fail:
        # Some params may need a privileged container (cap_sys_admin) or a
        # kernel module (e.g. tcp_bbr, sunrpc). Surface the count but don't
        # fail startup — they appear as N/A in the UI for the user to fix.
        logger.info(
            "Recommended kernel defaults: %d applied, %d failed "
            "(check container privileges / kernel modules)",
            ok,
            fail,
        )
        for r in results:
            if not r["success"]:
                logger.warning(
                    "Recommended kernel default %s failed: %s",
                    r["name"],
                    r.get("error") or "unknown error",
                )
    else:
        logger.info("Recommended kernel defaults: all %d applied", ok)
    return {
        "applied": ok,
        "skipped": len(saved_keys),
        "failed": fail,
    }


async def load_saved_rpsxps(db: AsyncSession) -> dict:
    """Load RPS/XPS settings saved in DB."""
    result = await db.execute(
        select(SystemSetting).where(SystemSetting.category == "rpsxps")
    )
    return {s.key: s.value for s in result.scalars().all()}


# ── Application Settings (log level, timezone) ──────────────────────────────

VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")
VALID_TIMEZONES_COMMON = [
    "UTC",
    "Europe/Berlin",
    "Europe/London",
    "Europe/Paris",
    "Europe/Amsterdam",
    "Europe/Zurich",
    "Europe/Vienna",
    "Europe/Rome",
    "Europe/Madrid",
    "Europe/Warsaw",
    "Europe/Prague",
    "Europe/Stockholm",
    "Europe/Helsinki",
    "Europe/Moscow",
    "Europe/Istanbul",
    "US/Eastern",
    "US/Central",
    "US/Mountain",
    "US/Pacific",
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "America/Toronto",
    "America/Sao_Paulo",
    "Asia/Tokyo",
    "Asia/Shanghai",
    "Asia/Kolkata",
    "Asia/Singapore",
    "Asia/Dubai",
    "Asia/Seoul",
    "Asia/Hong_Kong",
    "Australia/Sydney",
    "Australia/Melbourne",
    "Pacific/Auckland",
]


async def get_app_settings(db: AsyncSession) -> dict:
    """Get application settings (from DB, falling back to env/defaults)."""
    result = await db.execute(
        select(SystemSetting).where(SystemSetting.category == "app")
    )
    saved = {s.key: s.value for s in result.scalars().all()}

    return {
        "log_level": saved.get(
            "log_level", os.environ.get("LOG_LEVEL", "INFO")
        ).upper(),
        "timezone": saved.get("timezone", os.environ.get("TZ", "UTC")),
        "valid_log_levels": list(VALID_LOG_LEVELS),
        "valid_timezones": VALID_TIMEZONES_COMMON,
    }


async def update_app_settings(data: dict, db: AsyncSession) -> dict:
    """Update application settings (log level, timezone)."""
    results = {}

    # Log level
    if "log_level" in data:
        level = data["log_level"].upper()
        if level not in VALID_LOG_LEVELS:
            return {"success": False, "error": f"Invalid log level: {level}"}
        set_log_level(level)
        await _save_setting(db, "app", "log_level", level)
        await db.commit()
        results["log_level"] = level
        logger.info("Log level changed to %s", level)

    # Timezone
    if "timezone" in data:
        tz = data["timezone"]
        # Validate by checking if the timezone file exists
        if tz != "UTC" and not os.path.isfile(f"/usr/share/zoneinfo/{tz}"):
            return {"success": False, "error": f"Invalid timezone: {tz}"}
        os.environ["TZ"] = tz
        try:
            time.tzset()  # type: ignore[attr-defined]
        except AttributeError:
            pass  # Windows doesn't have tzset
        await _save_setting(db, "app", "timezone", tz)
        await db.commit()
        results["timezone"] = tz
        logger.info("Timezone changed to %s", tz)

    return {"success": True, **results}


async def apply_saved_app_settings(db: AsyncSession):
    """Apply saved app settings at startup (log level, timezone)."""
    result = await db.execute(
        select(SystemSetting).where(SystemSetting.category == "app")
    )
    saved = {s.key: s.value for s in result.scalars().all()}

    if "log_level" in saved:
        set_log_level(saved["log_level"])
        logger.info("Restored log level: %s", saved["log_level"])

    if "timezone" in saved:
        os.environ["TZ"] = saved["timezone"]
        try:
            time.tzset()  # type: ignore[attr-defined]
        except AttributeError:
            pass
        logger.info("Restored timezone: %s", saved["timezone"])


async def auto_apply_saved_settings(db: AsyncSession):
    """Apply all saved kernel + RPS/XPS + app settings (called at startup)."""
    # App settings (log level, timezone) — apply first
    await apply_saved_app_settings(db)

    # Upgrade untouched defaults from older versions before anything is applied
    await migrate_legacy_defaults(db)

    # Kernel params
    saved = await load_saved_kernel_params(db)
    if saved:
        logger.info("Auto-applying %d saved kernel parameters...", len(saved))
        results = await apply_kernel_tuning(saved)
        ok = sum(1 for r in results if r["success"])
        fail = sum(1 for r in results if not r["success"])
        logger.info("Kernel params: %d applied, %d failed", ok, fail)

    # Fill in any recommended NFS defaults the user hasn't customised yet.
    # On a fresh install this seeds the full optimal tuning profile.
    await apply_recommended_kernel_defaults(db)

    # RPS/XPS
    rpsxps = await load_saved_rpsxps(db)
    if rpsxps:
        logger.info("Auto-applying saved RPS/XPS settings...")
        rps_result = await apply_rps_xps(rpsxps)
        if rps_result.get("success"):
            logger.info("RPS/XPS settings applied successfully")
        else:
            logger.warning("RPS/XPS apply: %s", rps_result.get("error", "unknown"))

    # ZFS tuning: streaming defaults first, then values saved in the UI win
    try:
        await apply_zfs_auto_defaults(db)
    except Exception:
        logger.exception("ZFS auto defaults failed (continuing)")
    zfs_saved = await load_saved_zfs_params(db)
    if zfs_saved:
        logger.info("Auto-applying %d saved ZFS parameters...", len(zfs_saved))
        zfs_results = await apply_zfs_tuning(zfs_saved, persist=False)
        ok = sum(1 for r in zfs_results if r.get("success"))
        fail = sum(1 for r in zfs_results if not r.get("success"))
        logger.info("ZFS params: %d applied, %d failed", ok, fail)


# ── RPS/XPS CPU Load Balancing ───────────────────────────────────────────────


_VIRTUAL_IFACE_PREFIXES = (
    "lo",
    "docker",
    "br-",
    "veth",
    "wg",
    "virbr",
    "tun",
    "tap",
    "tailscale",
    "zt",
    "vnet",
    "cni",
    "flannel",
    "cali",
)


def _is_virtual_interface(name: str) -> bool:
    return name.startswith(_VIRTUAL_IFACE_PREFIXES)


def _detect_primary_interface() -> str | None:
    """Detect the primary NIC.

    Order: NETWORK_INTERFACE override, lowest-metric non-virtual default route,
    first physical NIC that is up. Mirrors the selection in entrypoint.sh.
    """
    override = os.environ.get("NETWORK_INTERFACE", "").strip()
    if override and os.path.isdir(f"/sys/class/net/{override}"):
        return override

    try:
        routes: list[tuple[int, str]] = []
        with open("/proc/net/route") as f:
            next(f, None)
            for line in f:
                cols = line.split()
                if len(cols) < 11 or cols[1] != "00000000":
                    continue
                if not int(cols[3], 16) & 0x1:  # RTF_UP
                    continue
                routes.append((int(cols[6]), cols[0]))
        for _, name in sorted(routes):
            if not _is_virtual_interface(name) and os.path.isdir(
                f"/sys/class/net/{name}"
            ):
                return name
    except Exception:
        pass

    try:
        for name in sorted(os.listdir("/sys/class/net")):
            base = f"/sys/class/net/{name}"
            if _is_virtual_interface(name) or not os.path.exists(f"{base}/device"):
                continue
            with open(f"{base}/operstate") as f:
                if f.read().strip() == "up":
                    return name
    except Exception:
        pass
    return None


def get_rps_xps_info() -> dict:
    """Read current RPS/XPS settings from sysfs."""
    iface = _detect_primary_interface()
    if not iface:
        return {
            "interface": None,
            "cpu_count": os.cpu_count() or 1,
            "rps_cpus": "N/A",
            "xps_cpus": "N/A",
            "mtu": "N/A",
        }

    cpu_count = os.cpu_count() or 1

    # Read RPS mask from first rx queue
    rps_cpus = "N/A"
    rps_files = sorted(glob.glob(f"/sys/class/net/{iface}/queues/rx-*/rps_cpus"))
    if rps_files:
        try:
            with open(rps_files[0]) as f:
                rps_cpus = f.read().strip()
        except Exception:
            pass

    # Read XPS mask from first tx queue
    xps_cpus = "N/A"
    xps_files = sorted(glob.glob(f"/sys/class/net/{iface}/queues/tx-*/xps_cpus"))
    if xps_files:
        try:
            with open(xps_files[0]) as f:
                xps_cpus = f.read().strip()
        except Exception:
            pass

    # Read MTU
    mtu = "N/A"
    try:
        with open(f"/sys/class/net/{iface}/mtu") as f:
            mtu = f.read().strip()
    except Exception:
        pass

    return {
        "interface": iface,
        "cpu_count": cpu_count,
        "rps_cpus": rps_cpus,
        "xps_cpus": xps_cpus,
        "mtu": mtu,
    }


async def apply_rps_xps(settings: dict, db: AsyncSession | None = None) -> dict:
    """Apply RPS/XPS settings. settings keys: rps_cpus, xps_cpus, mtu."""
    iface = _detect_primary_interface()
    if not iface:
        return {"success": False, "error": "No primary network interface found"}

    errors = []

    # Apply RPS
    rps_mask = settings.get("rps_cpus")
    if rps_mask:
        rps_files = glob.glob(f"/sys/class/net/{iface}/queues/rx-*/rps_cpus")
        for path in rps_files:
            try:
                with open(path, "w") as f:
                    f.write(rps_mask)
            except Exception as e:
                errors.append(f"RPS {path}: {e}")

    # Apply XPS
    xps_mask = settings.get("xps_cpus")
    if xps_mask and xps_mask != "N/A":
        tx_dirs = glob.glob(f"/sys/class/net/{iface}/queues/tx-*")
        for tx_dir in tx_dirs:
            path = os.path.join(tx_dir, "xps_cpus")
            if not os.path.exists(path):
                continue
            try:
                with open(path, "w") as f:
                    f.write(xps_mask)
            except Exception as e:
                errors.append(f"XPS {path}: {e}")

    # Apply MTU
    mtu = settings.get("mtu")
    if mtu:
        result = await _run(["ip", "link", "set", "dev", iface, "mtu", str(mtu)])
        if result.returncode != 0:
            errors.append(f"MTU: {result.stderr.strip()}")

    # Save to DB
    if db is not None:
        for key in ("rps_cpus", "xps_cpus", "mtu"):
            val = settings.get(key)
            if val:
                await _save_setting(db, "rpsxps", key, str(val))
        await db.commit()

    if errors:
        return {"success": False, "error": "; ".join(errors)}
    return {"success": True}


async def get_diagnostics() -> dict:
    """Collect full performance diagnostics for NFS, MergerFS, kernel params."""
    diag = {
        "nfs_mounts": [],
        "mergerfs_mounts": [],
        "nfs_exports": [],
        "nfs_threads": None,
        "read_ahead": [],
        "kernel_params": {},
        "rps_xps": {},
        "nfs_connections": 0,
    }

    # NFS Mounts with options
    r = await _run(["mount", "-t", "nfs,nfs4"])
    if r.returncode == 0 and r.stdout.strip():
        for line in r.stdout.strip().split("\n"):
            if not line:
                continue
            parts = line.split()
            if len(parts) >= 6:
                opts = line.split("(")[-1].rstrip(")") if "(" in line else ""
                opts_list = opts.split(",")
                entry = {
                    "device": parts[0],
                    "mount_point": parts[2],
                    "options": opts,
                    "checks": {
                        "nconnect": "nconnect=" in opts,
                        "rsize": "rsize=" in opts,
                        "wsize": "wsize=" in opts,
                        "async": "sync" not in opts_list,
                        "noatime": "noatime" in opts,
                    },
                }
                diag["nfs_mounts"].append(entry)

    # MergerFS mounts
    # Collect mergerfs process command lines from /proc for accurate option detection
    mergerfs_cmdlines = {}
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                cmdline_path = f"/proc/{pid}/cmdline"
                with open(cmdline_path, "rb") as f:
                    raw = f.read()
                args = raw.decode("utf-8", errors="replace").split("\x00")
                if not any("mergerfs" in a for a in args[:2]):
                    continue
                opt_str = ""
                mp = ""
                for i, a in enumerate(args):
                    if a == "-o" and i + 1 < len(args):
                        opt_str = args[i + 1]
                    elif (
                        a.startswith("/") and ":" not in a and not a.startswith("/proc")
                    ):
                        mp = a
                if mp and opt_str:
                    mergerfs_cmdlines[mp] = opt_str
            except (OSError, PermissionError):
                continue
    except OSError:
        pass

    # Also check DB for configured options as cross-reference
    mergerfs_db_opts = {}
    try:
        from ..database import async_session as _async_session
        from ..models.mergerfs_config import MergerFSConfig
        from sqlalchemy import select as _select

        async with _async_session() as _db:
            res = await _db.execute(_select(MergerFSConfig))
            for cfg in res.scalars().all():
                mergerfs_db_opts[cfg.mount_point] = cfg.options or ""
    except Exception:
        pass

    r = await _run(["mount", "-t", "fuse.mergerfs"])
    if r.returncode == 0 and r.stdout.strip():
        for line in r.stdout.strip().split("\n"):
            if not line:
                continue
            parts = line.split()
            if len(parts) >= 6:
                opts = line.split("(")[-1].rstrip(")") if "(" in line else ""
                mount_point = parts[2]
                # Priority: /proc cmdline > xattr > DB config > mount output
                source_used = "mount"
                full_opts = mergerfs_cmdlines.get(mount_point, "")
                if full_opts:
                    source_used = "proc_cmdline"
                else:
                    try:
                        raw = os.getxattr(mount_point, "user.mergerfs.options")  # type: ignore[attr-defined]
                        full_opts = raw.decode("utf-8", errors="replace")
                        source_used = "xattr"
                    except (OSError, AttributeError) as xe:
                        db_opts = mergerfs_db_opts.get(mount_point, "")
                        if db_opts:
                            full_opts = db_opts
                            source_used = "database"
                        else:
                            full_opts = opts
                entry = {
                    "device": parts[0],
                    "mount_point": mount_point,
                    "options": opts,
                    "full_options": full_opts,
                    "options_source": source_used,
                    "checks": {
                        "kernel_cache": "kernel_cache" in full_opts,
                        "splice_move": "splice_move" in full_opts,
                        "splice_read": "splice_read" in full_opts,
                        "dropcacheonclose": "dropcacheonclose" in full_opts,
                        "direct_io": "direct_io" in full_opts,
                    },
                }
                diag["mergerfs_mounts"].append(entry)

    # NFS exports
    try:
        cmd = ["exportfs", "-v"]
        if os.path.isfile("/proc/1/root/etc/exports"):
            cmd = ["nsenter", "-t", "1", "-m", "-p", "-n", "-i", "--", "exportfs", "-v"]
        r = await _run(cmd, timeout=15)
        if r.returncode == 0 and r.stdout.strip():
            lines = []
            for raw in r.stdout.strip().split("\n"):
                if not raw.strip():
                    continue
                if raw[0] in (" ", "\t") and lines:
                    lines[-1] += " " + raw.strip()
                else:
                    lines.append(raw.strip())
            for line in lines:
                has_async = "async" in line
                diag["nfs_exports"].append({"line": line, "async": has_async})
    except Exception:
        pass

    # NFS threads
    try:
        with open("/proc/fs/nfsd/threads") as f:
            diag["nfs_threads"] = int(f.read().strip())
    except Exception:
        pass

    # Read-ahead for NFS BDIs
    try:
        for bdi in os.listdir("/sys/class/bdi"):
            ra_path = f"/sys/class/bdi/{bdi}/read_ahead_kb"
            if os.path.isfile(ra_path) and bdi.startswith("0:"):
                with open(ra_path) as f:
                    val = int(f.read().strip())
                diag["read_ahead"].append(
                    {"device": bdi, "read_ahead_kb": val, "ok": val >= 16384}
                )
    except Exception:
        pass

    # Kernel params (thresholds follow the detected link speed)
    high_speed = get_network_profile()["speed_mbps"] >= HIGH_SPEED_MBPS
    buf_min = 134217728 if high_speed else 16777216
    params = {
        "sunrpc.tcp_max_slot_table_entries": {"min": 128},
        "net.core.rmem_max": {"min": buf_min},
        "net.core.wmem_max": {"min": buf_min},
        "net.ipv4.tcp_congestion_control": {"expected": "bbr"},
        "net.core.default_qdisc": {"expected": "fq"},
        "vm.dirty_ratio": {"min": 5},
        "vm.dirty_background_ratio": {"min": 3},
        "net.core.netdev_budget": {"min": 300},
        "net.core.optmem_max": {"min": 262144 if high_speed else 65536},
    }
    for param, check in params.items():
        try:
            r = await _run(["sysctl", "-n", param], timeout=3)
            val = r.stdout.strip() if r.returncode == 0 else None
            ok = False
            if val is not None:
                if "expected" in check:
                    ok = val == check["expected"]
                elif "min" in check:
                    try:
                        ok = int(val) >= check["min"]
                    except ValueError:
                        ok = False
            diag["kernel_params"][param] = {"value": val, "ok": ok}
        except Exception:
            diag["kernel_params"][param] = {"value": None, "ok": False}

    # RPS/XPS
    try:
        eth = _detect_primary_interface()
        if eth:
            diag["rps_xps"]["interface"] = eth
            rps_path = f"/sys/class/net/{eth}/queues/rx-0/rps_cpus"
            xps_path = f"/sys/class/net/{eth}/queues/tx-0/xps_cpus"
            if os.path.isfile(rps_path):
                with open(rps_path) as f:
                    rps = f.read().strip()
                diag["rps_xps"]["rps"] = rps
                diag["rps_xps"]["rps_ok"] = rps not in (
                    "0",
                    "00000000",
                    "00000000,00000000",
                )
            else:
                diag["rps_xps"]["rps"] = None
                diag["rps_xps"]["rps_ok"] = None
            if os.path.isfile(xps_path):
                with open(xps_path) as f:
                    xps = f.read().strip()
                diag["rps_xps"]["xps"] = xps
                diag["rps_xps"]["xps_ok"] = xps not in (
                    "0",
                    "00000000",
                    "00000000,00000000",
                )
            else:
                diag["rps_xps"]["xps"] = None
                diag["rps_xps"]["xps_ok"] = None
    except Exception:
        pass

    # NFS TCP connections
    try:
        r = await _run(["ss", "-ant"])
        if r.returncode == 0:
            diag["nfs_connections"] = sum(
                1 for l in r.stdout.split("\n") if ":2049" in l
            )
    except Exception:
        pass

    return diag


# ---------------------------------------------------------------------------
# NFS Mount Performance Benchmark
# ---------------------------------------------------------------------------


async def run_benchmark(mount_path: str, file_size_mb: int = 256) -> dict:
    """Run performance benchmark on an NFS mount point.

    Tests: sequential write, sequential read, latency, metadata ops.
    Uses dd with direct I/O to bypass local caches and measure real NFS throughput.
    """
    import time as _time

    if not os.path.isdir(mount_path):
        return {"error": f"Path {mount_path} does not exist or is not mounted"}

    test_dir = os.path.join(mount_path, ".nfs-benchmark")
    test_file = os.path.join(test_dir, "bench.tmp")
    results = {
        "mount_path": mount_path,
        "file_size_mb": file_size_mb,
        "write": None,
        "read": None,
        "latency": None,
        "metadata": None,
    }

    try:
        os.makedirs(test_dir, exist_ok=True)
    except OSError as e:
        return {"error": f"Cannot create test directory: {e}"}

    loop = asyncio.get_event_loop()
    # Dynamic timeout: at least 120s, or ~2s per MB (50MB/s minimum expected)
    dd_timeout = max(120, file_size_mb // 50 + 60)

    try:
        # --- Sequential Write ---
        try:
            write_cmd = [
                "dd",
                "if=/dev/zero",
                f"of={test_file}",
                f"bs=1M",
                f"count={file_size_mb}",
                "conv=fdatasync",
                "oflag=direct",
            ]
            t0 = _time.monotonic()
            wr = await loop.run_in_executor(
                None,
                lambda: subprocess.run(
                    write_cmd, capture_output=True, text=True, timeout=dd_timeout
                ),
            )
            elapsed = _time.monotonic() - t0

            if wr.returncode == 0:
                speed_mbps = file_size_mb / elapsed if elapsed > 0 else 0
                results["write"] = {
                    "speed_mbps": round(speed_mbps, 1),
                    "elapsed_s": round(elapsed, 2),
                    "size_mb": file_size_mb,
                }
            else:
                # Try without oflag=direct (some NFS mounts don't support it)
                write_cmd = [
                    "dd",
                    "if=/dev/zero",
                    f"of={test_file}",
                    f"bs=1M",
                    f"count={file_size_mb}",
                    "conv=fdatasync",
                ]
                t0 = _time.monotonic()
                wr = await loop.run_in_executor(
                    None,
                    lambda: subprocess.run(
                        write_cmd, capture_output=True, text=True, timeout=dd_timeout
                    ),
                )
                elapsed = _time.monotonic() - t0
                if wr.returncode == 0:
                    speed_mbps = file_size_mb / elapsed if elapsed > 0 else 0
                    results["write"] = {
                        "speed_mbps": round(speed_mbps, 1),
                        "elapsed_s": round(elapsed, 2),
                        "size_mb": file_size_mb,
                    }
                else:
                    results["write"] = {"error": wr.stderr.strip()[:200]}
        except subprocess.TimeoutExpired:
            results["write"] = {"error": f"Write test timed out ({dd_timeout}s)"}

        # --- Sequential Read ---
        if os.path.isfile(test_file):
            try:
                # Drop caches before read test
                try:
                    with open("/proc/sys/vm/drop_caches", "w") as f:
                        f.write("3")
                except (PermissionError, OSError):
                    pass

                read_cmd = [
                    "dd",
                    f"if={test_file}",
                    "of=/dev/null",
                    "bs=1M",
                    "iflag=direct",
                ]
                t0 = _time.monotonic()
                rd = await loop.run_in_executor(
                    None,
                    lambda: subprocess.run(
                        read_cmd, capture_output=True, text=True, timeout=dd_timeout
                    ),
                )
                elapsed = _time.monotonic() - t0

                if rd.returncode == 0:
                    speed_mbps = file_size_mb / elapsed if elapsed > 0 else 0
                    results["read"] = {
                        "speed_mbps": round(speed_mbps, 1),
                        "elapsed_s": round(elapsed, 2),
                        "size_mb": file_size_mb,
                    }
                else:
                    # Try without iflag=direct
                    read_cmd = [
                        "dd",
                        f"if={test_file}",
                        "of=/dev/null",
                        "bs=1M",
                    ]
                    t0 = _time.monotonic()
                    rd = await loop.run_in_executor(
                        None,
                        lambda: subprocess.run(
                            read_cmd, capture_output=True, text=True, timeout=dd_timeout
                        ),
                    )
                    elapsed = _time.monotonic() - t0
                    if rd.returncode == 0:
                        speed_mbps = file_size_mb / elapsed if elapsed > 0 else 0
                        results["read"] = {
                            "speed_mbps": round(speed_mbps, 1),
                            "elapsed_s": round(elapsed, 2),
                            "size_mb": file_size_mb,
                        }
                    else:
                        results["read"] = {"error": rd.stderr.strip()[:200]}
            except subprocess.TimeoutExpired:
                results["read"] = {"error": f"Read test timed out ({dd_timeout}s)"}

        # --- Latency (small file create + sync) ---
        try:
            latency_file = os.path.join(test_dir, "latency.tmp")
            samples = 10
            times = []
            for _ in range(samples):
                t0 = _time.monotonic()
                await loop.run_in_executor(None, lambda: _write_sync(latency_file))
                elapsed_ms = (_time.monotonic() - t0) * 1000
                times.append(elapsed_ms)
                try:
                    os.unlink(latency_file)
                except OSError:
                    pass

            if times:
                results["latency"] = {
                    "avg_ms": round(sum(times) / len(times), 2),
                    "min_ms": round(min(times), 2),
                    "max_ms": round(max(times), 2),
                    "samples": samples,
                }
        except Exception as e:
            results["latency"] = {"error": str(e)[:200]}

        # --- Metadata ops (stat performance) ---
        try:
            # Create 100 small files, then stat them all
            meta_dir = os.path.join(test_dir, "meta")
            os.makedirs(meta_dir, exist_ok=True)
            num_files = 100

            # Create
            t0 = _time.monotonic()
            for i in range(num_files):
                p = os.path.join(meta_dir, f"f{i}")
                with open(p, "w") as f:
                    f.write("x")
            create_elapsed = _time.monotonic() - t0

            # Stat
            t0 = _time.monotonic()
            for i in range(num_files):
                os.stat(os.path.join(meta_dir, f"f{i}"))
            stat_elapsed = _time.monotonic() - t0

            # Cleanup
            for i in range(num_files):
                try:
                    os.unlink(os.path.join(meta_dir, f"f{i}"))
                except OSError:
                    pass
            try:
                os.rmdir(meta_dir)
            except OSError:
                pass

            results["metadata"] = {
                "create_ops_per_sec": (
                    round(num_files / create_elapsed, 0) if create_elapsed > 0 else 0
                ),
                "stat_ops_per_sec": (
                    round(num_files / stat_elapsed, 0) if stat_elapsed > 0 else 0
                ),
                "num_files": num_files,
                "create_elapsed_s": round(create_elapsed, 3),
                "stat_elapsed_s": round(stat_elapsed, 3),
            }
        except Exception as e:
            results["metadata"] = {"error": str(e)[:200]}

    finally:
        # Cleanup
        try:
            if os.path.isfile(test_file):
                os.unlink(test_file)
            if os.path.isdir(test_dir):
                import shutil

                shutil.rmtree(test_dir, ignore_errors=True)
        except OSError:
            pass

    return results


def _write_sync(path: str) -> None:
    """Write a small file and sync to measure latency."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, b"benchmark-latency-test\n")
        os.fsync(fd)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Server Health Check  (comprehensive live status)
# ---------------------------------------------------------------------------


async def get_health_check() -> dict:
    """Run comprehensive server health check — live system status (parallelized)."""
    import json as _json

    hc: dict = {}

    # ── Instant reads (no subprocess, no blocking) ───────────────────────
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    try:
        load = list(os.getloadavg())  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        cpu = _get_cpu()
        load = [cpu, cpu, cpu]

    hc["system"] = {
        "uptime_seconds": int(psutil.boot_time()),
        "uptime": _format_uptime(psutil.boot_time()),
        "load_avg": [round(l, 2) for l in load],
        "cpu_cores": os.cpu_count() or 1,
        "cpu_percent": _get_cpu(),
    }

    # buff/cache
    buff_cache = 0
    try:
        buffers = getattr(mem, "buffers", 0) or 0
        cached = getattr(mem, "cached", 0) or 0
        buff_cache = buffers + cached
    except Exception:
        pass

    hc["memory"] = {
        "total": mem.total,
        "used": mem.used,
        "free": mem.available,
        "buff_cache": buff_cache,
        "available": mem.available,
        "percent": mem.percent,
        "swap_total": swap.total,
        "swap_used": swap.used,
        "swap_free": swap.free,
        "swap_percent": swap.percent,
    }
    try:
        with open("/proc/meminfo") as f:
            mi = {}
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    mi[parts[0].rstrip(":")] = int(parts[1]) * 1024
        hc["memory"]["buff_cache"] = mi.get("Buffers", 0) + mi.get("Cached", 0)
        hc["memory"]["free"] = mi.get("MemFree", 0)
        hc["memory"]["available"] = mi.get("MemAvailable", mem.available)
    except Exception:
        pass

    # ── NFS Mounts from /proc/mounts (instant) ──────────────────────────
    nfs_mounts = []
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[2] in ("nfs", "nfs4"):
                    device = parts[0]
                    server = device.split(":")[0] if ":" in device else ""
                    export_path = device.split(":", 1)[1] if ":" in device else device
                    nfs_mounts.append(
                        {
                            "server": server,
                            "export": export_path,
                            "mount_point": parts[1],
                            "fs_type": parts[2],
                            "options": parts[3],
                        }
                    )
    except Exception:
        pass
    hc["nfs_mounts"] = nfs_mounts

    # ── NFS RPC Slots (instant /proc read) ──────────────────────────────
    try:
        with open("/proc/sys/sunrpc/tcp_max_slot_table_entries") as f:
            hc["nfs_rpc_slots"] = int(f.read().strip())
    except Exception:
        hc["nfs_rpc_slots"] = None

    # ── NFS Read-Ahead (instant /sys reads) ─────────────────────────────
    read_ahead = []
    try:
        for bdi in sorted(os.listdir("/sys/class/bdi")):
            ra_path = f"/sys/class/bdi/{bdi}/read_ahead_kb"
            if os.path.isfile(ra_path) and bdi.startswith("0:"):
                with open(ra_path) as f:
                    val = int(f.read().strip())
                read_ahead.append({"device": bdi, "read_ahead_kb": val})
    except Exception:
        pass
    hc["nfs_read_ahead"] = read_ahead

    # ── MergerFS from /proc (instant, no subprocess) ────────────────────
    mergerfs_info: dict = {"running": False}
    try:
        pids = []
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/comm") as f:
                    if f.read().strip() == "mergerfs":
                        pids.append(int(pid))
            except (OSError, PermissionError):
                continue

        if pids:
            main_pid = pids[0]
            mergerfs_info["running"] = True
            mergerfs_info["pid"] = main_pid
            with open(f"/proc/{main_pid}/cmdline", "rb") as f:
                raw = f.read()
            args = raw.decode("utf-8", errors="replace").split("\x00")
            options_str = ""
            branches = ""
            mount_point = ""
            for i, a in enumerate(args):
                if a == "-o" and i + 1 < len(args):
                    options_str = args[i + 1]
                elif ":" in a and a.startswith("/"):
                    branches = a
                elif a.startswith("/") and not a.startswith("/proc") and ":" not in a:
                    mount_point = a
            mergerfs_info["mount_point"] = mount_point
            mergerfs_info["branches"] = branches.split(":") if branches else []
            opts_dict = {}
            for opt in options_str.split(","):
                if "=" in opt:
                    k, v = opt.split("=", 1)
                    opts_dict[k] = v
                elif opt:
                    opts_dict[opt] = True
            mergerfs_info["options"] = opts_dict
            mergerfs_info["options_raw"] = options_str
    except Exception:
        pass

    # ── Network (instant psutil + /sys reads) ────────────────────────────
    try:
        iface = _detect_primary_interface()
        net = psutil.net_io_counters()
        net_info = {
            "interface": iface,
            "bytes_recv": net.bytes_recv,
            "bytes_sent": net.bytes_sent,
            "packets_recv": net.packets_recv,
            "packets_sent": net.packets_sent,
        }
        if iface:
            rps_files = sorted(
                glob.glob(f"/sys/class/net/{iface}/queues/rx-*/rps_cpus")
            )
            if rps_files:
                with open(rps_files[0]) as f:
                    net_info["rps_cpus"] = f.read().strip()
        hc["network"] = net_info
    except Exception:
        hc["network"] = {}

    # ── Parallel subprocess / async tasks ────────────────────────────────

    async def _gather_vmstat() -> dict:
        """vmstat single instant sample (no 2-second sleep)."""
        try:
            r = await _run(["vmstat", "-n", "1", "1"], timeout=3)
            if r.returncode == 0:
                lines = [l for l in r.stdout.strip().split("\n") if l.strip()]
                if len(lines) >= 2:
                    vals = lines[-1].split()
                    if len(vals) >= 17:
                        return {
                            "procs_r": int(vals[0]),
                            "procs_b": int(vals[1]),
                            "io_bi": int(vals[8]),
                            "io_bo": int(vals[9]),
                            "cpu_us": int(vals[12]),
                            "cpu_sy": int(vals[13]),
                            "cpu_id": int(vals[14]),
                            "cpu_wa": int(vals[15]),
                        }
        except Exception:
            pass
        return {}

    async def _gather_nfs_stats() -> dict:
        """nfsstat client stats."""
        try:
            r = await _run(["nfsstat", "-c", "-3", "-4"], timeout=5)
            nfs_stats: dict = {
                "raw": "",
                "rpc_calls": 0,
                "retransmits": 0,
                "auth_refresh": 0,
            }
            if r.returncode == 0:
                nfs_stats["raw"] = r.stdout.strip()
                for line in r.stdout.split("\n"):
                    line = line.strip()
                    if line.startswith("calls"):
                        parts = line.split()
                        if len(parts) >= 4:
                            nfs_stats["rpc_calls"] = (
                                int(parts[1]) if parts[1].isdigit() else 0
                            )
                            nfs_stats["retransmits"] = (
                                int(parts[2]) if parts[2].isdigit() else 0
                            )
                            nfs_stats["auth_refresh"] = (
                                int(parts[3]) if parts[3].isdigit() else 0
                            )
            return nfs_stats
        except Exception:
            return {}

    async def _gather_nfs_connections() -> dict:
        """NFS TCP connections via ss."""
        try:
            r = await _run(["ss", "-tn"], timeout=5)
            conn_per_server: dict[str, int] = {}
            total_nfs = 0
            if r.returncode == 0:
                for line in r.stdout.split("\n"):
                    if ":2049" in line:
                        total_nfs += 1
                        parts = line.split()
                        for p in parts:
                            if ":2049" in p:
                                ip = p.rsplit(":", 1)[0]
                                conn_per_server[ip] = conn_per_server.get(ip, 0) + 1
                                break
            return {"total": total_nfs, "per_server": conn_per_server}
        except Exception:
            return {"total": 0, "per_server": {}}

    async def _gather_kernel() -> dict:
        """All kernel params in a single sysctl call."""
        params = [
            "net.core.rmem_max",
            "net.core.wmem_max",
            "net.ipv4.tcp_congestion_control",
            "net.ipv4.tcp_rmem",
            "net.ipv4.tcp_wmem",
            "vm.dirty_ratio",
            "vm.dirty_background_ratio",
            "vm.vfs_cache_pressure",
            "vm.swappiness",
            "vm.max_map_count",
            "sunrpc.tcp_max_slot_table_entries",
            "net.core.default_qdisc",
        ]
        result = {p: None for p in params}
        try:
            r = await _run(["sysctl"] + params, timeout=5)
            output = r.stdout.strip()
            if r.returncode != 0:
                output = (r.stdout + "\n" + r.stderr).strip()
            for line in output.split("\n"):
                if "=" in line:
                    key, _, val = line.partition("=")
                    key = key.strip()
                    val = val.strip()
                    if key in result:
                        result[key] = val
        except Exception:
            pass
        return result

    async def _gather_mergerfs_version() -> str | None:
        """Get mergerfs version string."""
        try:
            r = await _run(["mergerfs", "--version"], timeout=3)
            if r.returncode == 0:
                ver = r.stderr.strip() or r.stdout.strip()
                for part in ver.split("\n"):
                    if "version" in part.lower():
                        return part.split(":")[-1].strip().split()[0]
                if ver:
                    return ver.split()[0]
        except Exception:
            pass
        return None

    async def _gather_storage() -> list:
        """Storage info via os.statvfs (avoids df subprocess on NFS mounts)."""
        storage = []
        mount_points: set[tuple[str, str]] = set()
        try:
            with open("/proc/mounts") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 2 and "/mnt" in parts[1]:
                        mount_points.add((parts[0], parts[1]))
        except Exception:
            pass
        loop = asyncio.get_event_loop()
        for src, mp in sorted(mount_points, key=lambda x: x[1]):
            try:
                st = await loop.run_in_executor(None, os.statvfs, mp)  # type: ignore[attr-defined]
                size = st.f_frsize * st.f_blocks
                avail = st.f_frsize * st.f_bavail
                used = size - (st.f_frsize * st.f_bfree)
                pct = f"{int(used * 100 / size)}%" if size > 0 else "0%"
                storage.append(
                    {
                        "filesystem": src,
                        "size": size,
                        "used": used,
                        "avail": avail,
                        "use_percent": pct,
                        "mount_point": mp,
                    }
                )
            except Exception:
                continue
        return storage

    async def _gather_docker() -> list:
        """Docker containers via nsenter."""
        containers = []
        try:
            r = await _run(
                [
                    "nsenter",
                    "-t",
                    "1",
                    "-m",
                    "-p",
                    "-n",
                    "-i",
                    "--",
                    "docker",
                    "ps",
                    "--format",
                    "{{json .}}",
                ],
                timeout=10,
            )
            if r.returncode != 0:
                r = await _run(
                    ["docker", "ps", "--format", "{{json .}}"],
                    timeout=5,
                )
            if r.returncode == 0:
                for line in r.stdout.strip().split("\n"):
                    if not line.strip():
                        continue
                    try:
                        c = _json.loads(line)
                        containers.append(
                            {
                                "name": c.get("Names", ""),
                                "image": c.get("Image", ""),
                                "status": c.get("Status", ""),
                                "ports": c.get("Ports", ""),
                            }
                        )
                    except _json.JSONDecodeError:
                        pass
        except Exception:
            pass
        return containers

    async def _gather_database() -> dict:
        """DB quick view."""
        db_info: dict = {"mergerfs_configs": [], "nfs_mounts": []}
        try:
            from ..database import async_session as _async_session
            from ..models.mergerfs_config import MergerFSConfig
            from ..models.nfs_mount import NFSMount
            from sqlalchemy import select as _select

            async with _async_session() as _db:
                res = await _db.execute(_select(MergerFSConfig))
                for cfg in res.scalars().all():
                    db_info["mergerfs_configs"].append(
                        {
                            "name": cfg.name,
                            "mount_point": cfg.mount_point,
                            "sources": cfg.sources,
                            "options": cfg.options,
                        }
                    )
                res = await _db.execute(_select(NFSMount))
                for m in res.scalars().all():
                    db_info["nfs_mounts"].append(
                        {
                            "name": m.name,
                            "server": m.server_ip,
                            "remote_path": m.remote_path,
                            "local_path": m.local_path,
                            "options": m.options,
                        }
                    )
        except Exception:
            pass
        return db_info

    # ── Run all subprocess/async tasks concurrently ──────────────────────
    (
        vmstat_data,
        nfs_stats_data,
        nfs_conn_data,
        kernel_data,
        mergerfs_ver,
        storage_data,
        docker_data,
        db_data,
    ) = await asyncio.gather(
        _gather_vmstat(),
        _gather_nfs_stats(),
        _gather_nfs_connections(),
        _gather_kernel(),
        _gather_mergerfs_version(),
        _gather_storage(),
        _gather_docker(),
        _gather_database(),
    )

    # ── Assemble results ─────────────────────────────────────────────────
    if vmstat_data:
        hc["vmstat"] = vmstat_data
    hc["nfs_stats"] = nfs_stats_data
    hc["nfs_connections"] = nfs_conn_data
    hc["kernel"] = kernel_data
    if mergerfs_ver:
        mergerfs_info["version"] = mergerfs_ver
    hc["mergerfs"] = mergerfs_info
    hc["storage"] = storage_data
    hc["docker"] = docker_data
    hc["database"] = db_data

    return hc


def _format_uptime(boot_time: float) -> str:
    """Format uptime from boot_time timestamp."""
    import time as _time

    diff = _time.time() - boot_time
    days = int(diff // 86400)
    hours = int((diff % 86400) // 3600)
    mins = int((diff % 3600) // 60)
    parts = []
    if days > 0:
        parts.append(f"{days}d")
    if hours > 0:
        parts.append(f"{hours}h")
    parts.append(f"{mins}m")
    return " ".join(parts)
