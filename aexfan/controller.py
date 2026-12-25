"""Deterministic fan curve interpolation, directional hysteresis, failsafe, and profile state machine."""

from __future__ import annotations

import dataclasses
from typing import List, Optional, Tuple

from . import (
    FAN_CONTROL_BIOS,
    FAN_CONTROL_CURVE,
    FAN_CONTROL_MAX,
    FAN_MODE_AUTO,
    FAN_MODE_MAX,
    PPD_TO_PROFILE,
    PROFILE_BALANCED,
    VALID_FAN_CONTROL_MODES,
    VALID_PROFILES,
)
from .config import Config, CurvePoint
from .fan_backend import mode_label

THERMAL_RUNAWAY_WARN_TEMP_C = 95.0
THERMAL_RUNAWAY_WARN_INTERVAL_SEC = 60.0


def interpolate_curve(points: List[CurvePoint], temp_c: float) -> float:
    """Piecewise linear interpolation over sorted (temp_c, fan_pct) control points."""
    if not points:
        return 0.0
    if temp_c <= points[0][0]:
        return points[0][1]
    if temp_c >= points[-1][0]:
        return points[-1][1]
    for idx in range(len(points) - 1):
        t0, p0 = points[idx]
        t1, p1 = points[idx + 1]
        if t0 <= temp_c <= t1:
            if t1 <= t0:
                return p1
            ratio = (temp_c - t0) / (t1 - t0)
            return round(p0 + ratio * (p1 - p0), 1)
    return points[-1][1]


class DirectionalHysteresis:
    """Anti-hunting thermal filter: responds promptly on rising temp, holds deadband on cool-down."""

    def __init__(self, hysteresis_c: float = 5.0, min_step_pct: float = 4.0) -> None:
        self.hysteresis_c = max(0.0, hysteresis_c)
        self.min_step_pct = max(0.0, min_step_pct)
        self.latched_temp_c: Optional[float] = None
        self.last_output_pct: Optional[float] = None

    def update_params(self, hysteresis_c: float, min_step_pct: float) -> None:
        self.hysteresis_c = max(0.0, hysteresis_c)
        self.min_step_pct = max(0.0, min_step_pct)

    def reset(self) -> None:
        self.latched_temp_c = None
        self.last_output_pct = None

    def evaluate(self, temp_c: float, curve: List[CurvePoint], force: bool = False) -> Tuple[float, bool]:
        """Return (target_pct, should_apply) using directional deadband + step suppression."""
        if self.latched_temp_c is None or force:
            self.latched_temp_c = temp_c
        elif temp_c > self.latched_temp_c:
            # Promptly track rising temperatures
            self.latched_temp_c = temp_c
        elif temp_c <= (self.latched_temp_c - self.hysteresis_c):
            # Only step down once temperature drops below the hysteresis band
            self.latched_temp_c = temp_c

        raw_pct = interpolate_curve(curve, self.latched_temp_c)
        if self.last_output_pct is None or force:
            self.last_output_pct = raw_pct
            return raw_pct, True

        # Always apply boundary transitions (0% or 100%) or meaningful deltas >= min_step_pct
        hit_boundary = (raw_pct in (0.0, 100.0)) and (raw_pct != self.last_output_pct)
        if hit_boundary or abs(raw_pct - self.last_output_pct) >= self.min_step_pct:
            self.last_output_pct = raw_pct
            return raw_pct, True

        return self.last_output_pct, False


@dataclasses.dataclass
class ControlAction:
    kind: str  # "none", "ec_curve", "max", "bios_auto"
    target_pct: Optional[float] = None
    fan2_target_pct: Optional[float] = None
    reason: Optional[str] = None
    is_failsafe: bool = False
    source: str = "none"  # "none", "failsafe", "manual", "curve", "fallback"


class FanGuardStateMachine:
    """Backward-compatible hp-wmi Auto<->Max hysteresis controller (also used as fallback)."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.engaged_by_guard: bool = False
        self.engaged_since: Optional[float] = None
        self.hot_since: Optional[float] = None
        self.cool_since: Optional[float] = None
        self.sensor_lost_since: Optional[float] = None
        self.manual_cooldown_until: float = 0.0
        self.last_profile: Optional[str] = None
        self.last_runaway_warn_at: Optional[float] = None

    def update_config(self, cfg: Config) -> None:
        self.cfg = cfg

    def reclaim_engaged(self, now: float) -> None:
        self.engaged_by_guard = True
        self.engaged_since = now
        self.hot_since = None
        self.cool_since = None

    def on_resume(self, current_mode: Optional[str]) -> str:
        self.hot_since = None
        self.cool_since = None
        self.sensor_lost_since = None
        if self.engaged_by_guard and current_mode != FAN_MODE_MAX:
            self.engaged_by_guard = False
            self.engaged_since = None
            return f"system resume detected (EC reset mode to {mode_label(current_mode)}); state resynced"
        return "system resume detected; transient timers reset"

    def evaluate(
        self,
        now: float,
        max_temp_c: Optional[float],
        current_mode: Optional[str],
        platform_profile: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        profile_changed = (
            platform_profile is not None
            and self.last_profile is not None
            and platform_profile != self.last_profile
        )
        if platform_profile is not None:
            self.last_profile = platform_profile

        if self.engaged_by_guard and current_mode != FAN_MODE_MAX:
            self.engaged_by_guard = False
            self.engaged_since = None
            self.cool_since = None
            self.hot_since = None
            if profile_changed:
                if max_temp_c is not None and max_temp_c >= self.cfg.high_temp_c:
                    return (
                        FAN_MODE_MAX,
                        f"power profile changed to {platform_profile!r} (EC reset fan), "
                        f"re-engaging Max at {max_temp_c:.1f} C >= {self.cfg.high_temp_c:.1f} C",
                    )
                return (
                    None,
                    f"power profile changed to {platform_profile!r} (EC reset mode to {mode_label(current_mode)}); state resynced",
                )
            self.manual_cooldown_until = now + self.cfg.manual_override_cooldown_sec
            return (
                None,
                f"external override detected (mode is now {mode_label(current_mode)}); "
                f"pausing auto-max for {int(self.cfg.manual_override_cooldown_sec)}s unless emergency",
            )

        if max_temp_c is None:
            self.hot_since = None
            self.cool_since = None
            if self.sensor_lost_since is None:
                self.sensor_lost_since = now
            lost_for = now - self.sensor_lost_since
            if lost_for >= self.cfg.sensor_loss_failsafe_sec and current_mode != FAN_MODE_MAX:
                return (
                    FAN_MODE_MAX,
                    f"FAIL-SAFE: all thermal sensors unreadable for {lost_for:.1f}s",
                )
            return None, None

        self.sensor_lost_since = None

        if self.engaged_by_guard:
            self.hot_since = None
            if max_temp_c >= THERMAL_RUNAWAY_WARN_TEMP_C:
                if (
                    self.last_runaway_warn_at is None
                    or (now - self.last_runaway_warn_at) >= THERMAL_RUNAWAY_WARN_INTERVAL_SEC
                ):
                    self.last_runaway_warn_at = now
                    return (
                        None,
                        f"WARN: sustained critical temp {max_temp_c:.1f} C even under Max Fan",
                    )
            if max_temp_c <= self.cfg.low_temp_c:
                if self.cool_since is None:
                    self.cool_since = now
                cooled_long_enough = (now - self.cool_since) >= self.cfg.cool_sustain_sec
                min_hold_elapsed = (
                    self.engaged_since is None
                    or (now - self.engaged_since) >= self.cfg.min_max_duration_sec
                )
                if cooled_long_enough and min_hold_elapsed:
                    return (
                        FAN_MODE_AUTO,
                        f"cooled to {max_temp_c:.1f} C <= {self.cfg.low_temp_c:.1f} C",
                    )
            else:
                self.cool_since = None
            return None, None

        if current_mode == FAN_MODE_MAX:
            self.hot_since = None
            self.cool_since = None
            return None, None

        if max_temp_c >= self.cfg.emergency_temp_c:
            self.hot_since = None
            return (
                FAN_MODE_MAX,
                f"EMERGENCY temp {max_temp_c:.1f} C >= {self.cfg.emergency_temp_c:.1f} C",
            )

        if now < self.manual_cooldown_until:
            self.hot_since = None
            return None, None

        if max_temp_c >= self.cfg.high_temp_c:
            if self.hot_since is None:
                self.hot_since = now
            if (now - self.hot_since) >= self.cfg.hot_sustain_sec:
                return (
                    FAN_MODE_MAX,
                    f"temp {max_temp_c:.1f} C >= {self.cfg.high_temp_c:.1f} C for {now - self.hot_since:.1f}s",
                )
        else:
            self.hot_since = None

        return None, None

    def mark_applied(self, now: float, mode: str) -> None:
        if mode == FAN_MODE_MAX:
            self.engaged_by_guard = True
            self.engaged_since = now
            self.hot_since = None
            self.cool_since = None
            self.manual_cooldown_until = 0.0
            self.last_runaway_warn_at = None
        elif mode == FAN_MODE_AUTO:
            self.engaged_by_guard = False
            self.engaged_since = None
            self.hot_since = None
            self.cool_since = None
            self.last_runaway_warn_at = None


class UnifiedFanController:
    """Coordinates Power Profile, AC/Battery auto-switch, EC curve + hysteresis, and hp-wmi fallback."""

    def __init__(
        self,
        cfg: Config,
        initial_profile: Optional[str] = None,
        initial_ac_online: Optional[bool] = None,
    ) -> None:
        self.cfg = cfg
        prof = initial_profile if initial_profile in VALID_PROFILES else cfg.default_profile
        self.profile: str = prof
        self.last_ac_profile: str = prof
        self.fan_mode: str = FAN_CONTROL_CURVE  # Always starts in curve mode on boot
        self.ac_online: Optional[bool] = initial_ac_online
        self.battery_manual_override: bool = False

        self.hysteresis = DirectionalHysteresis(
            hysteresis_c=cfg.curve_hysteresis_c,
            min_step_pct=cfg.curve_min_step_pct,
        )
        self.fallback_sm = FanGuardStateMachine(cfg)
        self.failsafe_active: bool = False
        self.failsafe_engaged_since: Optional[float] = None
        self.failsafe_cool_since: Optional[float] = None
        self.sensor_lost_since: Optional[float] = None
        self.last_runaway_warn_at: Optional[float] = None
        self.force_reapply_fan: bool = True
        self._manual_applied: bool = False
        self._last_seen_platform_profile: Optional[str] = None
        self.max_until_mono: Optional[float] = None
        self._last_gpu_suspended: Optional[bool] = None

    def max_remaining_sec(self, now: float) -> Optional[int]:
        if self.fan_mode != FAN_CONTROL_MAX or self.max_until_mono is None:
            return None
        rem = self.max_until_mono - now
        return max(0, int(round(rem)))

    def update_config(self, cfg: Config) -> None:
        self.cfg = cfg
        self.hysteresis.update_params(cfg.curve_hysteresis_c, cfg.curve_min_step_pct)
        self.fallback_sm.update_config(cfg)
        self.force_reapply_fan = True

    def set_profile(self, profile: str, source: str = "manual") -> Tuple[bool, str]:
        if profile not in VALID_PROFILES:
            raise ValueError(f"unsupported profile: {profile!r}")
        changed = profile != self.profile
        self.profile = profile
        if self.ac_online is True or self.ac_online is None:
            self.last_ac_profile = profile
        elif self.ac_online is False and source in ("manual", "ipc", "ppd"):
            # Respect user override while on battery until next AC plug event
            self.battery_manual_override = True
        self.hysteresis.reset()
        self.force_reapply_fan = True
        return changed, f"profile -> {profile} ({source})"

    def set_fan_mode(
        self,
        mode: str,
        source: str = "manual",
        duration_sec: Optional[float] = None,
        now: Optional[float] = None,
    ) -> Tuple[bool, str]:
        if mode not in VALID_FAN_CONTROL_MODES:
            raise ValueError(f"unsupported fan mode: {mode!r}")
        prev = self.fan_mode
        changed = mode != prev
        self.fan_mode = mode
        self._manual_applied = False
        if mode == FAN_CONTROL_MAX and duration_sec is not None:
            dur = max(15.0, min(3600.0, float(duration_sec)))
            base = now if now is not None else 0.0
            self.max_until_mono = base + dur
        else:
            self.max_until_mono = None
        if prev == FAN_CONTROL_MAX and mode == FAN_CONTROL_CURVE:
            # Exiting explicit manual Max -> Curve must release fallback_sm hold immediately
            self.fallback_sm.engaged_by_guard = False
            self.fallback_sm.engaged_since = None
            self.fallback_sm.cool_since = None
            self.fallback_sm.hot_since = None
        self.hysteresis.reset()
        self.force_reapply_fan = True
        if mode == FAN_CONTROL_MAX and duration_sec is not None:
            return changed, f"fan mode -> max for {int(round(max(15.0, min(3600.0, float(duration_sec)))))}s ({source})"
        return changed, f"fan mode -> {mode} ({source})"

    def on_external_ppd_profile(self, ppd_profile: str) -> Optional[str]:
        """Handle 2-way sync when user changes profile via GNOME Quick Settings."""
        mapped = PPD_TO_PROFILE.get(ppd_profile)
        if mapped is None or mapped == self.profile:
            return None
        _, note = self.set_profile(mapped, source="ppd")
        return f"external power-profiles-daemon sync: {note}"

    def on_ac_change(self, ac_online: Optional[bool]) -> Tuple[Optional[str], Optional[str]]:
        """Handle AC plug/unplug transitions. Returns (new_profile_or_None, note)."""
        if ac_online is None:
            return None, None
        prev = self.ac_online
        self.ac_online = ac_online
        if prev is None or prev == ac_online:
            return None, None

        notes: List[str] = []
        new_prof: Optional[str] = None
        if not ac_online:
            # Unplugged -> Battery
            self.battery_manual_override = False
            if self.fan_mode == FAN_CONTROL_MAX:
                self.fan_mode = FAN_CONTROL_CURVE
                self.max_until_mono = None
                self._manual_applied = False
                self.fallback_sm.engaged_by_guard = False
                self.fallback_sm.engaged_since = None
                self.hysteresis.reset()
                self.force_reapply_fan = True
                notes.append("unplugged: fan mode max -> curve")
            if self.cfg.auto_profile_on_battery and self.profile != self.cfg.battery_profile:
                self.profile = self.cfg.battery_profile
                self.hysteresis.reset()
                self.force_reapply_fan = True
                new_prof = self.profile
                notes.append(f"unplugged: profile -> {self.profile}")
        else:
            # Plugged in -> AC
            self.battery_manual_override = False
            if self.cfg.auto_profile_on_battery and self.profile != self.last_ac_profile:
                self.profile = self.last_ac_profile
                self.hysteresis.reset()
                self.force_reapply_fan = True
                new_prof = self.profile
                notes.append(f"AC connected: restored profile -> {self.profile}")

        return new_prof, ("; ".join(notes) if notes else None)

    def on_prepare_sleep(self) -> str:
        self.failsafe_active = False
        self.failsafe_engaged_since = None
        self.failsafe_cool_since = None
        self.sensor_lost_since = None
        if self.fan_mode == FAN_CONTROL_MAX and self.max_until_mono is not None:
            self.fan_mode = FAN_CONTROL_CURVE
            self.max_until_mono = None
            self._manual_applied = False
        self.hysteresis.reset()
        return "preparing for sleep: restoring BIOS Auto"

    def on_resume(self, current_hwmon_mode: Optional[str]) -> str:
        note = self.fallback_sm.on_resume(current_hwmon_mode)
        self.hysteresis.reset()
        self.failsafe_active = False
        self.failsafe_engaged_since = None
        self.failsafe_cool_since = None
        self.sensor_lost_since = None
        self.force_reapply_fan = True
        return note

    def evaluate(
        self,
        now: float,
        max_temp_c: Optional[float],
        current_hwmon_mode: Optional[str],
        supports_ec_curve: bool,
        platform_profile: Optional[str] = None,
        gpu_suspended: bool = False,
    ) -> ControlAction:
        """Compute the next fan control action across EC curve, hp-wmi fallback, overrides, and failsafes."""
        profile_changed = (
            platform_profile is not None
            and self._last_seen_platform_profile is not None
            and platform_profile != self._last_seen_platform_profile
        )
        if platform_profile is not None:
            self._last_seen_platform_profile = platform_profile

        # 1. Sensor-loss fail-safe applies in ALL modes (including bios/curve).
        if max_temp_c is None:
            if self.sensor_lost_since is None:
                self.sensor_lost_since = now
            lost_for = now - self.sensor_lost_since
            if lost_for >= self.cfg.sensor_loss_failsafe_sec:
                if not self.failsafe_active or current_hwmon_mode != FAN_MODE_MAX:
                    self.failsafe_active = True
                    self.failsafe_engaged_since = now
                    self.failsafe_cool_since = None
                    return ControlAction(
                        kind="max",
                        target_pct=100.0,
                        reason=f"FAIL-SAFE: all thermal sensors unreadable for {lost_for:.1f}s",
                        is_failsafe=True,
                        source="failsafe",
                    )
            return ControlAction(kind="none")
        self.sensor_lost_since = None

        # 2. Emergency temperature fail-safe applies in ALL modes (bypasses silent cap & bios mode).
        if max_temp_c >= self.cfg.emergency_temp_c:
            self.failsafe_cool_since = None
            if not self.failsafe_active or current_hwmon_mode != FAN_MODE_MAX:
                self.failsafe_active = True
                self.failsafe_engaged_since = now
                return ControlAction(
                    kind="max",
                    target_pct=100.0,
                    reason=f"EMERGENCY temp {max_temp_c:.1f} C >= {self.cfg.emergency_temp_c:.1f} C",
                    is_failsafe=True,
                    source="failsafe",
                )
            if max_temp_c >= THERMAL_RUNAWAY_WARN_TEMP_C:
                if (
                    self.last_runaway_warn_at is None
                    or (now - self.last_runaway_warn_at) >= THERMAL_RUNAWAY_WARN_INTERVAL_SEC
                ):
                    self.last_runaway_warn_at = now
                    return ControlAction(
                        kind="none",
                        reason=f"WARN: sustained critical temp {max_temp_c:.1f} C even under Max Fan",
                        is_failsafe=True,
                        source="failsafe",
                    )
            return ControlAction(kind="none")

        # 3. Release fail-safe once cooled & min hold elapsed.
        if self.failsafe_active:
            if max_temp_c <= self.cfg.low_temp_c:
                if self.failsafe_cool_since is None:
                    self.failsafe_cool_since = now
                cooled_ok = (now - self.failsafe_cool_since) >= self.cfg.cool_sustain_sec
                held_ok = (
                    self.failsafe_engaged_since is None
                    or (now - self.failsafe_engaged_since) >= self.cfg.min_max_duration_sec
                )
                if cooled_ok and held_ok:
                    self.failsafe_active = False
                    self.failsafe_engaged_since = None
                    self.failsafe_cool_since = None
                    self.fallback_sm.engaged_by_guard = False
                    self.fallback_sm.engaged_since = None
                    self.fallback_sm.cool_since = None
                    self.fallback_sm.hot_since = None
                    self.hysteresis.reset()
                    self.force_reapply_fan = True
                    self._manual_applied = False
                    if not supports_ec_curve and self.fan_mode != FAN_CONTROL_MAX:
                        self.force_reapply_fan = False
                        return ControlAction(
                            kind="bios_auto",
                            reason=f"failsafe cooled to {max_temp_c:.1f} C <= {self.cfg.low_temp_c:.1f} C; restoring auto",
                            source="failsafe",
                        )
                    # Fall through to apply normal EC curve / manual mode immediately
                else:
                    return ControlAction(kind="none")
            else:
                self.failsafe_cool_since = None
                return ControlAction(kind="none")

        # 4. Explicit user Fan Mode: MAX (supports optional timed cooldown auto-release)
        if self.fan_mode == FAN_CONTROL_MAX:
            if self.max_until_mono is not None and now >= self.max_until_mono:
                self.fan_mode = FAN_CONTROL_CURVE
                self.max_until_mono = None
                self._manual_applied = False
                self.fallback_sm.engaged_by_guard = False
                self.fallback_sm.engaged_since = None
                self.hysteresis.reset()
                self.force_reapply_fan = True
                if not supports_ec_curve and current_hwmon_mode == FAN_MODE_MAX:
                    self.force_reapply_fan = False
                    return ControlAction(
                        kind="bios_auto",
                        reason="timed max fan finished; returning to curve",
                        source="curve",
                    )
                # Fall through to apply normal EC curve immediately
            else:
                if self.force_reapply_fan or not self._manual_applied:
                    self.force_reapply_fan = False
                    self._manual_applied = True
                    return ControlAction(kind="max", target_pct=100.0, reason="manual fan mode: max", source="manual")
                if current_hwmon_mode != FAN_MODE_MAX:
                    if profile_changed:
                        return ControlAction(
                            kind="max",
                            target_pct=100.0,
                            reason=f"power profile changed to {platform_profile!r}; re-asserting manual max",
                            source="manual",
                        )
                    # External tool (e.g. AEXDeck) switched hwmon out of Max -> yield cleanly without fighting
                    self.fan_mode = FAN_CONTROL_CURVE
                    self.max_until_mono = None
                    self._manual_applied = False
                    self.hysteresis.reset()
                    return ControlAction(
                        kind="none",
                        reason=f"external hwmon override ({mode_label(current_hwmon_mode)}); yielding manual max to curve",
                        source="manual",
                    )
                return ControlAction(kind="none")

        # 5. Explicit user Fan Mode: BIOS Auto (yield cleanly if external tool engages Max)
        if self.fan_mode == FAN_CONTROL_BIOS:
            if self.force_reapply_fan or not self._manual_applied:
                self.force_reapply_fan = False
                self._manual_applied = True
                return ControlAction(kind="bios_auto", reason="manual fan mode: bios auto", source="manual")
            if current_hwmon_mode == FAN_MODE_MAX:
                self.fan_mode = FAN_CONTROL_CURVE
                self._manual_applied = False
                self.hysteresis.reset()
                return ControlAction(
                    kind="none",
                    reason="external hwmon override (max); yielding manual bios mode to curve",
                    source="manual",
                )
            return ControlAction(kind="none")

        # 6. Normal Fan Mode: CURVE
        if supports_ec_curve:
            curve = self.cfg.curve_for_profile(self.profile)
            gpu_state_changed = (
                self._last_gpu_suspended is not None and self._last_gpu_suspended != gpu_suspended
            )
            self._last_gpu_suspended = gpu_suspended
            force = self.force_reapply_fan or profile_changed or gpu_state_changed
            self.force_reapply_fan = False
            pct, should_apply = self.hysteresis.evaluate(max_temp_c, curve, force=force)
            if should_apply:
                fan2_pct = pct
                if gpu_suspended and pct > 0.0 and self.cfg.gpu_d3_fan2_ratio < 0.999:
                    fan2_pct = round(pct * self.cfg.gpu_d3_fan2_ratio, 1)
                return ControlAction(
                    kind="ec_curve",
                    target_pct=pct,
                    fan2_target_pct=fan2_pct,
                    reason=(
                        f"curve[{self.profile}] temp={max_temp_c:.1f}C "
                        f"(latched={self.hysteresis.latched_temp_c:.1f}C) -> {pct:.0f}%"
                        + (f"/f2={fan2_pct:.0f}% (dGPU D3)" if fan2_pct != pct else "")
                    ),
                    source="curve",
                )
            return ControlAction(kind="none")

        # 7. Fallback when EC curve is unavailable: hp-wmi Auto<->Max hysteresis state machine
        if self.force_reapply_fan and not self.fallback_sm.engaged_by_guard and current_hwmon_mode == FAN_MODE_MAX:
            # Returning from manual max -> curve on hp-wmi restores Auto immediately
            self.force_reapply_fan = False
            return ControlAction(kind="bios_auto", reason="restoring hp-wmi auto for curve mode", source="curve")
        self.force_reapply_fan = False

        desired, reason = self.fallback_sm.evaluate(
            now=now,
            max_temp_c=max_temp_c,
            current_mode=current_hwmon_mode,
            platform_profile=platform_profile,
        )
        if desired == FAN_MODE_MAX:
            return ControlAction(kind="max", target_pct=100.0, reason=reason, source="fallback")
        if desired == FAN_MODE_AUTO:
            return ControlAction(kind="bios_auto", reason=reason, source="fallback")
        return ControlAction(kind="none", reason=reason, source="fallback")
