# Changelog

All notable changes to **AEXFan** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-12-31

### Added
- **Native Ubuntu/Debian Packaging (`.deb`):** Added `scripts/package.sh` and `packaging/debian/control` to build reproducible `aexfan_<version>_all.deb` packages with `conffiles` preservation, `aexdeck-fan` group provisioning, systemd/udev integration, and clean purge handling.
- **Diagnostics Command (`aexfan doctor`):** Added a copy-pasteable, read-only system and hardware diagnostic subcommand checking OS/kernel, DMI board, `aexdeck-fan` group membership, config validation, daemon IPC reachability, `hp-wmi` hwmon permissions, `ec_sys` probe status, and GTK4/Tray runtime availability.
- **GitHub Release Pipeline & Interactive Showcase:** Added automated `.github/workflows/release.yml` (`.deb` + source archive + `SHA256SUMS.txt`), `.github/workflows/pages.yml`, static showcase website with interactive Fan Curve & Hysteresis Simulator (`site/`), Issue/PR templates, Dependabot, and `AGENTS.md`.
- **Keyboard Shortcuts Dialog (`Ctrl+?`):** Added native Libadwaita Keyboard Shortcuts dialog and `issue_url` metadata in `aexfan-ui`.

### Changed
- **Minimal Native Ubuntu Yaru / Libadwaita Dashboard (`aexfan-ui`):** Redesigned the GTK4 dashboard to defer all surfaces and accents natively to Ubuntu Yaru / Libadwaita Light & Dark mode, with flat `Adw.HeaderBar` live status dot, native `Adw.ToggleGroup` controls, native `Gtk.ProgressBar` target indicator, and native `Adw.PreferencesGroup` sensor rows.
- **Silent Failsafe Tray Indicator (`aexfan-tray`):** Removed noisy desktop notification popups in favor of a clean Top Bar warning icon (`dialog-warning-symbolic`) and `!` indicator suffix during failsafe or Max Fan.
- **Prefix-Aware Package & UI Resolution:** Updated `bin/aexfan*` entrypoints and `aexfan.tray.resolve_ui_command()` to resolve `/usr/lib/aexfan` and `/usr/libexec/aexfan-ui` cleanly alongside `/usr/local` and repository dev checkouts.

### Fixed
- **Strict Non-Finite JSON Hardening in Config Loader:** Rejected `NaN`/`Infinity` constants in `Config.load_with_errors()` via strict `parse_constant` and finite checks in `_int()` so malformed config files can never raise `OverflowError`/`ValueError`.
- **Unambiguous Secondary Sensor Display:** Formatted `iGPU & Chassis` row positionally (`iGPU / Chassis`, using `--` for absent sensors) in `aexfan-ui`.

## [1.0.0] - 2026-12-25

### Added
- **AEXFan System Daemon (`aexfan.service`):**
  - Hybrid fan controller pairing verified HP OMEN 15-en0xxx (`8787`) ACPI EC linear curves (`ec_sys write_support=1`) with seamless `hp-wmi` `pwm1_enable` (`Auto` ↔ `Max`) hysteresis fallback and transient EC self-heal retries.
  - Independent `FAN1` (CPU) / `FAN2` (GPU) quiet scaling (`gpu_d3_fan2_ratio`) when the NVIDIA dGPU is D3-suspended.
  - Directional cool-down hysteresis (`5°C` deadband), timed Max Fan cool-down (`duration_sec` `15..3600s`), emergency thermal failsafe (`>= 92°C` or sensor loss `>= 10s`), and guaranteed BIOS Auto restore on shutdown and suspend.
  - Zero-subprocess telemetry via Linux `hwmon` (`k10temp`, `amdgpu`, `acpitz`), RAPL `energy_uj`, and D3-aware `ctypes` NVML (`libnvidia-ml.so.1`), with `control_use_chassis_temp` separation, `ChassisGlitchFilter`, and `hotspot_sensor` attribution.
  - Two-way `power-profiles-daemon` D-Bus sync (`UPower` & `net.hadess` with auto-reconnect), CPU `scaling_governor`/AMD boost tuning, AC/Battery auto-switching, `login1` `PrepareForSleep` + wall-clock recovery safety net, and rotating `/var/lib/aexfan/thermal-spikes.csv` logging.
- **Hardened No-Sudo IPC (`NDJSON v1`) & CLI (`aexfan`):**
  - Unix domain socket `/run/aexfan/control.sock` (`0660 root:aexdeck-fan`, `SO_PEERCRED`) supporting `status`, `set_profile`, `set_fan_mode` (with optional `duration_sec`), `get_config`, `reload`, and `subscribe` live push streaming.
  - Ergonomic CLI commands: `status`, `watch`, `ui`, `silent`/`balanced`/`perf`, `curve`/`bios`/`max [--for]`, `cooldown`, `spikes`, `probe-ec [--dump]`, `validate`, and `reload`.
- **Native GTK4 + Libadwaita GNOME UI (`aexfan-ui`):**
  - Single-instance `Adw.Application` (`dev.aexdeck.AexFan`) with 3 KPI metric cards, GPU-accelerated `Gsk.PathBuilder` live telemetry chart, segmented Profile & Fan Mode controls, `Cool 3m` countdown pill, hotspot indicator, sensor & power telemetry, active fan curve preview with hysteresis deadband overlay, keyboard shortcuts, and App Grid `.desktop` + minimalist AEX squircle SVG icon.
- **Ultra-Compact Hardened System Tray (`aexfan-tray.service`):**
  - Top Bar temperature & profile indicator (`62°C B` / `85°C P!`), 4-item menu (`Open AEXFan`, `Profile ▸`, `Fan Mode ▸`, `Quit Tray`), and `systemd-run --user` cgroup-isolated UI launcher.
- **Security & Packaging:**
  - Hardened system and user `systemd` units, shared `aexdeck-fan` udev rule (`65-aexfan.rules`), TOCTOU-safe `O_NOFOLLOW` file access, strict finite JSON parsing, bounded IPC buffers, serialized single-worker command queues, and automated GitHub Actions CI.
