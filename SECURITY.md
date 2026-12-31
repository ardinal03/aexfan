# Security Policy

## Security Model

**AEXFan** is a local-only hardware thermal and fan control utility with zero network listeners, zero cloud accounts, and zero arbitrary shell execution:

- **Privilege Separation:** The privileged daemon (`aexfan.service`) runs under tight `systemd` confinement (`ProtectSystem=strict`, `PrivateNetwork=yes`, `IPAddressDeny=any`, `ProtectHome=yes`, `ProtectProc=invisible`, `SystemCallFilter`, `MemoryMax=80M`, `TasksMax=16`) with surgical `ReadWritePaths` (`/sys/devices/platform/hp-wmi/hwmon`, `/sys/devices/system/cpu`, `/sys/kernel/debug/ec`) and `DeviceAllow` (`/dev/nvidiactl`, `/dev/nvidia0`).
- **IPC Authentication & Framing:** `/run/aexfan/control.sock` (`0660 root:aexdeck-fan`) verifies every peer via `SO_PEERCRED` (`root`, daemon owner UID, or members of `aexdeck-fan`), rejects non-finite JSON constants (`NaN`/`Infinity`), caps outbound/inbound line & event buffers (`8 KiB`–`64 KiB`), and enforces a strict command allowlist (`status`, `set_profile`, `set_fan_mode`, `get_config`, `reload`, `subscribe`).
- **Hardware Write Safety:**
  - `hp-wmi` writes validate canonical `sysfs` paths under `/sys/devices` with `O_NOFOLLOW` and only allow modes `0` (Max) and `2` (Auto).
  - ACPI EC writes are **disabled by default until read-only verification passes** (board allowlist, plausible CPU temp register, valid BIOS control register, and live RPM sanity checks). Any EC error falls back safely to `hp-wmi`, and shutdown/suspend always restores BIOS Auto.
- **Client & Launcher Hardening:**
  - Config, lock, state, and spike CSV reads enforce `O_NOFOLLOW`, `S_ISREG`, size caps, and ownership/non-group-writable checks.
  - The system tray (`aexfan-tray.service`) runs confined (`NoNewPrivileges=yes`, `UMask=0077`, `TasksMax=16`, `MemoryMax=80M`, `LockPersonality=yes`, `SystemCallArchitectures=native`), never resolves binaries from raw `$PATH`, verifies root/owner non-writable executables before launching `aexfan-ui`, and isolates the UI outside the tray's cgroup via `systemd-run --user`.

### Threat Model & Scope

- Members of the `aexdeck-fan` Unix group are intentionally authorized to query telemetry, switch power profiles, switch fan modes, and trigger config reloads without `sudo` (shared with **AEXDeck**).
- Configuration edits require `root` ownership (`0640 root:aexdeck-fan` at `/etc/aexfan/config.json`) so unprivileged users cannot alter thermal safety thresholds or disable emergency failsafes.

## Supported Versions

| Version | Supported |
|---|---|
| `1.1.x` | Yes |
| `1.0.x` | Security fixes only |

## Reporting a Vulnerability

Please **do not** open a public GitHub Issue for security vulnerabilities.

Instead, report vulnerabilities privately via **GitHub Security Advisories** ("Report a vulnerability" in the repository's **Security** tab).

Please include:
- A clear description of the issue and potential impact.
- Reproduction steps or proof-of-concept.
- Output of `aexfan --version` and `aexfan status`.

We aim to acknowledge reports within 72 hours and coordinate a fix before public disclosure.
