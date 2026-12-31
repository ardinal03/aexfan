"""Main AEXFan daemon orchestrator."""

from __future__ import annotations

import math
import os
import select
import signal
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from . import (
    DEFAULT_SOCKET_NAME,
    FAN_CONTROL_BIOS,
    FAN_CONTROL_CURVE,
    FAN_CONTROL_MAX,
    FAN_MODE_AUTO,
    FAN_MODE_MAX,
    IPC_PROTOCOL_VERSION,
    PROFILE_SHORT_CODE,
    VALID_FAN_CONTROL_MODES,
    VALID_PROFILES,
    VERSION,
)
from .config import Config, log
from .controller import UnifiedFanController
from .fan_backend import FanDevice, HybridFanBackend, discover_fan_device, mode_label
from .ipc import IpcServer
from .power import PowerProfileSync, SystemDbusWatcher, apply_cpu_tuning, read_cpu_boost, read_cpu_governor
from .sensors import (
    ChassisGlitchFilter,
    D3AwareNvmlReader,
    NvmlSample,
    RaplPowerReader,
    format_temps,
    read_ac_online,
    read_load_avg_1m,
    read_platform_profile,
    read_temperatures,
    select_control_temps,
)
from .state import (
    InstanceLock,
    OwnershipStateStore,
    PersistentProfileStore,
    SpikeCsvLogger,
    SystemdNotifier,
    check_running_pid,
    secure_runtime_dir,
    secure_state_dir,
)


def sleep_interruptible(seconds: float, should_stop: Callable[[], bool]) -> None:
    left = seconds
    while left > 0 and not should_stop():
        step = min(0.5, left)
        time.sleep(step)
        left -= step


def wait_for_fan_device(
    dry_run: bool,
    should_stop: Callable[[], bool],
    notifier: Optional[SystemdNotifier] = None,
) -> Optional[FanDevice]:
    """Wait with capped backoff for hwmon + udev permissions at boot."""
    backoff = 1.0
    warned = False
    while not should_stop():
        dev = discover_fan_device()
        if dev is not None and (dev.writable or dry_run):
            return dev
        if not warned:
            if dev is None:
                log("WARN: waiting for controllable hwmon pwm*_enable device...")
            else:
                log(
                    f"WARN: waiting for write permission on {dev.pwm_enable_path} "
                    f"(uid={os.getuid()})..."
                )
            warned = True
        if notifier is not None:
            notifier.send("WATCHDOG=1")
        sleep_interruptible(backoff, should_stop)
        backoff = min(10.0, backoff * 2.0)
    return None


def run_daemon(cfg: Config, config_path: Path, dry_run: bool = False) -> int:
    stop_requested = False
    reload_requested = False

    wake_r, wake_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)

    def _wake() -> None:
        try:
            os.write(wake_w, b"1")
        except OSError:
            pass

    def _handle_stop(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True
        log(f"Received signal {signum}, shutting down...")
        _wake()

    def _handle_reload(_signum: int, _frame: object) -> None:
        nonlocal reload_requested
        reload_requested = True
        _wake()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGHUP, _handle_reload)

    notifier = SystemdNotifier()
    is_system_rt = bool(os.environ.get("RUNTIME_DIRECTORY", "").strip())
    file_mode = 0o640 if is_system_rt else 0o600

    rt_dir = secure_runtime_dir(for_status_read=False)
    st_dir = secure_state_dir()

    lock = InstanceLock(rt_dir / "aexfan.lock", mode=file_mode)
    state_store = OwnershipStateStore(rt_dir / "aexfan.state", mode=file_mode)
    profile_store = PersistentProfileStore(st_dir / "state.json", mode=0o640)
    csv_logger = SpikeCsvLogger(
        path=st_dir / "thermal-spikes.csv",
        enabled=cfg.telemetry_csv_enabled and not dry_run,
        spike_temp_c=cfg.telemetry_spike_temp_c,
        max_bytes=cfg.telemetry_max_bytes,
    )

    if not dry_run:
        if not lock.acquire():
            holder = check_running_pid(lock.path)
            log(f"ERROR: another aexfan instance is already running (pid={holder}).")
            os.close(wake_r)
            os.close(wake_w)
            return 1
        state_store.cleanup_stale_tmp()

    nvml = D3AwareNvmlReader()
    rapl = RaplPowerReader()
    chassis_filter = ChassisGlitchFilter()
    ppd = PowerProfileSync(enabled=cfg.sync_power_profiles_daemon, dry_run=dry_run)
    dbus_watcher = SystemDbusWatcher(on_wakeup=_wake)
    ipc_server: Optional[IpcServer] = None

    try:
        notifier.send("STATUS=Waiting for hwmon fan device")
        dev = wait_for_fan_device(
            dry_run=dry_run,
            should_stop=lambda: stop_requested,
            notifier=notifier,
        )
        if dev is None:
            return 0

        # Initial sensor read to verify EC sanity against live k10temp & fan RPMs
        init_temps, init_nvml = read_temperatures(
            include_gpu=cfg.include_gpu_temp,
            include_chassis=cfg.include_chassis_temp,
            nvml_reader=nvml,
        )
        backend = HybridFanBackend(
            dev=dev,
            ec_enabled=cfg.ec_curve_enabled,
            ec_max_rpm=cfg.ec_max_rpm,
            dry_run=dry_run,
        )
        if cfg.ec_curve_enabled:
            probe = backend.init_ec(live_cpu_temp_c=init_temps.get("cpu"))
            if backend.supports_curve:
                log(
                    f"EC curve backend VERIFIED (board={probe.board_name} bios={probe.bios_version}, "
                    f"ec_cpu={probe.ec_cpu_temp}C, ec_bios_ctrl=0x{probe.ec_bios_ctrl:02x})"
                )
            else:
                log(
                    f"INFO: EC curve unavailable ({'; '.join(probe.reasons)}); "
                    f"using safe hp-wmi fallback ({dev.pwm_enable_path})"
                )
        else:
            log(f"INFO: EC curve disabled in config; using hp-wmi fallback ({dev.pwm_enable_path})")

        initial_ac = read_ac_online()
        saved_profile = profile_store.load_profile(fallback=cfg.default_profile)
        ctrl = UnifiedFanController(
            cfg=cfg,
            initial_profile=saved_profile,
            initial_ac_online=initial_ac,
        )
        if initial_ac is False and cfg.auto_profile_on_battery:
            ctrl.profile = cfg.battery_profile

        now_start = time.monotonic()
        ctrl.fallback_sm.last_profile = read_platform_profile()

        if not dry_run and state_store.read_engaged():
            cur = backend.read_hwmon_mode()
            if cur == FAN_MODE_MAX:
                ctrl.fallback_sm.reclaim_engaged(now_start)
                log("INFO: reclaimed Max Fan ownership from previous crashed instance")
            else:
                state_store.write_engaged(False, "cleared stale marker on startup")

        pending_ppd_sync = False

        def _apply_power_and_cpu(profile: str, sync_ppd: bool = True) -> None:
            nonlocal pending_ppd_sync
            if sync_ppd and cfg.sync_power_profiles_daemon:
                ok_p, msg_p = ppd.set_profile(profile)
                if not ok_p:
                    pending_ppd_sync = True
                    log(f"WARN: {msg_p} (will retry once power-profiles-daemon is ready)")
                else:
                    pending_ppd_sync = False
            elif not sync_ppd:
                pending_ppd_sync = False
            if cfg.manage_cpu_governor_boost:
                ok_c, msg_c = apply_cpu_tuning(profile, dry_run=dry_run)
                if not ok_c:
                    log(f"WARN: CPU tuning incomplete: {msg_c}")
            if not dry_run:
                profile_store.save_profile(ctrl.profile, ctrl.last_ac_profile)

        _apply_power_and_cpu(ctrl.profile, sync_ppd=True)

        # Latest telemetry snapshot shared across IPC status + subscribe stream
        def _hotspot(temps: Dict[str, float]) -> Tuple[Optional[float], Optional[str]]:
            ctrl_temps = select_control_temps(temps, use_chassis=cfg.control_use_chassis_temp)
            if not ctrl_temps:
                return None, None
            sensor, temp = max(ctrl_temps.items(), key=lambda kv: kv[1])
            return temp, sensor

        init_max, init_hotspot = _hotspot(init_temps)
        latest_state: Dict[str, Any] = {
            "version": VERSION,
            "pid": os.getpid(),
            "profile": ctrl.profile,
            "profile_code": PROFILE_SHORT_CODE.get(ctrl.profile, "?"),
            "last_ac_profile": ctrl.last_ac_profile,
            "fan_mode": ctrl.fan_mode,
            "max_remaining_sec": ctrl.max_remaining_sec(now_start),
            "backend": backend.backend_name,
            "supports_curve": backend.supports_curve,
            "failsafe_active": ctrl.failsafe_active,
            "ac_online": ctrl.ac_online,
            "temps": init_temps,
            "max_temp_c": init_max,
            "hotspot_sensor": init_hotspot,
            "latched_temp_c": ctrl.hysteresis.latched_temp_c,
            "cpu_watts": None,
            "gpu_watts": init_nvml.power_w,
            "gpu_runtime_status": init_nvml.runtime_status,
            "rpms": backend.read_rpms(),
            "target_pct": backend.active_target_pct,
            "fan2_target_pct": backend.active_fan2_pct,
            "hwmon_mode": mode_label(backend.read_hwmon_mode()),
            "platform_profile": read_platform_profile(),
            "cpu_governor": read_cpu_governor(),
            "cpu_boost": read_cpu_boost(),
            "load_1m": read_load_avg_1m(),
            "ts": int(time.time()),
        }

        def _build_snapshot(
            temps: Dict[str, float],
            nvml_sample: NvmlSample,
            cpu_watts: Optional[float],
            rpms: Dict[str, int],
            hwmon_raw: Optional[str],
            plat_prof: Optional[str],
            now_mono: float,
        ) -> Dict[str, Any]:
            max_t, hotspot = _hotspot(temps)
            return {
                "version": VERSION,
                "pid": os.getpid(),
                "profile": ctrl.profile,
                "profile_code": PROFILE_SHORT_CODE.get(ctrl.profile, "?"),
                "last_ac_profile": ctrl.last_ac_profile,
                "fan_mode": ctrl.fan_mode,
                "max_remaining_sec": ctrl.max_remaining_sec(now_mono),
                "backend": backend.backend_name,
                "supports_curve": backend.supports_curve,
                "failsafe_active": ctrl.failsafe_active,
                "ac_online": ctrl.ac_online,
                "temps": temps,
                "max_temp_c": max_t,
                "hotspot_sensor": hotspot,
                "latched_temp_c": ctrl.hysteresis.latched_temp_c,
                "cpu_watts": cpu_watts,
                "gpu_watts": nvml_sample.power_w,
                "gpu_runtime_status": nvml_sample.runtime_status,
                "rpms": rpms,
                "target_pct": backend.active_target_pct,
                "fan2_target_pct": backend.active_fan2_pct,
                "hwmon_mode": mode_label(hwmon_raw),
                "platform_profile": plat_prof,
                "cpu_governor": read_cpu_governor(),
                "cpu_boost": read_cpu_boost(),
                "load_1m": read_load_avg_1m(),
                "ts": int(time.time()),
            }

        immediate_tick = False

        def _handle_ipc(req: Dict[str, Any], _cred: Tuple[int, int, int]) -> Dict[str, Any]:
            nonlocal reload_requested, immediate_tick
            cmd = str(req.get("cmd", "")).strip().lower()
            if cmd == "status":
                return {"v": IPC_PROTOCOL_VERSION, "ok": True, "data": latest_state}
            if cmd == "get_config":
                return {"v": IPC_PROTOCOL_VERSION, "ok": True, "data": cfg.to_public_dict()}
            if cmd == "set_profile":
                prof = str(req.get("profile", "")).strip().lower()
                if prof == "perf":
                    prof = "performance"
                if prof not in VALID_PROFILES:
                    return {
                        "v": IPC_PROTOCOL_VERSION,
                        "ok": False,
                        "error": f"invalid profile {prof!r} (allowed: {', '.join(VALID_PROFILES)})",
                    }
                _, note = ctrl.set_profile(prof, source="ipc")
                _apply_power_and_cpu(prof, sync_ppd=True)
                log(f"IPC: {note}")
                immediate_tick = True
                _wake()
                latest_state["profile"] = ctrl.profile
                latest_state["profile_code"] = PROFILE_SHORT_CODE.get(ctrl.profile, "?")
                latest_state["last_ac_profile"] = ctrl.last_ac_profile
                return {"v": IPC_PROTOCOL_VERSION, "ok": True, "message": note, "data": latest_state}
            if cmd == "set_fan_mode":
                mode = str(req.get("mode", "")).strip().lower()
                if mode == "auto":
                    mode = FAN_CONTROL_BIOS
                if mode not in VALID_FAN_CONTROL_MODES:
                    return {
                        "v": IPC_PROTOCOL_VERSION,
                        "ok": False,
                        "error": f"invalid fan mode {mode!r} (allowed: {', '.join(VALID_FAN_CONTROL_MODES)})",
                    }
                dur_val: Optional[float] = None
                if "duration_sec" in req and req["duration_sec"] is not None:
                    raw_d = req["duration_sec"]
                    if (
                        isinstance(raw_d, bool)
                        or not isinstance(raw_d, (int, float))
                        or not math.isfinite(float(raw_d))
                        or float(raw_d) < 15.0
                        or float(raw_d) > 3600.0
                    ):
                        return {
                            "v": IPC_PROTOCOL_VERSION,
                            "ok": False,
                            "error": "invalid duration_sec (expected finite number 15..3600)",
                        }
                    dur_val = float(raw_d)
                now_ipc = time.monotonic()
                _, note = ctrl.set_fan_mode(mode, source="ipc", duration_sec=dur_val, now=now_ipc)
                log(f"IPC: {note}")
                immediate_tick = True
                _wake()
                latest_state["fan_mode"] = ctrl.fan_mode
                latest_state["max_remaining_sec"] = ctrl.max_remaining_sec(now_ipc)
                return {"v": IPC_PROTOCOL_VERSION, "ok": True, "message": note, "data": latest_state}
            if cmd == "reload":
                reload_requested = True
                _wake()
                return {"v": IPC_PROTOCOL_VERSION, "ok": True, "message": "reload scheduled"}
            return {"v": IPC_PROTOCOL_VERSION, "ok": False, "error": f"unknown cmd {cmd!r}"}

        if not dry_run:
            ipc_server = IpcServer(
                socket_path=rt_dir / DEFAULT_SOCKET_NAME,
                handler=_handle_ipc,
                socket_mode=0o660 if is_system_rt else 0o600,
            )
            ipc_server.start()
            log(f"IPC listening on {ipc_server.socket_path} (NDJSON v{IPC_PROTOCOL_VERSION})")

        if dbus_watcher.start():
            log("D-Bus watcher active (login1 PrepareForSleep + power-profiles-daemon sync)")

        log(
            f"Started aexfan v{VERSION} (pid={os.getpid()}, uid={os.getuid()}, "
            f"backend={backend.backend_name}, profile={ctrl.profile}, fan_mode={ctrl.fan_mode}, "
            f"ac_online={ctrl.ac_online}, emergency>={cfg.emergency_temp_c:.1f}C, "
            f"poll={cfg.poll_interval_sec:.1f}s{', DRY-RUN' if dry_run else ''})"
        )
        notifier.send(f"READY=1\nSTATUS=Running ({backend.backend_name}, profile={ctrl.profile})")

        last_error_msg = ""
        last_wall = time.time()
        last_mono = now_start
        last_ec_keepalive = now_start
        next_tick_at = now_start
        sleeping = False
        sleeping_since_mono: Optional[float] = None
        ec_retry_count = 0
        ec_retry_after_mono: Optional[float] = None
        EC_MAX_RETRIES = 3
        EC_RETRY_BACKOFF_SEC = 60.0

        while not stop_requested:
            now_mono = time.monotonic()
            timeout = 0.0 if immediate_tick else max(0.05, min(cfg.poll_interval_sec, next_tick_at - now_mono))
            rlist = [wake_r]
            if ipc_server is not None and ipc_server.server_fd is not None:
                rlist.append(ipc_server.server_fd)
                rlist.extend(ipc_server.client_fds())

            try:
                readable, _, _ = select.select(rlist, [], [], timeout)
            except InterruptedError:
                readable = []
            except (OSError, ValueError):
                if ipc_server is not None:
                    ipc_server.prune_dead_clients()
                readable = []

            if ipc_server is not None:
                ipc_server.prune_idle_clients()

            for fd in readable:
                if fd == wake_r:
                    try:
                        while os.read(wake_r, 64):
                            pass
                    except BlockingIOError:
                        pass
                elif ipc_server is not None and fd == ipc_server.server_fd:
                    ipc_server.accept_pending()
                elif ipc_server is not None:
                    ipc_server.handle_client_readable(fd, lambda: latest_state)

            if stop_requested:
                break

            # Process D-Bus events (PrepareForSleep & external GNOME Quick Settings profile changes)
            for ev_type, payload in dbus_watcher.drain_events():
                if ev_type == "prepare_for_sleep":
                    if payload is True:
                        sleeping = True
                        sleeping_since_mono = time.monotonic()
                        note = ctrl.on_prepare_sleep()
                        log(f"INFO: {note}")
                        nvml.close()
                        try:
                            backend.restore_bios_auto()
                        except OSError as exc:
                            log(f"WARN: pre-sleep restore failed: {exc}")
                        if not dry_run:
                            state_store.write_engaged(False, "prepare_for_sleep")
                    else:
                        sleeping = False
                        sleeping_since_mono = None
                        chassis_filter.reset()
                        ec_retry_count = 0
                        if cfg.ec_curve_enabled and not backend.ec.verified:
                            ec_retry_after_mono = time.monotonic() + 3.0
                        cur_hw = backend.read_hwmon_mode()
                        note = ctrl.on_resume(cur_hw)
                        log(f"INFO: {note}")
                        _apply_power_and_cpu(ctrl.profile, sync_ppd=True)
                        immediate_tick = True
                elif ev_type == "ppd_profile" and isinstance(payload, str):
                    if not ppd.is_self_echo(payload) and not pending_ppd_sync:
                        note = ctrl.on_external_ppd_profile(payload)
                        if note:
                            log(f"INFO: {note}")
                            _apply_power_and_cpu(ctrl.profile, sync_ppd=False)
                            immediate_tick = True

            now_mono = time.monotonic()
            if not immediate_tick and now_mono < next_tick_at and not reload_requested:
                continue

            immediate_tick = False
            next_tick_at = now_mono + cfg.poll_interval_sec
            notifier.send("WATCHDOG=1")

            if sleeping:
                # Safety net: auto-recover if PrepareForSleep(False) was ever dropped or sleep aborted
                now_wall_chk = time.time()
                wall_jump = (now_wall_chk - last_wall) - (now_mono - last_mono)
                resume_thr = max(15.0, cfg.poll_interval_sec * 5.0)
                stuck_too_long = sleeping_since_mono is not None and (now_mono - sleeping_since_mono) > 120.0
                if wall_jump > resume_thr or stuck_too_long:
                    sleeping = False
                    sleeping_since_mono = None
                    log("INFO: recovered from sleep state via wall-clock safety net")
                else:
                    continue

            try:
                if reload_requested:
                    reload_requested = False
                    prev_ec_enabled = cfg.ec_curve_enabled
                    cfg = Config.load(config_path)
                    ctrl.update_config(cfg)
                    backend.ec.max_rpm = cfg.ec_max_rpm
                    backend.ec_enabled = cfg.ec_curve_enabled
                    if prev_ec_enabled and not cfg.ec_curve_enabled:
                        try:
                            backend.restore_bios_auto()
                        except OSError as exc:
                            log(f"WARN: EC disable restore failed: {exc}")
                        ec_retry_after_mono = None
                    elif not prev_ec_enabled and cfg.ec_curve_enabled and not backend.ec.verified:
                        ec_retry_count = 0
                        re_temps, _ = read_temperatures(include_gpu=False, include_chassis=False, nvml_reader=None)
                        probe = backend.init_ec(live_cpu_temp_c=re_temps.get("cpu"))
                        log(f"Reload EC probe: verified={probe.verified} ({'; '.join(probe.reasons)})")
                    csv_logger.update_config(
                        enabled=cfg.telemetry_csv_enabled and not dry_run,
                        spike_temp_c=cfg.telemetry_spike_temp_c,
                        max_bytes=cfg.telemetry_max_bytes,
                    )
                    log(f"Reloaded config from {config_path} (backend={backend.backend_name}, max_rpm={cfg.ec_max_rpm})")
                    notifier.send("STATUS=Config reloaded")

                now_wall = time.time()
                wall_delta = now_wall - last_wall
                mono_delta = now_mono - last_mono
                last_wall = now_wall
                last_mono = now_mono

                if not backend.dev.pwm_enable_path.exists():
                    new_dev = discover_fan_device()
                    if new_dev is not None:
                        backend.dev = new_dev
                        log(f"Re-discovered fan device: {new_dev.driver} ({new_dev.pwm_enable_path})")

                current_hwmon_mode = backend.read_hwmon_mode()
                platform_profile = read_platform_profile()

                # Fallback wall-clock sleep/resume detection (in case D-Bus PrepareForSleep missed)
                resume_threshold = max(15.0, cfg.poll_interval_sec * 5.0)
                if (wall_delta - mono_delta) > resume_threshold or wall_delta > resume_threshold * 2.0:
                    note = ctrl.on_resume(current_hwmon_mode)
                    if not ctrl.fallback_sm.engaged_by_guard and not dry_run:
                        state_store.write_engaged(False, "ec reset on resume")
                    log(f"INFO: {note}")
                    _apply_power_and_cpu(ctrl.profile, sync_ppd=True)

                # AC / Battery transition handling
                ac_now = read_ac_online()
                ac_new_prof, ac_note = ctrl.on_ac_change(ac_now)
                if ac_note:
                    log(f"INFO: {ac_note}")
                if ac_new_prof is not None:
                    _apply_power_and_cpu(ac_new_prof, sync_ppd=True)

                # Retry early-boot power-profiles-daemon sync once PPD comes up
                if pending_ppd_sync and cfg.sync_power_profiles_daemon:
                    ok_p, msg_p = ppd.set_profile(ctrl.profile)
                    if ok_p:
                        pending_ppd_sync = False
                        log(f"INFO: deferred power-profiles-daemon sync succeeded ({msg_p})")

                # Periodic 2-way poll safety net if D-Bus signal missed
                if cfg.sync_power_profiles_daemon and not dbus_watcher._started and not pending_ppd_sync:
                    ext_ppd = ppd.get_active_ppd_profile()
                    if ext_ppd and not ppd.is_self_echo(ext_ppd):
                        note = ctrl.on_external_ppd_profile(ext_ppd)
                        if note:
                            log(f"INFO: {note}")
                            _apply_power_and_cpu(ctrl.profile, sync_ppd=False)

                temps, nvml_sample = read_temperatures(
                    include_gpu=cfg.include_gpu_temp,
                    include_chassis=cfg.include_chassis_temp,
                    nvml_reader=nvml,
                )
                if "chassis" in temps:
                    filtered_ch = chassis_filter.filter(temps["chassis"])
                    if filtered_ch is not None:
                        temps["chassis"] = filtered_ch
                control_temps = select_control_temps(temps, use_chassis=cfg.control_use_chassis_temp)
                max_temp = max(control_temps.values()) if control_temps else None
                cpu_watts = rapl.read_watts(now_mono)
                rpms = backend.read_rpms()

                # Bounded EC self-heal after transient I/O error (e.g. post-suspend settle)
                if (
                    cfg.ec_curve_enabled
                    and not backend.ec.verified
                    and ec_retry_after_mono is not None
                    and now_mono >= ec_retry_after_mono
                ):
                    ec_retry_after_mono = None
                    probe = backend.init_ec(live_cpu_temp_c=temps.get("cpu"))
                    if backend.supports_curve:
                        ec_retry_count = 0
                        ctrl.force_reapply_fan = True
                        log("INFO: EC curve backend self-healed after transient error")
                    elif ec_retry_count < EC_MAX_RETRIES:
                        ec_retry_count += 1
                        ec_retry_after_mono = now_mono + EC_RETRY_BACKOFF_SEC
                        log(f"INFO: EC re-probe retry {ec_retry_count}/{EC_MAX_RETRIES} deferred ({'; '.join(probe.reasons)})")

                prev_fallback_engaged = ctrl.fallback_sm.engaged_by_guard
                action = ctrl.evaluate(
                    now=now_mono,
                    max_temp_c=max_temp,
                    current_hwmon_mode=current_hwmon_mode,
                    supports_ec_curve=backend.supports_curve,
                    platform_profile=platform_profile,
                    gpu_suspended=(nvml_sample.runtime_status == "suspended"),
                )
                if prev_fallback_engaged and not ctrl.fallback_sm.engaged_by_guard and not dry_run:
                    state_store.write_engaged(False, "external/profile override")

                if action.kind == "none":
                    if action.reason:
                        log(f"INFO: {action.reason} ({format_temps(temps)})")
                    # EC watchdog keepalive while manual curve is active
                    if (
                        backend.supports_curve
                        and backend.ec.manual_active
                        and (now_mono - last_ec_keepalive) >= cfg.ec_watchdog_refresh_sec
                    ):
                        try:
                            backend.refresh_ec_keepalive()
                            last_ec_keepalive = now_mono
                        except OSError as exc:
                            log(f"WARN: EC keepalive failed ({exc}); falling back to hp-wmi")
                            backend.ec.verified = False
                            if ec_retry_count < EC_MAX_RETRIES:
                                ec_retry_count += 1
                                ec_retry_after_mono = now_mono + EC_RETRY_BACKOFF_SEC
                elif action.kind == "ec_curve" and action.target_pct is not None:
                    try:
                        ok, detail = backend.apply_curve_pct(action.target_pct, fan2_pct=action.fan2_target_pct)
                        if ok:
                            last_ec_keepalive = now_mono
                            ec_retry_count = 0
                            log(f"Fan -> {detail} | {action.reason} | {format_temps(temps)}")
                            last_error_msg = ""
                    except (OSError, ValueError, RuntimeError) as exc:
                        log(f"ERROR: EC curve write failed ({exc}); falling back to hp-wmi")
                        backend.ec.verified = False
                        backend.ec.manual_active = False
                        ctrl.force_reapply_fan = True
                        if ec_retry_count < EC_MAX_RETRIES:
                            ec_retry_count += 1
                            ec_retry_after_mono = now_mono + EC_RETRY_BACKOFF_SEC
                elif action.kind == "max":
                    try:
                        ok, detail = backend.apply_max_fan()
                        if ok:
                            if action.source == "fallback":
                                ctrl.fallback_sm.mark_applied(now_mono, FAN_MODE_MAX)
                            if not dry_run:
                                state_store.write_engaged(
                                    action.source in ("fallback", "failsafe"),
                                    action.reason or "max",
                                )
                            log(f"Fan -> {detail} | {action.reason} | {format_temps(temps)}")
                            last_error_msg = ""
                    except (OSError, ValueError) as exc:
                        err = f"failed engaging max fan: {exc}"
                        if err != last_error_msg:
                            log(f"ERROR: {err}")
                            last_error_msg = err
                elif action.kind == "bios_auto":
                    try:
                        ok, detail = backend.restore_bios_auto()
                        if ok:
                            if action.source in ("fallback", "failsafe", "curve"):
                                ctrl.fallback_sm.mark_applied(now_mono, FAN_MODE_AUTO)
                            if not dry_run:
                                state_store.write_engaged(False, action.reason or "bios_auto")
                            log(f"Fan -> {detail} | {action.reason} | {format_temps(temps)}")
                            last_error_msg = ""
                    except (OSError, ValueError) as exc:
                        err = f"failed restoring bios auto: {exc}"
                        if err != last_error_msg:
                            log(f"ERROR: {err}")
                            last_error_msg = err

                # Update live snapshot & push to IPC subscribers (Tray, AEXDeck, aexfan watch)
                current_hwmon_after = backend.read_hwmon_mode()
                latest_state = _build_snapshot(
                    temps=temps,
                    nvml_sample=nvml_sample,
                    cpu_watts=cpu_watts,
                    rpms=rpms,
                    hwmon_raw=current_hwmon_after,
                    plat_prof=platform_profile,
                    now_mono=now_mono,
                )
                if ipc_server is not None:
                    ipc_server.broadcast_status(latest_state)

                # Lightweight spike / failsafe CSV logging (evaluated on control sensors)
                csv_logger.maybe_log(
                    now_mono=now_mono,
                    event="failsafe" if action.is_failsafe else "spike",
                    profile=ctrl.profile,
                    fan_mode=ctrl.fan_mode,
                    backend=backend.backend_name,
                    ac_online=ctrl.ac_online,
                    temps=control_temps,
                    cpu_watts=cpu_watts,
                    gpu_watts=nvml_sample.power_w,
                    rpms=rpms,
                    target_pct=backend.active_target_pct,
                    load_1m=latest_state["load_1m"],
                    force=action.is_failsafe and action.kind == "max",
                )

                notifier.send(
                    f"STATUS={ctrl.profile}/{ctrl.fan_mode} ({backend.backend_name}) {format_temps(temps)}"
                )
            except Exception as exc:
                err = f"unexpected tick error: {exc}"
                if err != last_error_msg:
                    log(f"ERROR: {err}")
                    last_error_msg = err

        # Guaranteed safe shutdown: ALWAYS restore BIOS Auto so fans never get stuck
        notifier.send("STOPPING=1")
        try:
            ok, detail = backend.restore_bios_auto()
            log(f"Shutdown: restored fan -> {detail} (ok={ok})")
        except (OSError, ValueError) as exc:
            log(f"WARN: failed restoring BIOS Auto on shutdown: {exc}")
        if not dry_run:
            state_store.write_engaged(False, "clean shutdown")
            profile_store.save_profile(ctrl.profile, ctrl.last_ac_profile)

        return 0
    finally:
        dbus_watcher.stop()
        if ipc_server is not None:
            ipc_server.close()
        nvml.close()
        lock.release()
        try:
            os.close(wake_r)
        except OSError:
            pass
        try:
            os.close(wake_w)
        except OSError:
            pass
