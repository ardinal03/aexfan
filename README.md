<div align="center">

<p align="center">
  <img src="desktop/dev.aexdeck.AexFan.svg" alt="AEXFan — Hardened Thermal & Fan Control for Linux" width="96" height="96" />
</p>

# AEXFan

**Lightweight, hardened Linux thermal guard, linear fan curve daemon, and native GNOME dashboard for HP OMEN laptops. Part of the [AEX Ecosystem](https://github.com/ardinal03/aexdeck).**

[![Release](https://img.shields.io/badge/Version-v1.0.0-4F8CFF?style=flat)](CHANGELOG.md)
[![Python](https://img.shields.io/badge/Runtime-Python%203.10%2B%20(Zero%20Pip%20Deps)-38BDF8?logo=python&logoColor=white)](https://www.python.org/)
[![UI](https://img.shields.io/badge/GNOME%20UI-GTK4%20%2B%20Libadwaita-10B981?logo=gnome&logoColor=white)](https://gnome.pages.gitlab.gnome.org/libadwaita/)
[![Protocol](https://img.shields.io/badge/IPC-NDJSON%20v1%20(SO__PEERCRED)-8B5CF6)](docs/IPC_PROTOCOL.md)
[![CI](https://github.com/ardinal03/aexfan/actions/workflows/ci.yml/badge.svg)](https://github.com/ardinal03/aexfan/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-F59E0B.svg)](LICENSE)

</div>

---

**AEXFan** replaces core **OMEN Gaming Hub** thermal, fan curve, and power profile controls on Linux without bloat, cloud accounts, or external Python dependencies. Built with the same local-first security and engineering discipline as **AEXDeck** and **AEXTube**, it runs as a tightly sandboxed `systemd` daemon (`< 40 MB` RAM) paired with a native **GTK4 + Libadwaita** dashboard, an ultra-compact **GNOME Top Bar tray**, and a no-`sudo` **NDJSON IPC socket** ready for **AEXDeck**.

> Verified target hardware: **HP OMEN 15-en0xxx** (AMD Ryzen 7 4800H + NVIDIA RTX 2060, board `8787`, Ubuntu 24.04+ GNOME).

---

## ✨ Key Features

- **🌀 Hybrid Fan Control (EC Linear Curve + `hp-wmi` Fallback)**
  - **Primary**: Smooth piecewise-linear fan curves (`Silent`, `Balanced`, `Performance`) written to verified OMEN EC registers (`ec_sys write_support=1`) with periodic keepalive, independent `FAN1`/`FAN2` quiet scaling (`gpu_d3_fan2_ratio`) when the dGPU is D3-suspended, transient EC self-heal retries, and strict **read-only sanity verification** before any write.
  - **Automatic Fallback**: Seamlessly falls back to `hp-wmi` `pwm1_enable` (`Auto` ↔ `Max`) hysteresis if `ec_sys` is unavailable or fails verification.
  - **Directional Hysteresis, Timed Cool-Down & Hard Failsafe**: Prompt ramp-up with 5°C cool-down deadband to eliminate hunting; timed Max Fan cool-down (`aexfan cooldown` / `aexfan max --for 5m`) that auto-returns to `curve`; emergency Max Fan at `>= 92°C` or sensor loss `>= 10s`; `SIGTERM`/`SIGINT` and `PrepareForSleep` always restore **BIOS Auto**.

- **🌡️ Pure Sysfs & Smart D3-Aware Telemetry (Zero Subprocesses)**
  - Reads `k10temp` (CPU), `amdgpu` (iGPU), `acpitz` (chassis), RAPL `energy_uj` (live CPU Watts), and **D3-aware NVML via `ctypes`** (`libnvidia-ml.so.1`, only queries RTX 2060 when PCI `runtime_status == "active"` — never wakes a sleeping dGPU).
  - Keeps noisy `acpitz` (`chassis`) visible in telemetry while excluding it from fan-control triggers by default (`control_use_chassis_temp: false`, automatic fallback if primary sensors fail) alongside single-tick glitch suppression (`ChassisGlitchFilter`) and `hotspot_sensor` attribution.

- **⚡ Power Profiles, AC/Battery & Sleep Awareness**
  - 2-way D-Bus sync with `power-profiles-daemon` (GNOME Quick Settings) + CPU `scaling_governor` & AMD Turbo Boost (`Silent`: `power-saver` + `schedutil` + `boost=0`; `Balanced`: `balanced` + `schedutil` + `boost=1`; `Performance`: `performance` + `performance` + `boost=1`).
  - Automatic AC/Battery switching (unplug → `Silent` + `max`→`curve`; plug back → restores last AC profile; manual overrides always respected).
  - Remembers last AC power profile across reboots while always resetting Fan Mode to `curve` on boot.
  - D-Bus `login1` `PrepareForSleep` (with wall-clock recovery safety net) restores BIOS Auto before suspend and resyncs on resume.

- **🖥️ Native GTK4 + Libadwaita GNOME UI & Ultra-Compact System Tray**
  - **Single-Instance GNOME Dashboard** (`aexfan ui` / `aexfan-ui` / GNOME App Grid): **AEXDeck Dark-Slate Glass** default theme (`#0D1017` / `#151A24` / `#38BDF8 → #4F8CFF`) with live *Follow GNOME System* toggle, 3 KPI metric cards (`Peak Thermal`, `Fan Speed`, `CPU Power`), GPU-accelerated GTK4 `Gsk.PathBuilder` live telemetry chart (`~2 min` CPU, dGPU/iGPU, Fan %), quick segmented Profile & Fan Mode controls, `Cool 3m` countdown pill, sensor & power tiles, active fan curve preview with hysteresis band overlay, and native keyboard shortcuts (`Ctrl+1/2/3`, `Ctrl+R`, `Ctrl+Q`/`Esc`). Exits cleanly (`0 MB` RAM) when closed.
  - **Compact System Tray** (`aexfan-tray.service`): Live Top Bar indicator (`62°C B` / `85°C P!`), streamlined 4-item dropdown (`Open AEXFan`, `Profile ▸`, `Fan Mode ▸`, `Quit Tray`), cgroup-isolated UI launcher (`systemd-run --user`), and rate-limited GNOME desktop failsafe notifications.

- **🔌 No-Sudo IPC Socket (`control.sock`) & Spike Telemetry**
  - Hardened Unix Domain Socket `/run/aexfan/control.sock` (`0660 root:aexdeck-fan`, `SO_PEERCRED`, strict finite JSON, bounded buffers) speaking **NDJSON v1** — ready for **AEXDeck**, GNOME shortcuts, and scripts. See [docs/IPC_PROTOCOL.md](docs/IPC_PROTOCOL.md).
  - Rotating `/var/lib/aexfan/thermal-spikes.csv` logging thermal spikes (`>= 80°C`) & failsafe events, inspectable via `aexfan spikes`.

---

## 🏗️ Architecture

```mermaid
flowchart LR
    subgraph Desktop["GNOME User Session (No sudo · group aexdeck-fan)"]
        UI["AEXFan UI\n(GTK4 + Libadwaita + GSK)"]
        TRAY["AEXFan Tray\n(Compact 4-Item AppIndicator)"]
        CLI["aexfan CLI / AEXDeck"]
    end

    subgraph Daemon["aexfan.service (Sandboxed System Daemon)"]
        IPC["Unix Socket IPC\n(/run/aexfan/control.sock · NDJSON v1)"]
        CTRL["UnifiedFanController\n(Curves · Hysteresis · Failsafe · AC/Bat)"]
        SENS["Zero-Subprocess Telemetry\n(sysfs · RAPL · D3-Aware NVML)"]
        PWR["Power & Sleep Sync\n(PPD D-Bus · login1 · cpufreq)"]
        HW["HybridFanBackend\n(Verified OMEN EC + hp-wmi Fallback)"]
        IPC <--> CTRL
        SENS --> CTRL
        PWR <--> CTRL
        CTRL --> HW
    end

    UI <-->|"NDJSON v1 / subscribe"| IPC
    TRAY <-->|"NDJSON v1 / subscribe"| IPC
    CLI <-->|"NDJSON v1"| IPC
```

---

## 📦 Installation

### 1. Install System Daemon, CLI & GNOME UI
Run from the project root:
```bash
sudo ./scripts/install-system-service.sh
```
*(If upgrading from a pre-rebrand `omen-fan-guard` installation, the installer automatically disables and removes legacy units and files cleanly.)*

### 2. Enable Optional Top Bar System Tray (GNOME)
```bash
systemctl --user daemon-reload
systemctl --user enable --now aexfan-tray.service
```

### 3. Uninstall
```bash
sudo ./scripts/uninstall-system-service.sh
```

---

## ⌨️ CLI Reference (`aexfan`, no `sudo` needed)

```bash
aexfan                      # Show live status (default when invoked without args)
aexfan status --json        # Machine-readable JSON snapshot
aexfan watch                # Live streaming telemetry in terminal
aexfan ui                   # Open native GTK4/Libadwaita GNOME Dashboard (single-instance)

aexfan silent               # Silent profile (power-saver, boost OFF, gentle curve)
aexfan balanced             # Balanced profile
aexfan perf                 # Performance profile (performance governor, aggressive curve)

aexfan curve                # Automatic fan curve mode (default)
aexfan bios                 # Hand fan control back to HP BIOS Auto
aexfan max                  # Force 100% Max Fan
aexfan max --for 5m         # Timed Max Fan (15s..60m), auto-returns to curve
aexfan cooldown             # Quick 3-minute Max Fan cool-down (or --for 5m)

aexfan spikes               # Inspect recent thermal spikes & failsafe summary (--tail N, --summary)
aexfan probe-ec             # Safe read-only EC register verification diagnostic
sudo aexfan probe-ec --dump # Read-only 256-byte EC hexdump + register candidates
aexfan validate             # Strictly validate /etc/aexfan/config.json
aexfan reload               # Live-reload config without restarting daemon
```

---

## 🛡️ Security & Hardening

AEXFan is designed for defense-in-depth on local Linux hardware. Highlights include:
- Strict systemd sandboxing (`ProtectSystem=strict`, `PrivateNetwork=yes`, `ProtectHome=yes`, `ProtectProc=invisible`, `SystemCallFilter`, `MemoryMax=80M`, surgical `ReadWritePaths` & `DeviceAllow`).
- `SO_PEERCRED` Unix socket authentication (`root` + `aexdeck-fan`), strict finite JSON parsing (`NaN`/`Infinity` rejected), and bounded frame/event buffers.
- `O_NOFOLLOW` TOCTOU-safe config, state, sysfs, and EC reads/writes; trusted executable ownership & permission verification in the tray launcher.

See [SECURITY.md](SECURITY.md) for the complete security model and vulnerability reporting instructions.

---

## 🧪 Verification & Tests

```bash
/usr/bin/python3 -I -B -m unittest discover -s tests -v
```

---

## 📄 License

Released under the [MIT License](LICENSE) — Copyright © 2026 **ardinal311** (**AEX Ecosystem**).
