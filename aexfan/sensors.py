"""Pure Linux sysfs + Smart D3-aware ctypes NVML telemetry (zero subprocesses)."""

from __future__ import annotations

import ctypes
import dataclasses
import math
import os
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import (
    HWMON_ROOT,
    PLATFORM_PROFILE_PATH,
    POWER_SUPPLY_ROOT,
    RAPL_ENERGY_PATH,
    RAPL_MAX_ENERGY_PATH,
)

MAX_SYSFS_READ_BYTES = 256

CPU_TEMP_DRIVERS = ("k10temp", "coretemp", "zenpower", "cpu_thermal", "x86_pkg_temp")
IGPU_TEMP_DRIVERS = ("amdgpu", "nouveau")
CHASSIS_TEMP_DRIVERS = ("acpitz",)

TEMP_INPUT_RE = re.compile(r"^temp([0-9]+)_input$")
FAN_INPUT_RE = re.compile(r"^fan([0-9]+)_input$")


def read_bounded_text(path: Path, max_bytes: int = MAX_SYSFS_READ_BYTES) -> Optional[str]:
    """Safely read a small sysfs/proc text file with non-blocking open and byte cap."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        data = os.read(fd, max_bytes)
        return data.decode("utf-8", errors="replace").strip()
    except OSError:
        return None
    finally:
        os.close(fd)


def read_fan_rpms(hwmon_dir: Path) -> Dict[str, int]:
    rpms: Dict[str, int] = {}
    try:
        entries = sorted(hwmon_dir.iterdir())
    except OSError:
        return rpms
    for child in entries:
        m = FAN_INPUT_RE.match(child.name)
        if not m:
            continue
        raw = read_bounded_text(child)
        if raw is None:
            continue
        try:
            val = int(raw)
        except ValueError:
            continue
        if val >= 0:
            rpms[f"fan{m.group(1)}"] = val
    return rpms


def read_best_hwmon_temp(hwmon_dir: Path, preferred_labels: Tuple[str, ...]) -> Optional[float]:
    candidates: List[Tuple[int, str, float]] = []
    try:
        entries = sorted(hwmon_dir.iterdir())
    except OSError:
        return None
    for child in entries:
        m = TEMP_INPUT_RE.match(child.name)
        if not m:
            continue
        num = int(m.group(1))
        raw = read_bounded_text(child)
        if raw is None:
            continue
        try:
            milli_c = float(raw)
        except ValueError:
            continue
        if not math.isfinite(milli_c):
            continue
        temp_c = round(milli_c / 1000.0, 1)
        if temp_c < -20.0 or temp_c > 150.0:
            continue
        lbl = (read_bounded_text(hwmon_dir / f"temp{num}_label") or "").lower()
        candidates.append((num, lbl, temp_c))

    if not candidates:
        return None

    for pref in preferred_labels:
        for _, lbl, temp_c in candidates:
            if temp_c > 0.0 and pref in lbl:
                return temp_c
    for _, _, temp_c in candidates:
        if temp_c > 0.0:
            return temp_c
    return candidates[0][2]


def read_sysfs_temperatures(
    include_gpu: bool = True,
    include_chassis: bool = True,
    hwmon_root: Path = HWMON_ROOT,
) -> Dict[str, float]:
    """Read CPU, iGPU, and chassis temperatures purely from Linux sysfs hwmon."""
    temps: Dict[str, float] = {}
    if not hwmon_root.is_dir():
        return temps

    try:
        entries = sorted(hwmon_root.iterdir())
    except OSError:
        return temps

    cpu_best_rank = len(CPU_TEMP_DRIVERS) + 1
    cpu_temp: Optional[float] = None
    igpu_best_rank = len(IGPU_TEMP_DRIVERS) + 1
    igpu_temp: Optional[float] = None
    chassis_temp: Optional[float] = None

    for entry in entries:
        if not entry.name.startswith("hwmon"):
            continue
        driver = (read_bounded_text(entry / "name") or "").lower()
        if driver in CPU_TEMP_DRIVERS:
            rank = CPU_TEMP_DRIVERS.index(driver)
            if rank < cpu_best_rank:
                t = read_best_hwmon_temp(entry, ("tctl", "tdie", "package id 0", "cpu"))
                if t is not None:
                    cpu_best_rank = rank
                    cpu_temp = t
        elif include_gpu and driver in IGPU_TEMP_DRIVERS:
            rank = IGPU_TEMP_DRIVERS.index(driver)
            if rank < igpu_best_rank:
                t = read_best_hwmon_temp(entry, ("edge", "junction", "gpu"))
                if t is not None:
                    igpu_best_rank = rank
                    igpu_temp = t
        elif include_chassis and driver in CHASSIS_TEMP_DRIVERS and chassis_temp is None:
            t = read_best_hwmon_temp(entry, ())
            if t is not None:
                chassis_temp = t

    if cpu_temp is not None:
        temps["cpu"] = cpu_temp
    if igpu_temp is not None:
        temps["igpu"] = igpu_temp
    if chassis_temp is not None:
        temps["chassis"] = chassis_temp
    return temps


def read_platform_profile(path: Path = PLATFORM_PROFILE_PATH) -> Optional[str]:
    return read_bounded_text(path)


def read_ac_online(power_supply_root: Path = POWER_SUPPLY_ROOT) -> Optional[bool]:
    """Return True if AC adapter is online, False if on battery, None if unknown."""
    if not power_supply_root.is_dir():
        return None
    try:
        entries = sorted(power_supply_root.iterdir())
    except OSError:
        return None

    for entry in entries:
        ps_type = (read_bounded_text(entry / "type") or "").lower()
        if ps_type == "mains" or entry.name.upper().startswith(("AC", "ADP")):
            val = read_bounded_text(entry / "online")
            if val == "1":
                return True
            if val == "0":
                return False

    # Fallback: check battery status
    for entry in entries:
        ps_type = (read_bounded_text(entry / "type") or "").lower()
        if ps_type == "battery" or entry.name.upper().startswith("BAT"):
            status = (read_bounded_text(entry / "status") or "").lower()
            if status == "discharging":
                return False
            if status in ("charging", "full", "not charging"):
                return True
    return None


def read_load_avg_1m() -> Optional[float]:
    try:
        return round(os.getloadavg()[0], 2)
    except OSError:
        return None


def find_nvidia_pci_runtime_status_path(pci_root: Path = Path("/sys/bus/pci/devices")) -> Optional[Path]:
    """Locate NVIDIA VGA/3D controller PCI power/runtime_status path."""
    if not pci_root.is_dir():
        return None
    try:
        entries = sorted(pci_root.iterdir())
    except OSError:
        return None
    for dev in entries:
        vendor = (read_bounded_text(dev / "vendor") or "").lower()
        if vendor != "0x10de":
            continue
        dev_class = (read_bounded_text(dev / "class") or "").lower()
        # 0x0300xx = VGA compatible, 0x0302xx = 3D controller
        if dev_class.startswith(("0x0300", "0x0302")):
            rt = dev / "power" / "runtime_status"
            if rt.exists():
                return rt
    return None


@dataclasses.dataclass
class NvmlSample:
    temp_c: Optional[float] = None
    power_w: Optional[float] = None
    runtime_status: str = "unavailable"


class D3AwareNvmlReader:
    """Zero-subprocess ctypes NVML reader that never wakes a D3-suspended NVIDIA dGPU."""

    NVML_TEMPERATURE_GPU = 0

    def __init__(
        self,
        pci_runtime_status_path: Optional[Path] = None,
        lib_name: str = "libnvidia-ml.so.1",
        auto_discover_pci: bool = True,
    ) -> None:
        self._pci_rt_path = (
            pci_runtime_status_path
            if pci_runtime_status_path is not None
            else (find_nvidia_pci_runtime_status_path() if auto_discover_pci else None)
        )
        self._lib_name = lib_name
        self._lib: Optional[ctypes.CDLL] = None
        self._handle: Optional[ctypes.c_void_p] = None
        self._initialized: bool = False
        self._load_failed: bool = False

    def is_gpu_active(self) -> Tuple[bool, str]:
        if self._pci_rt_path is None:
            # No NVIDIA GPU discovered on PCI bus
            return False, "absent"
        status = (read_bounded_text(self._pci_rt_path) or "unknown").lower()
        return status == "active", status

    def _ensure_init(self) -> bool:
        if self._initialized and self._lib is not None and self._handle is not None:
            return True
        if self._load_failed:
            return False
        try:
            lib = ctypes.CDLL(self._lib_name)
            if lib.nvmlInit_v2() != 0:
                return False
            handle = ctypes.c_void_p()
            if lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(handle)) != 0:
                lib.nvmlShutdown()
                return False
            self._lib = lib
            self._handle = handle
            self._initialized = True
            return True
        except OSError:
            self._load_failed = True
            return False
        except Exception:
            return False

    def read(self) -> NvmlSample:
        active, status = self.is_gpu_active()
        if not active:
            # Release NVML if GPU went to D3 suspend so we don't hold stale handle
            if self._initialized:
                self.close()
            return NvmlSample(temp_c=None, power_w=None, runtime_status=status)

        if not self._ensure_init() or self._lib is None or self._handle is None:
            return NvmlSample(temp_c=None, power_w=None, runtime_status=status)

        temp_c: Optional[float] = None
        power_w: Optional[float] = None
        try:
            t_val = ctypes.c_uint()
            t_rc = self._lib.nvmlDeviceGetTemperature(
                self._handle, self.NVML_TEMPERATURE_GPU, ctypes.byref(t_val)
            )
            if t_rc == 0:
                if 0 <= t_val.value <= 140:
                    temp_c = float(t_val.value)
            else:
                # Re-initialize cleanly on next tick (e.g. after S3 suspend/resume)
                self.close()
                return NvmlSample(temp_c=None, power_w=None, runtime_status=status)
            p_mw = ctypes.c_uint()
            if self._lib.nvmlDeviceGetPowerUsage(self._handle, ctypes.byref(p_mw)) == 0:
                power_w = round(p_mw.value / 1000.0, 1)
        except Exception:
            self.close()
        return NvmlSample(temp_c=temp_c, power_w=power_w, runtime_status=status)

    def close(self) -> None:
        if self._initialized and self._lib is not None:
            try:
                self._lib.nvmlShutdown()
            except Exception:
                pass
        self._initialized = False
        self._handle = None


class RaplPowerReader:
    """Computes live CPU package wattage from Linux RAPL energy_uj counter."""

    def __init__(
        self,
        energy_path: Path = RAPL_ENERGY_PATH,
        max_energy_path: Path = RAPL_MAX_ENERGY_PATH,
    ) -> None:
        self._energy_path = energy_path
        self._max_energy_path = max_energy_path
        self._last_uj: Optional[int] = None
        self._last_mono: Optional[float] = None
        self._max_uj: Optional[int] = None

    def read_watts(self, now_mono: float) -> Optional[float]:
        raw = read_bounded_text(self._energy_path)
        if raw is None:
            return None
        try:
            cur_uj = int(raw)
        except ValueError:
            return None

        if self._max_uj is None:
            raw_max = read_bounded_text(self._max_energy_path)
            if raw_max and raw_max.isdigit():
                self._max_uj = int(raw_max)

        prev_uj = self._last_uj
        prev_mono = self._last_mono
        self._last_uj = cur_uj
        self._last_mono = now_mono

        if prev_uj is None or prev_mono is None:
            return None
        dt = now_mono - prev_mono
        if dt <= 0.1 or dt > 30.0:
            return None

        delta_uj = cur_uj - prev_uj
        if delta_uj < 0:
            if self._max_uj and self._max_uj > prev_uj:
                delta_uj = (self._max_uj - prev_uj) + cur_uj
            else:
                return None

        watts = (delta_uj / 1_000_000.0) / dt
        if watts < 0.0 or watts > 250.0:
            return None
        return round(watts, 1)


def read_temperatures(
    include_gpu: bool = True,
    include_chassis: bool = True,
    hwmon_root: Path = HWMON_ROOT,
    nvml_reader: Optional[D3AwareNvmlReader] = None,
) -> Tuple[Dict[str, float], NvmlSample]:
    """Read combined sysfs + optional D3-aware NVML temperatures."""
    temps = read_sysfs_temperatures(
        include_gpu=include_gpu,
        include_chassis=include_chassis,
        hwmon_root=hwmon_root,
    )
    nvml_sample = NvmlSample(runtime_status="disabled")
    if include_gpu and nvml_reader is not None:
        nvml_sample = nvml_reader.read()
        if nvml_sample.temp_c is not None:
            temps["dgpu"] = nvml_sample.temp_c
    return temps, nvml_sample


def select_control_temps(
    temps: Dict[str, float],
    use_chassis: bool = False,
) -> Dict[str, float]:
    """Select thermal sensors that drive fan control & failsafe (chassis excluded by default unless primary sensors absent)."""
    if not temps:
        return {}
    if use_chassis:
        return dict(temps)
    primary = {k: v for k, v in temps.items() if k != "chassis"}
    return primary if primary else dict(temps)


class ChassisGlitchFilter:
    """Suppresses isolated 1-tick acpitz spike glitches (+20C jump) without delaying CPU/dGPU protection."""

    def __init__(self, max_single_tick_jump_c: float = 20.0) -> None:
        self.max_jump_c = max(5.0, float(max_single_tick_jump_c))
        self._last_accepted: Optional[float] = None
        self._pending_spike: Optional[float] = None

    def filter(self, raw_chassis_c: Optional[float]) -> Optional[float]:
        if raw_chassis_c is None or not math.isfinite(raw_chassis_c):
            self._pending_spike = None
            return None
        if self._last_accepted is None:
            self._last_accepted = raw_chassis_c
            return raw_chassis_c
        if (raw_chassis_c - self._last_accepted) >= self.max_jump_c:
            # Require 2 consecutive ticks to confirm a huge jump on noisy acpitz
            if self._pending_spike is not None and (self._pending_spike - self._last_accepted) >= self.max_jump_c:
                self._last_accepted = raw_chassis_c
                self._pending_spike = None
                return raw_chassis_c
            self._pending_spike = raw_chassis_c
            return self._last_accepted
        self._pending_spike = None
        self._last_accepted = raw_chassis_c
        return raw_chassis_c

    def reset(self) -> None:
        self._last_accepted = None
        self._pending_spike = None


def format_temps(temps: Dict[str, float]) -> str:
    if not temps:
        return "none"
    return ", ".join(f"{k}={v:.1f}C" for k, v in temps.items())
