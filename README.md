<div align="center">

<p align="center">
  <img src="site/assets/readme-banner.png" alt="AEXFan - Thermal and Fan Control for Linux" width="100%" />
</p>

**Tame your HP OMEN fans on Linux without OMEN Gaming Hub. Linear EC fan curves, a calm GTK4 dashboard, and no more jet-engine spin-ups at idle.**

[![Website](https://img.shields.io/badge/Showcase-v1.1.0-38BDF8?style=flat)](https://ardinal03.github.io/aexfan/)
[![Release](https://img.shields.io/badge/Release-v1.1.0-4F8CFF?style=flat)](https://github.com/ardinal03/aexfan/releases/latest)
[![Stack](https://img.shields.io/badge/Stack-Python%203.10%2B%20%C2%B7%20Zero%20Pip%20Deps-38BDF8?style=flat)](https://www.python.org/)
[![UI](https://img.shields.io/badge/UI-GTK4%20%2B%20Libadwaita-10B981?style=flat)](https://gnome.pages.gitlab.gnome.org/libadwaita/)
[![CI](https://github.com/ardinal03/aexfan/actions/workflows/ci.yml/badge.svg)](https://github.com/ardinal03/aexfan/actions/workflows/ci.yml)
[![License: GPL-3.0](https://img.shields.io/badge/License-GPL--3.0-F59E0B?style=flat)](LICENSE)

</div>

---

HP never shipped OMEN Gaming Hub for Linux, and default laptop fan tables love ramping up loudly over short CPU spikes. **AEXFan** replaces those thermal, fan curve, and power profile controls with a sandboxed `systemd` daemon (`< 40 MB` RAM, zero pip dependencies), a native **GTK4 + Libadwaita** dashboard, a compact GNOME Top Bar tray, and a no-`sudo` NDJSON v1 socket ready for [AEXDeck](https://github.com/ardinal03/aexdeck).

> Interactive showcase & live Fan Curve Simulator: [https://ardinal03.github.io/aexfan/](https://ardinal03.github.io/aexfan/)
>
> Verified hardware: **HP OMEN 15-en0xxx** (AMD Ryzen 7 4800H + NVIDIA RTX 2060, board `8787`, Ubuntu 24.04+ GNOME).

---

## Dashboard Preview (`v1.1.0`)

<p align="center">
  <a href="https://ardinal03.github.io/aexfan/">
    <img src="site/assets/og-preview.png" alt="AEXFan v1.1.0 Native GTK4/Libadwaita Dashboard and Active Fan Curve" width="100%" />
  </a>
</p>

---

## Key Features

- **Hybrid Fan Control (EC Linear Curve + `hp-wmi` Fallback)**
  - **Primary:** Smooth piecewise-linear fan curves (`Silent`, `Balanced`, `Performance`) written to verified OMEN EC registers (`ec_sys write_support=1`), with periodic keepalive, quieter `FAN2` scaling (`gpu_d3_fan2_ratio: 0.75`) when the NVIDIA dGPU is D3-suspended, transient EC self-heal retries, and read-only sanity checks before any register write.
  - **Automatic Fallback:** Drops cleanly to `hp-wmi` `pwm1_enable` (`Auto` / `Max`) hysteresis when `ec_sys` is unavailable or on an unverified board.
  - **Hysteresis, Timed Cool-Down & Hard Failsafe:** Fast ramp-up with a `5°C` cool-down deadband to stop fan hunting; timed Max Fan cool-down (`aexfan cooldown` or `aexfan max --for 5m`) that returns to `curve` automatically; emergency Max Fan at `>= 92°C` or sensor loss `>= 10s`; `SIGTERM`/`SIGINT` and `PrepareForSleep` always hand control back to BIOS Auto.

- **Pure Sysfs & D3-Aware Telemetry (Zero Subprocesses)**
  - Reads `k10temp` (CPU), `amdgpu` (iGPU), `acpitz` (chassis), RAPL `energy_uj` (live CPU Watts), and NVIDIA NVML via `ctypes` (`libnvidia-ml.so.1`) only when PCI `runtime_status == "active"`, so it never wakes a sleeping dGPU.
  - Shows `acpitz` chassis temps in the UI while excluding them from fan triggers by default (`control_use_chassis_temp: false`, with automatic fallback if primary sensors vanish), paired with `ChassisGlitchFilter` and `hotspot_sensor` attribution.

- **Power Profiles, AC/Battery & Sleep Sync**
  - Two-way D-Bus sync with `power-profiles-daemon` (GNOME Quick Settings) plus CPU `scaling_governor` and AMD Turbo Boost (`Silent`: `power-saver` + `schedutil` + `boost=0`; `Balanced`: `balanced` + `schedutil` + `boost=1`; `Performance`: `performance` + `performance` + `boost=1`).
  - Switches to `Silent` on battery and restores your last AC profile when plugged back in, while always respecting manual overrides and resetting Fan Mode to `curve` on boot.
  - Listens to `login1` `PrepareForSleep` (plus a wall-clock recovery net) to restore BIOS Auto before suspend and resync on wake.

- **Native GTK4 + Libadwaita Dashboard & Compact Tray**
  - **Single-Instance GNOME Dashboard (`aexfan ui` / `aexfan-ui`):** Native Ubuntu Yaru / Libadwaita Light & Dark mode, flat `Adw.HeaderBar` with live status dot, 3 KPI metric cards (`Peak Thermal`, `Fan Speed`, `CPU Power`), `Adw.ToggleGroup` controls, `Cool 3m` countdown button, GTK4 `Gsk.PathBuilder` live telemetry chart (`~2 min` history), sensor rows, active curve view, and keyboard shortcuts (`Ctrl+1/2/3`, `Ctrl+R`, `Ctrl+?`, `Ctrl+Q`/`Esc`). Uses `0 MB` RAM when closed.
  - **Top Bar Tray (`aexfan-tray.service`):** Live indicator (`62°C B` / `85°C P!`) with silent warning icon during failsafe, a 4-item menu (`Open AEXFan`, `Profile`, `Fan Mode`, `Quit Tray`), and cgroup-isolated UI launching (`systemd-run --user`).

- **No-Sudo NDJSON v1 IPC (`control.sock`) & Spike Log**
  - Unix socket `/run/aexfan/control.sock` (`0660 root:aexdeck-fan`, `SO_PEERCRED`, strict finite JSON) built for [AEXDeck](https://github.com/ardinal03/aexdeck), GNOME shortcuts, and local scripts. See [docs/IPC_PROTOCOL.md](docs/IPC_PROTOCOL.md).
  - Rotating `/var/lib/aexfan/thermal-spikes.csv` for spikes (`>= 80°C`) and failsafe events, readable via `aexfan spikes`.

---

## Architecture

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

## Installation

### Option A: Debian Package (`.deb`, Recommended)
Pre-built Ubuntu 24.04 LTS+ / Debian (`all`) packages are published on [GitHub Releases](https://github.com/ardinal03/aexfan/releases/latest) with `SHA256SUMS.txt`:

```bash
sha256sum -c SHA256SUMS.txt --ignore-missing
sudo apt install ./aexfan_1.1.0_all.deb
aexfan doctor
```

*(If your user was just added to `aexdeck-fan`, log out and back in once so no-`sudo` IPC access takes effect.)*

### Option B: Install from Source
Run from the cloned project root:
```bash
sudo ./scripts/install-system-service.sh
```
*(Upgrading from a pre-rebrand `omen-fan-guard` setup automatically disables and cleans up legacy units.)*

### Optional GNOME Top Bar Tray
```bash
systemctl --user daemon-reload && systemctl --user enable --now aexfan-tray.service
```

### Uninstall
- **Debian package:** `sudo apt remove aexfan` (or `sudo apt purge aexfan` to also remove `/etc/aexfan` and `/var/lib/aexfan`)
- **Source installer:** `sudo ./scripts/uninstall-system-service.sh`

---

## CLI Reference (`aexfan`, no `sudo` needed)

```bash
aexfan                      # Show live status (default)
aexfan status --json        # Machine-readable JSON snapshot
aexfan watch                # Live streaming telemetry in terminal
aexfan ui                   # Open native GTK4/Libadwaita Dashboard
aexfan doctor               # Copy-pasteable read-only system & hardware report

aexfan silent               # Silent profile (power-saver, boost OFF, gentle curve)
aexfan balanced             # Balanced profile
aexfan perf                 # Performance profile (performance governor, aggressive curve)

aexfan curve                # Automatic fan curve mode (default)
aexfan bios                 # Hand fan control back to HP BIOS Auto
aexfan max                  # Force 100% Max Fan
aexfan max --for 5m         # Timed Max Fan (15s..60m), auto-returns to curve
aexfan cooldown             # Quick 3-minute Max Fan cool-down (or --for 5m)

aexfan spikes               # Recent thermal spikes & failsafe summary (--tail N, --summary)
aexfan probe-ec             # Safe read-only EC register verification
sudo aexfan probe-ec --dump # Read-only 256-byte EC hexdump + register candidates
aexfan validate             # Strictly validate /etc/aexfan/config.json
aexfan reload               # Live-reload config without restarting daemon
```

---

## Security & Hardening

- **Systemd sandbox:** `ProtectSystem=strict`, `PrivateNetwork=yes`, `IPAddressDeny=any`, `ProtectHome=yes`, `ProtectProc=invisible`, `SystemCallFilter`, `MemoryMax=80M`, and explicit `ReadWritePaths` & `DeviceAllow`.
- **IPC authentication:** `SO_PEERCRED` (`root` or `aexdeck-fan`), strict finite JSON parsing (`NaN`/`Infinity` rejected in both IPC and config), and bounded frame/event buffers.
- **Safe file I/O:** `O_NOFOLLOW` TOCTOU-safe reads/writes for config, state, sysfs, and EC paths, plus trusted binary ownership checks in the tray launcher.

See [SECURITY.md](SECURITY.md) for the full threat model and vulnerability reporting instructions.

---

## Troubleshooting

Run the read-only diagnostic command first:
```bash
aexfan doctor
journalctl -u aexfan.service -n 50 --no-pager
```

- **Permission denied on `/run/aexfan/control.sock`:** Add your user to `aexdeck-fan` (`sudo usermod -aG aexdeck-fan "$USER"`), then log out and back in.
- **EC curve shows `hp-wmi` fallback:** Run `sudo aexfan probe-ec` to check whether `ec_sys` is loaded with `write_support=1` and whether your board DMI ID is in the verified allowlist (`8787`, `8786`, `8788`, `878A`, `878B`). Unverified boards stay on safe `hp-wmi` hysteresis instead of guessing EC registers.
- **GTK4 Dashboard or Tray fails to open:** Install PyGObject packages (`sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1`).
- **Filing a bug report:** Use the [Bug Report template](.github/ISSUE_TEMPLATE/bug_report.yml) and attach `aexfan doctor` output.

---

## Hardware Compatibility & Roadmap

- **Verified Full Support (EC Curve + `hp-wmi`):** HP OMEN 15-en0xxx (`8787`, `8786`, `8788`, `878A`, `878B`) on Ubuntu 24.04 LTS+ GNOME.
- **Safe Fallback Support (`hp-wmi` Hysteresis):** Other HP laptops exposing `hp-wmi` `pwm1_enable` under `/sys/class/hwmon`.
- **Next up:** Community-verified OMEN/Victus board profiles via read-only `probe-ec --dump`, plus a native AEXFan extension for [AEXDeck](https://github.com/ardinal03/aexdeck).

---

## Local Verification & Packaging

```bash
# Run unit & security hardening tests
/usr/bin/python3 -I -B -W error::ResourceWarning -m unittest discover -s tests -v

# Build Ubuntu/Debian .deb package -> dist/aexfan_<ver>_all.deb
./scripts/package.sh
```

---

## Documentation

| Document | Description |
| :--- | :--- |
| [AGENTS.md](AGENTS.md) | Agent context router, verification commands & non-negotiable invariants |
| [docs/IPC_PROTOCOL.md](docs/IPC_PROTOCOL.md) | Canonical NDJSON v1 Unix socket protocol & Go/AEXDeck client snippet |
| [SECURITY.md](SECURITY.md) | Defense-in-depth confinement, threat model & private vulnerability reporting |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Design principles, local verification checklist & PR workflow |
| [CHANGELOG.md](CHANGELOG.md) | Keep-a-Changelog release history |

---

## Part of the AEX Ecosystem

Small, local-first tools built for daily Android and Ubuntu GNOME workflows under [ardinal03.github.io](https://ardinal03.github.io/) — headlined by **Gekka**. No accounts, no cloud relays, no subscription nags.

| Project | What it does | Stack | Showcase |
|---|---|---|---|
| **[Gekka](https://github.com/ardinal03/gekka)** *(featured)* | **100% offline film & digicam camera studio with 17 bundled 3D LUTs and 4K 60fps Live-LUT video for Galaxy flagships** | Kotlin · Camera2 · OpenGL ES | [ardinal03.github.io/gekka](https://ardinal03.github.io/gekka/) |
| **[AEXDeck](https://github.com/ardinal03/aexdeck)** | Turn an Android phone/tablet into a LAN control deck for Ubuntu GNOME | Go · Kotlin · GTK3 | [ardinal03.github.io/aexdeck](https://ardinal03.github.io/aexdeck/) |
| **AEXFan** *(this repo)* | Linear ACPI EC fan curves, thermal guard, and native GTK4 dashboard for HP OMEN on Linux | Python · GTK4 · systemd | [ardinal03.github.io/aexfan](https://ardinal03.github.io/aexfan/) |
| **[AEXPack](https://github.com/ardinal03/aexpack)** | Find and safely clean Snap, APT, and Flatpak storage bloat on Ubuntu GNOME | Python · GTK4 · Polkit | [ardinal03.github.io/aexpack](https://ardinal03.github.io/aexpack/) |
| **[AEXTube](https://github.com/ardinal03/aextube)** | 6 MB client-only IPTV player for Android TV and 1 GB RAM STBs with LAN QR playlist upload | Kotlin · Compose TV · Media3 | [ardinal03.github.io/aextube](https://ardinal03.github.io/aextube/) |
| **[AEX TV OS](https://github.com/ardinal03/aextv)** | Fast, ad-free custom Android TV OS for legacy 1 GB RAM STBs (ZTE B860H v1.1) | Kotlin · C · AOSP 6 | [ardinal03.github.io/aextv](https://ardinal03.github.io/aextv/) |

---

## License

Released under the [GNU General Public License v3.0](LICENSE). Copyright (c) 2026 **ardinal03** (AEX Ecosystem).
