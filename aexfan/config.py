"""Hardened TOCTOU-safe configuration loader and validator."""

from __future__ import annotations

import dataclasses
import json
import math
import os
import stat
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

from . import (
    PROFILE_BALANCED,
    PROFILE_PERFORMANCE,
    PROFILE_SILENT,
    SYSTEM_CONFIG_PATH,
    VALID_PROFILES,
)

MAX_CONFIG_BYTES = 128 * 1024

CurvePoint = Tuple[float, float]

DEFAULT_CURVES: Dict[str, List[CurvePoint]] = {
    PROFILE_SILENT: [
        (45.0, 0.0),
        (55.0, 22.0),
        (65.0, 35.0),
        (75.0, 50.0),
        (85.0, 65.0),
    ],
    PROFILE_BALANCED: [
        (45.0, 0.0),
        (50.0, 25.0),
        (62.0, 42.0),
        (72.0, 62.0),
        (82.0, 82.0),
        (90.0, 100.0),
    ],
    PROFILE_PERFORMANCE: [
        (40.0, 25.0),
        (45.0, 35.0),
        (58.0, 55.0),
        (70.0, 78.0),
        (80.0, 95.0),
        (86.0, 100.0),
    ],
}

KNOWN_CONFIG_KEYS = frozenset(
    {
        # Core thermal, hysteresis & failsafe
        "high_temp_c",
        "low_temp_c",
        "emergency_temp_c",
        "poll_interval_sec",
        "hot_sustain_sec",
        "cool_sustain_sec",
        "min_max_duration_sec",
        "manual_override_cooldown_sec",
        "sensor_loss_failsafe_sec",
        "include_gpu_temp",
        "include_chassis_temp",
        "control_use_chassis_temp",
        # Hybrid EC fan curve & hysteresis
        "ec_curve_enabled",
        "ec_watchdog_refresh_sec",
        "ec_max_rpm",
        "gpu_d3_fan2_ratio",
        "curve_hysteresis_c",
        "curve_min_step_pct",
        "curves",
        "default_profile",
        # Power & AC/Battery automation
        "sync_power_profiles_daemon",
        "manage_cpu_governor_boost",
        "auto_profile_on_battery",
        "battery_profile",
        # Spike CSV telemetry
        "telemetry_csv_enabled",
        "telemetry_spike_temp_c",
        "telemetry_max_bytes",
    }
)


def _reject_nonfinite_json(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token!r}")


def log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def local_config_path() -> Path:
    return Path(__file__).resolve().parent.parent / "config.json"


def default_config_path() -> Path:
    if SYSTEM_CONFIG_PATH.exists():
        return SYSTEM_CONFIG_PATH
    return local_config_path()


def _clone_default_curves() -> Dict[str, List[CurvePoint]]:
    return {k: list(v) for k, v in DEFAULT_CURVES.items()}


@dataclasses.dataclass
class Config:
    # hp-wmi Auto<->Max hysteresis fallback & universal emergency thresholds
    high_temp_c: float = 85.0
    low_temp_c: float = 75.0
    emergency_temp_c: float = 92.0
    poll_interval_sec: float = 2.0
    hot_sustain_sec: float = 4.0
    cool_sustain_sec: float = 10.0
    min_max_duration_sec: float = 30.0
    manual_override_cooldown_sec: float = 60.0
    sensor_loss_failsafe_sec: float = 10.0
    include_gpu_temp: bool = True
    include_chassis_temp: bool = True
    control_use_chassis_temp: bool = False

    # Hybrid EC fan curve
    ec_curve_enabled: bool = True
    ec_watchdog_refresh_sec: float = 30.0
    ec_max_rpm: int = 5500
    gpu_d3_fan2_ratio: float = 0.75
    curve_hysteresis_c: float = 5.0
    curve_min_step_pct: float = 4.0
    curves: Dict[str, List[CurvePoint]] = dataclasses.field(default_factory=_clone_default_curves)
    default_profile: str = PROFILE_BALANCED

    # Power & AC/Battery automation
    sync_power_profiles_daemon: bool = True
    manage_cpu_governor_boost: bool = True
    auto_profile_on_battery: bool = True
    battery_profile: str = PROFILE_SILENT

    # Lightweight spike CSV logging
    telemetry_csv_enabled: bool = True
    telemetry_spike_temp_c: float = 80.0
    telemetry_max_bytes: int = 2 * 1024 * 1024

    def curve_for_profile(self, profile: str) -> List[CurvePoint]:
        return self.curves.get(profile, self.curves.get(PROFILE_BALANCED, DEFAULT_CURVES[PROFILE_BALANCED]))

    def to_public_dict(self) -> Dict[str, Any]:
        """Serialize safe read-only config fields (curves & thresholds) for IPC/UI clients."""
        return {
            "default_profile": self.default_profile,
            "battery_profile": self.battery_profile,
            "auto_profile_on_battery": self.auto_profile_on_battery,
            "ec_curve_enabled": self.ec_curve_enabled,
            "ec_max_rpm": self.ec_max_rpm,
            "gpu_d3_fan2_ratio": self.gpu_d3_fan2_ratio,
            "curve_hysteresis_c": self.curve_hysteresis_c,
            "curve_min_step_pct": self.curve_min_step_pct,
            "high_temp_c": self.high_temp_c,
            "low_temp_c": self.low_temp_c,
            "emergency_temp_c": self.emergency_temp_c,
            "control_use_chassis_temp": self.control_use_chassis_temp,
            "poll_interval_sec": self.poll_interval_sec,
            "curves": {
                prof: [[float(t), float(p)] for t, p in pts]
                for prof, pts in self.curves.items()
            },
        }

    @classmethod
    def load_with_errors(
        cls,
        path: Path,
        enforce_strict_perms: bool = True,
    ) -> Tuple["Config", List[str]]:
        cfg = cls()
        warnings: List[str] = []
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return cfg, warnings
        except OSError as exc:
            warnings.append(f"cannot safely open config {path} ({exc}); using defaults")
            return cfg, warnings

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                warnings.append(f"config {path} is not a regular file; using defaults")
                return cfg, warnings
            if enforce_strict_perms:
                if st.st_uid not in (0, os.getuid()):
                    warnings.append(
                        f"config {path} owned by untrusted uid {st.st_uid} "
                        f"(expected root or {os.getuid()}); using defaults"
                    )
                    return cfg, warnings
                if st.st_mode & 0o022:
                    warnings.append(
                        f"config {path} is group/world writable "
                        f"(mode {oct(stat.S_IMODE(st.st_mode))}); using defaults"
                    )
                    return cfg, warnings
            if st.st_size > MAX_CONFIG_BYTES:
                warnings.append(f"config {path} exceeds {MAX_CONFIG_BYTES} bytes; using defaults")
                return cfg, warnings

            chunks: List[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, 4096)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_CONFIG_BYTES:
                    warnings.append(
                        f"config {path} exceeded {MAX_CONFIG_BYTES} bytes during read; using defaults"
                    )
                    return cfg, warnings
                chunks.append(chunk)
            content = b"".join(chunks).decode("utf-8")
        except Exception as exc:
            warnings.append(f"failed reading config {path} ({exc}); using defaults")
            return cfg, warnings
        finally:
            os.close(fd)

        try:
            raw = json.loads(content, parse_constant=_reject_nonfinite_json)
        except Exception as exc:
            warnings.append(f"failed to parse config {path} ({exc}); using defaults")
            return cfg, warnings
        if not isinstance(raw, dict):
            warnings.append(f"config {path} must contain a JSON object; using defaults")
            return cfg, warnings

        unknown = sorted(k for k in raw.keys() if k not in KNOWN_CONFIG_KEYS)
        if unknown:
            warnings.append(f"ignoring unknown config key(s): {', '.join(unknown)}")

        def _float(key: str, default: float, lo: float, hi: float) -> float:
            if key not in raw:
                return default
            val = raw[key]
            if isinstance(val, bool):
                warnings.append(f"invalid bool for {key}; using {default}")
                return default
            try:
                num = float(val)
            except (TypeError, ValueError):
                warnings.append(f"invalid number for {key}; using {default}")
                return default
            if not math.isfinite(num):
                warnings.append(f"non-finite number for {key}; using {default}")
                return default
            clamped = max(lo, min(hi, num))
            if clamped != num:
                warnings.append(f"clamped {key} from {num} to {clamped} (allowed {lo}..{hi})")
            return clamped

        def _int(key: str, default: int, lo: int, hi: int) -> int:
            if key not in raw:
                return default
            val = raw[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                warnings.append(f"invalid int for {key}; using {default}")
                return default
            num = int(val)
            clamped = max(lo, min(hi, num))
            if clamped != num:
                warnings.append(f"clamped {key} from {num} to {clamped} (allowed {lo}..{hi})")
            return clamped

        cfg.high_temp_c = _float("high_temp_c", cfg.high_temp_c, 50.0, 105.0)
        cfg.low_temp_c = _float("low_temp_c", cfg.low_temp_c, 40.0, cfg.high_temp_c - 2.0)
        cfg.emergency_temp_c = _float(
            "emergency_temp_c",
            max(cfg.emergency_temp_c, cfg.high_temp_c + 3.0),
            cfg.high_temp_c,
            110.0,
        )
        cfg.poll_interval_sec = _float("poll_interval_sec", cfg.poll_interval_sec, 0.5, 30.0)
        cfg.hot_sustain_sec = _float("hot_sustain_sec", cfg.hot_sustain_sec, 0.0, 60.0)
        cfg.cool_sustain_sec = _float("cool_sustain_sec", cfg.cool_sustain_sec, 0.0, 120.0)
        cfg.min_max_duration_sec = _float("min_max_duration_sec", cfg.min_max_duration_sec, 0.0, 300.0)
        cfg.manual_override_cooldown_sec = _float(
            "manual_override_cooldown_sec", cfg.manual_override_cooldown_sec, 0.0, 600.0
        )
        cfg.sensor_loss_failsafe_sec = _float(
            "sensor_loss_failsafe_sec", cfg.sensor_loss_failsafe_sec, 2.0, 120.0
        )

        cfg.ec_watchdog_refresh_sec = _float(
            "ec_watchdog_refresh_sec", cfg.ec_watchdog_refresh_sec, 5.0, 90.0
        )
        cfg.ec_max_rpm = _int("ec_max_rpm", cfg.ec_max_rpm, 3000, 7500)
        cfg.gpu_d3_fan2_ratio = _float("gpu_d3_fan2_ratio", cfg.gpu_d3_fan2_ratio, 0.5, 1.0)
        cfg.curve_hysteresis_c = _float("curve_hysteresis_c", cfg.curve_hysteresis_c, 0.0, 15.0)
        cfg.curve_min_step_pct = _float("curve_min_step_pct", cfg.curve_min_step_pct, 0.0, 20.0)
        cfg.telemetry_spike_temp_c = _float(
            "telemetry_spike_temp_c", cfg.telemetry_spike_temp_c, 50.0, 105.0
        )
        cfg.telemetry_max_bytes = _int(
            "telemetry_max_bytes", cfg.telemetry_max_bytes, 64 * 1024, 50 * 1024 * 1024
        )

        for bool_key in (
            "include_gpu_temp",
            "include_chassis_temp",
            "control_use_chassis_temp",
            "ec_curve_enabled",
            "sync_power_profiles_daemon",
            "manage_cpu_governor_boost",
            "auto_profile_on_battery",
            "telemetry_csv_enabled",
        ):
            if bool_key in raw:
                if isinstance(raw[bool_key], bool):
                    setattr(cfg, bool_key, raw[bool_key])
                else:
                    warnings.append(f"invalid non-bool for {bool_key}; keeping default")

        for prof_key in ("default_profile", "battery_profile"):
            if prof_key in raw:
                val = raw[prof_key]
                if isinstance(val, str) and val in VALID_PROFILES:
                    setattr(cfg, prof_key, val)
                else:
                    warnings.append(
                        f"invalid {prof_key} {val!r} (expected one of {', '.join(VALID_PROFILES)}); keeping default"
                    )

        if "curves" in raw:
            cfg.curves = _parse_curves(raw["curves"], warnings)

        return cfg, warnings

    @classmethod
    def load(cls, path: Path, enforce_strict_perms: bool = True) -> "Config":
        cfg, warnings = cls.load_with_errors(path, enforce_strict_perms=enforce_strict_perms)
        for msg in warnings:
            log(f"WARN: {msg}")
        return cfg


def _parse_curves(raw_curves: Any, warnings: List[str]) -> Dict[str, List[CurvePoint]]:
    curves = _clone_default_curves()
    if not isinstance(raw_curves, dict):
        warnings.append("invalid curves section (must be object); using default curves")
        return curves

    for prof, pts_raw in raw_curves.items():
        if prof not in VALID_PROFILES:
            warnings.append(f"ignoring unknown curve profile {prof!r}")
            continue
        if not isinstance(pts_raw, list) or len(pts_raw) < 2:
            warnings.append(f"curve {prof!r} must have at least 2 [temp_c, fan_pct] points; keeping default")
            continue
        parsed: List[CurvePoint] = []
        valid = True
        for item in pts_raw:
            if not isinstance(item, list) or len(item) != 2:
                valid = False
                break
            t_raw, p_raw = item
            if isinstance(t_raw, bool) or isinstance(p_raw, bool):
                valid = False
                break
            try:
                t_val = float(t_raw)
                p_val = float(p_raw)
            except (TypeError, ValueError):
                valid = False
                break
            if not (math.isfinite(t_val) and math.isfinite(p_val)):
                valid = False
                break
            t_clamped = max(20.0, min(110.0, t_val))
            p_clamped = max(0.0, min(100.0, p_val))
            if t_clamped != t_val or p_clamped != p_val:
                warnings.append(f"clamped curve point ({t_val}, {p_val}) in {prof!r}")
            parsed.append((t_clamped, p_clamped))
        if not valid:
            warnings.append(f"invalid points in curve {prof!r}; keeping default")
            continue
        parsed.sort(key=lambda pair: pair[0])
        # Enforce strictly increasing temps and non-decreasing fan %
        deduped: List[CurvePoint] = []
        for t_val, p_val in parsed:
            if deduped and abs(t_val - deduped[-1][0]) < 0.1:
                warnings.append(f"duplicate temp {t_val} in curve {prof!r}; keeping higher pct")
                deduped[-1] = (t_val, max(deduped[-1][1], p_val))
            else:
                if deduped and p_val < deduped[-1][1]:
                    warnings.append(
                        f"non-monotonic fan pct in curve {prof!r} at {t_val}C; clamping to {deduped[-1][1]}%"
                    )
                    p_val = deduped[-1][1]
                deduped.append((t_val, p_val))
        if len(deduped) < 2:
            warnings.append(f"curve {prof!r} collapsed below 2 distinct temps; keeping default")
            continue
        curves[prof] = deduped

    return curves
