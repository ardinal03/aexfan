"""Two-way power-profiles-daemon sync, AMD CPU governor/boost control, and login1 PrepareForSleep watcher."""

from __future__ import annotations

import os
import queue
import stat
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from . import (
    CPU_BOOST_PATH,
    CPUFREQ_ROOT,
    PPD_TO_PROFILE,
    PROFILE_TO_CPU,
    PROFILE_TO_PPD,
    VALID_PROFILES,
)
from .sensors import read_bounded_text

PPD_BUS_NAMES = (
    ("org.freedesktop.UPower.PowerProfiles", "/org/freedesktop/UPower/PowerProfiles", "org.freedesktop.UPower.PowerProfiles"),
    ("net.hadess.PowerProfiles", "/net/hadess/PowerProfiles", "net.hadess.PowerProfiles"),
)


def read_cpu_boost(boost_path: Path = CPU_BOOST_PATH) -> Optional[bool]:
    raw = read_bounded_text(boost_path)
    if raw == "1":
        return True
    if raw == "0":
        return False
    return None


def read_cpu_governor(cpufreq_root: Path = CPUFREQ_ROOT) -> Optional[str]:
    return read_bounded_text(cpufreq_root / "cpu0" / "cpufreq" / "scaling_governor")


def _write_sysfs_small(path: Path, text: str) -> bool:
    payload = f"{text}\n".encode("ascii")
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        written = os.write(fd, payload)
        return written == len(payload)
    except OSError:
        return False
    finally:
        os.close(fd)


def apply_cpu_tuning(
    profile: str,
    cpufreq_root: Path = CPUFREQ_ROOT,
    boost_path: Path = CPU_BOOST_PATH,
    dry_run: bool = False,
) -> Tuple[bool, str]:
    """Apply CPU scaling_governor and AMD boost toggle for the active profile."""
    if profile not in PROFILE_TO_CPU:
        return False, f"unknown profile {profile!r}"
    governor, boost_on = PROFILE_TO_CPU[profile]
    if dry_run:
        return True, f"dry-run cpu governor={governor} boost={int(boost_on)}"

    gov_ok = 0
    gov_total = 0
    if cpufreq_root.is_dir():
        try:
            for child in sorted(cpufreq_root.iterdir()):
                if not child.name.startswith("cpu") or not child.name[3:].isdigit():
                    continue
                gov_path = child / "cpufreq" / "scaling_governor"
                if not gov_path.exists():
                    continue
                gov_total += 1
                avail = (read_bounded_text(child / "cpufreq" / "scaling_available_governors") or "").split()
                if avail and governor not in avail:
                    continue
                if _write_sysfs_small(gov_path, governor):
                    gov_ok += 1
        except OSError:
            pass

    boost_ok = False
    if boost_path.exists():
        boost_ok = _write_sysfs_small(boost_path, "1" if boost_on else "0")

    ok = (gov_total == 0 or gov_ok > 0) or boost_ok
    return ok, f"governor={governor} ({gov_ok}/{gov_total} cpus), boost={'on' if boost_on else 'off'} ({'ok' if boost_ok else 'skip'})"


class PowerProfileSync:
    """Two-way power-profiles-daemon D-Bus client with self-originated echo guard."""

    SELF_ECHO_GUARD_SEC = 2.0

    def __init__(self, enabled: bool = True, dry_run: bool = False) -> None:
        self.enabled = enabled
        self.dry_run = dry_run
        self._proxy = None
        self._bus = None
        self._iface: Optional[str] = None
        self._last_self_ppd: Optional[str] = None
        self._last_self_ts: float = 0.0
        self._last_connect_attempt: float = -9999.0

    def _connect(self) -> bool:
        if not self.enabled:
            return False
        if self._proxy is not None:
            return True
        now = time.monotonic()
        if (now - self._last_connect_attempt) < 5.0:
            return False
        self._last_connect_attempt = now
        try:
            from gi.repository import Gio  # type: ignore

            bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            for bus_name, obj_path, iface in PPD_BUS_NAMES:
                try:
                    proxy = Gio.DBusProxy.new_sync(
                        bus,
                        Gio.DBusProxyFlags.NONE,
                        None,
                        bus_name,
                        obj_path,
                        iface,
                        None,
                    )
                    val = proxy.get_cached_property("ActiveProfile")
                    if val is not None:
                        self._bus = bus
                        self._proxy = proxy
                        self._iface = iface
                        return True
                except Exception:
                    continue
        except Exception:
            return False
        return False

    @property
    def connected(self) -> bool:
        return self._connect()

    def get_active_ppd_profile(self) -> Optional[str]:
        if not self._connect() or self._proxy is None:
            return None
        try:
            from gi.repository import Gio, GLib  # type: ignore

            res = self._bus.call_sync(
                self._proxy.get_name(),
                self._proxy.get_object_path(),
                "org.freedesktop.DBus.Properties",
                "Get",
                GLib.Variant("(ss)", (self._iface, "ActiveProfile")),
                GLib.VariantType("(v)"),
                Gio.DBusCallFlags.NONE,
                1000,
                None,
            )
            return str(res.unpack()[0])
        except Exception:
            try:
                val = self._proxy.get_cached_property("ActiveProfile")
                return str(val.unpack()) if val is not None else None
            except Exception:
                return None

    def set_profile(self, profile: str) -> Tuple[bool, str]:
        if profile not in VALID_PROFILES:
            return False, f"invalid profile {profile!r}"
        ppd_name = PROFILE_TO_PPD[profile]
        if self.dry_run:
            self._last_self_ppd = ppd_name
            self._last_self_ts = time.monotonic()
            return True, f"dry-run ppd={ppd_name}"
        if not self._connect() or self._bus is None or self._proxy is None:
            return False, "power-profiles-daemon unavailable"
        try:
            from gi.repository import Gio, GLib  # type: ignore

            self._last_self_ppd = ppd_name
            self._last_self_ts = time.monotonic()
            self._bus.call_sync(
                self._proxy.get_name(),
                self._proxy.get_object_path(),
                "org.freedesktop.DBus.Properties",
                "Set",
                GLib.Variant("(ssv)", (self._iface, "ActiveProfile", GLib.Variant("s", ppd_name))),
                None,
                Gio.DBusCallFlags.NONE,
                1500,
                None,
            )
            return True, f"ppd={ppd_name}"
        except Exception as exc:
            # Drop cached proxy so daemon reconnects cleanly if power-profiles-daemon restarted
            self._proxy = None
            self._iface = None
            return False, f"ppd set failed: {exc}"

    def is_self_echo(self, ppd_name: str, now_mono: Optional[float] = None) -> bool:
        now = time.monotonic() if now_mono is None else now_mono
        return (
            self._last_self_ppd == ppd_name
            and (now - self._last_self_ts) <= self.SELF_ECHO_GUARD_SEC
        )


class SystemDbusWatcher:
    """Background GLib thread listening to login1 PrepareForSleep and power-profiles-daemon changes."""

    def __init__(self, on_wakeup: Optional[Callable[[], None]] = None) -> None:
        self._events: "queue.Queue[Tuple[str, object]]" = queue.Queue(maxsize=64)
        self._on_wakeup = on_wakeup
        self._thread: Optional[threading.Thread] = None
        self._loop = None
        self._started = False

    def start(self) -> bool:
        if self._started:
            return True
        try:
            from gi.repository import Gio, GLib  # type: ignore
        except Exception:
            return False

        ready = threading.Event()
        ok_holder: List[bool] = [False]

        def _run() -> None:
            try:
                ctx = GLib.MainContext.new()
                ctx.push_thread_default()
                loop = GLib.MainLoop.new(ctx, False)
                self._loop = loop
                bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)

                def _push(ev_type: str, payload: object) -> None:
                    try:
                        self._events.put_nowait((ev_type, payload))
                    except queue.Full:
                        pass
                    if self._on_wakeup is not None:
                        try:
                            self._on_wakeup()
                        except Exception:
                            pass

                # 1. org.freedesktop.login1.Manager PrepareForSleep(bool)
                def _on_sleep(_conn, _sender, _path, _iface, _sig, params) -> None:
                    try:
                        going_to_sleep = bool(params.unpack()[0])
                        _push("prepare_for_sleep", going_to_sleep)
                    except Exception:
                        pass

                bus.signal_subscribe(
                    "org.freedesktop.login1",
                    "org.freedesktop.login1.Manager",
                    "PrepareForSleep",
                    "/org/freedesktop/login1",
                    None,
                    Gio.DBusSignalFlags.NONE,
                    _on_sleep,
                )

                # 2. power-profiles-daemon PropertiesChanged (ActiveProfile)
                valid_ppd_ifaces = {iface for _, _, iface in PPD_BUS_NAMES}

                def _on_ppd_props(_conn, _sender, _path, _iface, _sig, params) -> None:
                    try:
                        iface_name, changed, _invalidated = params.unpack()
                        if iface_name in valid_ppd_ifaces and "ActiveProfile" in changed:
                            _push("ppd_profile", str(changed["ActiveProfile"]))
                    except Exception:
                        pass

                for bus_name, obj_path, _iface in PPD_BUS_NAMES:
                    bus.signal_subscribe(
                        bus_name,
                        "org.freedesktop.DBus.Properties",
                        "PropertiesChanged",
                        obj_path,
                        None,
                        Gio.DBusSignalFlags.NONE,
                        _on_ppd_props,
                    )

                ok_holder[0] = True
                ready.set()
                loop.run()
            except Exception:
                ready.set()

        self._thread = threading.Thread(target=_run, name="dbus-watcher", daemon=True)
        self._thread.start()
        ready.wait(timeout=2.0)
        self._started = ok_holder[0]
        return self._started

    def drain_events(self) -> List[Tuple[str, object]]:
        items: List[Tuple[str, object]] = []
        while True:
            try:
                items.append(self._events.get_nowait())
            except queue.Empty:
                break
        return items

    def stop(self) -> None:
        if self._loop is not None:
            try:
                self._loop.quit()
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._started = False
