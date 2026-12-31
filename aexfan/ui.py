"""Minimal native Ubuntu / Libadwaita live dashboard for AEXFan (AEXPack Design System)."""

from __future__ import annotations

import collections
import dataclasses
import math
import queue
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from . import (
    FAN_CONTROL_BIOS,
    FAN_CONTROL_CURVE,
    FAN_CONTROL_MAX,
    PROFILE_BALANCED,
    PROFILE_PERFORMANCE,
    PROFILE_SILENT,
    VERSION,
)
from .config import DEFAULT_CURVES, Config, default_config_path
from .controller import interpolate_curve
from .ipc import default_socket_path, ipc_request, ipc_subscribe

APP_ID = "dev.aexdeck.AexFan"
APP_TITLE = "AEXFan"
HISTORY_MAX_SAMPLES = 60  # ~2 minutes at 2s daemon poll interval
MAX_CURVE_POINTS = 32
_CMD_QUEUE_MAX = 8
_RELOAD_COOLDOWN_SEC = 1.0

PROFILE_LABELS: Dict[str, str] = {
    PROFILE_SILENT: "Silent",
    PROFILE_BALANCED: "Balanced",
    PROFILE_PERFORMANCE: "Performance",
}

FAN_MODE_LABELS: Dict[str, str] = {
    FAN_CONTROL_CURVE: "Auto Curve",
    FAN_CONTROL_BIOS: "BIOS Auto",
    FAN_CONTROL_MAX: "Max 100%",
}

HOTSPOT_LABELS: Dict[str, str] = {
    "cpu": "CPU",
    "dgpu": "dGPU",
    "igpu": "iGPU",
    "chassis": "Chassis",
}


def format_hotspot_subtitle(data: Optional[Dict[str, Any]]) -> str:
    if not data:
        return "Peak Temperature"
    hs = str(data.get("hotspot_sensor") or "").lower()
    label = HOTSPOT_LABELS.get(hs)
    return f"Peak · {label}" if label else "Peak Temperature"


def format_mmss(seconds: int) -> str:
    s = max(0, int(seconds))
    mins, rem = divmod(s, 60)
    return f"{mins}:{rem:02d}"


@dataclasses.dataclass(frozen=True)
class TelemetrySample:
    ts: float
    cpu_c: Optional[float]
    gpu_c: Optional[float]
    gpu_kind: str  # "dgpu" or "igpu"
    max_c: Optional[float]
    fan_pct: Optional[float]


class TelemetryHistory:
    """Bounded ring buffer of recent telemetry samples for the live GSK vector chart."""

    def __init__(self, maxlen: int = HISTORY_MAX_SAMPLES) -> None:
        self._samples: Deque[TelemetrySample] = collections.deque(maxlen=maxlen)

    def append_snapshot(self, data: Dict[str, Any]) -> TelemetrySample:
        temps = data.get("temps") or {}
        cpu_c = _as_float(temps.get("cpu"))
        dgpu_c = _as_float(temps.get("dgpu"))
        igpu_c = _as_float(temps.get("igpu"))
        if dgpu_c is not None:
            gpu_c, gpu_kind = dgpu_c, "dgpu"
        else:
            gpu_c, gpu_kind = igpu_c, "igpu"
        max_c = _as_float(data.get("max_temp_c"))
        fan_pct = _as_float(data.get("target_pct"))
        if fan_pct is None and data.get("fan_mode") == FAN_CONTROL_MAX:
            fan_pct = 100.0
        ts = _as_float(data.get("ts")) or time.time()
        sample = TelemetrySample(
            ts=ts,
            cpu_c=cpu_c,
            gpu_c=gpu_c,
            gpu_kind=gpu_kind,
            max_c=max_c,
            fan_pct=fan_pct,
        )
        self._samples.append(sample)
        return sample

    def samples(self) -> List[TelemetrySample]:
        return list(self._samples)

    def clear(self) -> None:
        self._samples.clear()

    def __len__(self) -> int:
        return len(self._samples)


def _as_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)) and math.isfinite(val):
        return float(val)
    return None


def _as_nonneg_int(val: Any) -> Optional[int]:
    f = _as_float(val)
    if f is None or f < 0.0:
        return None
    return int(round(f))


def _sanitize_text(val: Any, max_len: int = 24, fallback: str = "--") -> str:
    if val is None:
        return fallback
    cleaned = "".join(ch for ch in str(val) if ch >= " " and ch != "\x7f").strip()
    if not cleaned:
        return fallback
    return cleaned[:max_len]


def temp_severity(temp_c: Optional[float], failsafe: bool = False) -> str:
    """Classify temperature into semantic UI severity: normal, warning, critical, unknown."""
    if failsafe:
        return "critical"
    val = _as_float(temp_c)
    if val is None:
        return "unknown"
    if val >= 85.0:
        return "critical"
    if val >= 70.0:
        return "warning"
    return "normal"


def format_status_pill(data: Optional[Dict[str, Any]]) -> str:
    """Format compact HeaderBar status text like 'EC · AC' or 'Offline'."""
    if not data:
        return "Offline"
    backend = _sanitize_text(data.get("backend"), max_len=12, fallback="?").upper()
    ac = data.get("ac_online")
    power = "AC" if ac is True else ("Battery" if ac is False else "?")
    return f"{backend} · {power}"


def format_rpm_summary(rpms: Optional[Dict[str, Any]]) -> str:
    if not isinstance(rpms, dict) or not rpms:
        return "-- RPM"
    vals: List[str] = []
    for _, v in sorted(rpms.items()):
        rpm = _as_nonneg_int(v)
        if rpm is not None:
            vals.append(f"{rpm:,}")
    if not vals:
        return "-- RPM"
    return f"{' / '.join(vals[:4])} RPM"


def extract_curve_points(config_data: Optional[Dict[str, Any]], profile: str) -> List[Tuple[float, float]]:
    """Extract sorted, clamped [(temp_c, fan_pct), ...] for profile from IPC/local config dict."""
    if isinstance(config_data, dict):
        curves = config_data.get("curves")
        if isinstance(curves, dict):
            raw_pts = curves.get(profile) or curves.get(PROFILE_BALANCED)
            if isinstance(raw_pts, list) and len(raw_pts) >= 2:
                out: List[Tuple[float, float]] = []
                for item in raw_pts[:MAX_CURVE_POINTS]:
                    if isinstance(item, (list, tuple)) and len(item) == 2:
                        t_v = _as_float(item[0])
                        p_v = _as_float(item[1])
                        if t_v is not None and p_v is not None:
                            out.append((max(20.0, min(110.0, t_v)), max(0.0, min(100.0, p_v))))
                if len(out) >= 2:
                    out.sort(key=lambda pair: pair[0])
                    return out
    return list(DEFAULT_CURVES.get(profile, DEFAULT_CURVES[PROFILE_BALANCED]))


def load_fallback_config_dict() -> Dict[str, Any]:
    """Read local config with strict ownership/symlink checks if daemon lacks get_config."""
    try:
        cfg = Config.load(default_config_path(), enforce_strict_perms=True)
        return cfg.to_public_dict()
    except Exception:
        return Config().to_public_dict()


# AEXFan — Minimal Native Ubuntu / Libadwaita Companion Stylesheet (aligned with AEXPack)
# Defers all primary surfaces (window, headerbar, cards, preferences groups, rows,
# toggles, progress bars, dialogs, banners) to native Ubuntu Yaru / Libadwaita colors
# and the user's system accent (@accent_color / @accent_bg_color).
UI_CSS = """
/* ---- Header Status Indicator ---- */
.aex-status-dot {
    min-width: 7px;
    min-height: 7px;
    border-radius: 999px;
}

.aex-status-dot-idle {
    background-color: alpha(currentColor, 0.42);
}

.aex-status-dot-ok {
    background-color: #26A269;
}

.aex-status-dot-warn {
    background-color: #E5A50A;
}

.aex-status-dot-danger {
    background-color: #E01B24;
}

.aex-header-status {
    font-variant-numeric: tabular-nums;
    font-size: 0.80em;
    font-weight: 500;
    opacity: 0.68;
}

/* ---- Native Cards & Metric Typography (AEXPack Grammar) ---- */
.aex-content-card {
    padding: 16px 18px;
    border-radius: 12px;
}

.aex-metric-card {
    padding: 14px 16px;
    border-radius: 12px;
    box-shadow: inset 0 0 0 1px alpha(currentColor, 0.06);
}

.aex-metric-icon {
    opacity: 0.92;
}

.aex-metric-icon-amber { color: #D97706; }
.aex-metric-icon-cyan  { color: #0284C7; }
.aex-metric-icon-blue  { color: #2563EB; }
.aex-metric-icon-green { color: #059669; }
.aex-metric-icon-red   { color: #DC2626; }

window.aex-native-dark .aex-metric-icon-amber { color: #FBBF24; }
window.aex-native-dark .aex-metric-icon-cyan  { color: #38BDF8; }
window.aex-native-dark .aex-metric-icon-blue  { color: #60A5FA; }
window.aex-native-dark .aex-metric-icon-green { color: #34D399; }
window.aex-native-dark .aex-metric-icon-red   { color: #F87171; }

.aex-metric-value {
    font-variant-numeric: tabular-nums;
    font-size: 1.75em;
    font-weight: 800;
    letter-spacing: -0.02em;
}

.aex-metric-label {
    font-size: 0.85em;
    font-weight: 600;
    opacity: 0.82;
}

.aex-metric-meta {
    font-variant-numeric: tabular-nums;
    font-size: 0.76em;
    font-weight: 600;
    opacity: 0.56;
}

.aex-metric-sub {
    font-variant-numeric: tabular-nums;
    font-size: 0.76em;
    opacity: 0.66;
}

.aex-mono {
    font-family: "Ubuntu Mono", monospace;
    font-variant-numeric: tabular-nums;
}

.aex-row-value {
    font-variant-numeric: tabular-nums;
    font-size: 0.96em;
    font-weight: 700;
}

/* ---- Minimal Borderless Semantic Tags (Auto-Adaptive Light & Dark) ---- */
.aex-badge {
    border-radius: 6px;
    padding: 2px 8px;
    font-size: 0.75em;
    font-weight: 700;
    letter-spacing: 0.02em;
}

.aex-badge-cyan {
    background-color: rgba(2, 132, 199, 0.13);
    color: #0369A1;
}

.aex-badge-blue {
    background-color: rgba(37, 99, 235, 0.13);
    color: #1D4ED8;
}

.aex-badge-green {
    background-color: rgba(5, 150, 105, 0.13);
    color: #047857;
}

.aex-badge-warn {
    background-color: rgba(217, 119, 6, 0.15);
    color: #B45309;
}

.aex-badge-danger {
    background-color: rgba(220, 38, 38, 0.14);
    color: #B91C1C;
}

.aex-badge-muted {
    background-color: alpha(currentColor, 0.10);
    color: alpha(currentColor, 0.78);
}

window.aex-native-dark .aex-badge-cyan {
    background-color: rgba(56, 189, 248, 0.16);
    color: #7DD3FC;
}

window.aex-native-dark .aex-badge-blue {
    background-color: rgba(96, 165, 250, 0.17);
    color: #93C5FD;
}

window.aex-native-dark .aex-badge-green {
    background-color: rgba(52, 211, 153, 0.16);
    color: #6EE7B7;
}

window.aex-native-dark .aex-badge-warn {
    background-color: rgba(251, 191, 36, 0.18);
    color: #FCD34D;
}

window.aex-native-dark .aex-badge-danger {
    background-color: rgba(248, 113, 113, 0.18);
    color: #FCA5A5;
}

window.aex-native-dark .aex-badge-muted {
    background-color: alpha(currentColor, 0.11);
    color: alpha(currentColor, 0.78);
}

/* ---- Subtle Temperature Severity Tints ---- */
.temp-warning { color: #B45309; }
.temp-critical { color: #B91C1C; }
.temp-unknown { opacity: 0.56; }

window.aex-native-dark .temp-warning { color: #FBBF24; }
window.aex-native-dark .temp-critical { color: #F87171; }

.aex-cooldown-btn {
    min-height: 26px;
    padding: 2px 10px;
    font-size: 0.80em;
    font-weight: 600;
}
"""


def run_ui(socket_path: Optional[Path] = None, argv: Optional[List[str]] = None) -> int:
    try:
        import gi  # type: ignore

        gi.require_version("Gtk", "4.0")
        gi.require_version("Gsk", "4.0")
        gi.require_version("Graphene", "1.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gsk, Gtk, Pango  # type: ignore
    except Exception as exc:
        print(f"ERROR: GTK4 / Libadwaita unavailable: {exc}", file=sys.stderr)
        return 1

    explicit_sock = socket_path
    has_toggle_group = hasattr(Adw, "ToggleGroup") and hasattr(Adw, "Toggle")

    def _resolve_sock() -> Path:
        return explicit_sock or default_socket_path(for_client=True)

    def _is_dark() -> bool:
        try:
            return bool(Adw.StyleManager.get_default().get_dark())
        except Exception:
            return False

    def _rgba(r: float, g: float, b: float, a: float = 1.0) -> Gdk.RGBA:
        c = Gdk.RGBA()
        c.red, c.green, c.blue, c.alpha = float(r), float(g), float(b), float(a)
        return c

    def _parse_rgba(color_hex: str) -> Gdk.RGBA:
        c = Gdk.RGBA()
        if not c.parse(color_hex):
            c.parse("#3584e4")
        return c

    def _pt(x: float, y: float) -> Graphene.Point:
        p = Graphene.Point()
        p.init(float(x), float(y))
        return p

    def _make_rect(x: float, y: float, w: float, h: float) -> Graphene.Rect:
        r = Graphene.Rect()
        r.init(float(x), float(y), max(0.0, float(w)), max(0.0, float(h)))
        return r

    def _make_rounded_rect(x: float, y: float, w: float, h: float, radius: float) -> Gsk.RoundedRect:
        rr = Gsk.RoundedRect()
        rr.init_from_rect(_make_rect(x, y, w, h), float(radius))
        return rr

    def _gsk_stroke_polyline(
        snapshot: Gtk.Snapshot,
        pts: List[Tuple[float, float]],
        color: Gdk.RGBA,
        width: float = 2.0,
        dash: Optional[List[float]] = None,
    ) -> None:
        if len(pts) < 2:
            return
        pb = Gsk.PathBuilder.new()
        pb.move_to(float(pts[0][0]), float(pts[0][1]))
        for px, py in pts[1:]:
            pb.line_to(float(px), float(py))
        stroke = Gsk.Stroke.new(float(width))
        stroke.set_line_cap(Gsk.LineCap.ROUND)
        stroke.set_line_join(Gsk.LineJoin.ROUND)
        if dash:
            stroke.set_dash(dash)
        snapshot.append_stroke(pb.to_path(), stroke, color)

    def _gsk_fill_polygon(
        snapshot: Gtk.Snapshot,
        pts: List[Tuple[float, float]],
        color: Gdk.RGBA,
    ) -> None:
        if len(pts) < 3:
            return
        pb = Gsk.PathBuilder.new()
        pb.move_to(float(pts[0][0]), float(pts[0][1]))
        for px, py in pts[1:]:
            pb.line_to(float(px), float(py))
        pb.close()
        snapshot.append_fill(pb.to_path(), Gsk.FillRule.WINDING, color)

    def _gsk_circle(
        snapshot: Gtk.Snapshot,
        cx: float,
        cy: float,
        radius: float,
        color: Gdk.RGBA,
    ) -> None:
        pb = Gsk.PathBuilder.new()
        pb.add_circle(_pt(cx, cy), float(radius))
        snapshot.append_fill(pb.to_path(), Gsk.FillRule.WINDING, color)

    _label_font = Pango.FontDescription.from_string("Ubuntu Mono 8")

    def _gsk_text(
        widget: Gtk.Widget,
        snapshot: Gtk.Snapshot,
        x: float,
        y: float,
        text: str,
        color: Gdk.RGBA,
    ) -> None:
        layout = widget.create_pango_layout(text)
        layout.set_font_description(_label_font)
        snapshot.save()
        snapshot.translate(_pt(x, y))
        snapshot.append_layout(layout, color)
        snapshot.restore()

    def _make_preferences_group(title: str = "", description: str = "") -> Adw.PreferencesGroup:
        group = Adw.PreferencesGroup()
        if title:
            group.set_title(GLib.markup_escape_text(title))
        if description:
            group.set_description(GLib.markup_escape_text(description))
        return group

    def _make_action_row(title: str, subtitle: str = "") -> Adw.ActionRow:
        row = Adw.ActionRow()
        row.set_use_markup(False)
        row.set_title(title)
        if subtitle:
            row.set_subtitle(subtitle)
        return row

    def _make_section_header(title: str, subtitle: str = "") -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        t = Gtk.Label(label=title, xalign=0.0)
        t.add_css_class("heading")
        box.append(t)
        if subtitle:
            s = Gtk.Label(label=subtitle, xalign=0.0, wrap=True)
            s.add_css_class("dim-label")
            s.add_css_class("caption")
            box.append(s)
        return box

    class _ColorDot(Gtk.Widget):
        """Circular legend dot rendered via Gtk.Snapshot (exact AEXPack StorageBar style)."""

        def __init__(self, color_hex: str, size: int = 8) -> None:
            super().__init__()
            self._rgba = _parse_rgba(color_hex)
            self.set_size_request(size, size)
            self.set_valign(Gtk.Align.CENTER)
            self.set_halign(Gtk.Align.CENTER)

        def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
            w = float(self.get_width())
            h = float(self.get_height())
            if w <= 0 or h <= 0:
                return
            radius = min(w, h) / 2.0
            snapshot.push_rounded_clip(_make_rounded_rect(0.0, 0.0, w, h, radius))
            snapshot.append_color(self._rgba, _make_rect(0.0, 0.0, w, h))
            snapshot.pop()

    class _VectorCanvas(Gtk.Widget):
        """Native GPU-accelerated GTK4 vector widget using Gsk.PathBuilder."""

        def __init__(self, height: int, draw_fn: Any) -> None:
            super().__init__()
            self._height = height
            self._draw_fn = draw_fn
            self.set_hexpand(True)
            self.set_size_request(-1, height)

        def do_measure(self, orientation: Gtk.Orientation, _for_size: int) -> Tuple[int, int, int, int]:
            if orientation == Gtk.Orientation.VERTICAL:
                return (self._height, self._height, -1, -1)
            return (120, 360, -1, -1)

        def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
            w = self.get_width()
            h = self.get_height()
            if w > 0 and h > 0:
                self._draw_fn(self, snapshot, w, h)

    class _SegmentedControl:
        """Uses native Libadwaita Adw.ToggleGroup (1.7+) with linked Gtk.ToggleButton fallback."""

        def __init__(
            self,
            items: List[Tuple[str, str]],
            on_changed: Callable[[str], None],
        ) -> None:
            self._on_changed = on_changed
            self._suppress = False
            self._buttons: Dict[str, Gtk.ToggleButton] = {}
            self._toggle_group: Optional[Any] = None

            if has_toggle_group:
                tg = Adw.ToggleGroup()
                tg.set_homogeneous(True)
                tg.set_hexpand(True)
                for key, label in items:
                    tg.add(Adw.Toggle(label=label, name=key))
                tg.connect("notify::active-name", self._on_tg_changed)
                self._toggle_group = tg
                self.widget: Gtk.Widget = tg
            else:
                box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
                box.add_css_class("linked")
                box.set_homogeneous(True)
                group_leader: Optional[Gtk.ToggleButton] = None
                for key, label in items:
                    btn = Gtk.ToggleButton(label=label)
                    if group_leader is not None:
                        btn.set_group(group_leader)
                    else:
                        group_leader = btn
                    btn.connect("toggled", self._on_btn_toggled, key)
                    self._buttons[key] = btn
                    box.append(btn)
                self.widget = box

        def _on_tg_changed(self, tg: Any, _pspec: Any) -> None:
            if self._suppress:
                return
            name = tg.get_active_name()
            if name:
                self._on_changed(str(name))

        def _on_btn_toggled(self, btn: Gtk.ToggleButton, key: str) -> None:
            if self._suppress or not btn.get_active():
                return
            self._on_changed(key)

        def set_active(self, key: str) -> None:
            self._suppress = True
            try:
                if self._toggle_group is not None:
                    if self._toggle_group.get_active_name() != key:
                        self._toggle_group.set_active_name(key)
                elif key in self._buttons and not self._buttons[key].get_active():
                    self._buttons[key].set_active(True)
            finally:
                self._suppress = False

    class AexFanWindow(Adw.ApplicationWindow):
        def __init__(self, app: Adw.Application) -> None:
            super().__init__(application=app, title=APP_TITLE)
            self.set_default_size(560, 740)
            self.set_size_request(420, 520)

            self._stop_ev = threading.Event()
            self._closed = False
            self._updating_ui = False
            self._last_reload_mono = 0.0
            self._cmd_queue: "queue.Queue[Optional[Tuple[Dict[str, Any], Optional[str], bool]]]" = queue.Queue(
                maxsize=_CMD_QUEUE_MAX
            )
            self._history = TelemetryHistory(maxlen=HISTORY_MAX_SAMPLES)
            self._latest_data: Optional[Dict[str, Any]] = None
            self._config_data: Dict[str, Any] = load_fallback_config_dict()

            self._build_ui()

            # Defer theme entirely to Ubuntu system Light/Dark (exact AEXPack behavior)
            self._style_mgr = Adw.StyleManager.get_default()
            self._style_mgr.set_color_scheme(Adw.ColorScheme.DEFAULT)
            self._style_sig = self._style_mgr.connect("notify::dark", self._on_theme_changed)
            self._sync_native_dark_class()

            self.connect("close-request", self._on_close_request)
            self._cmd_thread = threading.Thread(
                target=self._command_worker,
                name="ui-ipc-cmd",
                daemon=True,
            )
            self._cmd_thread.start()
            self._fetch_config_async()
            self._sub_thread = threading.Thread(
                target=self._subscriber_loop,
                name="ui-ipc-sub",
                daemon=True,
            )
            self._sub_thread.start()

        def _sync_native_dark_class(self) -> None:
            if _is_dark():
                self.add_css_class("aex-native-dark")
            else:
                self.remove_css_class("aex-native-dark")

        def _build_ui(self) -> None:
            toolbar_view = Adw.ToolbarView()
            toolbar_view.set_top_bar_style(Adw.ToolbarStyle.FLAT)

            # Flat Native Ubuntu / Libadwaita HeaderBar
            header = Adw.HeaderBar()
            self.header_title = Adw.WindowTitle(title=APP_TITLE, subtitle="Thermal & Fan Control")
            header.set_title_widget(self.header_title)

            status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            status_box.set_valign(Gtk.Align.CENTER)
            status_box.set_margin_start(6)

            self.status_dot = Gtk.Box()
            self.status_dot.set_valign(Gtk.Align.CENTER)
            self.status_dot.set_halign(Gtk.Align.CENTER)
            self.status_dot.add_css_class("aex-status-dot")
            self.status_dot.add_css_class("aex-status-dot-danger")
            status_box.append(self.status_dot)

            self.status_label = Gtk.Label(label="Offline")
            self.status_label.set_valign(Gtk.Align.CENTER)
            self.status_label.add_css_class("aex-header-status")
            status_box.append(self.status_label)
            header.pack_start(status_box)

            menu_model = Gio.Menu()
            sec1 = Gio.Menu()
            sec1.append("Reload Config", "app.reload-config")
            menu_model.append_section(None, sec1)
            sec2 = Gio.Menu()
            sec2.append("Keyboard Shortcuts", "app.shortcuts")
            sec2.append("About AEXFan", "app.about")
            menu_model.append_section(None, sec2)

            menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu_model)
            menu_btn.set_tooltip_text("Main Menu")
            header.pack_end(menu_btn)

            toolbar_view.add_top_bar(header)

            # Native Failsafe Banner
            self.failsafe_banner = Adw.Banner(title="Thermal Failsafe Active — Max Fan Forced")
            self.failsafe_banner.set_revealed(False)
            toolbar_view.add_top_bar(self.failsafe_banner)

            # Main Stack: Offline StatusPage vs Live Dashboard
            self.stack = Gtk.Stack()
            self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
            self.stack.set_transition_duration(160)

            offline_page = Adw.StatusPage(
                icon_name="network-offline-symbolic",
                title="Daemon Offline",
                description=(
                    "Waiting for aexfan.service on /run/aexfan/control.sock.\n"
                    "Start it with: sudo systemctl start aexfan.service"
                ),
            )
            spinner = Gtk.Spinner(spinning=True)
            spinner.set_halign(Gtk.Align.CENTER)
            offline_page.set_child(spinner)
            self.stack.add_named(offline_page, "offline")

            # Scrollable Minimal Native Overview
            scrolled = Gtk.ScrolledWindow()
            scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            scrolled.set_vexpand(True)

            clamp = Adw.Clamp(maximum_size=640)
            root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)
            root_box.set_margin_top(12)
            root_box.set_margin_bottom(24)
            root_box.set_margin_start(18)
            root_box.set_margin_end(18)

            root_box.append(self._build_kpi_row())
            root_box.append(self._build_controls_section())
            root_box.append(self._build_chart_section())
            root_box.append(self._build_sensors_group())
            root_box.append(self._build_curve_section())

            clamp.set_child(root_box)
            scrolled.set_child(clamp)
            self.stack.add_named(scrolled, "dashboard")
            self.stack.set_visible_child_name("offline")

            self.toast_overlay = Adw.ToastOverlay()
            self.toast_overlay.set_child(self.stack)
            toolbar_view.set_content(self.toast_overlay)
            self.set_content(toolbar_view)

        def _make_metric_card(
            self,
            title: str,
            icon_name: str,
            icon_class: str,
        ) -> Tuple[Gtk.Image, Gtk.Label, Gtk.Label, Gtk.Label, Gtk.Label, Gtk.Box]:
            """Build an AEXPack-style minimal native KPI card."""
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            card.add_css_class("card")
            card.add_css_class("aex-metric-card")

            top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            icon = Gtk.Image.new_from_icon_name(icon_name)
            icon.set_pixel_size(16)
            icon.set_valign(Gtk.Align.CENTER)
            icon.add_css_class("aex-metric-icon")
            icon.add_css_class(icon_class)
            top_row.append(icon)

            spacer = Gtk.Box()
            spacer.set_hexpand(True)
            top_row.append(spacer)

            meta_lbl = Gtk.Label(label="--")
            meta_lbl.set_valign(Gtk.Align.CENTER)
            meta_lbl.add_css_class("aex-metric-meta")
            top_row.append(meta_lbl)
            card.append(top_row)

            val_lbl = Gtk.Label(label="--", xalign=0.0)
            val_lbl.set_margin_top(6)
            val_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            val_lbl.add_css_class("aex-metric-value")
            card.append(val_lbl)

            title_lbl = Gtk.Label(label=title, xalign=0.0)
            title_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            title_lbl.add_css_class("aex-metric-label")
            card.append(title_lbl)

            sub_lbl = Gtk.Label(label="--", xalign=0.0)
            sub_lbl.set_margin_top(2)
            sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            sub_lbl.add_css_class("aex-metric-sub")
            card.append(sub_lbl)

            return icon, val_lbl, title_lbl, meta_lbl, sub_lbl, card

        def _build_kpi_row(self) -> Gtk.Widget:
            cards = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            cards.set_homogeneous(True)

            (
                self.kpi_temp_icon,
                self.kpi_temp_val,
                self.kpi_temp_lbl,
                self.kpi_temp_meta,
                self.kpi_temp_sub,
                c1,
            ) = self._make_metric_card("Peak Thermal", "sensors-temperature-symbolic", "aex-metric-icon-green")
            (
                self.kpi_fan_icon,
                self.kpi_fan_val,
                self.kpi_fan_lbl,
                self.kpi_fan_meta,
                self.kpi_fan_sub,
                c2,
            ) = self._make_metric_card("Fan Speed", "weather-windy-symbolic", "aex-metric-icon-cyan")
            (
                self.kpi_pwr_icon,
                self.kpi_pwr_val,
                self.kpi_pwr_lbl,
                self.kpi_pwr_meta,
                self.kpi_pwr_sub,
                c3,
            ) = self._make_metric_card("CPU Power", "power-profile-balanced-symbolic", "aex-metric-icon-blue")

            for c in (c1, c2, c3):
                cards.append(c)
            return cards

        def _build_controls_section(self) -> Gtk.Widget:
            section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            section.append(_make_section_header("Controls"))

            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            card.add_css_class("card")
            card.add_css_class("aex-content-card")

            # Power Profile (native Adw.ToggleGroup)
            prof_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            prof_lbl = Gtk.Label(label="Power Profile", xalign=0.0)
            prof_lbl.add_css_class("caption")
            prof_lbl.add_css_class("dim-label")
            prof_box.append(prof_lbl)

            self._prof_ctrl = _SegmentedControl(
                [(k, PROFILE_LABELS[k]) for k in (PROFILE_SILENT, PROFILE_BALANCED, PROFILE_PERFORMANCE)],
                on_changed=self._on_profile_selected,
            )
            prof_box.append(self._prof_ctrl.widget)
            card.append(prof_box)

            # Fan Mode + Cool 3m native button
            fan_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            fan_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            fan_lbl = Gtk.Label(label="Fan Mode", xalign=0.0)
            fan_lbl.add_css_class("caption")
            fan_lbl.add_css_class("dim-label")
            fan_lbl.set_hexpand(True)
            fan_lbl.set_valign(Gtk.Align.CENTER)
            fan_hdr.append(fan_lbl)

            self.cooldown_btn = Gtk.Button(label="Cool 3m")
            self.cooldown_btn.add_css_class("aex-cooldown-btn")
            self.cooldown_btn.set_tooltip_text("Run Max Fan for 3 minutes, then auto-return to Curve")
            self.cooldown_btn.connect("clicked", self._on_cooldown_clicked)
            fan_hdr.append(self.cooldown_btn)
            fan_box.append(fan_hdr)

            self._fan_ctrl = _SegmentedControl(
                [(k, FAN_MODE_LABELS[k]) for k in (FAN_CONTROL_CURVE, FAN_CONTROL_BIOS, FAN_CONTROL_MAX)],
                on_changed=self._on_fan_selected,
            )
            fan_box.append(self._fan_ctrl.widget)
            card.append(fan_box)

            # Native Ubuntu ProgressBar (shown only when fan % target or Max/Failsafe is active)
            self.fan_progress = Gtk.ProgressBar()
            self.fan_progress.set_fraction(0.0)
            self.fan_progress.set_visible(False)
            card.append(self.fan_progress)

            section.append(card)
            return section

        def _build_chart_section(self) -> Gtk.Widget:
            section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

            hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            title = Gtk.Label(label="Live Telemetry", xalign=0.0)
            title.add_css_class("heading")
            title.set_hexpand(True)
            hdr.append(title)

            # Minimal AEXPack-style dot legend (no loud pills)
            legend = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            legend.set_valign(Gtk.Align.CENTER)

            for color_hex, label_text, attr_name in (
                ("#3584E4", "CPU", None),
                ("#26A269", "dGPU", "legend_gpu_label"),
                ("#9141AC", "Fan %", None),
            ):
                item = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
                item.append(_ColorDot(color_hex, size=8))
                lbl = Gtk.Label(label=label_text)
                lbl.add_css_class("caption")
                lbl.add_css_class("dim-label")
                item.append(lbl)
                if attr_name:
                    setattr(self, attr_name, lbl)
                legend.append(item)

            hdr.append(legend)
            section.append(hdr)

            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            card.add_css_class("card")
            card.add_css_class("aex-content-card")
            self.chart_area = _VectorCanvas(132, self._draw_telemetry_chart)
            card.append(self.chart_area)
            section.append(card)

            return section

        def _build_sensors_group(self) -> Gtk.Widget:
            group = _make_preferences_group(title="Sensors & Hardware")

            # Row 1: CPU
            self.row_cpu = _make_action_row(title="CPU", subtitle="--")
            self.boost_badge = Gtk.Label(label="Boost --")
            self.boost_badge.set_valign(Gtk.Align.CENTER)
            self.boost_badge.add_css_class("aex-badge")
            self.boost_badge.add_css_class("aex-badge-muted")
            self.row_cpu.add_suffix(self.boost_badge)

            self.row_cpu_val = Gtk.Label(label="--")
            self.row_cpu_val.set_valign(Gtk.Align.CENTER)
            self.row_cpu_val.add_css_class("aex-mono")
            self.row_cpu_val.add_css_class("aex-row-value")
            self.row_cpu.add_suffix(self.row_cpu_val)
            group.add(self.row_cpu)

            # Row 2: Discrete GPU
            self.row_gpu = _make_action_row(title="Discrete GPU", subtitle="--")
            self.row_gpu_val = Gtk.Label(label="--")
            self.row_gpu_val.set_valign(Gtk.Align.CENTER)
            self.row_gpu_val.add_css_class("aex-mono")
            self.row_gpu_val.add_css_class("aex-row-value")
            self.row_gpu.add_suffix(self.row_gpu_val)
            group.add(self.row_gpu)

            # Row 3: iGPU & Chassis
            self.row_aux = _make_action_row(title="iGPU & Chassis", subtitle="Secondary thermal sensors")
            self.row_aux_val = Gtk.Label(label="--")
            self.row_aux_val.set_valign(Gtk.Align.CENTER)
            self.row_aux_val.add_css_class("aex-mono")
            self.row_aux_val.add_css_class("aex-row-value")
            self.row_aux.add_suffix(self.row_aux_val)
            group.add(self.row_aux)

            # Row 4: Cooling Fans
            self.row_fan = _make_action_row(title="Cooling Fans", subtitle="--")
            self.row_fan_val = Gtk.Label(label="-- RPM")
            self.row_fan_val.set_valign(Gtk.Align.CENTER)
            self.row_fan_val.add_css_class("aex-mono")
            self.row_fan_val.add_css_class("aex-row-value")
            self.row_fan.add_suffix(self.row_fan_val)
            group.add(self.row_fan)

            return group

        def _build_curve_section(self) -> Gtk.Widget:
            wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

            # Mode A: EC Curve visual canvas
            self.curve_visual_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            title = Gtk.Label(label="Active Fan Curve", xalign=0.0)
            title.add_css_class("heading")
            title.set_hexpand(True)
            hdr.append(title)

            self.curve_meta_label = Gtk.Label(label="Balanced")
            self.curve_meta_label.set_valign(Gtk.Align.CENTER)
            self.curve_meta_label.add_css_class("aex-badge")
            self.curve_meta_label.add_css_class("aex-badge-cyan")
            hdr.append(self.curve_meta_label)
            self.curve_visual_box.append(hdr)

            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            card.add_css_class("card")
            card.add_css_class("aex-content-card")
            self.curve_area = _VectorCanvas(118, self._draw_curve_preview)
            card.append(self.curve_area)
            self.curve_visual_box.append(card)
            wrap.append(self.curve_visual_box)

            # Mode B: Native PreferencesGroup for hp-wmi Hysteresis Fallback
            self.fallback_group = _make_preferences_group(title="Thermal Policy")
            self.fallback_row = _make_action_row(
                title="hp-wmi Hysteresis Fallback",
                subtitle="EC curve unavailable; automatic BIOS ↔ Max fan protection active.",
            )
            self.fallback_badge = Gtk.Label(label="HP-WMI")
            self.fallback_badge.set_valign(Gtk.Align.CENTER)
            self.fallback_badge.add_css_class("aex-badge")
            self.fallback_badge.add_css_class("aex-badge-blue")
            self.fallback_row.add_suffix(self.fallback_badge)
            self.fallback_group.add(self.fallback_row)
            self.fallback_group.set_visible(False)
            wrap.append(self.fallback_group)

            return wrap

        # --- Native GTK4 GSK Vector Chart Renderers ---

        def _draw_telemetry_chart(
            self,
            widget: Gtk.Widget,
            snapshot: Gtk.Snapshot,
            width: int,
            height: int,
        ) -> None:
            dark = _is_dark()
            pad_l, pad_r, pad_t, pad_b = 32.0, 10.0, 8.0, 16.0
            plot_w = max(10.0, width - pad_l - pad_r)
            plot_h = max(10.0, height - pad_t - pad_b)

            min_t, max_t = 30.0, 100.0
            grid_col = _rgba(1.0, 1.0, 1.0, 0.09) if dark else _rgba(0.0, 0.0, 0.0, 0.08)
            text_col = _rgba(1.0, 1.0, 1.0, 0.52) if dark else _rgba(0.0, 0.0, 0.0, 0.50)

            for deg in (40, 60, 80, 100):
                y = pad_t + plot_h * (1.0 - (deg - min_t) / (max_t - min_t))
                _gsk_stroke_polyline(snapshot, [(pad_l, y), (pad_l + plot_w, y)], grid_col, width=1.0)
                _gsk_text(widget, snapshot, 1.0, y - 6.0, f"{deg}°", text_col)

            samples = self._history.samples()
            if not samples:
                _gsk_text(
                    widget,
                    snapshot,
                    pad_l + 8.0,
                    pad_t + plot_h / 2.0 - 6.0,
                    "Collecting samples…",
                    text_col,
                )
                return

            n = len(samples)
            denom = max(1, HISTORY_MAX_SAMPLES - 1)
            x_offset = HISTORY_MAX_SAMPLES - n

            def _x_for(idx: int) -> float:
                return pad_l + plot_w * ((x_offset + idx) / denom)

            def _y_temp(val: float) -> float:
                clamped = max(min_t, min(max_t, val))
                return pad_t + plot_h * (1.0 - (clamped - min_t) / (max_t - min_t))

            def _y_pct(val: float) -> float:
                clamped = max(0.0, min(100.0, val))
                return pad_t + plot_h * (1.0 - clamped / 100.0)

            # 1. Subtle Fan % area overlay (GNOME purple)
            fan_pts = [(_x_for(i), _y_pct(s.fan_pct)) for i, s in enumerate(samples) if s.fan_pct is not None]
            if len(fan_pts) >= 2:
                base_y = pad_t + plot_h
                area_poly = [(fan_pts[0][0], base_y), *fan_pts, (fan_pts[-1][0], base_y)]
                _gsk_fill_polygon(snapshot, area_poly, _rgba(0.57, 0.25, 0.67, 0.14 if dark else 0.10))
                _gsk_stroke_polyline(snapshot, fan_pts, _rgba(0.68, 0.42, 0.80, 0.65), width=1.2)

            # 2. GPU temperature line (GNOME green #26A269 / #34D399)
            gpu_pts = [(_x_for(i), _y_temp(s.gpu_c)) for i, s in enumerate(samples) if s.gpu_c is not None]
            gpu_col = _rgba(0.20, 0.83, 0.60, 0.95) if dark else _rgba(0.15, 0.64, 0.41, 0.95)
            self._stroke_series(snapshot, gpu_pts, gpu_col, line_width=2.0)

            # 3. CPU temperature line (GNOME blue #3584E4 / #60A5FA)
            cpu_pts = [(_x_for(i), _y_temp(s.cpu_c)) for i, s in enumerate(samples) if s.cpu_c is not None]
            cpu_col = _rgba(0.38, 0.65, 0.98, 1.0) if dark else _rgba(0.21, 0.52, 0.89, 1.0)
            self._stroke_series(snapshot, cpu_pts, cpu_col, line_width=2.2)

            _gsk_text(widget, snapshot, pad_l, height - 13.0, "-2m", text_col)
            _gsk_text(widget, snapshot, pad_l + plot_w - 22.0, height - 13.0, "now", text_col)

        def _stroke_series(
            self,
            snapshot: Gtk.Snapshot,
            pts: List[Tuple[float, float]],
            color: Gdk.RGBA,
            line_width: float = 2.0,
        ) -> None:
            if not pts:
                return
            if len(pts) >= 2:
                _gsk_stroke_polyline(snapshot, pts, color, width=line_width)
            lx, ly = pts[-1]
            _gsk_circle(snapshot, lx, ly, 3.0, color)

        def _draw_curve_preview(
            self,
            widget: Gtk.Widget,
            snapshot: Gtk.Snapshot,
            width: int,
            height: int,
        ) -> None:
            dark = _is_dark()
            pad_l, pad_r, pad_t, pad_b = 34.0, 12.0, 10.0, 18.0
            plot_w = max(10.0, width - pad_l - pad_r)
            plot_h = max(10.0, height - pad_t - pad_b)

            min_t, max_t = 35.0, 100.0
            grid_col = _rgba(1.0, 1.0, 1.0, 0.09) if dark else _rgba(0.0, 0.0, 0.0, 0.08)
            text_col = _rgba(1.0, 1.0, 1.0, 0.52) if dark else _rgba(0.0, 0.0, 0.0, 0.50)

            def _tx(temp: float) -> float:
                c = max(min_t, min(max_t, temp))
                return pad_l + plot_w * ((c - min_t) / (max_t - min_t))

            def _py(pct: float) -> float:
                c = max(0.0, min(100.0, pct))
                return pad_t + plot_h * (1.0 - c / 100.0)

            for pct in (0, 50, 100):
                y = _py(float(pct))
                _gsk_stroke_polyline(snapshot, [(pad_l, y), (pad_l + plot_w, y)], grid_col, width=1.0)
                _gsk_text(widget, snapshot, 1.0, y - 6.0, f"{pct}%", text_col)

            for deg in (40, 60, 80, 100):
                x = _tx(float(deg))
                _gsk_stroke_polyline(snapshot, [(x, pad_t), (x, pad_t + plot_h)], grid_col, width=1.0)
                _gsk_text(widget, snapshot, x - 10.0, height - 13.0, f"{deg}°", text_col)

            emerg_t = _as_float(self._config_data.get("emergency_temp_c")) or 92.0
            ex = _tx(emerg_t)
            _gsk_stroke_polyline(
                snapshot,
                [(ex, pad_t), (ex, pad_t + plot_h)],
                _rgba(0.88, 0.11, 0.14, 0.55),
                width=1.2,
                dash=[3.0, 3.0],
            )

            data = self._latest_data or {}
            prof = str(data.get("profile") or PROFILE_BALANCED)
            pts = extract_curve_points(self._config_data, prof)

            poly: List[Tuple[float, float]] = [(_tx(min_t), _py(pts[0][1]))]
            for t_val, p_val in pts:
                poly.append((_tx(t_val), _py(p_val)))
            poly.append((_tx(max_t), _py(pts[-1][1])))

            base_y = _py(0.0)
            area_poly = [(poly[0][0], base_y), *poly, (poly[-1][0], base_y)]
            line_rgb = (0.38, 0.65, 0.98) if dark else (0.21, 0.52, 0.89)
            _gsk_fill_polygon(snapshot, area_poly, _rgba(*line_rgb, 0.15 if dark else 0.11))
            _gsk_stroke_polyline(snapshot, poly, _rgba(*line_rgb, 0.95), width=2.0)

            for t_val, p_val in pts:
                _gsk_circle(snapshot, _tx(t_val), _py(p_val), 2.8, _rgba(*line_rgb, 1.0))

            latched_t = _as_float(data.get("latched_temp_c"))
            hyst_c = _as_float(self._config_data.get("curve_hysteresis_c")) or 5.0
            if latched_t is not None and hyst_c > 0.1:
                x_hi = _tx(latched_t)
                x_lo = _tx(latched_t - hyst_c)
                if x_hi - x_lo >= 1.5:
                    band_poly = [
                        (x_lo, pad_t),
                        (x_hi, pad_t),
                        (x_hi, pad_t + plot_h),
                        (x_lo, pad_t + plot_h),
                    ]
                    _gsk_fill_polygon(snapshot, band_poly, _rgba(0.90, 0.65, 0.04, 0.14 if dark else 0.11))

            max_temp = _as_float(data.get("max_temp_c"))
            if max_temp is not None:
                target_pct = _as_float(data.get("target_pct"))
                if target_pct is None:
                    if data.get("fan_mode") == FAN_CONTROL_MAX or data.get("failsafe_active"):
                        target_pct = 100.0
                    else:
                        target_pct = interpolate_curve(pts, max_temp)
                ox, oy = _tx(max_temp), _py(target_pct)
                sev = temp_severity(max_temp, bool(data.get("failsafe_active")))
                if sev == "critical":
                    rgb = (0.88, 0.11, 0.14)
                elif sev == "warning":
                    rgb = (0.90, 0.65, 0.04)
                else:
                    rgb = (0.15, 0.64, 0.41)

                _gsk_circle(snapshot, ox, oy, 7.0, _rgba(*rgb, 0.26))
                _gsk_circle(snapshot, ox, oy, 4.0, _rgba(*rgb, 1.0))

        # --- Actions & IPC ---

        def _on_theme_changed(self, *_args: Any) -> None:
            if self._closed:
                return
            self._sync_native_dark_class()
            self.chart_area.queue_draw()
            self.curve_area.queue_draw()

        def _show_toast(self, message: str) -> bool:
            if self._closed or self._stop_ev.is_set():
                return False
            toast = Adw.Toast.new(_sanitize_text(message, max_len=120, fallback=""))
            toast.set_timeout(2)
            self.toast_overlay.add_toast(toast)
            return False

        def _command_worker(self) -> None:
            """Single serialized IPC worker prevents thread exhaustion and keeps command order."""
            while not self._stop_ev.is_set():
                try:
                    task = self._cmd_queue.get(timeout=0.5)
                except queue.Empty:
                    continue
                if task is None:
                    return
                payload, toast_ok, refresh_cfg = task
                if payload.get("_internal") == "fetch_config":
                    self._fetch_config_sync()
                    continue
                try:
                    resp = ipc_request(payload, socket_path=_resolve_sock(), timeout=2.0)
                    if not resp.get("ok"):
                        err = _sanitize_text(resp.get("error"), max_len=80, fallback="command failed")
                        GLib.idle_add(self._show_toast, f"Error: {err}")
                        continue
                    if toast_ok:
                        GLib.idle_add(self._show_toast, toast_ok)
                    if refresh_cfg:
                        if not self._stop_ev.wait(0.35):
                            self._fetch_config_sync()
                except (OSError, ValueError) as exc:
                    GLib.idle_add(self._show_toast, f"IPC error: {exc}")

        def _enqueue_cmd(
            self,
            payload: Dict[str, Any],
            toast_ok: Optional[str] = None,
            refresh_cfg: bool = False,
        ) -> None:
            if self._closed or self._stop_ev.is_set():
                return
            item = (payload, toast_ok, refresh_cfg)
            try:
                self._cmd_queue.put_nowait(item)
            except queue.Full:
                try:
                    self._cmd_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._cmd_queue.put_nowait(item)
                except queue.Full:
                    pass

        def _fetch_config_sync(self) -> None:
            if self._stop_ev.is_set():
                return
            try:
                resp = ipc_request({"cmd": "get_config"}, socket_path=_resolve_sock(), timeout=1.5)
                if resp.get("ok") and isinstance(resp.get("data"), dict):
                    GLib.idle_add(self._apply_config, resp["data"])
                    return
            except (OSError, ValueError):
                pass
            GLib.idle_add(self._apply_config, load_fallback_config_dict())

        def _fetch_config_async(self) -> None:
            self._enqueue_cmd({"_internal": "fetch_config"})

        def _apply_config(self, cfg_data: Dict[str, Any]) -> bool:
            if self._closed or self._stop_ev.is_set():
                return False
            self._config_data = cfg_data
            self.curve_area.queue_draw()
            return False

        def trigger_reload(self) -> None:
            now = time.monotonic()
            if (now - self._last_reload_mono) < _RELOAD_COOLDOWN_SEC:
                return
            self._last_reload_mono = now
            self._enqueue_cmd({"cmd": "reload"}, toast_ok="Config reloaded", refresh_cfg=True)

        def trigger_profile(self, prof_key: str) -> None:
            if prof_key in PROFILE_LABELS:
                self._enqueue_cmd({"cmd": "set_profile", "profile": prof_key})

        def _on_cooldown_clicked(self, _btn: Gtk.Button) -> None:
            rem = _as_nonneg_int((self._latest_data or {}).get("max_remaining_sec"))
            if rem is not None and rem > 0:
                self._enqueue_cmd({"cmd": "set_fan_mode", "mode": FAN_CONTROL_CURVE}, toast_ok="Cool-down cancelled")
            else:
                self._enqueue_cmd(
                    {"cmd": "set_fan_mode", "mode": FAN_CONTROL_MAX, "duration_sec": 180},
                    toast_ok="Cool-down started (3 min)",
                )

        def _on_profile_selected(self, prof_key: str) -> None:
            if self._updating_ui:
                return
            self._enqueue_cmd({"cmd": "set_profile", "profile": prof_key})

        def _on_fan_selected(self, fan_key: str) -> None:
            if self._updating_ui:
                return
            self._enqueue_cmd({"cmd": "set_fan_mode", "mode": fan_key})

        def open_shortcuts_dialog(self) -> None:
            """Native Libadwaita Keyboard Shortcuts dialog (matching AEXPack)."""
            if hasattr(Adw, "Dialog"):
                dlg = Adw.Dialog(title="Keyboard Shortcuts")
                dlg.set_content_width(400)
                dlg.set_content_height(340)
                tv = Adw.ToolbarView()
                tv.set_top_bar_style(Adw.ToolbarStyle.FLAT)
                tv.add_top_bar(Adw.HeaderBar())
            else:
                dlg = Adw.Window(transient_for=self, modal=True, title="Keyboard Shortcuts")
                dlg.set_default_size(400, 340)
                tv = Adw.ToolbarView()
                tv.set_top_bar_style(Adw.ToolbarStyle.FLAT)
                tv.add_top_bar(Adw.HeaderBar())

            scroll = Gtk.ScrolledWindow()
            scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

            clamp = Adw.Clamp(maximum_size=380)
            clamp.set_margin_top(12)
            clamp.set_margin_bottom(20)
            clamp.set_margin_start(16)
            clamp.set_margin_end(16)

            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

            prof_group = _make_preferences_group(title="Power Profiles")
            for title, accel in (
                ("Silent Profile", "Ctrl+1"),
                ("Balanced Profile", "Ctrl+2"),
                ("Performance Profile", "Ctrl+3"),
            ):
                row = _make_action_row(title=title)
                lbl = Gtk.Label(label=accel)
                lbl.add_css_class("aex-badge")
                lbl.add_css_class("aex-badge-muted")
                lbl.add_css_class("aex-mono")
                lbl.set_valign(Gtk.Align.CENTER)
                row.add_suffix(lbl)
                prof_group.add(row)
            box.append(prof_group)

            gen_group = _make_preferences_group(title="General")
            for title, accel in (
                ("Reload Config", "Ctrl+R"),
                ("Keyboard Shortcuts", "Ctrl+?"),
                ("Close Window", "Ctrl+Q / Esc"),
            ):
                row = _make_action_row(title=title)
                lbl = Gtk.Label(label=accel)
                lbl.add_css_class("aex-badge")
                lbl.add_css_class("aex-badge-muted")
                lbl.add_css_class("aex-mono")
                lbl.set_valign(Gtk.Align.CENTER)
                row.add_suffix(lbl)
                gen_group.add(row)
            box.append(gen_group)

            clamp.set_child(box)
            scroll.set_child(clamp)
            tv.set_content(scroll)
            if hasattr(Adw, "Dialog"):
                dlg.set_child(tv)
                dlg.present(self)
            else:
                dlg.set_content(tv)
                dlg.present()

        def _set_severity_class(self, widget: Gtk.Widget, severity: str) -> None:
            for cls in ("temp-normal", "temp-warning", "temp-critical", "temp-unknown"):
                widget.remove_css_class(cls)
            if severity in ("warning", "critical", "unknown"):
                widget.add_css_class(f"temp-{severity}")

        def _set_icon_tone(self, widget: Gtk.Widget, tone: str) -> None:
            for cls in (
                "aex-metric-icon-amber",
                "aex-metric-icon-cyan",
                "aex-metric-icon-blue",
                "aex-metric-icon-green",
                "aex-metric-icon-red",
            ):
                widget.remove_css_class(cls)
            widget.add_css_class(f"aex-metric-icon-{tone}")

        def _set_dot_tone(self, tone: str) -> None:
            for cls in (
                "aex-status-dot-idle",
                "aex-status-dot-ok",
                "aex-status-dot-warn",
                "aex-status-dot-danger",
            ):
                self.status_dot.remove_css_class(cls)
            self.status_dot.add_css_class(f"aex-status-dot-{tone}")

        def _set_badge_tone(self, widget: Gtk.Widget, tone: str) -> None:
            for cls in (
                "aex-badge-cyan",
                "aex-badge-blue",
                "aex-badge-green",
                "aex-badge-warn",
                "aex-badge-danger",
                "aex-badge-muted",
            ):
                widget.remove_css_class(cls)
            widget.add_css_class(f"aex-badge-{tone}")

        def _apply_snapshot(self, data: Dict[str, Any]) -> bool:
            if self._closed or self._stop_ev.is_set():
                return False
            self._updating_ui = True
            try:
                was_offline = self._latest_data is None
                self._latest_data = data
                self._history.append_snapshot(data)
                if was_offline:
                    self._fetch_config_async()

                self.stack.set_visible_child_name("dashboard")

                failsafe = bool(data.get("failsafe_active"))
                self.failsafe_banner.set_revealed(failsafe)

                prof = str(data.get("profile") or "")
                fan_mode = str(data.get("fan_mode") or "")
                prof_name = PROFILE_LABELS.get(prof, prof.title() or "--")
                fmode_name = FAN_MODE_LABELS.get(fan_mode, fan_mode.title() or "--")
                self.header_title.set_subtitle(f"{prof_name} · {fmode_name}")

                # Header minimal status dot + text
                self.status_label.set_label(format_status_pill(data))
                if failsafe:
                    self._set_dot_tone("danger")
                elif data.get("ac_online") is False:
                    self._set_dot_tone("warn")
                else:
                    self._set_dot_tone("ok")

                # KPI 1: Peak Thermal
                max_temp = _as_float(data.get("max_temp_c"))
                sev = temp_severity(max_temp, failsafe)
                self.kpi_temp_val.set_label(f"{int(round(max_temp))}°C" if max_temp is not None else "--°C")
                self._set_severity_class(self.kpi_temp_val, sev)
                self._set_icon_tone(
                    self.kpi_temp_icon,
                    "red" if sev == "critical" else ("amber" if sev == "warning" else "green"),
                )
                hs_code = str(data.get("hotspot_sensor") or "").lower()
                self.kpi_temp_meta.set_label(HOTSPOT_LABELS.get(hs_code, "--"))
                self.kpi_temp_lbl.set_label(format_hotspot_subtitle(data))
                ac_str = "AC" if data.get("ac_online") is True else ("Battery" if data.get("ac_online") is False else "--")
                backend_str = _sanitize_text(data.get("backend"), max_len=12, fallback="?").upper()
                self.kpi_temp_sub.set_label(f"{ac_str} · {backend_str}")

                # KPI 2: Fan Speed + Optional Native Progress Bar
                target_pct = _as_float(data.get("target_pct"))
                fan2_pct = _as_float(data.get("fan2_target_pct"))
                rem_sec = _as_nonneg_int(data.get("max_remaining_sec"))
                rpms = data.get("rpms") or {}

                if failsafe:
                    self.kpi_fan_val.set_label("100%")
                    self._set_severity_class(self.kpi_fan_val, "critical")
                    self._set_icon_tone(self.kpi_fan_icon, "red")
                    self.kpi_fan_meta.set_label("Failsafe")
                    self.kpi_fan_lbl.set_label("Max Forced")
                    self.fan_progress.set_fraction(1.0)
                    self.fan_progress.set_visible(True)
                elif fan_mode == FAN_CONTROL_MAX:
                    self.kpi_fan_val.set_label("100%")
                    self._set_severity_class(self.kpi_fan_val, "warning")
                    self._set_icon_tone(self.kpi_fan_icon, "amber")
                    if rem_sec is not None and rem_sec > 0:
                        self.kpi_fan_meta.set_label(format_mmss(rem_sec))
                        self.kpi_fan_lbl.set_label("Cool Down")
                    else:
                        self.kpi_fan_meta.set_label("Manual")
                        self.kpi_fan_lbl.set_label("Max Fan")
                    self.fan_progress.set_fraction(1.0)
                    self.fan_progress.set_visible(True)
                elif target_pct is not None:
                    if fan2_pct is not None and abs(target_pct - fan2_pct) >= 0.5:
                        self.kpi_fan_val.set_label(f"{int(round(target_pct))}/{int(round(fan2_pct))}%")
                    else:
                        self.kpi_fan_val.set_label(f"{int(round(target_pct))}%")
                    self._set_severity_class(self.kpi_fan_val, "normal")
                    self._set_icon_tone(self.kpi_fan_icon, "cyan")
                    self.kpi_fan_meta.set_label("Curve")
                    self.kpi_fan_lbl.set_label("Fan Target")
                    self.fan_progress.set_fraction(max(0.0, min(1.0, target_pct / 100.0)))
                    self.fan_progress.set_visible(True)
                else:
                    self.kpi_fan_val.set_label("AUTO")
                    self._set_severity_class(self.kpi_fan_val, "normal")
                    self._set_icon_tone(self.kpi_fan_icon, "cyan")
                    self.kpi_fan_meta.set_label("BIOS")
                    self.kpi_fan_lbl.set_label("Fan Speed")
                    self.fan_progress.set_visible(False)
                self.kpi_fan_sub.set_label(format_rpm_summary(rpms))

                # KPI 3: Power Draw
                cpu_w = _as_float(data.get("cpu_watts"))
                gpu_w = _as_float(data.get("gpu_watts"))
                gpu_rt = _sanitize_text(data.get("gpu_runtime_status"), max_len=16, fallback="")
                self.kpi_pwr_val.set_label(f"{cpu_w:.1f}W" if cpu_w is not None else "--W")
                self.kpi_pwr_meta.set_label(ac_str)
                self._set_icon_tone(self.kpi_pwr_icon, "amber" if data.get("ac_online") is False else "blue")
                if gpu_w is not None:
                    self.kpi_pwr_sub.set_label(f"dGPU {gpu_w:.1f}W")
                elif gpu_rt == "suspended":
                    self.kpi_pwr_sub.set_label("dGPU D3 Sleep")
                else:
                    self.kpi_pwr_sub.set_label("dGPU idle")

                # Cool 3m native button state
                if fan_mode == FAN_CONTROL_MAX and rem_sec is not None and rem_sec > 0:
                    self.cooldown_btn.set_label(f"{format_mmss(rem_sec)} · Stop")
                    self.cooldown_btn.add_css_class("suggested-action")
                else:
                    self.cooldown_btn.set_label("Cool 3m")
                    self.cooldown_btn.remove_css_class("suggested-action")

                # Sync segmented controls
                if prof in PROFILE_LABELS:
                    self._prof_ctrl.set_active(prof)
                if fan_mode in FAN_MODE_LABELS:
                    self._fan_ctrl.set_active(fan_mode)

                # Native Sensors & Hardware ActionRows
                temps = data.get("temps") or {}
                cpu_t = _as_float(temps.get("cpu"))
                dgpu_t = _as_float(temps.get("dgpu"))
                igpu_t = _as_float(temps.get("igpu"))
                chassis_t = _as_float(temps.get("chassis"))
                gov = _sanitize_text(data.get("cpu_governor"), max_len=20)
                load_1m = _as_float(data.get("load_1m"))
                load_txt = f"{load_1m:.2f}" if load_1m is not None else "--"

                cpu_w_txt = f"{cpu_w:.1f}W" if cpu_w is not None else "RAPL idle"
                self.row_cpu.set_subtitle(f"{cpu_w_txt} · Governor: {gov}")
                self.row_cpu_val.set_label(f"{cpu_t:.0f}°C" if cpu_t is not None else "--")
                self._set_severity_class(self.row_cpu_val, temp_severity(cpu_t))

                boost = data.get("cpu_boost")
                if boost is True:
                    self.boost_badge.set_label("Boost ON")
                    self._set_badge_tone(self.boost_badge, "green")
                elif boost is False:
                    self.boost_badge.set_label("Boost OFF")
                    self._set_badge_tone(self.boost_badge, "muted")
                else:
                    self.boost_badge.set_label("Boost --")
                    self._set_badge_tone(self.boost_badge, "muted")

                if dgpu_t is not None:
                    gpu_sub = f"{gpu_w:.1f}W · {gpu_rt or 'active'}" if gpu_w is not None else (gpu_rt or "active")
                    self.row_gpu.set_subtitle(gpu_sub)
                    self.row_gpu_val.set_label(f"{dgpu_t:.0f}°C")
                    self._set_severity_class(self.row_gpu_val, temp_severity(dgpu_t))
                    self.legend_gpu_label.set_label("dGPU")
                else:
                    self.row_gpu.set_subtitle("D3 runtime suspended" if gpu_rt == "suspended" else (gpu_rt or "inactive"))
                    self.row_gpu_val.set_label("Sleep" if gpu_rt == "suspended" else "--")
                    self._set_severity_class(self.row_gpu_val, "unknown")
                    self.legend_gpu_label.set_label("iGPU")

                if igpu_t is not None or chassis_t is not None:
                    igpu_str = f"{igpu_t:.0f}°C" if igpu_t is not None else "--"
                    chassis_str = f"{chassis_t:.0f}°C" if chassis_t is not None else "--"
                    self.row_aux_val.set_label(f"{igpu_str} / {chassis_str}")
                else:
                    self.row_aux_val.set_label("--")

                hwmon_txt = _sanitize_text(data.get("hwmon_mode"), max_len=18)
                self.row_fan.set_subtitle(f"hwmon: {hwmon_txt} · Load 1m: {load_txt}")
                self.row_fan_val.set_label(format_rpm_summary(rpms))

                # Active Fan Curve vs Native Thermal Policy Row
                supports_curve = bool(data.get("supports_curve"))
                if supports_curve:
                    hyst = _as_float(self._config_data.get("curve_hysteresis_c")) or 5.0
                    self.curve_meta_label.set_label(f"{prof_name} · ±{hyst:.0f}°C")
                    self._set_badge_tone(self.curve_meta_label, "cyan")
                    self.curve_visual_box.set_visible(True)
                    self.fallback_group.set_visible(False)
                    self.curve_area.queue_draw()
                else:
                    hi = _as_float(self._config_data.get("high_temp_c")) or 85.0
                    lo = _as_float(self._config_data.get("low_temp_c")) or 75.0
                    em = _as_float(self._config_data.get("emergency_temp_c")) or 92.0
                    self.fallback_row.set_subtitle(
                        f"Max Fan ≥ {hi:.0f}°C · Auto ≤ {lo:.0f}°C · Emergency ≥ {em:.0f}°C"
                    )
                    self.curve_visual_box.set_visible(False)
                    self.fallback_group.set_visible(True)

                self.chart_area.queue_draw()
            finally:
                self._updating_ui = False
            return False

        def _mark_offline(self) -> bool:
            if self._closed or self._stop_ev.is_set():
                return False
            self._latest_data = None
            self.failsafe_banner.set_revealed(False)
            self.header_title.set_subtitle("Daemon Offline")
            self.status_label.set_label("Offline")
            self._set_dot_tone("danger")
            self.stack.set_visible_child_name("offline")
            return False

        def _subscriber_loop(self) -> None:
            while not self._stop_ev.is_set():
                sock_path = _resolve_sock()
                try:
                    for ev in ipc_subscribe(socket_path=sock_path, timeout=35.0, stop_event=self._stop_ev):
                        if self._stop_ev.is_set():
                            return
                        data = ev.get("data")
                        if isinstance(data, dict):
                            GLib.idle_add(self._apply_snapshot, data)
                except (OSError, TimeoutError):
                    if not self._stop_ev.is_set():
                        GLib.idle_add(self._mark_offline)
                        self._stop_ev.wait(2.5)

        def _on_close_request(self, *_args: Any) -> bool:
            self._closed = True
            self._stop_ev.set()
            try:
                self._cmd_queue.put_nowait(None)
            except queue.Full:
                pass
            try:
                self._style_mgr.disconnect(self._style_sig)
            except Exception:
                pass
            return False

    class AexFanApp(Adw.Application):
        def __init__(self) -> None:
            super().__init__(
                application_id=APP_ID,
                flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
            )
            self._win: Optional[AexFanWindow] = None

        def do_startup(self) -> None:
            Adw.Application.do_startup(self)

            provider = Gtk.CssProvider()
            if hasattr(provider, "load_from_string"):
                provider.load_from_string(UI_CSS)
            else:
                provider.load_from_data(UI_CSS.encode("utf-8"))
            display = Gdk.Display.get_default()
            if display is not None:
                Gtk.StyleContext.add_provider_for_display(
                    display,
                    provider,
                    Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
                )

            reload_act = Gio.SimpleAction.new("reload-config", None)
            reload_act.connect("activate", self._on_reload_action)
            self.add_action(reload_act)

            shortcuts_act = Gio.SimpleAction.new("shortcuts", None)
            shortcuts_act.connect("activate", self._on_shortcuts_action)
            self.add_action(shortcuts_act)

            about_act = Gio.SimpleAction.new("about", None)
            about_act.connect("activate", self._on_about_action)
            self.add_action(about_act)

            quit_act = Gio.SimpleAction.new("quit", None)
            quit_act.connect("activate", self._on_quit_action)
            self.add_action(quit_act)

            for prof_key, accel in (
                (PROFILE_SILENT, "<Control>1"),
                (PROFILE_BALANCED, "<Control>2"),
                (PROFILE_PERFORMANCE, "<Control>3"),
            ):
                act = Gio.SimpleAction.new(f"profile-{prof_key}", None)
                act.connect("activate", self._on_profile_shortcut, prof_key)
                self.add_action(act)
                self.set_accels_for_action(f"app.profile-{prof_key}", [accel])

            self.set_accels_for_action("app.reload-config", ["<Control>r"])
            self.set_accels_for_action("app.shortcuts", ["<Control>question"])
            self.set_accels_for_action("app.quit", ["<Control>q", "Escape"])

        def do_activate(self) -> None:
            if self._win is None:
                self._win = AexFanWindow(self)
                self._win.connect("destroy", self._on_win_destroyed)
            self._win.present()

        def _on_win_destroyed(self, *_args: Any) -> None:
            self._win = None

        def _on_reload_action(self, *_args: Any) -> None:
            if self._win is not None:
                self._win.trigger_reload()

        def _on_shortcuts_action(self, *_args: Any) -> None:
            if self._win is not None:
                self._win.open_shortcuts_dialog()

        def _on_quit_action(self, *_args: Any) -> None:
            if self._win is not None:
                self._win.close()
            else:
                self.quit()

        def _on_profile_shortcut(self, _act: Any, _param: Any, prof_key: str) -> None:
            if self._win is not None:
                self._win.trigger_profile(prof_key)

        def _on_about_action(self, *_args: Any) -> None:
            parent = self._win
            if hasattr(Adw, "AboutDialog"):
                dlg = Adw.AboutDialog(
                    application_name=APP_TITLE,
                    application_icon=APP_ID,
                    version=VERSION,
                    comments="Hardened Linux thermal, fan curve, and power profile dashboard for HP OMEN laptops. Part of the AEX Ecosystem.",
                    developer_name="ardinal03 (AEX Ecosystem)",
                    website="https://ardinal03.github.io/aexfan/",
                    issue_url="https://github.com/ardinal03/aexfan/issues",
                    license_type=Gtk.License.GPL_3_0,
                )
                dlg.present(parent)
            else:
                dlg = Adw.AboutWindow(
                    transient_for=parent,
                    application_name=APP_TITLE,
                    application_icon=APP_ID,
                    version=VERSION,
                    comments="Hardened Linux thermal, fan curve, and power profile dashboard for HP OMEN laptops. Part of the AEX Ecosystem.",
                    developer_name="ardinal03 (AEX Ecosystem)",
                    website="https://ardinal03.github.io/aexfan/",
                    issue_url="https://github.com/ardinal03/aexfan/issues",
                    license_type=Gtk.License.GPL_3_0,
                )
                dlg.present()

    app = AexFanApp()

    def _on_unix_signal(*_args: Any) -> bool:
        app.quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _on_unix_signal)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _on_unix_signal)

    run_args = argv if argv is not None else [sys.argv[0]]
    return int(app.run(run_args))
