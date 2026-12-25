"""Ultra-compact hardened GTK3 + AyatanaAppIndicator3 System Tray client for AEXFan."""

from __future__ import annotations

import math
import os
import queue
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import (
    FAN_CONTROL_BIOS,
    FAN_CONTROL_CURVE,
    FAN_CONTROL_MAX,
    PROFILE_BALANCED,
    PROFILE_PERFORMANCE,
    PROFILE_SHORT_CODE,
    PROFILE_SILENT,
)
from .ipc import default_socket_path, ipc_request, ipc_subscribe

_PROFILE_SHORT_TITLE: Dict[str, str] = {
    PROFILE_SILENT: "Silent",
    PROFILE_BALANCED: "Balanced",
    PROFILE_PERFORMANCE: "Performance",
}

_FAN_SHORT_TITLE: Dict[str, str] = {
    FAN_CONTROL_CURVE: "Curve",
    FAN_CONTROL_BIOS: "BIOS",
    FAN_CONTROL_MAX: "Max",
}

_TRUSTED_SYSTEMD_RUN = (
    Path("/usr/bin/systemd-run"),
    Path("/bin/systemd-run"),
)
_LAUNCH_COOLDOWN_SEC = 1.0
_ALERT_COOLDOWN_SEC = 300.0
_CMD_QUEUE_MAX = 8


def _is_trusted_executable(path: Path) -> bool:
    """Verify path resolves to a regular, executable file owned by root or current UID, not group/world writable."""
    try:
        resolved = path.resolve(strict=True)
        st = os.stat(resolved)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False
    if st.st_uid not in (0, os.getuid()):
        return False
    if st.st_mode & 0o022:
        return False
    if not os.access(resolved, os.X_OK):
        return False
    return True


def _finite_number(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def format_tray_label(data: Dict[str, Any]) -> str:
    """Build compact Top Bar label like '62°C B' or '85°C P!'."""
    max_temp = _finite_number(data.get("max_temp_c"))
    raw_code = data.get("profile_code") or PROFILE_SHORT_CODE.get(str(data.get("profile", "")), "?")
    code = str(raw_code).strip()[:2] or "?"
    failsafe = bool(data.get("failsafe_active"))
    fan_mode = str(data.get("fan_mode", ""))
    suffix = "!" if (failsafe or fan_mode == FAN_CONTROL_MAX) else ""
    if max_temp is not None:
        return f"{int(round(max_temp))}°C {code}{suffix}"
    return f"--°C {code}{suffix}"


def format_profile_menu_label(data: Optional[Dict[str, Any]]) -> str:
    """Build compact parent label like 'Profile (Balanced)'."""
    if not data:
        return "Profile (--)"
    prof = str(data.get("profile", ""))
    name = _PROFILE_SHORT_TITLE.get(prof, "--")
    return f"Profile ({name})"


def format_fan_menu_label(data: Optional[Dict[str, Any]]) -> str:
    """Build compact parent label like 'Fan Mode (Curve)', 'Fan Mode (Max 2m)', or 'Fan Mode (Failsafe!)'."""
    if not data:
        return "Fan Mode (--)"
    if data.get("failsafe_active"):
        return "Fan Mode (Failsafe!)"
    fmode = str(data.get("fan_mode", ""))
    rem = _finite_number(data.get("max_remaining_sec"))
    if fmode == FAN_CONTROL_MAX and rem is not None and rem > 0:
        secs = int(round(rem))
        span = f"{(secs + 59) // 60}m" if secs >= 60 else f"{secs}s"
        return f"Fan Mode (Max {span})"
    name = _FAN_SHORT_TITLE.get(fmode, "--")
    return f"Fan Mode ({name})"


def send_desktop_notification(summary: str, body: str, urgency: int = 2) -> bool:
    """Send a lightweight GNOME desktop notification over session D-Bus (zero subprocesses)."""
    try:
        from gi.repository import Gio, GLib  # type: ignore

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        hints = {"urgency": GLib.Variant("y", max(0, min(2, int(urgency))))}
        bus.call_sync(
            "org.freedesktop.Notifications",
            "/org/freedesktop/Notifications",
            "org.freedesktop.Notifications",
            "Notify",
            GLib.Variant(
                "(susssasa{sv}i)",
                (
                    "AEXFan",
                    0,
                    "dialog-warning-symbolic",
                    summary[:100],
                    body[:240],
                    [],
                    hints,
                    8000,
                ),
            ),
            GLib.VariantType("(u)"),
            Gio.DBusCallFlags.NONE,
            1500,
            None,
        )
        return True
    except Exception:
        return False


def resolve_ui_command(socket_path: Optional[Path] = None) -> List[str]:
    """Resolve trusted executable command to launch the GTK4/Libadwaita UI (never trusts raw $PATH)."""
    repo_bin = Path(__file__).resolve().parent.parent / "bin" / "aexfan-ui"
    candidates = (
        repo_bin,
        Path("/usr/local/libexec/aexfan-ui"),
        Path("/usr/local/bin/aexfan-ui"),
    )
    cmd: Optional[List[str]] = None
    for cand in candidates:
        if _is_trusted_executable(cand):
            cmd = [str(cand.resolve())]
            break
    if cmd is None:
        for cli_cand in (Path("/usr/local/libexec/aexfan"), Path("/usr/local/bin/aexfan")):
            if _is_trusted_executable(cli_cand):
                cmd = [str(cli_cand.resolve()), "ui"]
                break
    if cmd is None:
        cmd = [sys.executable, "-I", "-B", "-m", "aexfan.cli", "ui"]
    if socket_path is not None:
        cmd.extend(["--socket", str(socket_path)])
    return cmd


def _resolve_systemd_run() -> Optional[str]:
    for cand in _TRUSTED_SYSTEMD_RUN:
        if _is_trusted_executable(cand):
            return str(cand.resolve())
    return None


def launch_dashboard_ui(socket_path: Optional[Path] = None) -> bool:
    """Launch or focus the GTK4 UI outside aexfan-tray.service's 80M cgroup."""
    ui_cmd = resolve_ui_command(socket_path=socket_path)
    systemd_run = _resolve_systemd_run()
    if systemd_run:
        try:
            res = subprocess.run(
                [
                    systemd_run,
                    "--user",
                    "--collect",
                    "--no-block",
                    "--quiet",
                    "--setenv=PYTHONSAFEPATH=1",
                    "--setenv=PYTHONHASHSEED=random",
                    "--",
                    *ui_cmd,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                timeout=3.0,
                check=False,
            )
            if res.returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass

    try:
        subprocess.Popen(
            ui_cmd,
            start_new_session=True,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError as exc:
        print(f"aexfan-tray: failed to launch UI ({ui_cmd}): {exc}", file=sys.stderr, flush=True)
        return False


def run_tray(socket_path: Optional[Path] = None) -> int:
    try:
        import gi  # type: ignore

        gi.require_version("Gtk", "3.0")
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3, GLib, Gtk  # type: ignore
    except Exception as exc:
        print(f"ERROR: GTK3 / AyatanaAppIndicator3 unavailable: {exc}", file=sys.stderr)
        return 1

    explicit_sock = socket_path
    stop_ev = threading.Event()
    updating_ui = False
    cmd_queue: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=_CMD_QUEUE_MAX)
    last_launch_mono = 0.0
    prev_failsafe = False
    last_alert_mono = -9999.0

    def _resolve_sock() -> Path:
        return explicit_sock or default_socket_path(for_client=True)

    indicator = AyatanaAppIndicator3.Indicator.new(
        "aexfan-tray",
        "sensors-temperature-symbolic",
        AyatanaAppIndicator3.IndicatorCategory.HARDWARE,
    )
    indicator.set_status(AyatanaAppIndicator3.IndicatorStatus.ACTIVE)
    indicator.set_label("--°C", "99°C P!")

    menu = Gtk.Menu()

    # 1. Primary launcher item
    open_item = Gtk.MenuItem(label="Open AEXFan")
    menu.append(open_item)

    menu.append(Gtk.SeparatorMenuItem())

    # 2. Compact Profile submenu
    profile_parent = Gtk.MenuItem(label="Profile (--)")
    profile_submenu = Gtk.Menu()
    prof_items: Dict[str, Any] = {}
    prof_group = None
    for key, title in (
        (PROFILE_SILENT, "Silent"),
        (PROFILE_BALANCED, "Balanced"),
        (PROFILE_PERFORMANCE, "Performance"),
    ):
        item = Gtk.RadioMenuItem.new_with_label(prof_group, title)
        if prof_group is None:
            prof_group = item.get_group()
        prof_items[key] = item
        profile_submenu.append(item)
    profile_parent.set_submenu(profile_submenu)
    menu.append(profile_parent)

    # 3. Compact Fan Mode submenu
    fan_parent = Gtk.MenuItem(label="Fan Mode (--)")
    fan_submenu = Gtk.Menu()
    fan_items: Dict[str, Any] = {}
    fan_group = None
    for key, title in (
        (FAN_CONTROL_CURVE, "Auto Curve"),
        (FAN_CONTROL_BIOS, "BIOS Auto"),
        (FAN_CONTROL_MAX, "Max Fan (100%)"),
    ):
        item = Gtk.RadioMenuItem.new_with_label(fan_group, title)
        if fan_group is None:
            fan_group = item.get_group()
        fan_items[key] = item
        fan_submenu.append(item)
    fan_submenu.append(Gtk.SeparatorMenuItem())
    cooldown_item = Gtk.MenuItem(label="Cool Down (3 min)")
    fan_submenu.append(cooldown_item)
    fan_parent.set_submenu(fan_submenu)
    menu.append(fan_parent)

    menu.append(Gtk.SeparatorMenuItem())

    # 4. Quit Tray
    quit_item = Gtk.MenuItem(label="Quit Tray")
    menu.append(quit_item)
    menu.show_all()
    indicator.set_menu(menu)

    def _command_worker() -> None:
        """Single serialized worker prevents thread exhaustion and preserves command ordering."""
        while not stop_ev.is_set():
            try:
                item = cmd_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                return
            if item.get("_action") == "launch_ui":
                launch_dashboard_ui(socket_path=explicit_sock)
                continue
            if item.get("_action") == "notify":
                send_desktop_notification(
                    str(item.get("summary", "AEXFan Alert")),
                    str(item.get("body", "")),
                    urgency=int(item.get("urgency", 2)),
                )
                continue
            try:
                ipc_request(item, socket_path=_resolve_sock(), timeout=2.0)
            except (OSError, ValueError) as exc:
                print(f"aexfan-tray: IPC command failed: {exc}", file=sys.stderr, flush=True)

    def _enqueue_cmd(payload: Dict[str, Any]) -> None:
        try:
            cmd_queue.put_nowait(payload)
        except queue.Full:
            try:
                cmd_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                cmd_queue.put_nowait(payload)
            except queue.Full:
                pass

    def _on_open_ui(_widget: Any) -> None:
        nonlocal last_launch_mono
        now = time.monotonic()
        if (now - last_launch_mono) < _LAUNCH_COOLDOWN_SEC:
            return
        last_launch_mono = now
        _enqueue_cmd({"_action": "launch_ui"})

    def _on_profile_toggled(widget: Any, prof_key: str) -> None:
        if updating_ui or not widget.get_active():
            return
        _enqueue_cmd({"cmd": "set_profile", "profile": prof_key})

    def _on_fan_toggled(widget: Any, fan_key: str) -> None:
        if updating_ui or not widget.get_active():
            return
        _enqueue_cmd({"cmd": "set_fan_mode", "mode": fan_key})

    def _on_cooldown(_widget: Any) -> None:
        _enqueue_cmd({"cmd": "set_fan_mode", "mode": FAN_CONTROL_MAX, "duration_sec": 180})

    open_item.connect("activate", _on_open_ui)
    cooldown_item.connect("activate", _on_cooldown)
    for k, item in prof_items.items():
        item.connect("toggled", _on_profile_toggled, k)
    for k, item in fan_items.items():
        item.connect("toggled", _on_fan_toggled, k)

    def _quit(*_args: Any) -> bool:
        stop_ev.set()
        try:
            cmd_queue.put_nowait(None)
        except queue.Full:
            pass
        Gtk.main_quit()
        return False

    quit_item.connect("activate", _quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _quit)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _quit)

    def _apply_snapshot(data: Dict[str, Any]) -> bool:
        nonlocal updating_ui, prev_failsafe, last_alert_mono
        if stop_ev.is_set():
            return False
        updating_ui = True
        try:
            failsafe_now = bool(data.get("failsafe_active"))
            if failsafe_now and not prev_failsafe:
                now_m = time.monotonic()
                if (now_m - last_alert_mono) >= _ALERT_COOLDOWN_SEC:
                    last_alert_mono = now_m
                    peak = _finite_number(data.get("max_temp_c"))
                    hotspot = str(data.get("hotspot_sensor") or "").upper()
                    peak_txt = f"{peak:.0f}°C" if peak is not None else "sensor lost"
                    if hotspot:
                        peak_txt = f"{peak_txt} ({hotspot})"
                    _enqueue_cmd(
                        {
                            "_action": "notify",
                            "summary": "Thermal Failsafe Active",
                            "body": f"Max Fan forced at {peak_txt}. Fans will return to normal once cooled.",
                            "urgency": 2,
                        }
                    )
            prev_failsafe = failsafe_now

            label = format_tray_label(data)
            indicator.set_label(label, "99°C P!")
            if failsafe_now:
                indicator.set_icon_full("dialog-warning-symbolic", "Thermal Failsafe")
            elif data.get("fan_mode") == FAN_CONTROL_MAX:
                indicator.set_icon_full("weather-windy-symbolic", "Max Fan")
            else:
                indicator.set_icon_full("sensors-temperature-symbolic", "AEXFan")

            profile_parent.set_label(format_profile_menu_label(data))
            fan_parent.set_label(format_fan_menu_label(data))

            prof = str(data.get("profile", ""))
            if prof in prof_items and not prof_items[prof].get_active():
                prof_items[prof].set_active(True)
            fmode = str(data.get("fan_mode", ""))
            if fmode in fan_items and not fan_items[fmode].get_active():
                fan_items[fmode].set_active(True)
        finally:
            updating_ui = False
        return False

    def _mark_disconnected() -> bool:
        if stop_ev.is_set():
            return False
        indicator.set_label("OFF", "99°C P!")
        indicator.set_icon_full("dialog-error-symbolic", "Daemon disconnected")
        profile_parent.set_label("Profile (Offline)")
        fan_parent.set_label("Fan Mode (Offline)")
        return False

    def _subscriber_loop() -> None:
        last_err = ""
        while not stop_ev.is_set():
            sock_path = _resolve_sock()
            try:
                for ev in ipc_subscribe(socket_path=sock_path, timeout=35.0, stop_event=stop_ev):
                    if stop_ev.is_set():
                        return
                    data = ev.get("data")
                    if isinstance(data, dict):
                        last_err = ""
                        GLib.idle_add(_apply_snapshot, data)
            except (OSError, TimeoutError) as exc:
                err_str = f"{sock_path}: {exc}"
                if err_str != last_err:
                    print(f"aexfan-tray: daemon socket error ({err_str})", file=sys.stderr, flush=True)
                    last_err = err_str
                if not stop_ev.is_set():
                    GLib.idle_add(_mark_disconnected)
                    stop_ev.wait(3.0)

    threading.Thread(target=_command_worker, name="tray-ipc-cmd", daemon=True).start()
    threading.Thread(target=_subscriber_loop, name="tray-ipc-sub", daemon=True).start()
    Gtk.main()
    return 0
