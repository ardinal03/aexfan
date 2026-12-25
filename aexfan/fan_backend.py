"""Hybrid fan backend: verified OMEN EC linear curve with seamless hp-wmi pwm1_enable fallback."""

from __future__ import annotations

import dataclasses
import os
import re
import stat
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import (
    ALLOWED_SYSFS_ROOT,
    EC_IO_PATH,
    FAN_MODE_AUTO,
    FAN_MODE_MANUAL,
    FAN_MODE_MAX,
    HWMON_ROOT,
    VALID_HWMON_WRITE_MODES,
)
from .ec import EcProbeResult, OmenEcController
from .sensors import read_bounded_text, read_fan_rpms

FAN_DRIVER_PREFERRED = (
    "hp",
    "asus-nb-wmi",
    "asus_ec_sensors",
    "dell_smm",
    "thinkpad",
    "acer",
    "msi-ec",
    "legion_hwmon",
    "gigabyte_wmi",
)
PWM_ENABLE_RE = re.compile(r"^pwm([0-9]+)_enable$")


def mode_label(raw: Optional[str]) -> str:
    if raw == FAN_MODE_MAX:
        return "max (0)"
    if raw == FAN_MODE_AUTO:
        return "auto (2)"
    if raw == FAN_MODE_MANUAL:
        return "manual (1)"
    return f"unknown ({raw})"


@dataclasses.dataclass
class FanDevice:
    driver: str
    hwmon_dir: Path
    pwm_enable_path: Path
    writable: bool


def validate_pwm_enable_path(
    path: Path,
    allowed_root: Path = ALLOWED_SYSFS_ROOT,
) -> Path:
    """Resolve and validate that pwm*_enable points to a real sysfs attribute under allowed_root."""
    resolved = path.resolve(strict=True)
    root_resolved = allowed_root.resolve(strict=True)
    try:
        resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"{resolved} escapes allowed root {root_resolved}") from exc
    if not PWM_ENABLE_RE.match(resolved.name):
        raise ValueError(f"{resolved.name} is not a valid pwm*_enable attribute")
    st = os.lstat(resolved)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{resolved} is not a regular file")
    return resolved


def find_pwm_enable(hwmon_dir: Path) -> Optional[Path]:
    p1 = hwmon_dir / "pwm1_enable"
    if p1.is_file():
        return p1
    candidates: List[Tuple[int, Path]] = []
    try:
        for child in hwmon_dir.iterdir():
            m = PWM_ENABLE_RE.match(child.name)
            if m and child.is_file():
                candidates.append((int(m.group(1)), child))
    except OSError:
        return None
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1] if candidates else None


def discover_fan_device(
    hwmon_root: Path = HWMON_ROOT,
    allowed_root: Path = ALLOWED_SYSFS_ROOT,
) -> Optional[FanDevice]:
    if not hwmon_root.is_dir():
        return None

    best: Optional[Tuple[int, FanDevice]] = None
    try:
        entries = sorted(hwmon_root.iterdir())
    except OSError:
        return None

    for entry in entries:
        if not entry.name.startswith("hwmon"):
            continue
        driver = (read_bounded_text(entry / "name") or "").lower()
        pwm_path = find_pwm_enable(entry)
        if pwm_path is None:
            continue
        try:
            resolved_pwm = validate_pwm_enable_path(pwm_path, allowed_root=allowed_root)
        except (OSError, ValueError):
            continue
        writable = os.access(resolved_pwm, os.W_OK)
        score = 100
        if writable:
            score += 20
        if driver in FAN_DRIVER_PREFERRED:
            score += 50
        elif driver in ("amdgpu", "nouveau"):
            score -= 30
        dev = FanDevice(
            driver=driver or "unknown",
            hwmon_dir=entry,
            pwm_enable_path=resolved_pwm,
            writable=writable,
        )
        if best is None or score > best[0]:
            best = (score, dev)
    return best[1] if best else None


def write_fan_mode(
    pwm_enable_path: Path,
    mode: str,
    allowed_root: Path = ALLOWED_SYSFS_ROOT,
) -> None:
    if mode not in VALID_HWMON_WRITE_MODES:
        raise ValueError(f"unsupported write mode {mode!r}")
    resolved = validate_pwm_enable_path(pwm_enable_path, allowed_root=allowed_root)
    payload = f"{mode}\n".encode("ascii")
    fd = os.open(resolved, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{resolved} is not a regular file")
        written = os.write(fd, payload)
        if written != len(payload):
            raise OSError(f"short write to {resolved}: {written}/{len(payload)} bytes")
    finally:
        os.close(fd)


class HybridFanBackend:
    """Coordinates verified OMEN EC linear curve with hp-wmi pwm1_enable fallback."""

    def __init__(
        self,
        dev: FanDevice,
        ec_enabled: bool = True,
        ec_max_rpm: int = 5500,
        ec_path: Path = EC_IO_PATH,
        allowed_root: Path = ALLOWED_SYSFS_ROOT,
        dry_run: bool = False,
    ) -> None:
        self.dev = dev
        self.ec_enabled = ec_enabled
        self.allowed_root = allowed_root
        self.dry_run = dry_run
        self.ec = OmenEcController(ec_path=ec_path, max_rpm=ec_max_rpm)
        self.ec_probe: Optional[EcProbeResult] = None
        self.last_hwmon_written_mode: Optional[str] = None
        self.active_target_pct: Optional[float] = None
        self.active_fan2_pct: Optional[float] = None

    @property
    def backend_name(self) -> str:
        return "ec" if (self.ec_enabled and self.ec.verified) else "hp-wmi"

    @property
    def supports_curve(self) -> bool:
        return self.ec_enabled and self.ec.verified

    def init_ec(self, live_cpu_temp_c: Optional[float] = None) -> EcProbeResult:
        rpms = read_fan_rpms(self.dev.hwmon_dir)
        self.ec_probe = self.ec.verify(live_cpu_temp_c=live_cpu_temp_c, live_fan_rpms=rpms)
        return self.ec_probe

    def read_hwmon_mode(self) -> Optional[str]:
        return read_bounded_text(self.dev.pwm_enable_path)

    def read_rpms(self) -> Dict[str, int]:
        return read_fan_rpms(self.dev.hwmon_dir)

    def apply_hwmon_mode(self, mode: str) -> bool:
        if self.dry_run:
            self.last_hwmon_written_mode = mode
            return True
        write_fan_mode(self.dev.pwm_enable_path, mode, allowed_root=self.allowed_root)
        actual = self.read_hwmon_mode()
        if actual == mode:
            self.last_hwmon_written_mode = mode
            return True
        return False

    def apply_curve_pct(self, pct: float, fan2_pct: Optional[float] = None) -> Tuple[bool, str]:
        """Apply linear fan curve percentage via EC (with optional independent FAN2 target)."""
        clamped1 = round(max(0.0, min(100.0, pct)), 1)
        clamped2 = clamped1 if fan2_pct is None else round(max(0.0, min(100.0, fan2_pct)), 1)
        if not self.supports_curve:
            return False, "ec backend not active"
        if self.dry_run:
            self.active_target_pct = clamped1
            self.active_fan2_pct = clamped2
            self.ec.manual_active = True
            self.ec.last_pct = clamped1
            self.ec.last_fan2_pct = clamped2
            if abs(clamped1 - clamped2) >= 0.5:
                return True, f"dry-run ec f1={clamped1:.0f}%/f2={clamped2:.0f}%"
            return True, f"dry-run ec {clamped1:.0f}%"
        # Ensure hp-wmi pwm1_enable is not stuck in hardware Max (0) when running sub-100% curve
        if max(clamped1, clamped2) < 99.5 and self.read_hwmon_mode() == FAN_MODE_MAX:
            self.apply_hwmon_mode(FAN_MODE_AUTO)
        u1, u2 = self.ec.set_fan_percents(clamped1, clamped2)
        self.active_target_pct = clamped1
        self.active_fan2_pct = clamped2
        if u1 != u2:
            return True, f"ec f1={clamped1:.0f}%({u1 * 100})/f2={clamped2:.0f}%({u2 * 100}) RPM"
        return True, f"ec={clamped1:.0f}% ({u1 * 100} RPM target)"

    def apply_max_fan(self) -> Tuple[bool, str]:
        """Engage full Max Fan reliably across both EC and hp-wmi."""
        if self.supports_curve:
            if not self.dry_run:
                self.ec.restore_bios_auto()
            else:
                self.ec.manual_active = False
        ok = self.apply_hwmon_mode(FAN_MODE_MAX)
        if ok:
            self.active_target_pct = 100.0
            self.active_fan2_pct = 100.0
            return True, "hwmon max (0)"
        # If hwmon write failed but EC is verified, fall back to EC 100%
        if self.supports_curve and not self.dry_run:
            self.ec.set_fan_percents(100.0, 100.0)
            self.active_target_pct = 100.0
            self.active_fan2_pct = 100.0
            return True, "ec 100%"
        return False, "failed applying max fan"

    def restore_bios_auto(self) -> Tuple[bool, str]:
        """Restore BIOS Auto mode cleanly across both EC and hp-wmi."""
        ec_err: Optional[str] = None
        if self.ec.verified or self.ec.manual_active:
            try:
                if not self.dry_run:
                    self.ec.restore_bios_auto()
                else:
                    self.ec.manual_active = False
                    self.ec.last_pct = None
                    self.ec.last_fan2_pct = None
            except OSError as exc:
                ec_err = str(exc)
        self.active_target_pct = None
        self.active_fan2_pct = None
        ok = self.apply_hwmon_mode(FAN_MODE_AUTO)
        if ec_err:
            return ok, f"hwmon auto (2), ec restore warn: {ec_err}"
        return ok, "bios auto (2)"

    def refresh_ec_keepalive(self) -> None:
        if not self.dry_run and self.supports_curve and self.ec.manual_active:
            self.ec.refresh_keepalive()
