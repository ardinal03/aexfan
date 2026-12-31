# Contributing to AEXFan

Thank you for your interest in contributing to **AEXFan** (part of the **AEX Ecosystem**)!

## Development Prerequisites

- **Ubuntu 24.04 LTS+ (GNOME)** or equivalent Linux distribution with `systemd`
- **Python 3.10+** (standard library only for daemon/CLI/tests)
- For GNOME UI & Tray development (pre-installed on Ubuntu GNOME):
  - `python3-gi` (GTK 4 + Libadwaita 1 for `aexfan-ui`, GTK 3 + `AyatanaAppIndicator3` for `aexfan-tray`)
  - `desktop-file-utils` (`desktop-file-validate`)

## Design Principles

1. **Zero Pip Dependencies:** Keep the daemon, CLI, UI, and tray runnable on stock system Python + PyGObject.
2. **Hardware Safety First:** Never add unverified EC register writes. Always keep read-only verification gates and guaranteed BIOS Auto restore intact.
3. **Hardened by Default:** Use `O_NOFOLLOW`, bounded reads, strict finite JSON parsing, and explicit path/permission checks for any new file or IPC interaction.
4. **Stay On-Mission:** Keep AEXFan focused on lightweight thermal, fan curve, and power profile control for HP OMEN laptops.

## Local Verification Checklist

Before opening a pull request, run:

```bash
# 1. Unit & security hardening tests
/usr/bin/python3 -I -B -W error::ResourceWarning -m unittest discover -s tests -v

# 2. Syntax, config, shell, desktop entry, and .deb package validation
/usr/bin/python3 -I -B -m py_compile aexfan/*.py bin/aexfan bin/aexfan-tray bin/aexfan-ui tests/*.py
bash -n scripts/install-system-service.sh scripts/uninstall-system-service.sh scripts/package.sh
desktop-file-validate desktop/dev.aexdeck.AexFan.desktop
./bin/aexfan --config ./config.json validate
./bin/aexfan --config ./config.json doctor
./scripts/package.sh
```

If you change any IPC command or snapshot field, update both [`docs/IPC_PROTOCOL.md`](docs/IPC_PROTOCOL.md) and [`tests/test_aexfan.py`](tests/test_aexfan.py) while keeping **NDJSON v1** backwards-compatible for **AEXDeck**.
