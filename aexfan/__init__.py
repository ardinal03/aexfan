"""AEXFan: Hardened Linux thermal, fan curve, and power profile daemon (AEX Ecosystem)."""

from __future__ import annotations

from pathlib import Path

VERSION = "1.0.0"
IPC_PROTOCOL_VERSION = 1

SYSTEM_CONFIG_PATH = Path("/etc/aexfan/config.json")
SYSTEM_RUNTIME_DIR = Path("/run/aexfan")
SYSTEM_STATE_DIR = Path("/var/lib/aexfan")
DEFAULT_SOCKET_NAME = "control.sock"

HWMON_ROOT = Path("/sys/class/hwmon")
ALLOWED_SYSFS_ROOT = Path("/sys/devices")
PLATFORM_PROFILE_PATH = Path("/sys/firmware/acpi/platform_profile")
POWER_SUPPLY_ROOT = Path("/sys/class/power_supply")
CPUFREQ_ROOT = Path("/sys/devices/system/cpu")
CPU_BOOST_PATH = Path("/sys/devices/system/cpu/cpufreq/boost")
RAPL_ENERGY_PATH = Path("/sys/devices/virtual/powercap/intel-rapl/intel-rapl:0/energy_uj")
RAPL_MAX_ENERGY_PATH = Path("/sys/devices/virtual/powercap/intel-rapl/intel-rapl:0/max_energy_range_uj")
EC_IO_PATH = Path("/sys/kernel/debug/ec/ec0/io")
DMI_ROOT = Path("/sys/class/dmi/id")

FAN_MODE_MAX = "0"
FAN_MODE_MANUAL = "1"
FAN_MODE_AUTO = "2"
VALID_HWMON_WRITE_MODES = (FAN_MODE_MAX, FAN_MODE_AUTO)

PROFILE_SILENT = "silent"
PROFILE_BALANCED = "balanced"
PROFILE_PERFORMANCE = "performance"
VALID_PROFILES = (PROFILE_SILENT, PROFILE_BALANCED, PROFILE_PERFORMANCE)

FAN_CONTROL_CURVE = "curve"
FAN_CONTROL_BIOS = "bios"
FAN_CONTROL_MAX = "max"
VALID_FAN_CONTROL_MODES = (FAN_CONTROL_CURVE, FAN_CONTROL_BIOS, FAN_CONTROL_MAX)

PROFILE_TO_PPD = {
    PROFILE_SILENT: "power-saver",
    PROFILE_BALANCED: "balanced",
    PROFILE_PERFORMANCE: "performance",
}
PPD_TO_PROFILE = {
    "power-saver": PROFILE_SILENT,
    "cool": PROFILE_SILENT,
    "balanced": PROFILE_BALANCED,
    "performance": PROFILE_PERFORMANCE,
}

PROFILE_TO_CPU = {
    PROFILE_SILENT: ("schedutil", False),
    PROFILE_BALANCED: ("schedutil", True),
    PROFILE_PERFORMANCE: ("performance", True),
}

PROFILE_SHORT_CODE = {
    PROFILE_SILENT: "S",
    PROFILE_BALANCED: "B",
    PROFILE_PERFORMANCE: "P",
}
