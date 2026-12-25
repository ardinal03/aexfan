"""Atomic instance locking, persistent profile/crash state, systemd notify, and rotating spike CSV logger."""

from __future__ import annotations

import csv
import fcntl
import io
import json
import os
import socket
import stat
import time
from pathlib import Path
from typing import Any, Dict, Optional

from . import PROFILE_BALANCED, SYSTEM_RUNTIME_DIR, SYSTEM_STATE_DIR, VALID_PROFILES
from .config import log

MAX_STATE_BYTES = 4096

SPIKE_CSV_HEADER = (
    "timestamp",
    "event",
    "profile",
    "fan_mode",
    "backend",
    "ac_online",
    "max_temp_c",
    "cpu_temp_c",
    "dgpu_temp_c",
    "igpu_temp_c",
    "cpu_watts",
    "gpu_watts",
    "fan1_rpm",
    "fan2_rpm",
    "target_pct",
    "load_1m",
)


def is_trusted_runtime_dir(path: Path, allow_group_read: bool = False) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        return False
    if st.st_mode & 0o007:
        return False
    if not allow_group_read and (st.st_mode & 0o070):
        return False
    if allow_group_read and (st.st_mode & 0o020):
        return False
    return st.st_uid in (0, os.getuid()) or (allow_group_read and st.st_gid in os.getgroups())


def secure_runtime_dir(for_status_read: bool = False) -> Path:
    """Resolve runtime directory safely for both system-service and user-service modes."""
    systemd_rt = os.environ.get("RUNTIME_DIRECTORY", "").strip()
    if systemd_rt:
        p = Path(systemd_rt.split(":")[0])
        if is_trusted_runtime_dir(p, allow_group_read=True):
            return p

    if for_status_read and is_trusted_runtime_dir(SYSTEM_RUNTIME_DIR, allow_group_read=True):
        return SYSTEM_RUNTIME_DIR

    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime:
        p = Path(xdg_runtime)
        if is_trusted_runtime_dir(p, allow_group_read=False):
            return p

    fallback = Path("/tmp") / f"aexfan-{os.getuid()}"
    fallback.mkdir(mode=0o700, exist_ok=True)
    st = os.lstat(fallback)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise PermissionError(f"insecure fallback runtime dir: {fallback}")
    os.chmod(fallback, 0o700)
    return fallback


def secure_state_dir() -> Path:
    """Resolve persistent state directory (/var/lib/aexfan under systemd, or XDG state)."""
    systemd_st = os.environ.get("STATE_DIRECTORY", "").strip()
    if systemd_st:
        p = Path(systemd_st.split(":")[0])
        if p.is_dir():
            return p
    if SYSTEM_STATE_DIR.is_dir() and os.access(SYSTEM_STATE_DIR, os.W_OK):
        return SYSTEM_STATE_DIR

    xdg_state = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg_state) if xdg_state else (Path.home() / ".local" / "state")
    target = base / "aexfan"
    target.mkdir(parents=True, exist_ok=True, mode=0o750)
    return target


def default_lock_path(for_status_read: bool = False) -> Path:
    return secure_runtime_dir(for_status_read=for_status_read) / "aexfan.lock"


def default_state_path(for_status_read: bool = False) -> Path:
    return secure_runtime_dir(for_status_read=for_status_read) / "aexfan.state"


class InstanceLock:
    """Non-blocking exclusive flock guard with ownership & symlink hardening."""

    def __init__(self, path: Optional[Path] = None, mode: int = 0o600) -> None:
        self.path = path or default_lock_path()
        self.mode = mode
        self._fd: Optional[int] = None

    def acquire(self) -> bool:
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            fd = os.open(self.path, flags, self.mode)
        except OSError as exc:
            log(f"ERROR: failed opening lock file {self.path}: {exc}")
            return False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                os.close(fd)
                log(f"ERROR: lock file {self.path} failed ownership/type check")
                return False
            os.fchmod(fd, self.mode)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        try:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(self._fd)
        except OSError:
            pass
        self._fd = None


def check_running_pid(lock_path: Optional[Path] = None) -> Optional[int]:
    """Return holding daemon PID if lock is actively held, else None."""
    path = lock_path or default_lock_path(for_status_read=True)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raw = os.read(fd, 32).decode("ascii", errors="ignore").strip()
            return int(raw) if raw.isdigit() else -1
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return None
    finally:
        os.close(fd)


class OwnershipStateStore:
    """Atomic runtime marker so crash-restarted daemon reclaims Max Fan ownership."""

    def __init__(self, path: Optional[Path] = None, mode: int = 0o600) -> None:
        self.path = path or default_state_path()
        self.mode = mode

    def cleanup_stale_tmp(self) -> None:
        prefix = f".{self.path.name}."
        try:
            for child in self.path.parent.iterdir():
                if child.name.startswith(prefix) and child.name.endswith(".tmp"):
                    try:
                        st = os.lstat(child)
                        if stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid():
                            os.unlink(child)
                    except OSError:
                        pass
        except OSError:
            pass

    def read_data(self) -> Dict[str, Any]:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            fd = os.open(self.path, flags)
        except OSError:
            return {}
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_STATE_BYTES:
                return {}
            if st.st_mode & 0o022:
                return {}
            raw = os.read(fd, MAX_STATE_BYTES).decode("utf-8", errors="ignore")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}
        finally:
            os.close(fd)

    def read_engaged(self) -> bool:
        return self.read_data().get("engaged_by_guard") is True

    def write_data(self, data: Dict[str, Any]) -> None:
        payload = json.dumps(data).encode("utf-8") + b"\n"
        tmp_path = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            fd = os.open(tmp_path, flags, self.mode)
        except OSError:
            return
        try:
            os.fchmod(fd, self.mode)
            written = os.write(fd, payload)
            if written != len(payload):
                raise OSError("short write on state file")
            os.fsync(fd)
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return
        finally:
            os.close(fd)
        try:
            os.replace(tmp_path, self.path)
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def write_engaged(self, engaged: bool, reason: str = "") -> None:
        self.write_data(
            {
                "engaged_by_guard": bool(engaged),
                "pid": os.getpid(),
                "ts": int(time.time()),
                "reason": reason[:160],
            }
        )


class PersistentProfileStore:
    """Remembers last power profile across reboots while Fan Mode always resets to curve."""

    def __init__(self, path: Path, mode: int = 0o640) -> None:
        self._store = OwnershipStateStore(path=path, mode=mode)

    def load_profile(self, fallback: str = PROFILE_BALANCED) -> str:
        data = self._store.read_data()
        prof = data.get("last_ac_profile") or data.get("profile")
        return str(prof) if prof in VALID_PROFILES else fallback

    def save_profile(self, profile: str, last_ac_profile: str) -> None:
        self._store.write_data(
            {
                "profile": profile,
                "last_ac_profile": last_ac_profile,
                "ts": int(time.time()),
            }
        )


class SpikeCsvLogger:
    """Minimal rotating CSV logger recording thermal spikes (>= threshold) and failsafe events."""

    def __init__(
        self,
        path: Path,
        enabled: bool = True,
        spike_temp_c: float = 80.0,
        max_bytes: int = 2 * 1024 * 1024,
        min_interval_sec: float = 5.0,
    ) -> None:
        self.path = path
        self.enabled = enabled
        self.spike_temp_c = spike_temp_c
        self.max_bytes = max(64 * 1024, max_bytes)
        self.min_interval_sec = min_interval_sec
        self._last_spike_mono: float = -9999.0

    def update_config(self, enabled: bool, spike_temp_c: float, max_bytes: int) -> None:
        self.enabled = enabled
        self.spike_temp_c = spike_temp_c
        self.max_bytes = max(64 * 1024, max_bytes)

    def maybe_log(
        self,
        now_mono: float,
        event: str,
        profile: str,
        fan_mode: str,
        backend: str,
        ac_online: Optional[bool],
        temps: Dict[str, float],
        cpu_watts: Optional[float],
        gpu_watts: Optional[float],
        rpms: Dict[str, int],
        target_pct: Optional[float],
        load_1m: Optional[float],
        force: bool = False,
    ) -> bool:
        if not self.enabled:
            return False
        max_temp = max(temps.values()) if temps else None
        is_spike = max_temp is not None and max_temp >= self.spike_temp_c
        if not force and not is_spike:
            return False
        if not force and (now_mono - self._last_spike_mono) < self.min_interval_sec:
            return False

        self._last_spike_mono = now_mono
        row = [
            time.strftime("%Y-%m-%dT%H:%M:%S"),
            event,
            profile,
            fan_mode,
            backend,
            "" if ac_online is None else ("1" if ac_online else "0"),
            "" if max_temp is None else f"{max_temp:.1f}",
            "" if "cpu" not in temps else f"{temps['cpu']:.1f}",
            "" if "dgpu" not in temps else f"{temps['dgpu']:.1f}",
            "" if "igpu" not in temps else f"{temps['igpu']:.1f}",
            "" if cpu_watts is None else f"{cpu_watts:.1f}",
            "" if gpu_watts is None else f"{gpu_watts:.1f}",
            "" if "fan1" not in rpms else str(rpms["fan1"]),
            "" if "fan2" not in rpms else str(rpms["fan2"]),
            "" if target_pct is None else f"{target_pct:.0f}",
            "" if load_1m is None else f"{load_1m:.2f}",
        ]
        return self._append_row(row)

    def _append_row(self, row: list) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
            if self.path.exists() and not self.path.is_symlink():
                if self.path.stat().st_size >= self.max_bytes:
                    rotated = self.path.with_suffix(self.path.suffix + ".1")
                    os.replace(self.path, rotated)

            need_header = not self.path.exists() or self.path.stat().st_size == 0
            buf = io.StringIO()
            writer = csv.writer(buf, lineterminator="\n")
            if need_header:
                writer.writerow(SPIKE_CSV_HEADER)
            writer.writerow(row)
            payload = buf.getvalue().encode("utf-8")

            flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = os.open(self.path, flags, 0o640)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return False
                os.write(fd, payload)
            finally:
                os.close(fd)
            return True
        except OSError:
            return False


class SystemdNotifier:
    """Stdlib-only sd_notify client for Type=notify + WatchdogSec liveness."""

    def __init__(self, notify_socket: Optional[str] = None) -> None:
        raw = notify_socket if notify_socket is not None else os.environ.get("NOTIFY_SOCKET", "")
        raw = raw.strip()
        if raw.startswith("@"):
            self._addr: Optional[str] = "\0" + raw[1:]
        elif raw:
            self._addr = raw
        else:
            self._addr = None

    @property
    def enabled(self) -> bool:
        return self._addr is not None

    def send(self, state: str) -> bool:
        if not self._addr:
            return False
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM | socket.SOCK_CLOEXEC) as sock:
                sock.settimeout(0.5)
                sock.sendto(state.encode("utf-8"), self._addr)
            return True
        except OSError:
            return False
