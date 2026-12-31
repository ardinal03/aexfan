# AGENTS.md — AEXFan

Lightweight, hardened Linux thermal guard, hybrid ACPI EC linear fan curve + `hp-wmi` fallback daemon, no-`sudo` NDJSON v1 IPC socket (`/run/aexfan/control.sock`), native **GTK4 + Libadwaita** GNOME dashboard, and compact **Ayatana** system tray for HP OMEN laptops (**Python 3.10+**, zero external pip dependencies). Part of the **AEX Ecosystem**.

## Context Routing (Read Only What Your Task Needs)

| Task Area | Read First | Primary Code Paths |
|---|---|---|
| Core constants, config schema & strict loader | [`config.json`](config.json), [`aexfan/config.py`](aexfan/config.py) | `aexfan/__init__.py`, `aexfan/config.py` |
| Fan curve interpolation, hysteresis, failsafe & AC/Bat | [`aexfan/controller.py`](aexfan/controller.py) | `aexfan/controller.py`, `aexfan/daemon.py` |
| ACPI EC verification, `hp-wmi` fallback & telemetry | [`aexfan/ec.py`](aexfan/ec.py), [`aexfan/fan_backend.py`](aexfan/fan_backend.py) | `aexfan/ec.py`, `aexfan/fan_backend.py`, `aexfan/sensors.py`, `aexfan/power.py` |
| NDJSON v1 IPC socket, CLI & `doctor` | [`docs/IPC_PROTOCOL.md`](docs/IPC_PROTOCOL.md) | `aexfan/ipc.py`, `aexfan/cli.py`, `aexfan/state.py`, `bin/aexfan` |
| Native GTK4/Libadwaita UI & compact GTK3 Tray | [`aexfan/ui.py`](aexfan/ui.py), [`aexfan/tray.py`](aexfan/tray.py) | `aexfan/ui.py`, `aexfan/tray.py`, `bin/aexfan-ui`, `bin/aexfan-tray`, `desktop/` |
| Systemd hardening, udev, `.deb` packaging & CI/CD | [`SECURITY.md`](SECURITY.md), [`scripts/package.sh`](scripts/package.sh) | `systemd/`, `udev/`, `packaging/`, `scripts/`, `.github/workflows/` |
| GitHub Pages showcase & visual assets | [`site/index.html`](site/index.html) | `site/` |

## Verification & Packaging Commands

```bash
/usr/bin/python3 -I -B -W error::ResourceWarning -m unittest discover -s tests -v
/usr/bin/python3 -I -B -m py_compile aexfan/*.py bin/aexfan bin/aexfan-tray bin/aexfan-ui tests/*.py
bash -n scripts/install-system-service.sh scripts/uninstall-system-service.sh scripts/package.sh
desktop-file-validate desktop/dev.aexdeck.AexFan.desktop
./bin/aexfan --config ./config.json validate
./bin/aexfan --config ./config.json doctor
./scripts/package.sh
```

## Non-Negotiable Invariants

1. **Zero external pip dependencies:** Daemon, CLI, and test suite MUST run on stock Ubuntu system Python 3.10+ stdlib; UI and tray use stock Ubuntu PyGObject (`python3-gi`) only.
2. **Hardware write safety first:** Never write to ACPI EC without passing read-only `probe_ec()` verification (board allowlist, plausible CPU temp, valid BIOS control byte, RPM sanity). `SIGTERM`/`SIGINT` and `PrepareForSleep` MUST always restore HP BIOS Auto.
3. **TOCTOU & IPC hardening:** Enforce `O_NOFOLLOW`, `S_ISREG`, byte limits, strict finite JSON parsing (`NaN`/`Infinity` rejected), and `SO_PEERCRED` (`root` / `aexdeck-fan`) authorization on every file and socket boundary.
4. **D3-safe NVIDIA telemetry:** Never invoke `nvidia-smi` subprocesses and never query NVML when PCI `runtime_status != "active"`.
5. **NDJSON v1 backwards compatibility:** Preserve existing IPC command & snapshot field semantics for **AEXDeck**; update `docs/IPC_PROTOCOL.md` and `tests/test_aexfan.py` for any additive fields.
6. **Strict local Git identity:** Verify `git config user.name` (`ardinal03`) and `git config user.email` (`ardinal.arif.s@gmail.com`) before committing or pushing.
