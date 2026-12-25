"""Safe HP OMEN 15-en0xxx (board 8787) ACPI EC fan curve backend with read-only probe verification."""

from __future__ import annotations

import dataclasses
import os
import stat
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import DMI_ROOT, EC_IO_PATH
from .sensors import read_bounded_text

# HP OMEN 15-en0xxx (2020 AMD Renoir, board 8787) register layout (omen-fan / nbfc compatible).
# Writes are NEVER enabled until read-only probe verifies board compatibility and live register sanity.
SUPPORTED_BOARD_PREFIXES = ("8787", "8786", "8788", "878A", "878B")

REG_FAN1_SPEED_SET = 0x34  # Target speed in 100-RPM units (0..55 => 0..5500 RPM)
REG_FAN2_SPEED_SET = 0x35  # Target speed in 100-RPM units (0..55 => 0..5500 RPM)
REG_FAN1_SPEED_PCT = 0x2E  # Live fan 1 speed (100-RPM units or %)
REG_FAN2_SPEED_PCT = 0x2F  # Live fan 2 speed (100-RPM units or %)
REG_CPU_TEMP = 0x57        # EC CPU temp in deg C
REG_GPU_TEMP = 0xB7        # EC GPU temp in deg C
REG_THERMAL_POLICY = 0x95  # Performance/thermal mode byte
REG_TIMER_COUNTDOWN = 0x63 # Countdown timer (seconds) before EC resets manual speed (~120s)
REG_BIOS_CONTROL = 0xEC    # 0x00 = BIOS Auto enabled, 0x06 = BIOS Auto disabled (manual EC control)
REG_FAN_STATE = 0xF4       # 0x00 = Auto/normal, 0x02 = Manual override

BIOS_CTRL_ENABLE = 0x00
BIOS_CTRL_DISABLE = 0x06
TIMER_KEEPALIVE_VAL = 0x78  # 120 seconds countdown refresh

EC_SIZE_BYTES = 256


@dataclasses.dataclass
class EcProbeResult:
    available: bool
    writable: bool
    verified: bool
    board_name: str
    product_name: str
    bios_version: str
    ec_cpu_temp: Optional[int] = None
    ec_gpu_temp: Optional[int] = None
    ec_fan1_reg2e: Optional[int] = None
    ec_fan2_reg2f: Optional[int] = None
    ec_fan1_reg34: Optional[int] = None
    ec_fan2_reg35: Optional[int] = None
    ec_bios_ctrl: Optional[int] = None
    ec_timer_reg63: Optional[int] = None
    reasons: List[str] = dataclasses.field(default_factory=list)


def read_dmi_info(dmi_root: Path = DMI_ROOT) -> Tuple[str, str, str]:
    board = read_bounded_text(dmi_root / "board_name") or ""
    product = read_bounded_text(dmi_root / "product_name") or ""
    bios = read_bounded_text(dmi_root / "bios_version") or ""
    return board, product, bios


def read_ec_dump(ec_path: Path = EC_IO_PATH) -> Optional[bytes]:
    """Read 256-byte EC address space safely (read-only, O_NOFOLLOW)."""
    try:
        fd = os.open(ec_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        data = os.pread(fd, EC_SIZE_BYTES, 0)
        return data if len(data) == EC_SIZE_BYTES else None
    except OSError:
        return None
    finally:
        os.close(fd)


def _check_ec_access(ec_path: Path) -> Tuple[bool, bool, Optional[str]]:
    """Return (available, writable, err_reason) distinguishing PermissionError vs missing/unsafe file."""
    try:
        fd = os.open(ec_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except PermissionError:
        return True, False, f"permission denied reading {ec_path} (run with: sudo aexfan probe-ec)"
    except FileNotFoundError:
        return False, False, f"{ec_path} missing (load ec_sys with write_support=1)"
    except OSError as exc:
        return False, False, f"cannot open {ec_path}: {exc}"
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False, False, f"{ec_path} is not a regular file"
    finally:
        os.close(fd)
    return True, os.access(ec_path, os.R_OK | os.W_OK), None


def format_ec_dump(
    dump: bytes,
    live_cpu_temp_c: Optional[float] = None,
    live_gpu_temp_c: Optional[float] = None,
    live_fan_rpms: Optional[Dict[str, int]] = None,
) -> str:
    """Format a read-only 256-byte EC hexdump plus candidate register hints for board verification."""
    if len(dump) < EC_SIZE_BYTES:
        return "ERROR: incomplete EC dump"
    lines: List[str] = ["      " + " ".join(f"{col:02x}" for col in range(16))]
    for row in range(0, EC_SIZE_BYTES, 16):
        chunk = dump[row : row + 16]
        hex_str = " ".join(f"{b:02x}" for b in chunk)
        lines.append(f"0x{row:02x}: {hex_str}")

    hints: List[str] = []
    if live_cpu_temp_c is not None:
        cands = [
            f"0x{i:02x}={dump[i]}C"
            for i in range(EC_SIZE_BYTES)
            if 20 <= dump[i] <= 115 and abs(dump[i] - live_cpu_temp_c) <= 8.0
        ]
        hints.append(f"CPU ({live_cpu_temp_c:.1f}C) candidates : " + (", ".join(cands[:12]) if cands else "none"))
    if live_gpu_temp_c is not None:
        cands = [
            f"0x{i:02x}={dump[i]}C"
            for i in range(EC_SIZE_BYTES)
            if 20 <= dump[i] <= 115 and abs(dump[i] - live_gpu_temp_c) <= 8.0
        ]
        hints.append(f"dGPU ({live_gpu_temp_c:.1f}C) candidates: " + (", ".join(cands[:12]) if cands else "none"))
    if live_fan_rpms:
        for fname, rpm in sorted(live_fan_rpms.items()):
            if rpm >= 500:
                target_u = rpm / 100.0
                cands = [
                    f"0x{i:02x}={dump[i]}"
                    for i in range(EC_SIZE_BYTES)
                    if 5 <= dump[i] <= 75 and abs(dump[i] - target_u) <= 3.0
                ]
                hints.append(f"{fname} ({rpm} RPM ~{target_u:.0f}) cands: " + (", ".join(cands[:12]) if cands else "none"))
    if hints:
        lines.append("")
        lines.extend(hints)
    return "\n".join(lines)


def probe_ec(
    ec_path: Path = EC_IO_PATH,
    dmi_root: Path = DMI_ROOT,
    live_cpu_temp_c: Optional[float] = None,
    live_fan_rpms: Optional[Dict[str, int]] = None,
) -> EcProbeResult:
    """Strictly verify board + EC registers read-only before allowing any EC writes."""
    board, product, bios = read_dmi_info(dmi_root)
    avail, writable, access_err = _check_ec_access(ec_path)
    result = EcProbeResult(
        available=avail,
        writable=writable,
        verified=False,
        board_name=board,
        product_name=product,
        bios_version=bios,
    )

    if not board or not any(board.upper().startswith(pfx) for pfx in SUPPORTED_BOARD_PREFIXES):
        result.reasons.append(f"board {board!r} not in verified OMEN 15-en0xxx allowlist")
        return result

    if access_err is not None:
        result.reasons.append(access_err)
        return result

    dump = read_ec_dump(ec_path)
    if dump is None:
        result.reasons.append(f"cannot read 256-byte EC dump from {ec_path}")
        return result

    result.ec_cpu_temp = dump[REG_CPU_TEMP]
    result.ec_gpu_temp = dump[REG_GPU_TEMP]
    result.ec_fan1_reg2e = dump[REG_FAN1_SPEED_PCT]
    result.ec_fan2_reg2f = dump[REG_FAN2_SPEED_PCT]
    result.ec_fan1_reg34 = dump[REG_FAN1_SPEED_SET]
    result.ec_fan2_reg35 = dump[REG_FAN2_SPEED_SET]
    result.ec_bios_ctrl = dump[REG_BIOS_CONTROL]
    result.ec_timer_reg63 = dump[REG_TIMER_COUNTDOWN]

    # Sanity check 1: EC CPU temp register must be a plausible temperature (15..115 C)
    if not (15 <= result.ec_cpu_temp <= 115):
        result.reasons.append(f"EC reg 0x57 CPU temp implausible ({result.ec_cpu_temp})")
        return result

    # Sanity check 2: If live k10temp is available, EC CPU temp should be reasonably close (within 25 C)
    if live_cpu_temp_c is not None and abs(result.ec_cpu_temp - live_cpu_temp_c) > 25.0:
        result.reasons.append(
            f"EC reg 0x57 ({result.ec_cpu_temp}C) diverges from k10temp ({live_cpu_temp_c:.1f}C)"
        )
        return result

    # Sanity check 3: BIOS control register must be a known state (0x00 auto or 0x06 manual)
    if result.ec_bios_ctrl not in (BIOS_CTRL_ENABLE, BIOS_CTRL_DISABLE):
        result.reasons.append(
            f"EC reg 0xEC BIOS control has unexpected value 0x{result.ec_bios_ctrl:02x} (expected 0x00 or 0x06)"
        )
        return result

    # Sanity check 4: If live fan RPMs exist, verify fan speed registers look sane (0..100)
    if result.ec_fan1_reg34 > 100 or result.ec_fan2_reg35 > 100:
        result.reasons.append(
            f"EC fan target regs 0x34={result.ec_fan1_reg34}, 0x35={result.ec_fan2_reg35} out of range 0..100"
        )
        return result

    if live_fan_rpms:
        f1 = live_fan_rpms.get("fan1")
        if f1 is not None and f1 >= 1500:
            # On OMEN 15-en0xxx, 0x2E/0x34 are in 100-RPM units (e.g. 24 => 2400 RPM) or % (0..100).
            # Check that at least one of reg2e/reg34 is non-zero when fan1 is spinning >= 1500 RPM.
            if result.ec_fan1_reg2e == 0 and result.ec_fan1_reg34 == 0:
                result.reasons.append(
                    f"fan1 is {f1} RPM but EC regs 0x2E/0x34 are both 0 (register layout mismatch)"
                )
                return result

    result.verified = True
    result.reasons.append("OMEN 15-en0xxx EC register sanity checks passed")
    return result


class OmenEcController:
    """Writes verified OMEN 15-en0xxx EC fan registers with keepalive and safe BIOS Auto restore."""

    def __init__(
        self,
        ec_path: Path = EC_IO_PATH,
        max_rpm: int = 5500,
        dmi_root: Path = DMI_ROOT,
    ) -> None:
        self.ec_path = ec_path
        self.max_rpm = max(3000, min(7500, int(max_rpm)))
        self.dmi_root = dmi_root
        self.verified: bool = False
        self.manual_active: bool = False
        self.last_pct: Optional[float] = None
        self.last_fan2_pct: Optional[float] = None
        self.last_probe: Optional[EcProbeResult] = None

    def verify(
        self,
        live_cpu_temp_c: Optional[float] = None,
        live_fan_rpms: Optional[Dict[str, int]] = None,
    ) -> EcProbeResult:
        res = probe_ec(
            ec_path=self.ec_path,
            dmi_root=self.dmi_root,
            live_cpu_temp_c=live_cpu_temp_c,
            live_fan_rpms=live_fan_rpms,
        )
        self.last_probe = res
        self.verified = res.verified and res.writable
        return res

    def _write_reg(self, offset: int, value: int) -> None:
        if not self.verified:
            raise RuntimeError("refusing EC write: EC controller not verified")
        if not (0 <= offset < EC_SIZE_BYTES) or not (0 <= value <= 255):
            raise ValueError(f"invalid EC write offset=0x{offset:02x} value=0x{value:02x}")
        fd = os.open(self.ec_path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"{self.ec_path} is not a regular file")
            written = os.pwrite(fd, bytes([value]), offset)
            if written != 1:
                raise OSError(f"short EC pwrite at 0x{offset:02x}")
        finally:
            os.close(fd)

    def _read_reg(self, offset: int) -> Optional[int]:
        try:
            fd = os.open(self.ec_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            return None
        try:
            data = os.pread(fd, 1, offset)
            return data[0] if len(data) == 1 else None
        except OSError:
            return None
        finally:
            os.close(fd)

    def pct_to_speed_units(self, pct: float) -> int:
        clamped = max(0.0, min(100.0, pct))
        max_units = max(1, min(65, round(self.max_rpm / 100.0)))
        return int(round((clamped / 100.0) * max_units))

    def set_fan_percents(self, fan1_pct: float, fan2_pct: Optional[float] = None) -> Tuple[int, int]:
        """Disable BIOS Auto and apply independent FAN1 (CPU) & FAN2 (GPU) targets + refresh timer."""
        p1 = max(0.0, min(100.0, float(fan1_pct)))
        p2 = p1 if fan2_pct is None else max(0.0, min(100.0, float(fan2_pct)))
        u1 = self.pct_to_speed_units(p1)
        u2 = self.pct_to_speed_units(p2)
        self._write_reg(REG_BIOS_CONTROL, BIOS_CTRL_DISABLE)
        self._write_reg(REG_FAN1_SPEED_SET, u1)
        self._write_reg(REG_FAN2_SPEED_SET, u2)
        self._write_reg(REG_TIMER_COUNTDOWN, TIMER_KEEPALIVE_VAL)
        self.manual_active = True
        self.last_pct = p1
        self.last_fan2_pct = p2
        return u1, u2

    def set_fan_percent(self, pct: float) -> int:
        """Disable BIOS Auto and apply target fan percentage to both fans (backward-compatible)."""
        u1, _ = self.set_fan_percents(pct, pct)
        return u1

    def refresh_keepalive(self) -> None:
        """Refresh EC countdown timer so OMEN EC does not auto-reset manual curve after ~120s."""
        if not self.manual_active or self.last_pct is None:
            return
        self.set_fan_percents(self.last_pct, self.last_fan2_pct)

    def restore_bios_auto(self) -> None:
        """Hand fan speed control cleanly back to HP BIOS/EC."""
        if not self.verified:
            self.manual_active = False
            self.last_pct = None
            self.last_fan2_pct = None
            return
        self._write_reg(REG_BIOS_CONTROL, BIOS_CTRL_ENABLE)
        self._write_reg(REG_FAN1_SPEED_SET, 0)
        self._write_reg(REG_FAN2_SPEED_SET, 0)
        self.manual_active = False
        self.last_pct = None
        self.last_fan2_pct = None
