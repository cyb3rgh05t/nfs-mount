import asyncio
import glob
import json
import logging
import os
import subprocess

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import async_session
from ..models.nfs_mount import NFSMount
from ..services import firewall_service
from .cache import cached, invalidate_prefix

logger = logging.getLogger("nfs-manager.service.nfs")


def ensure_read_ahead(min_kb: int = 16384) -> int:
    """Raise read-ahead on NFS/FUSE BDIs (anonymous devices 0:N) below the minimum.

    Local block devices (8:0, 259:0, ...) are deliberately left alone.
    Returns the number of devices updated.
    """
    updated = 0
    for ra_path in glob.glob("/sys/class/bdi/0:*/read_ahead_kb"):
        try:
            with open(ra_path) as f:
                current = int(f.read().strip())
            if current < min_kb:
                with open(ra_path, "w") as f:
                    f.write(str(min_kb))
                updated += 1
        except (ValueError, OSError):
            pass
    return updated


async def _run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    """Run a shell command asynchronously."""
    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(
            None,
            lambda: subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout
            ),
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            cmd, returncode=-1, stdout="", stderr=f"Command timed out after {timeout}s"
        )


def is_mounted(path: str) -> bool:
    """Check if a path is a mountpoint (cached 15s)."""
    return cached(f"nfs_mounted:{path}", 15.0, lambda: _check_mounted(path))


def _check_mounted(path: str) -> bool:
    """Actually check if a path is a mountpoint."""
    try:
        result = subprocess.run(
            ["mountpoint", "-q", path], capture_output=True, timeout=5
        )
        return result.returncode == 0
    except Exception:
        return False


def is_server_reachable(ip: str) -> bool:
    """Quick ping check (cached 30s)."""
    return cached(f"nfs_ping:{ip}", 30.0, lambda: _check_reachable(ip))


def _check_reachable(ip: str) -> bool:
    """Actually ping a server."""
    try:
        result = subprocess.run(
            ["ping", "-c", "1", "-W", "2", ip], capture_output=True, timeout=5
        )
        return result.returncode == 0
    except Exception:
        return False


async def mount_nfs(mount: NFSMount) -> dict:
    """Mount a single NFS share."""
    local = mount.local_path
    remote = f"{mount.server_ip}:{mount.remote_path}"
    options = (
        mount.options
        or "rw,nfsvers=4.2,rsize=1048576,wsize=1048576,hard,proto=tcp,nconnect=16,timeo=600,retrans=2,noatime,async"
    )

    # Unmount first if already mounted (clean remount)
    if is_mounted(local):
        logger.info(f"Unmounting existing NFS at {local}")
        await _run(["umount", "-l", local])

    # Create directory (after unmounting stale mounts)
    try:
        os.makedirs(local, exist_ok=True)
    except FileExistsError:
        logger.warning(f"Stale mount detected at {local}, force unmounting")
        await _run(["umount", "-l", local])
        os.makedirs(local, exist_ok=True)

    logger.info(f"Mounting NFS {remote} -> {local}")
    result = await _run(["mount", "-t", "nfs", "-o", options, remote, local])

    if result.returncode != 0:
        logger.error(f"NFS mount failed: {result.stderr}")
        return {"success": False, "error": result.stderr.strip(), "name": mount.name}

    # Invalidate cached status for this mount
    invalidate_prefix(f"nfs_mounted:{local}")
    invalidate_prefix(f"nfs_ping:{mount.server_ip}")

    # Update client firewall to allow traffic to this server
    await firewall_service.apply_client_firewall()

    # NFS read-ahead tuning (16MB for smooth 4K streaming)
    ensure_read_ahead()

    logger.info(f"NFS mount successful: {local}")
    return {"success": True, "name": mount.name}


async def unmount_nfs(local_path: str) -> dict:
    """Unmount an NFS share."""
    if not _check_mounted(local_path):
        return {"success": True, "message": "Not mounted"}

    result = await _run(["umount", "-l", local_path])
    if result.returncode != 0:
        return {"success": False, "error": result.stderr.strip()}

    # Invalidate cached status
    invalidate_prefix(f"nfs_mounted:{local_path}")

    # Update client firewall (may remove server if no other mount uses it)
    await firewall_service.apply_client_firewall()

    return {"success": True}


def validate_nfs(mount: NFSMount) -> bool:
    """Validate NFS mount by checking for a validation file."""
    if not mount.check_file:
        return is_mounted(mount.local_path)
    return os.path.isfile(mount.check_file)


def _get_live_nfs_options(local_path: str) -> str | None:
    """Read actual mount options from /proc/mounts for a given path."""
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if (
                    len(parts) >= 4
                    and parts[1] == local_path
                    and parts[2] in ("nfs", "nfs4")
                ):
                    return parts[3]
    except Exception:
        pass
    return None


async def get_mount_status(mount: NFSMount) -> dict:
    """Get comprehensive status for an NFS mount."""
    mounted = is_mounted(mount.local_path)
    status = {
        "id": mount.id,
        "name": mount.name,
        "local_path": mount.local_path,
        "mounted": mounted,
        "validated": validate_nfs(mount),
        "server_reachable": is_server_reachable(mount.server_ip),
        "auto_mount": mount.auto_mount,
        "live_options": None,
        "db_options": mount.options or "",
    }
    if mounted:
        status["live_options"] = _get_live_nfs_options(mount.local_path)
    return status


async def auto_mount_nfs() -> list[dict]:
    """Auto-mount all enabled NFS mounts with auto_mount=True."""
    results = []
    async with async_session() as session:
        query = select(NFSMount).where(
            NFSMount.enabled == True,  # noqa: E712
            NFSMount.auto_mount == True,  # noqa: E712
        )
        rows = await session.execute(query)
        mounts = rows.scalars().all()

        for m in mounts:
            result = await mount_nfs(m)
            results.append(result)
    return results
