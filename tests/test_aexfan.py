"""Comprehensive unit and security-hardening test suite for AEXFan."""

from __future__ import annotations

import json
import os
import select
import socket
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aexfan import (
    FAN_CONTROL_BIOS,
    FAN_CONTROL_CURVE,
    FAN_CONTROL_MAX,
    FAN_MODE_AUTO,
    FAN_MODE_MAX,
    IPC_PROTOCOL_VERSION,
    PROFILE_BALANCED,
    PROFILE_PERFORMANCE,
    PROFILE_SILENT,
    VERSION,
)
from aexfan.cli import load_spike_rows, parse_duration_sec, run_doctor, run_spikes_cli, validate_config_cli
from aexfan.config import MAX_CONFIG_BYTES, Config
from aexfan.controller import (
    DirectionalHysteresis,
    FanGuardStateMachine,
    UnifiedFanController,
    interpolate_curve,
)
from aexfan.ec import (
    BIOS_CTRL_DISABLE,
    BIOS_CTRL_ENABLE,
    EC_SIZE_BYTES,
    REG_BIOS_CONTROL,
    REG_CPU_TEMP,
    REG_FAN1_SPEED_PCT,
    REG_FAN1_SPEED_SET,
    REG_FAN2_SPEED_SET,
    REG_GPU_TEMP,
    REG_TIMER_COUNTDOWN,
    TIMER_KEEPALIVE_VAL,
    OmenEcController,
    format_ec_dump,
    probe_ec,
)
from aexfan.fan_backend import (
    FanDevice,
    HybridFanBackend,
    discover_fan_device,
    write_fan_mode,
)
from aexfan.ipc import MAX_EVENT_BYTES, MAX_LINE_BYTES, IpcServer, ipc_request, ipc_subscribe
from aexfan.power import PowerProfileSync, apply_cpu_tuning
from aexfan.sensors import (
    ChassisGlitchFilter,
    D3AwareNvmlReader,
    RaplPowerReader,
    read_ac_online,
    read_bounded_text,
    read_sysfs_temperatures,
    select_control_temps,
)
from aexfan.state import (
    InstanceLock,
    OwnershipStateStore,
    PersistentProfileStore,
    SpikeCsvLogger,
    SystemdNotifier,
    check_running_pid,
)
from aexfan.tray import (
    _is_trusted_executable,
    format_fan_menu_label,
    format_profile_menu_label,
    format_tray_label,
    resolve_ui_command,
)
from aexfan.ui import (
    MAX_CURVE_POINTS,
    TelemetryHistory,
    extract_curve_points,
    format_hotspot_subtitle,
    format_mmss,
    format_rpm_summary,
    format_status_pill,
    temp_severity,
)


class TestCurveAndHysteresis(unittest.TestCase):
    def test_linear_curve_interpolation(self) -> None:
        curve = [(40.0, 20.0), (60.0, 60.0), (80.0, 100.0)]
        self.assertEqual(interpolate_curve(curve, 30.0), 20.0)
        self.assertEqual(interpolate_curve(curve, 40.0), 20.0)
        self.assertEqual(interpolate_curve(curve, 50.0), 40.0)
        self.assertEqual(interpolate_curve(curve, 70.0), 80.0)
        self.assertEqual(interpolate_curve(curve, 95.0), 100.0)

    def test_directional_hysteresis_prevents_hunting(self) -> None:
        curve = [(45.0, 0.0), (55.0, 30.0), (75.0, 70.0), (90.0, 100.0)]
        hyst = DirectionalHysteresis(hysteresis_c=5.0, min_step_pct=4.0)

        # Initial ramp to 70C -> 60%
        pct, apply = hyst.evaluate(70.0, curve)
        self.assertTrue(apply)
        self.assertEqual(pct, 60.0)

        # Small drop within 5C deadband (66C) -> hold steady at 60%, no write
        pct, apply = hyst.evaluate(66.0, curve)
        self.assertFalse(apply)
        self.assertEqual(pct, 60.0)

        # Rising temp (75C) responds immediately -> 70%
        pct, apply = hyst.evaluate(75.0, curve)
        self.assertTrue(apply)
        self.assertEqual(pct, 70.0)

        # Drop 4C (71C) -> still inside deadband, hold 70%
        pct, apply = hyst.evaluate(71.0, curve)
        self.assertFalse(apply)
        self.assertEqual(pct, 70.0)

        # Drop >= 5C (69.5C) -> steps down smoothly
        pct, apply = hyst.evaluate(69.5, curve)
        self.assertTrue(apply)
        self.assertAlmostEqual(pct, 59.0, places=1)


class TestLegacyFallbackStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = Config(
            high_temp_c=85.0,
            low_temp_c=75.0,
            emergency_temp_c=92.0,
            hot_sustain_sec=4.0,
            cool_sustain_sec=10.0,
            min_max_duration_sec=30.0,
            manual_override_cooldown_sec=60.0,
            sensor_loss_failsafe_sec=10.0,
        )
        self.sm = FanGuardStateMachine(self.cfg)

    def test_hysteresis_and_min_hold(self) -> None:
        self.assertIsNone(self.sm.evaluate(0.0, 78.0, FAN_MODE_AUTO)[0])
        self.assertIsNone(self.sm.evaluate(2.0, 86.0, FAN_MODE_AUTO)[0])
        self.assertIsNone(self.sm.evaluate(4.0, 84.0, FAN_MODE_AUTO)[0])

        self.assertIsNone(self.sm.evaluate(10.0, 85.5, FAN_MODE_AUTO)[0])
        self.assertIsNone(self.sm.evaluate(12.0, 86.0, FAN_MODE_AUTO)[0])
        mode, _ = self.sm.evaluate(14.0, 86.5, FAN_MODE_AUTO)
        self.assertEqual(mode, FAN_MODE_MAX)
        self.sm.mark_applied(14.0, FAN_MODE_MAX)

        self.assertIsNone(self.sm.evaluate(20.0, 70.0, FAN_MODE_MAX)[0])
        self.assertIsNone(self.sm.evaluate(43.0, 70.0, FAN_MODE_MAX)[0])
        mode, _ = self.sm.evaluate(44.0, 70.0, FAN_MODE_MAX)
        self.assertEqual(mode, FAN_MODE_AUTO)

    def test_power_profile_change_reengages_without_cooldown(self) -> None:
        self.sm.last_profile = "balanced"
        mode, _ = self.sm.evaluate(10.0, 93.0, FAN_MODE_AUTO, "balanced")
        self.assertEqual(mode, FAN_MODE_MAX)
        self.sm.mark_applied(10.0, FAN_MODE_MAX)

        mode, reason = self.sm.evaluate(14.0, 87.0, FAN_MODE_AUTO, "performance")
        self.assertEqual(mode, FAN_MODE_MAX)
        assert reason is not None
        self.assertIn("power profile changed", reason)
        self.assertEqual(self.sm.manual_cooldown_until, 0.0)


class TestUnifiedController(unittest.TestCase):
    def test_ac_battery_autoswitch_and_max_drop_on_unplug(self) -> None:
        cfg = Config(auto_profile_on_battery=True, battery_profile=PROFILE_SILENT)
        ctrl = UnifiedFanController(cfg, initial_profile=PROFILE_PERFORMANCE, initial_ac_online=True)
        ctrl.set_fan_mode(FAN_CONTROL_MAX, source="manual")

        # Unplug charger -> drops to Silent + fan mode resets to curve
        new_prof, note = ctrl.on_ac_change(False)
        self.assertEqual(new_prof, PROFILE_SILENT)
        self.assertEqual(ctrl.profile, PROFILE_SILENT)
        self.assertEqual(ctrl.fan_mode, FAN_CONTROL_CURVE)
        assert note is not None
        self.assertIn("unplugged", note)

        # User overrides to Balanced via GNOME Quick Settings while on battery
        ext_note = ctrl.on_external_ppd_profile("balanced")
        self.assertIsNotNone(ext_note)
        self.assertEqual(ctrl.profile, PROFILE_BALANCED)
        self.assertTrue(ctrl.battery_manual_override)

        # Same battery poll does NOT bounce back to Silent
        new_prof2, _ = ctrl.on_ac_change(False)
        self.assertIsNone(new_prof2)
        self.assertEqual(ctrl.profile, PROFILE_BALANCED)

        # Plug AC back in -> restores last AC profile (Performance)
        new_prof3, _ = ctrl.on_ac_change(True)
        self.assertEqual(new_prof3, PROFILE_PERFORMANCE)
        self.assertEqual(ctrl.profile, PROFILE_PERFORMANCE)

    def test_silent_cap_bypassed_by_emergency_failsafe(self) -> None:
        cfg = Config(emergency_temp_c=92.0, low_temp_c=75.0, min_max_duration_sec=30.0, cool_sustain_sec=10.0)
        ctrl = UnifiedFanController(cfg, initial_profile=PROFILE_SILENT, initial_ac_online=True)

        # Normal hot under Silent caps at 65%
        act = ctrl.evaluate(0.0, 88.0, FAN_MODE_AUTO, supports_ec_curve=True)
        self.assertEqual(act.kind, "ec_curve")
        self.assertEqual(act.target_pct, 65.0)

        # Emergency >= 92C forces 100% Max Fan even in Silent
        act = ctrl.evaluate(5.0, 93.0, FAN_MODE_AUTO, supports_ec_curve=True)
        self.assertEqual(act.kind, "max")
        self.assertTrue(act.is_failsafe)
        self.assertTrue(ctrl.failsafe_active)

        # Cooled & held >= 30s -> releases failsafe back to curve
        self.assertEqual(ctrl.evaluate(25.0, 70.0, FAN_MODE_MAX, supports_ec_curve=True).kind, "none")
        act = ctrl.evaluate(36.0, 70.0, FAN_MODE_MAX, supports_ec_curve=True)
        self.assertFalse(ctrl.failsafe_active)
        self.assertEqual(act.kind, "ec_curve")

    def test_sensor_loss_failsafe_and_prepare_sleep(self) -> None:
        cfg = Config(sensor_loss_failsafe_sec=10.0)
        ctrl = UnifiedFanController(cfg, initial_profile=PROFILE_BALANCED, initial_ac_online=True)

        self.assertEqual(ctrl.evaluate(0.0, None, FAN_MODE_AUTO, supports_ec_curve=True).kind, "none")
        act = ctrl.evaluate(10.0, None, FAN_MODE_AUTO, supports_ec_curve=True)
        self.assertEqual(act.kind, "max")
        self.assertTrue(act.is_failsafe)

        # PrepareForSleep resets failsafe cleanly
        note = ctrl.on_prepare_sleep()
        self.assertIn("sleep", note.lower())
        self.assertFalse(ctrl.failsafe_active)

    def test_manual_max_to_curve_releases_immediately_on_hp_wmi(self) -> None:
        cfg = Config(min_max_duration_sec=30.0, cool_sustain_sec=10.0)
        ctrl = UnifiedFanController(cfg, initial_profile=PROFILE_BALANCED, initial_ac_online=True)
        ctrl.set_fan_mode(FAN_CONTROL_MAX, source="ipc")

        act1 = ctrl.evaluate(0.0, 60.0, FAN_MODE_AUTO, supports_ec_curve=False, platform_profile="balanced")
        self.assertEqual(act1.kind, "max")
        self.assertEqual(act1.source, "manual")

        # User switches back to curve 2 seconds later -> must restore auto immediately (no 30s wait)
        ctrl.set_fan_mode(FAN_CONTROL_CURVE, source="ipc")
        act2 = ctrl.evaluate(2.0, 60.0, FAN_MODE_MAX, supports_ec_curve=False, platform_profile="balanced")
        self.assertEqual(act2.kind, "bios_auto")

    def test_external_aexdeck_override_yields_cleanly_without_fighting(self) -> None:
        cfg = Config()
        ctrl = UnifiedFanController(cfg, initial_profile=PROFILE_BALANCED, initial_ac_online=True)
        ctrl.set_fan_mode(FAN_CONTROL_MAX, source="ipc")

        act1 = ctrl.evaluate(0.0, 60.0, FAN_MODE_AUTO, supports_ec_curve=False, platform_profile="balanced")
        self.assertEqual(act1.kind, "max")

        # Profile change resets EC to Auto -> manual max re-asserts cleanly
        act2 = ctrl.evaluate(2.0, 60.0, FAN_MODE_AUTO, supports_ec_curve=False, platform_profile="performance")
        self.assertEqual(act2.kind, "max")

        # External tool (e.g. AEXDeck) switches to Auto without profile change -> yield cleanly
        act3 = ctrl.evaluate(4.0, 60.0, FAN_MODE_AUTO, supports_ec_curve=False, platform_profile="performance")
        self.assertEqual(act3.kind, "none")
        self.assertEqual(ctrl.fan_mode, FAN_CONTROL_CURVE)

    def test_failsafe_release_restores_auto_immediately_on_hp_wmi(self) -> None:
        cfg = Config(emergency_temp_c=92.0, low_temp_c=75.0, min_max_duration_sec=30.0, cool_sustain_sec=10.0)
        ctrl = UnifiedFanController(cfg, initial_profile=PROFILE_BALANCED, initial_ac_online=True)

        act1 = ctrl.evaluate(0.0, 93.0, FAN_MODE_AUTO, supports_ec_curve=False)
        self.assertEqual(act1.kind, "max")
        self.assertEqual(act1.source, "failsafe")

        self.assertEqual(ctrl.evaluate(25.0, 70.0, FAN_MODE_MAX, supports_ec_curve=False).kind, "none")
        act2 = ctrl.evaluate(36.0, 70.0, FAN_MODE_MAX, supports_ec_curve=False)
        self.assertFalse(ctrl.failsafe_active)
        self.assertEqual(act2.kind, "bios_auto")

    def test_ipc_battery_override_timed_max_and_d3_gpu_fan2_ratio(self) -> None:
        cfg = Config(auto_profile_on_battery=True, battery_profile=PROFILE_SILENT, gpu_d3_fan2_ratio=0.75)
        ctrl = UnifiedFanController(cfg, initial_profile=PROFILE_SILENT, initial_ac_online=False)

        # IPC profile override on battery marks battery_manual_override
        ctrl.set_profile(PROFILE_BALANCED, source="ipc")
        self.assertTrue(ctrl.battery_manual_override)

        # When dGPU is D3 suspended, FAN2 target scales down by gpu_d3_fan2_ratio (0.75)
        act_d3 = ctrl.evaluate(0.0, 72.0, FAN_MODE_AUTO, supports_ec_curve=True, gpu_suspended=True)
        self.assertEqual(act_d3.kind, "ec_curve")
        self.assertEqual(act_d3.target_pct, 62.0)
        self.assertEqual(act_d3.fan2_target_pct, 46.5)

        # When dGPU wakes up (active), FAN2 immediately matches FAN1
        act_active = ctrl.evaluate(2.0, 72.0, FAN_MODE_AUTO, supports_ec_curve=True, gpu_suspended=False)
        self.assertEqual(act_active.kind, "ec_curve")
        self.assertEqual(act_active.target_pct, 62.0)
        self.assertEqual(act_active.fan2_target_pct, 62.0)

        # Timed Max Fan (cool-down) auto-returns to curve after duration expires
        ctrl.set_fan_mode(FAN_CONTROL_MAX, source="ipc", duration_sec=180.0, now=100.0)
        self.assertEqual(ctrl.max_remaining_sec(160.0), 120)
        a_max = ctrl.evaluate(100.0, 70.0, FAN_MODE_AUTO, supports_ec_curve=True)
        self.assertEqual(a_max.kind, "max")
        self.assertEqual(ctrl.evaluate(200.0, 70.0, FAN_MODE_MAX, supports_ec_curve=True).kind, "none")
        a_done = ctrl.evaluate(281.0, 70.0, FAN_MODE_MAX, supports_ec_curve=True)
        self.assertEqual(ctrl.fan_mode, FAN_CONTROL_CURVE)
        self.assertIsNone(ctrl.max_remaining_sec(281.0))
        self.assertEqual(a_done.kind, "ec_curve")

        # Timed Max Fan on hp-wmi fallback restores BIOS Auto cleanly when expired
        ctrl.set_fan_mode(FAN_CONTROL_MAX, source="ipc", duration_sec=60.0, now=300.0)
        self.assertEqual(ctrl.evaluate(300.0, 60.0, FAN_MODE_AUTO, supports_ec_curve=False).kind, "max")
        a_fb_done = ctrl.evaluate(361.0, 60.0, FAN_MODE_MAX, supports_ec_curve=False)
        self.assertEqual(ctrl.fan_mode, FAN_CONTROL_CURVE)
        self.assertEqual(a_fb_done.kind, "bios_auto")


class TestEcProbeAndHybridBackend(unittest.TestCase):
    def _make_mock_ec(self, tmp: Path, board: str = "8787", cpu_t: int = 58, bios_ctrl: int = 0x00, f1: int = 24):
        dmi = tmp / "dmi"
        dmi.mkdir()
        (dmi / "board_name").write_text(f"{board}\n", encoding="utf-8")
        (dmi / "product_name").write_text("OMEN Laptop 15-en0xxx\n", encoding="utf-8")
        (dmi / "bios_version").write_text("F.26\n", encoding="utf-8")
        ec_buf = bytearray(EC_SIZE_BYTES)
        ec_buf[REG_CPU_TEMP] = cpu_t
        ec_buf[REG_GPU_TEMP] = 45
        ec_buf[REG_BIOS_CONTROL] = bios_ctrl
        ec_buf[REG_FAN1_SPEED_PCT] = f1
        ec_buf[REG_FAN1_SPEED_SET] = f1
        ec_file = tmp / "ec0_io"
        ec_file.write_bytes(bytes(ec_buf))
        return dmi, ec_file

    def test_ec_probe_accepts_verified_8787_and_writes_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            dmi, ec_file = self._make_mock_ec(tmp, board="8787", cpu_t=60, bios_ctrl=BIOS_CTRL_ENABLE, f1=24)
            res = probe_ec(ec_path=ec_file, dmi_root=dmi, live_cpu_temp_c=62.5, live_fan_rpms={"fan1": 2400})
            self.assertTrue(res.verified)

            ec = OmenEcController(ec_path=ec_file, max_rpm=5500, dmi_root=dmi)
            self.assertTrue(ec.verify(live_cpu_temp_c=62.5, live_fan_rpms={"fan1": 2400}).verified)

            units = ec.set_fan_percent(50.0)
            self.assertEqual(units, 28)  # round(0.5 * 55)
            dump = ec_file.read_bytes()
            self.assertEqual(dump[REG_BIOS_CONTROL], BIOS_CTRL_DISABLE)
            self.assertEqual(dump[REG_FAN1_SPEED_SET], 28)
            self.assertEqual(dump[REG_FAN2_SPEED_SET], 28)
            self.assertEqual(dump[REG_TIMER_COUNTDOWN], TIMER_KEEPALIVE_VAL)

            # Independent FAN1/FAN2 speeds (e.g. dGPU D3 quiet offset)
            u1, u2 = ec.set_fan_percents(60.0, 45.0)
            self.assertEqual((u1, u2), (33, 25))
            dump_split = ec_file.read_bytes()
            self.assertEqual(dump_split[REG_FAN1_SPEED_SET], 33)
            self.assertEqual(dump_split[REG_FAN2_SPEED_SET], 25)

            # Read-only EC dump formatter highlights matching temp & fan candidates
            dump_txt = format_ec_dump(
                dump_split,
                live_cpu_temp_c=60.0,
                live_gpu_temp_c=45.0,
                live_fan_rpms={"fan1": 3300},
            )
            self.assertIn("0x57=60C", dump_txt)
            self.assertIn("0xb7=45C", dump_txt)
            self.assertIn("0x34=33", dump_txt)

            ec.restore_bios_auto()
            dump2 = ec_file.read_bytes()
            self.assertEqual(dump2[REG_BIOS_CONTROL], BIOS_CTRL_ENABLE)
            self.assertEqual(dump2[REG_FAN1_SPEED_SET], 0)
            self.assertEqual(dump2[REG_FAN2_SPEED_SET], 0)

    def test_ec_probe_rejects_mismatched_board_or_bad_registers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            dmi, ec_file = self._make_mock_ec(tmp, board="9999", cpu_t=60)
            self.assertFalse(probe_ec(ec_path=ec_file, dmi_root=dmi, live_cpu_temp_c=60.0).verified)

        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            dmi, ec_file = self._make_mock_ec(tmp, board="8787", cpu_t=25, bios_ctrl=0xFF)
            res = probe_ec(ec_path=ec_file, dmi_root=dmi, live_cpu_temp_c=70.0)
            self.assertFalse(res.verified)

            ec = OmenEcController(ec_path=ec_file, dmi_root=dmi)
            ec.verify(live_cpu_temp_c=70.0)
            with self.assertRaises(RuntimeError):
                ec.set_fan_percent(50.0)

    def test_hybrid_backend_falls_back_cleanly_to_hp_wmi(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            allowed = tmp / "devices"
            hw = allowed / "platform" / "hp-wmi" / "hwmon" / "hwmon6"
            hw.mkdir(parents=True)
            pwm = hw / "pwm1_enable"
            pwm.write_text("2\n", encoding="utf-8")
            dev = FanDevice(driver="hp", hwmon_dir=hw, pwm_enable_path=pwm, writable=True)

            backend = HybridFanBackend(
                dev=dev,
                ec_enabled=True,
                ec_path=tmp / "nonexistent_ec",
                allowed_root=allowed,
            )
            backend.init_ec(live_cpu_temp_c=60.0)
            self.assertEqual(backend.backend_name, "hp-wmi")
            self.assertFalse(backend.supports_curve)

            ok, _ = backend.apply_max_fan()
            self.assertTrue(ok)
            self.assertEqual(pwm.read_text(encoding="utf-8"), "0\n")

            ok, _ = backend.restore_bios_auto()
            self.assertTrue(ok)
            self.assertEqual(pwm.read_text(encoding="utf-8"), "2\n")


class TestSensorsPowerAndState(unittest.TestCase):
    def test_d3_aware_nvml_never_loads_when_suspended(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            rt = Path(tmp_s) / "runtime_status"
            rt.write_text("suspended\n", encoding="utf-8")
            reader = D3AwareNvmlReader(
                pci_runtime_status_path=rt,
                lib_name="nonexistent_should_not_be_loaded.so",
                auto_discover_pci=False,
            )
            sample = reader.read()
            self.assertIsNone(sample.temp_c)
            self.assertEqual(sample.runtime_status, "suspended")
            self.assertFalse(reader._load_failed)

    def test_rapl_watts_and_wraparound(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            e_path = Path(tmp_s) / "energy_uj"
            m_path = Path(tmp_s) / "max_energy_range_uj"
            m_path.write_text("100000000\n", encoding="utf-8")
            e_path.write_text("10000000\n", encoding="utf-8")

            rapl = RaplPowerReader(energy_path=e_path, max_energy_path=m_path)
            self.assertIsNone(rapl.read_watts(100.0))

            # +30J over 2s = 15.0W
            e_path.write_text("40000000\n", encoding="utf-8")
            self.assertEqual(rapl.read_watts(102.0), 15.0)

    def test_ac_online_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            ps = Path(tmp_s)
            acad = ps / "ACAD"
            acad.mkdir()
            (acad / "type").write_text("Mains\n", encoding="utf-8")
            (acad / "online").write_text("1\n", encoding="utf-8")
            self.assertTrue(read_ac_online(ps))

            (acad / "online").write_text("0\n", encoding="utf-8")
            self.assertFalse(read_ac_online(ps))

    def test_cpu_tuning_governor_and_boost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            cpu_root = Path(tmp_s)
            c0 = cpu_root / "cpu0" / "cpufreq"
            c0.mkdir(parents=True)
            (c0 / "scaling_available_governors").write_text("powersave schedutil performance\n", encoding="utf-8")
            gov = c0 / "scaling_governor"
            gov.write_text("schedutil\n", encoding="utf-8")
            boost_dir = cpu_root / "cpufreq"
            boost_dir.mkdir(parents=True)
            boost = boost_dir / "boost"
            boost.write_text("1\n", encoding="utf-8")

            ok, _ = apply_cpu_tuning(PROFILE_SILENT, cpufreq_root=cpu_root, boost_path=boost)
            self.assertTrue(ok)
            self.assertEqual(gov.read_text(encoding="utf-8").strip(), "schedutil")
            self.assertEqual(boost.read_text(encoding="utf-8").strip(), "0")

            ok, _ = apply_cpu_tuning(PROFILE_PERFORMANCE, cpufreq_root=cpu_root, boost_path=boost)
            self.assertTrue(ok)
            self.assertEqual(gov.read_text(encoding="utf-8").strip(), "performance")
            self.assertEqual(boost.read_text(encoding="utf-8").strip(), "1")

    def test_ppd_self_echo_guard(self) -> None:
        ppd = PowerProfileSync(enabled=True, dry_run=True)
        ppd.set_profile(PROFILE_SILENT)
        self.assertTrue(ppd.is_self_echo("power-saver"))
        self.assertFalse(ppd.is_self_echo("performance"))
        self.assertFalse(ppd.is_self_echo("power-saver", now_mono=time.monotonic() + 10.0))

    def test_persistent_profile_and_spike_csv_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            pstore = PersistentProfileStore(tmp / "state.json")
            self.assertEqual(pstore.load_profile(PROFILE_BALANCED), PROFILE_BALANCED)
            pstore.save_profile(PROFILE_SILENT, PROFILE_PERFORMANCE)
            # Last AC profile remembered across boot
            self.assertEqual(pstore.load_profile(PROFILE_BALANCED), PROFILE_PERFORMANCE)

            csv_path = tmp / "spikes.csv"
            logger = SpikeCsvLogger(csv_path, enabled=True, spike_temp_c=80.0, max_bytes=64 * 1024, min_interval_sec=0.0)
            # Below threshold -> not logged
            self.assertFalse(
                logger.maybe_log(1.0, "spike", "balanced", "curve", "ec", True, {"cpu": 65.0}, 12.0, 6.0, {"fan1": 2400}, 40.0, 0.5)
            )
            self.assertFalse(csv_path.exists())
            # Above threshold -> logged with header
            self.assertTrue(
                logger.maybe_log(2.0, "spike", "performance", "curve", "ec", True, {"cpu": 86.0, "dgpu": 72.0}, 45.0, 65.0, {"fan1": 4500, "fan2": 4400}, 95.0, 3.2)
            )
            lines = csv_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertIn("cpu_watts", lines[0])
            self.assertIn("86.0", lines[1])

    def test_chassis_glitch_filter_and_control_sensor_selection(self) -> None:
        # By default chassis is excluded from control when primary sensors exist
        temps = {"cpu": 56.0, "dgpu": 47.0, "chassis": 88.0}
        self.assertEqual(select_control_temps(temps, use_chassis=False), {"cpu": 56.0, "dgpu": 47.0})
        self.assertEqual(select_control_temps(temps, use_chassis=True), temps)
        # Falls back to chassis if all primary sensors disappear
        self.assertEqual(select_control_temps({"chassis": 72.0}, use_chassis=False), {"chassis": 72.0})

        # 1-tick +20C acpitz spike rejected; 2 consecutive hot ticks accepted
        flt = ChassisGlitchFilter(max_single_tick_jump_c=20.0)
        self.assertEqual(flt.filter(55.0), 55.0)
        self.assertEqual(flt.filter(95.0), 55.0)  # isolated glitch held at 55C
        self.assertEqual(flt.filter(56.0), 56.0)  # recovered -> normal tracking
        self.assertEqual(flt.filter(85.0), 56.0)  # 1st hot tick held
        self.assertEqual(flt.filter(86.0), 86.0)  # 2nd consecutive hot tick accepted
        self.assertIsNone(flt.filter(float("nan")))


class TestIpcAndTray(unittest.TestCase):
    def test_unix_socket_ndjson_request_and_subscribe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            sock_path = Path(tmp_s) / "control.sock"
            state = {"profile": "balanced", "profile_code": "B", "max_temp_c": 62.0, "fan_mode": "curve", "failsafe_active": False}

            def _handler(req, _cred):
                if req.get("cmd") == "status":
                    return {"ok": True, "data": state}
                if req.get("cmd") == "set_profile":
                    state["profile"] = req["profile"]
                    return {"ok": True, "message": f"profile -> {req['profile']}", "data": state}
                return {"ok": False, "error": "unknown"}

            srv = IpcServer(sock_path, handler=_handler, socket_mode=0o600)
            srv.start()
            stop = threading.Event()

            def _serve():
                while not stop.is_set():
                    rlist = [srv.server_fd] + srv.client_fds()
                    r, _, _ = select.select(rlist, [], [], 0.05)
                    for fd in r:
                        if fd == srv.server_fd:
                            srv.accept_pending()
                        else:
                            srv.handle_client_readable(fd, lambda: state)

            t = threading.Thread(target=_serve, daemon=True)
            t.start()
            try:
                resp = ipc_request({"cmd": "set_profile", "profile": "performance"}, socket_path=sock_path)
                self.assertTrue(resp["ok"])
                self.assertEqual(resp["v"], IPC_PROTOCOL_VERSION)
                self.assertEqual(resp["data"]["profile"], "performance")

                sub = ipc_subscribe(socket_path=sock_path, timeout=2.0)
                first_ev = next(sub)
                self.assertEqual(first_ev["event"], "status")
                self.assertEqual(first_ev["data"]["profile"], "performance")

                # Verify idle non-subscriber gets pruned after timeout while subscriber remains
                idle_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                idle_sock.connect(str(sock_path))
                time.sleep(0.1)
                self.assertGreaterEqual(len(srv.client_fds()), 2)
                srv.prune_idle_clients(now_mono=time.monotonic() + 30.0)
                # Only the subscribed client remains
                self.assertEqual(len(srv.client_fds()), 1)
                idle_sock.close()
            finally:
                stop.set()
                t.join(timeout=1.0)
                srv.close()

    def test_systemd_unit_has_no_ppd_ordering_cycle(self) -> None:
        self.assertEqual(VERSION, "1.1.0")
        unit_text = (ROOT / "systemd" / "aexfan.service").read_text(encoding="utf-8")
        self.assertNotIn("power-profiles-daemon.service", unit_text)
        self.assertIn("ProtectProc=invisible", unit_text)
        self.assertIn("PrivateNetwork=yes", unit_text)

        tray_unit_text = (ROOT / "systemd" / "aexfan-tray.user.service").read_text(encoding="utf-8")
        # User units must NOT set PrivateNetwork=yes/PrivateUsers=yes (maps supplementary group aexdeck-fan to 65534)
        self.assertNotIn("PrivateNetwork=yes", tray_unit_text)
        self.assertNotIn("PrivateUsers=yes", tray_unit_text)
        self.assertIn("NoNewPrivileges=yes", tray_unit_text)
        self.assertIn("UMask=0077", tray_unit_text)
        self.assertIn("TasksMax=16", tray_unit_text)
        self.assertIn("LockPersonality=yes", tray_unit_text)
        self.assertIn("SystemCallArchitectures=native", tray_unit_text)

    def test_tray_label_formatting(self) -> None:
        self.assertEqual(
            format_tray_label({"max_temp_c": 62.4, "profile_code": "B", "fan_mode": "curve", "failsafe_active": False}),
            "62°C B",
        )
        self.assertEqual(
            format_tray_label({"max_temp_c": 85.6, "profile_code": "P", "fan_mode": "max", "failsafe_active": False}),
            "86°C P!",
        )
        self.assertEqual(
            format_tray_label({"max_temp_c": 93.0, "profile_code": "S", "fan_mode": "curve", "failsafe_active": True}),
            "93°C S!",
        )

    def test_compact_tray_menu_labels_and_launcher(self) -> None:
        self.assertEqual(format_profile_menu_label({"profile": "balanced"}), "Profile (Balanced)")
        self.assertEqual(format_profile_menu_label({"profile": "silent"}), "Profile (Silent)")
        self.assertEqual(format_profile_menu_label(None), "Profile (--)")

        self.assertEqual(format_fan_menu_label({"fan_mode": "curve", "failsafe_active": False}), "Fan Mode (Curve)")
        self.assertEqual(format_fan_menu_label({"fan_mode": "bios", "failsafe_active": False}), "Fan Mode (BIOS)")
        self.assertEqual(format_fan_menu_label({"fan_mode": "max", "failsafe_active": False}), "Fan Mode (Max)")
        self.assertEqual(
            format_fan_menu_label({"fan_mode": "max", "max_remaining_sec": 125, "failsafe_active": False}),
            "Fan Mode (Max 3m)",
        )
        self.assertEqual(
            format_fan_menu_label({"fan_mode": "max", "max_remaining_sec": 42, "failsafe_active": False}),
            "Fan Mode (Max 42s)",
        )
        self.assertEqual(format_fan_menu_label({"fan_mode": "curve", "failsafe_active": True}), "Fan Mode (Failsafe!)")
        self.assertEqual(format_fan_menu_label(None), "Fan Mode (--)")

        self.assertEqual(format_hotspot_subtitle({"hotspot_sensor": "cpu"}), "Peak · CPU")
        self.assertEqual(format_hotspot_subtitle({"hotspot_sensor": "dgpu"}), "Peak · dGPU")
        self.assertEqual(format_hotspot_subtitle(None), "Peak Temperature")
        self.assertEqual(format_mmss(125), "2:05")

        # Duration parsing & spikes CSV reader
        self.assertEqual(parse_duration_sec("90"), 90.0)
        self.assertEqual(parse_duration_sec("3m"), 180.0)
        self.assertEqual(parse_duration_sec("1h"), 3600.0)
        with self.assertRaises(ValueError):
            parse_duration_sec("5s")
        with self.assertRaises(ValueError):
            parse_duration_sec("2h")

        with tempfile.TemporaryDirectory() as tmp_s:
            csv_p = Path(tmp_s) / "thermal-spikes.csv"
            logger = SpikeCsvLogger(csv_p, enabled=True, spike_temp_c=80.0, min_interval_sec=0.0)
            logger.maybe_log(1.0, "spike", "balanced", "curve", "ec", True, {"cpu": 84.0}, 28.0, 10.0, {"fan1": 3600}, 70.0, 1.5)
            logger.maybe_log(2.0, "failsafe", "balanced", "curve", "ec", True, {"cpu": 93.0}, 42.0, 60.0, {"fan1": 5500}, 100.0, 3.1, force=True)
            rows = load_spike_rows(csv_p)
            self.assertEqual(len(rows), 2)
            self.assertEqual(run_spikes_cli(csv_path=csv_p, tail=5, summary_only=True), 0)

        cmd = resolve_ui_command(socket_path=Path("/tmp/test.sock"))
        self.assertIn("--socket", cmd)
        self.assertIn("/tmp/test.sock", cmd)

        # Doctor diagnostic command must always complete cleanly without crashing
        with tempfile.TemporaryDirectory() as tmp_s:
            cfg_copy = Path(tmp_s) / "config.json"
            cfg_copy.write_text((ROOT / "config.json").read_text(encoding="utf-8"), encoding="utf-8")
            os.chmod(cfg_copy, 0o600)
            self.assertEqual(run_doctor(cfg_copy, socket_path=Path(tmp_s) / "missing.sock"), 0)

    def test_gnome_ui_helpers_and_public_config(self) -> None:
        self.assertEqual(temp_severity(None), "unknown")
        self.assertEqual(temp_severity(62.0), "normal")
        self.assertEqual(temp_severity(75.0), "warning")
        self.assertEqual(temp_severity(86.0), "critical")
        self.assertEqual(temp_severity(50.0, failsafe=True), "critical")

        self.assertEqual(format_status_pill(None), "Offline")
        self.assertEqual(format_status_pill({"backend": "ec", "ac_online": True}), "EC · AC")
        self.assertEqual(format_status_pill({"backend": "hp-wmi", "ac_online": False}), "HP-WMI · Battery")

        self.assertEqual(format_rpm_summary({"fan1": 2400, "fan2": 2500}), "2,400 / 2,500 RPM")
        self.assertEqual(format_rpm_summary({}), "-- RPM")

        hist = TelemetryHistory(maxlen=3)
        hist.append_snapshot({"temps": {"cpu": 60.0, "dgpu": 50.0}, "max_temp_c": 60.0, "target_pct": 35.0, "ts": 1})
        hist.append_snapshot({"temps": {"cpu": 65.0, "igpu": 48.0}, "max_temp_c": 65.0, "fan_mode": "max", "ts": 2})
        self.assertEqual(len(hist), 2)
        s0, s1 = hist.samples()
        self.assertEqual((s0.gpu_c, s0.gpu_kind, s0.fan_pct), (50.0, "dgpu", 35.0))
        self.assertEqual((s1.gpu_c, s1.gpu_kind, s1.fan_pct), (48.0, "igpu", 100.0))

        pub = Config().to_public_dict()
        self.assertIn("curves", pub)
        self.assertEqual(pub["emergency_temp_c"], 92.0)
        pts = extract_curve_points(pub, "performance")
        self.assertGreaterEqual(len(pts), 2)
        self.assertEqual(pts[0][0], 40.0)

        # Desktop entry, AEX icon & release metadata exist in repo
        desktop_text = (ROOT / "desktop" / "dev.aexdeck.AexFan.desktop").read_text(encoding="utf-8")
        self.assertIn("Exec=/usr/local/bin/aexfan-ui", desktop_text)
        self.assertIn("StartupWMClass=dev.aexdeck.AexFan", desktop_text)
        self.assertTrue((ROOT / "desktop" / "dev.aexdeck.AexFan.svg").is_file())
        self.assertTrue((ROOT / "LICENSE").is_file())
        self.assertTrue((ROOT / "SECURITY.md").is_file())
        self.assertTrue((ROOT / "CHANGELOG.md").is_file())
        self.assertTrue((ROOT / "CONTRIBUTING.md").is_file())

    def test_ui_tray_and_ipc_security_hardening(self) -> None:
        # 1. Bool / NaN / Inf / negative / control-char sanitization
        self.assertEqual(format_tray_label({"max_temp_c": True, "profile_code": "B"}), "--°C B")
        self.assertEqual(format_tray_label({"max_temp_c": float("nan"), "profile_code": "B"}), "--°C B")
        self.assertEqual(format_tray_label({"max_temp_c": float("inf"), "profile_code": "B"}), "--°C B")
        self.assertEqual(temp_severity(True), "unknown")  # type: ignore[arg-type]
        self.assertEqual(temp_severity(float("nan")), "unknown")
        self.assertEqual(format_rpm_summary({"fan1": True, "fan2": -50, "fan3": float("inf")}), "-- RPM")
        self.assertEqual(format_status_pill({"backend": "ec\n\x00evil", "ac_online": True}), "ECEVIL · AC")

        # 2. Curve point count cap & coordinate clamping
        huge_curve = {"curves": {"balanced": [[float(i), float(i * 10)] for i in range(100)]}}
        pts = extract_curve_points(huge_curve, "balanced")
        self.assertEqual(len(pts), MAX_CURVE_POINTS)
        self.assertTrue(all(20.0 <= t <= 110.0 and 0.0 <= p <= 100.0 for t, p in pts))

        # 3. Trusted executable verification rejects group/world-writable or non-exec files
        with tempfile.TemporaryDirectory() as tmp_s:
            exe = Path(tmp_s) / "fake-ui"
            exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(exe, 0o755)
            self.assertTrue(_is_trusted_executable(exe))
            os.chmod(exe, 0o775)
            self.assertFalse(_is_trusted_executable(exe))
            os.chmod(exe, 0o777)
            self.assertFalse(_is_trusted_executable(exe))
            os.chmod(exe, 0o600)
            self.assertFalse(_is_trusted_executable(exe))

        # 4. IPC request size bound + malformed response & subscribe OOM buffer cap
        with tempfile.TemporaryDirectory() as tmp_s:
            sock_path = Path(tmp_s) / "rogue.sock"
            with self.assertRaises(ValueError):
                ipc_request({"cmd": "status", "pad": "x" * MAX_LINE_BYTES}, socket_path=sock_path)

            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(4)

            def _rogue_server() -> None:
                # Conn 1: non-JSON response to ipc_request -> must raise OSError
                c1, _ = srv.accept()
                c1.recv(4096)
                c1.sendall(b"not-valid-json\n")
                c1.close()
                # Conn 1b: non-finite NaN JSON response -> must also raise OSError
                c1b, _ = srv.accept()
                c1b.recv(4096)
                c1b.sendall(b'{"v":1,"ok":true,"data":{"max_temp_c":NaN}}\n')
                c1b.close()
                # Conn 2: oversized non-newline flood to ipc_subscribe -> must raise OSError
                c2, _ = srv.accept()
                c2.recv(4096)
                try:
                    c2.sendall(b"A" * (MAX_EVENT_BYTES + 4096))
                except OSError:
                    pass
                c2.close()
                # Conn 3: idle stream interrupted cleanly by stop_event
                c3, _ = srv.accept()
                c3.recv(4096)
                time.sleep(0.6)
                c3.close()

            th = threading.Thread(target=_rogue_server, daemon=True)
            th.start()
            try:
                with self.assertRaises(OSError):
                    ipc_request({"cmd": "status"}, socket_path=sock_path, timeout=1.0)
                with self.assertRaises(OSError):
                    ipc_request({"cmd": "status"}, socket_path=sock_path, timeout=1.0)
                with self.assertRaises(OSError):
                    next(ipc_subscribe(socket_path=sock_path, timeout=2.0))
                stop_ev = threading.Event()
                threading.Timer(0.15, stop_ev.set).start()
                t0 = time.monotonic()
                events = list(ipc_subscribe(socket_path=sock_path, timeout=5.0, stop_event=stop_ev))
                self.assertEqual(events, [])
                self.assertLess(time.monotonic() - t0, 1.5)
            finally:
                th.join(timeout=2.0)
                srv.close()


class TestConfigAndSysfsSecurity(unittest.TestCase):
    def test_repo_default_config_is_strictly_valid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            cfg_copy = Path(tmp_s) / "config.json"
            cfg_copy.write_text((ROOT / "config.json").read_text(encoding="utf-8"), encoding="utf-8")
            os.chmod(cfg_copy, 0o600)
            self.assertEqual(validate_config_cli(cfg_copy), 0)

    def test_invalid_oversized_symlink_and_writable_configs_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            p = Path(tmp_s) / "bad.json"
            p.write_text("{not-json", encoding="utf-8")
            os.chmod(p, 0o600)
            self.assertEqual(Config.load(p).high_temp_c, 85.0)

            # Strict finite JSON check rejects NaN / Infinity without crashing
            p.write_text('{"ec_max_rpm": Infinity, "high_temp_c": NaN}', encoding="utf-8")
            cfg_inf, warns_inf = Config.load_with_errors(p, enforce_strict_perms=True)
            self.assertEqual(cfg_inf.ec_max_rpm, 5500)
            self.assertTrue(warns_inf)

            p.write_text(" " * (MAX_CONFIG_BYTES + 10), encoding="utf-8")
            self.assertEqual(Config.load(p).high_temp_c, 85.0)

            p.write_text(json.dumps({"high_temp_c": 60.0}), encoding="utf-8")
            os.chmod(p, 0o664)
            self.assertEqual(Config.load(p).high_temp_c, 85.0)

            os.chmod(p, 0o600)
            link = Path(tmp_s) / "link.json"
            link.symlink_to(p)
            self.assertEqual(Config.load(link).high_temp_c, 85.0)
            self.assertEqual(Config.load(p).high_temp_c, 60.0)

    def test_sysfs_validation_and_write_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            root = Path(tmp_s)
            allowed = root / "devices"
            hw = allowed / "platform" / "hp-wmi" / "hwmon" / "hwmon6"
            hw.mkdir(parents=True)
            pwm = hw / "pwm1_enable"
            pwm.write_text("2\n", encoding="utf-8")

            write_fan_mode(pwm, FAN_MODE_MAX, allowed_root=allowed)
            self.assertEqual(pwm.read_text(encoding="utf-8"), "0\n")
            write_fan_mode(pwm, FAN_MODE_AUTO, allowed_root=allowed)
            self.assertEqual(pwm.read_text(encoding="utf-8"), "2\n")

            with self.assertRaises(ValueError):
                write_fan_mode(pwm, "1", allowed_root=allowed)

            outside = root / "pwm1_enable"
            outside.write_text("2\n", encoding="utf-8")
            evil = hw / "pwm2_enable"
            evil.symlink_to(outside)
            with self.assertRaises(ValueError):
                write_fan_mode(evil, FAN_MODE_MAX, allowed_root=allowed)

    def test_hwmon_discovery_lock_state_and_notify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_s:
            root = Path(tmp_s)
            devices = root / "devices"
            hwmon_class = root / "hwmon"
            hwmon_class.mkdir()

            h_cpu = devices / "k10"
            h_cpu.mkdir(parents=True)
            (h_cpu / "name").write_text("k10temp\n", encoding="utf-8")
            (h_cpu / "temp1_label").write_text("Tctl\n", encoding="utf-8")
            (h_cpu / "temp1_input").write_text("86400\n", encoding="utf-8")
            (hwmon_class / "hwmon1").symlink_to(h_cpu)

            h_hp = devices / "hp"
            h_hp.mkdir(parents=True)
            (h_hp / "name").write_text("hp\n", encoding="utf-8")
            (h_hp / "pwm1_enable").write_text("2\n", encoding="utf-8")
            (hwmon_class / "hwmon4").symlink_to(h_hp)

            dev = discover_fan_device(hwmon_root=hwmon_class, allowed_root=devices)
            self.assertIsNotNone(dev)
            assert dev is not None
            self.assertEqual(dev.driver, "hp")
            self.assertEqual(read_sysfs_temperatures(hwmon_root=hwmon_class), {"cpu": 86.4})

            lock1 = InstanceLock(root / "test.lock")
            lock2 = InstanceLock(root / "test.lock")
            self.assertTrue(lock1.acquire())
            self.assertFalse(lock2.acquire())
            self.assertEqual(check_running_pid(root / "test.lock"), os.getpid())
            lock1.release()

            store = OwnershipStateStore(root / "omen.state")
            store.write_engaged(True, "emergency")
            self.assertTrue(store.read_engaged())
            self.assertEqual(stat.S_IMODE(os.stat(root / "omen.state").st_mode), 0o600)

            sock_path = str(root / "notify.sock")
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as srv:
                srv.bind(sock_path)
                srv.settimeout(1.0)
                notifier = SystemdNotifier(notify_socket=sock_path)
                self.assertTrue(notifier.send("READY=1\nWATCHDOG=1"))
                self.assertEqual(srv.recv(128), b"READY=1\nWATCHDOG=1")

            fifo = root / "pipe"
            os.mkfifo(fifo, 0o600)
            self.assertEqual(read_bounded_text(fifo), "")


if __name__ == "__main__":
    unittest.main()
