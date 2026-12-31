"""CLI for AEXFan (AEX Ecosystem)."""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import (
    FAN_CONTROL_BIOS,
    FAN_CONTROL_CURVE,
    FAN_CONTROL_MAX,
    PROFILE_BALANCED,
    PROFILE_PERFORMANCE,
    PROFILE_SILENT,
    SYSTEM_STATE_DIR,
    VERSION,
)
from .config import Config, default_config_path
from .daemon import run_daemon
from .ec import format_ec_dump, probe_ec, read_dmi_info, read_ec_dump
from .fan_backend import discover_fan_device, mode_label
from .ipc import default_socket_path, ipc_request, ipc_subscribe
from .power import read_cpu_boost, read_cpu_governor
from .sensors import (
    D3AwareNvmlReader,
    format_temps,
    read_ac_online,
    read_bounded_text,
    read_fan_rpms,
    read_platform_profile,
    read_temperatures,
)
from .state import OwnershipStateStore, check_running_pid, secure_runtime_dir, secure_state_dir

DEFAULT_COOLDOWN_SEC = 180.0
MAX_SPIKES_CSV_READ_BYTES = 4 * 1024 * 1024


def parse_duration_sec(raw: str) -> float:
    """Parse duration like '90', '90s', '3m', '1h' into bounded seconds (15..3600)."""
    text = raw.strip().lower()
    if not text:
        raise ValueError("empty duration")
    mult = 1.0
    if text.endswith("s"):
        text = text[:-1]
    elif text.endswith("m"):
        mult = 60.0
        text = text[:-1]
    elif text.endswith("h"):
        mult = 3600.0
        text = text[:-1]
    val = float(text)
    if not math.isfinite(val) or val <= 0:
        raise ValueError(f"invalid duration {raw!r}")
    secs = val * mult
    if secs < 15.0 or secs > 3600.0:
        raise ValueError("duration must be between 15s and 60m (3600s)")
    return secs


def format_countdown(seconds: int) -> str:
    s = max(0, int(seconds))
    mins, rem = divmod(s, 60)
    if mins > 0:
        return f"{mins}m{rem:02d}s"
    return f"{rem}s"


def default_spikes_csv_path() -> Path:
    sys_csv = SYSTEM_STATE_DIR / "thermal-spikes.csv"
    if sys_csv.exists():
        return sys_csv
    return secure_state_dir() / "thermal-spikes.csv"


def load_spike_rows(csv_path: Path) -> List[Dict[str, str]]:
    """Read thermal-spikes.csv safely (O_NOFOLLOW, regular file, bounded size)."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(csv_path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"{csv_path} is not a regular file")
        chunks: List[bytes] = []
        total = 0
        while total < MAX_SPIKES_CSV_READ_BYTES:
            chunk = os.read(fd, min(65536, MAX_SPIKES_CSV_READ_BYTES - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        text = b"".join(chunks).decode("utf-8", errors="replace")
    finally:
        os.close(fd)
    reader = csv.DictReader(io.StringIO(text))
    return [row for row in reader if isinstance(row, dict) and row.get("timestamp")]


def run_spikes_cli(csv_path: Optional[Path] = None, tail: int = 15, summary_only: bool = False) -> int:
    path = csv_path or default_spikes_csv_path()
    if not path.exists():
        print(f"No thermal spikes recorded yet ({path} does not exist).")
        return 0
    try:
        rows = load_spike_rows(path)
    except OSError as exc:
        print(f"ERROR: cannot read spike log {path}: {exc}", file=sys.stderr)
        return 1
    if not rows:
        print(f"No thermal spike entries in {path}.")
        return 0

    failsafes = sum(1 for r in rows if (r.get("event") or "").strip().lower() == "failsafe")
    max_temps = []
    cpu_ws = []
    gpu_ws = []
    for r in rows:
        try:
            if r.get("max_temp_c"):
                v = float(r["max_temp_c"])
                if math.isfinite(v):
                    max_temps.append(v)
        except ValueError:
            pass
        try:
            if r.get("cpu_watts"):
                v = float(r["cpu_watts"])
                if math.isfinite(v):
                    cpu_ws.append(v)
        except ValueError:
            pass
        try:
            if r.get("gpu_watts"):
                v = float(r["gpu_watts"])
                if math.isfinite(v):
                    gpu_ws.append(v)
        except ValueError:
            pass

    peak_str = f"{max(max_temps):.1f}°C" if max_temps else "n/a"
    avg_cw = f"{(sum(cpu_ws) / len(cpu_ws)):.1f}W" if cpu_ws else "n/a"
    avg_gw = f"{(sum(gpu_ws) / len(gpu_ws)):.1f}W" if gpu_ws else "n/a"
    print(
        f"Thermal Spikes ({path}): total={len(rows)}, failsafes={failsafes}, "
        f"peak={peak_str}, avg_cpu={avg_cw}, avg_gpu={avg_gw}"
    )
    if summary_only:
        return 0

    limit = max(1, min(200, int(tail)))
    recent = rows[-limit:]
    print("")
    print(f"{'Timestamp':19}  {'Event':8}  {'Prof':4}  {'Peak':6}  {'CPU':6}  {'dGPU':6}  {'Fan%':5}  {'RPM1':5}")
    print("-" * 74)
    for r in recent:
        ts = (r.get("timestamp") or "")[:19]
        ev = (r.get("event") or "")[:8]
        prof = (r.get("profile") or "")[:4]
        pk = f"{r.get('max_temp_c') or '--'}C"
        ct = f"{r.get('cpu_temp_c') or '--'}C"
        gt = f"{r.get('dgpu_temp_c') or '--'}C"
        fp = f"{r.get('target_pct') or '--'}%"
        rpm1 = r.get("fan1_rpm") or "--"
        print(f"{ts:19}  {ev:8}  {prof:4}  {pk:>6}  {ct:>6}  {gt:>6}  {fp:>5}  {rpm1:>5}")
    return 0

SUBCOMMAND_PROFILE_MAP = {
    "silent": PROFILE_SILENT,
    "balanced": PROFILE_BALANCED,
    "perf": PROFILE_PERFORMANCE,
    "performance": PROFILE_PERFORMANCE,
}

SUBCOMMAND_FAN_MAP = {
    "curve": FAN_CONTROL_CURVE,
    "bios": FAN_CONTROL_BIOS,
    "auto": FAN_CONTROL_BIOS,
    "max": FAN_CONTROL_MAX,
}


def validate_config_cli(config_path: Path) -> int:
    if not config_path.exists():
        print(f"ERROR: config file not found: {config_path}", file=sys.stderr)
        return 1
    cfg, warnings = Config.load_with_errors(config_path, enforce_strict_perms=True)
    if warnings:
        for msg in warnings:
            print(f"INVALID: {msg}", file=sys.stderr)
        return 1
    print(
        f"OK: {config_path} is valid "
        f"(ec_curve={cfg.ec_curve_enabled}, default_profile={cfg.default_profile}, "
        f"hysteresis={cfg.curve_hysteresis_c:.1f}C, emergency>={cfg.emergency_temp_c:.1f}C, "
        f"auto_battery={cfg.auto_profile_on_battery}, failsafe>={cfg.sensor_loss_failsafe_sec:.0f}s)"
    )
    return 0


def _print_ipc_status(data: Dict[str, Any], as_json: bool = False) -> int:
    if as_json:
        print(json.dumps(data, indent=2))
        return 0
    temps = data.get("temps") or {}
    rpms = data.get("rpms") or {}
    rpm_str = ", ".join(f"{k}={v} RPM" for k, v in rpms.items()) if rpms else "n/a"
    ac = data.get("ac_online")
    ac_str = "AC" if ac is True else ("Battery" if ac is False else "n/a")
    target = data.get("target_pct")
    target2 = data.get("fan2_target_pct")
    if isinstance(target, (int, float)):
        if isinstance(target2, (int, float)) and abs(target - target2) >= 0.5:
            target_str = f"F1 {target:.0f}% / F2 {target2:.0f}%"
        else:
            target_str = f"{target:.0f}%"
    else:
        target_str = "auto"
    rem = data.get("max_remaining_sec")
    fan_mode_str = str(data.get("fan_mode"))
    if isinstance(rem, (int, float)) and rem > 0:
        fan_mode_str = f"{fan_mode_str} ({format_countdown(int(rem))} left)"
    hotspot = data.get("hotspot_sensor")
    hotspot_suffix = f" [hotspot={hotspot}]" if hotspot else ""
    watts_parts = []
    if data.get("cpu_watts") is not None:
        watts_parts.append(f"cpu={data['cpu_watts']}W")
    if data.get("gpu_watts") is not None:
        watts_parts.append(f"dgpu={data['gpu_watts']}W ({data.get('gpu_runtime_status', '?')})")
    watts_str = ", ".join(watts_parts) if watts_parts else "n/a"

    print(
        f"Daemon     : running (pid {data.get('pid')}, v{data.get('version', VERSION)}, "
        f"backend={data.get('backend')}, failsafe={data.get('failsafe_active')})"
    )
    print(
        f"Profile    : {data.get('profile')} (platform={data.get('platform_profile')}, "
        f"governor={data.get('cpu_governor')}, boost={data.get('cpu_boost')}, power={ac_str})"
    )
    print(f"Fan Mode   : {fan_mode_str} (target={target_str}, hwmon={data.get('hwmon_mode')})")
    print(f"Temps      : {format_temps(temps)}{hotspot_suffix}")
    print(f"Power Draw : {watts_str}")
    print(f"Fan RPM    : {rpm_str}")
    return 0


def print_status(
    cfg: Config,
    config_path: Path,
    as_json: bool = False,
    socket_path: Optional[Path] = None,
) -> int:
    # 1. Try live IPC query first for complete daemon telemetry
    try:
        resp = ipc_request({"cmd": "status"}, socket_path=socket_path, timeout=1.0)
        if resp.get("ok") and isinstance(resp.get("data"), dict):
            return _print_ipc_status(resp["data"], as_json=as_json)
    except OSError:
        pass

    # 2. Fallback to direct sysfs read when daemon is stopped or socket unavailable
    rt_dir = secure_runtime_dir(for_status_read=True)
    pid = check_running_pid(rt_dir / "aexfan.lock")
    daemon_str = f"running (pid {pid})" if pid and pid > 0 else ("running" if pid == -1 else "stopped")
    guard_owned = OwnershipStateStore(rt_dir / "aexfan.state").read_engaged()
    dev = discover_fan_device()
    nvml = D3AwareNvmlReader()
    try:
        temps, nvml_sample = read_temperatures(
            include_gpu=cfg.include_gpu_temp,
            include_chassis=cfg.include_chassis_temp,
            nvml_reader=nvml,
        )
    finally:
        nvml.close()
    profile = read_platform_profile() or "n/a"
    ac = read_ac_online()
    rpms = read_fan_rpms(dev.hwmon_dir) if dev else {}
    current_mode = read_bounded_text(dev.pwm_enable_path) if dev else None

    if as_json:
        print(
            json.dumps(
                {
                    "running": bool(pid),
                    "pid": pid,
                    "guard_engaged": guard_owned,
                    "config": str(config_path),
                    "platform_profile": profile,
                    "ac_online": ac,
                    "cpu_governor": read_cpu_governor(),
                    "cpu_boost": read_cpu_boost(),
                    "temps": temps,
                    "gpu_watts": nvml_sample.power_w,
                    "gpu_runtime_status": nvml_sample.runtime_status,
                    "fan_device": dev.driver if dev else None,
                    "hwmon_mode": mode_label(current_mode),
                    "rpms": rpms,
                },
                indent=2,
            )
        )
        return 0 if dev is not None else 1

    print(f"Daemon     : {daemon_str} (guard_engaged={guard_owned}, runtime={rt_dir})")
    print(f"Config     : {config_path}")
    print(
        f"Profile    : platform={profile}, governor={read_cpu_governor()}, "
        f"boost={read_cpu_boost()}, power={'AC' if ac is True else ('Battery' if ac is False else 'n/a')}"
    )
    print(f"Temps      : {format_temps(temps)}")
    if nvml_sample.power_w is not None:
        print(f"GPU Power  : {nvml_sample.power_w}W ({nvml_sample.runtime_status})")
    if dev is None:
        print("Fan Device : NOT FOUND")
        return 1
    rpm_str = ", ".join(f"{k}={v} RPM" for k, v in rpms.items()) if rpms else "n/a"
    print(f"Fan Device : {dev.driver} ({dev.pwm_enable_path}, writable={dev.writable})")
    print(f"Fan Mode   : {mode_label(current_mode)}")
    print(f"Fan RPM    : {rpm_str}")
    return 0


def run_probe_ec(dump_hex: bool = False) -> int:
    dev = discover_fan_device()
    rpms = read_fan_rpms(dev.hwmon_dir) if dev else {}
    nvml = D3AwareNvmlReader() if dump_hex else None
    try:
        temps, _ = read_temperatures(include_gpu=dump_hex, include_chassis=False, nvml_reader=nvml)
    finally:
        if nvml is not None:
            nvml.close()
    res = probe_ec(live_cpu_temp_c=temps.get("cpu"), live_fan_rpms=rpms)
    print(f"Board      : {res.board_name or 'n/a'} ({res.product_name or 'n/a'}, BIOS {res.bios_version or 'n/a'})")
    print(f"EC Path    : available={res.available}, writable={res.writable}, verified={res.verified}")
    if res.ec_cpu_temp is not None:
        print(
            f"EC Regs    : cpu(0x57)={res.ec_cpu_temp}C, gpu(0xB7)={res.ec_gpu_temp}C, "
            f"bios_ctrl(0xEC)=0x{res.ec_bios_ctrl:02x}, timer(0x63)={res.ec_timer_reg63}, "
            f"fan1(0x2E/0x34)={res.ec_fan1_reg2e}/{res.ec_fan1_reg34}, "
            f"fan2(0x2F/0x35)={res.ec_fan2_reg2f}/{res.ec_fan2_reg35}"
        )
    dgpu_part = f", dgpu={temps['dgpu']}C" if "dgpu" in temps else ""
    print(f"Live Ref   : cpu={temps.get('cpu')}C{dgpu_part}, rpms={rpms}")
    for r in res.reasons:
        print(f"Detail     : {r}")
    if dump_hex:
        raw = read_ec_dump()
        print("")
        if raw is None:
            print("EC Dump    : unavailable (run with sudo if /sys/kernel/debug/ec/ec0/io requires root)")
        else:
            print(
                format_ec_dump(
                    raw,
                    live_cpu_temp_c=temps.get("cpu"),
                    live_gpu_temp_c=temps.get("dgpu"),
                    live_fan_rpms=rpms,
                )
            )
    return 0 if res.verified else 1


def _read_os_pretty_name() -> str:
    try:
        for line in Path("/etc/os-release").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("PRETTY_NAME="):
                return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return "Linux"


def _check_gi_module(module_name: str, version: str) -> bool:
    try:
        import gi  # type: ignore

        try:
            versions = gi.Repository.get_default().enumerate_versions(module_name)
            return version in versions
        except Exception:
            gi.require_version(module_name, version)
            return True
    except Exception:
        return False


def run_doctor(config_path: Path, socket_path: Optional[Path] = None) -> int:
    """Print a copy-pasteable, read-only system diagnostic report (for troubleshooting & bug reports)."""
    import grp
    import platform

    print(f"AEXFan Doctor (v{VERSION})")
    print("=" * 48)
    print(f"OS / Kernel : {_read_os_pretty_name()} ({platform.release()})")
    print(f"Python      : {platform.python_version()} ({sys.executable})")

    board, product, bios = read_dmi_info()
    print(f"Hardware    : {product or 'n/a'} | board={board or 'n/a'} | BIOS={bios or 'n/a'}")

    # Group membership check
    uid = os.getuid()
    in_fan_group = uid == 0
    group_exists = False
    try:
        g = grp.getgrnam("aexdeck-fan")
        group_exists = True
        if g.gr_gid in os.getgroups() or g.gr_gid == os.getgid():
            in_fan_group = True
    except KeyError:
        pass
    if uid == 0:
        grp_status = "OK (running as root)"
    elif in_fan_group:
        grp_status = "OK (current session is in aexdeck-fan)"
    elif group_exists:
        grp_status = "WARN (user not in aexdeck-fan — run: sudo usermod -aG aexdeck-fan $USER && re-login)"
    else:
        grp_status = "WARN (group aexdeck-fan does not exist — install via .deb or install-system-service.sh)"
    print(f"Group Auth  : {grp_status}")

    # Config validation
    if config_path.exists():
        _, warnings = Config.load_with_errors(config_path, enforce_strict_perms=True)
        cfg_status = "OK" if not warnings else f"WARN ({'; '.join(warnings[:2])})"
    else:
        cfg_status = "WARN (file not found; defaults active)"
    print(f"Config      : {config_path} -> {cfg_status}")

    # Live IPC socket check
    sock = socket_path or default_socket_path(for_client=True)
    ipc_status = "OFFLINE"
    try:
        resp = ipc_request({"cmd": "status"}, socket_path=sock, timeout=1.0)
        if resp.get("ok") and isinstance(resp.get("data"), dict):
            d = resp["data"]
            ipc_status = (
                f"OK (pid={d.get('pid')}, backend={d.get('backend')}, "
                f"profile={d.get('profile')}, fan_mode={d.get('fan_mode')}, failsafe={d.get('failsafe_active')})"
            )
        else:
            ipc_status = f"WARN ({resp.get('error', 'unexpected response')})"
    except OSError as exc:
        ipc_status = f"OFFLINE ({exc})"
    print(f"Daemon IPC  : {sock} -> {ipc_status}")

    # Hardware fan backend & EC probe
    dev = discover_fan_device()
    if dev is not None:
        hw_mode = mode_label(read_bounded_text(dev.pwm_enable_path))
        print(f"Fan Device  : OK ({dev.driver} @ {dev.pwm_enable_path}, writable={dev.writable}, mode={hw_mode})")
    else:
        print("Fan Device  : WARN (no controllable hwmon pwm*_enable device found)")

    ec_loaded = Path("/sys/module/ec_sys").is_dir()
    ec_res = probe_ec()
    ec_detail = ec_res.reasons[0] if ec_res.reasons else "ok"
    print(
        f"EC Backend  : ec_sys_loaded={ec_loaded}, available={ec_res.available}, "
        f"writable={ec_res.writable}, verified={ec_res.verified} ({ec_detail})"
    )

    # Desktop UI / Tray optional runtimes
    ui_ok = _check_gi_module("Gtk", "4.0") and _check_gi_module("Adw", "1")
    tray_ok = _check_gi_module("Gtk", "3.0") and _check_gi_module("AyatanaAppIndicator3", "0.1")
    print(f"Desktop UI  : GTK4+Libadwaita={'OK' if ui_ok else 'missing'} | Tray(GTK3+Ayatana)={'OK' if tray_ok else 'missing'}")
    return 0


def run_watch(socket_path: Optional[Path] = None) -> int:
    try:
        for ev in ipc_subscribe(socket_path=socket_path):
            data = ev.get("data")
            if not isinstance(data, dict):
                continue
            temps = data.get("temps") or {}
            rpms = data.get("rpms") or {}
            t_str = " ".join(f"{k}:{v:.0f}C" for k, v in temps.items()) or "no-temp"
            r_str = " ".join(f"{k}:{v}" for k, v in rpms.items()) or "no-rpm"
            pct = data.get("target_pct")
            pct_str = f"{pct:.0f}%" if isinstance(pct, (int, float)) else "auto"
            ac = "AC" if data.get("ac_online") is True else ("BAT" if data.get("ac_online") is False else "?")
            print(
                f"[{data.get('profile_code','?')}/{data.get('fan_mode')}:{pct_str} "
                f"{data.get('backend')} {ac}] {t_str} | {r_str}",
                flush=True,
            )
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        print(f"ERROR: cannot connect to daemon socket ({default_socket_path()}): {exc}", file=sys.stderr)
        return 1
    return 0


def _send_ipc_command(req: Dict[str, Any], socket_path: Optional[Path] = None) -> int:
    try:
        resp = ipc_request(req, socket_path=socket_path, timeout=2.5)
    except OSError as exc:
        print(
            f"ERROR: cannot reach aexfan daemon at {socket_path or default_socket_path()}: {exc}",
            file=sys.stderr,
        )
        return 1
    if not resp.get("ok"):
        print(f"ERROR: {resp.get('error', 'unknown daemon error')}", file=sys.stderr)
        return 1
    msg = resp.get("message")
    if msg:
        print(msg)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="aexfan",
        description="AEXFan — Hardened hybrid EC/hwmon fan curve, thermal guard, and power profile CLI (AEX Ecosystem)",
    )
    parser.add_argument("--config", type=Path, default=None, help="Path to JSON config file")
    parser.add_argument("--socket", type=Path, default=None, help="Override IPC Unix socket path")
    parser.add_argument("--status", action="store_true", help="Show daemon status, sensors, RPM, and profile")
    parser.add_argument("--json", action="store_true", help="Output status in JSON format")
    parser.add_argument("--validate-config", action="store_true", help="Validate config file strictly and exit")
    parser.add_argument("--dry-run", action="store_true", help="Run daemon loop without writing to hardware")
    parser.add_argument("--daemon", action="store_true", help="Run background daemon explicitly")
    parser.add_argument("--for", dest="duration", type=str, default=None, help="Timed duration for max/cooldown (e.g. 90s, 3m, 10m)")
    parser.add_argument("--tail", type=int, default=15, help="Number of recent spike rows to show for 'spikes'")
    parser.add_argument("--summary", action="store_true", help="Show summary only for 'spikes'")
    parser.add_argument("--dump", action="store_true", help="Print read-only 256-byte EC hexdump & register hints for 'probe-ec'")
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    parser.add_argument(
        "command",
        nargs="?",
        choices=(
            "silent",
            "balanced",
            "perf",
            "performance",
            "curve",
            "bios",
            "auto",
            "max",
            "cooldown",
            "status",
            "watch",
            "spikes",
            "ui",
            "probe-ec",
            "doctor",
            "reload",
            "validate",
            "daemon",
        ),
        help="Control subcommand (e.g. silent, balanced, perf, curve, bios, max, cooldown, status, watch, spikes, ui, probe-ec, doctor)",
    )
    args = parser.parse_args(argv)

    if args.version:
        print(f"aexfan {VERSION}")
        return 0

    config_path = args.config if args.config is not None else default_config_path()

    if args.validate_config or args.command == "validate":
        return validate_config_cli(config_path)

    if args.command == "probe-ec":
        return run_probe_ec(dump_hex=args.dump)

    if args.command == "doctor":
        return run_doctor(config_path=config_path, socket_path=args.socket)

    if args.command in SUBCOMMAND_PROFILE_MAP:
        return _send_ipc_command(
            {"cmd": "set_profile", "profile": SUBCOMMAND_PROFILE_MAP[args.command]},
            socket_path=args.socket,
        )

    if args.command in SUBCOMMAND_FAN_MAP:
        req: Dict[str, Any] = {"cmd": "set_fan_mode", "mode": SUBCOMMAND_FAN_MAP[args.command]}
        if args.duration is not None:
            if SUBCOMMAND_FAN_MAP[args.command] != FAN_CONTROL_MAX:
                print("ERROR: --for duration is only supported with 'max' or 'cooldown'", file=sys.stderr)
                return 2
            try:
                req["duration_sec"] = parse_duration_sec(args.duration)
            except ValueError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 2
        return _send_ipc_command(req, socket_path=args.socket)

    if args.command == "cooldown":
        try:
            dur = parse_duration_sec(args.duration) if args.duration is not None else DEFAULT_COOLDOWN_SEC
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        return _send_ipc_command(
            {"cmd": "set_fan_mode", "mode": FAN_CONTROL_MAX, "duration_sec": dur},
            socket_path=args.socket,
        )

    if args.command == "spikes":
        return run_spikes_cli(tail=args.tail, summary_only=args.summary)

    if args.command == "reload":
        return _send_ipc_command({"cmd": "reload"}, socket_path=args.socket)

    if args.command == "watch":
        return run_watch(socket_path=args.socket)

    if args.command == "ui":
        from .ui import run_ui

        return run_ui(socket_path=args.socket, argv=["aexfan-ui"])

    if args.status or args.command == "status":
        cfg = Config.load(config_path)
        return print_status(cfg, config_path, as_json=args.json, socket_path=args.socket)

    # Default with no arguments is status (never accidentally start a daemon unless --daemon / daemon / --dry-run)
    if not args.daemon and args.command != "daemon" and not args.dry_run:
        cfg = Config.load(config_path)
        return print_status(cfg, config_path, as_json=args.json, socket_path=args.socket)

    cfg = Config.load(config_path)
    return run_daemon(cfg, config_path, dry_run=args.dry_run)
