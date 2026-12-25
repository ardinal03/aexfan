#!/bin/bash
set -euo pipefail
umask 022
export PATH="/usr/sbin:/usr/bin:/sbin:/bin"

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "Please run with sudo: sudo $0" >&2
  exit 1
fi

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
SRC_PKG="$PROJECT_DIR/aexfan"
SRC_BIN="$PROJECT_DIR/bin/aexfan"
SRC_TRAY="$PROJECT_DIR/bin/aexfan-tray"
SRC_UI="$PROJECT_DIR/bin/aexfan-ui"
SRC_DESKTOP="$PROJECT_DIR/desktop/dev.aexdeck.AexFan.desktop"
SRC_ICON="$PROJECT_DIR/desktop/dev.aexdeck.AexFan.svg"
SRC_CFG="$PROJECT_DIR/config.json"
SRC_UNIT="$PROJECT_DIR/systemd/aexfan.service"
SRC_TRAY_UNIT="$PROJECT_DIR/systemd/aexfan-tray.user.service"
SRC_UDEV="$PROJECT_DIR/udev/65-aexfan.rules"

for f in "$SRC_BIN" "$SRC_TRAY" "$SRC_UI" "$SRC_DESKTOP" "$SRC_ICON" "$SRC_CFG" "$SRC_UNIT" "$SRC_TRAY_UNIT" "$SRC_UDEV"; do
  if [ ! -f "$f" ] || [ -L "$f" ]; then
    echo "ERROR: missing or unsafe source file: $f" >&2
    exit 1
  fi
done
if [ ! -d "$SRC_PKG" ] || [ -L "$SRC_PKG" ]; then
  echo "ERROR: missing or unsafe python package dir: $SRC_PKG" >&2
  exit 1
fi

# 1. Ensure aexdeck-fan group exists & includes invoking user (shared cleanly with AEXDeck)
if ! getent group aexdeck-fan >/dev/null 2>&1; then
  groupadd --system aexdeck-fan
fi
TARGET_USER="${SUDO_USER:-}"
TARGET_UID=""
TARGET_HOME=""
if [ -n "$TARGET_USER" ] && [ "$TARGET_USER" != "root" ] && id -- "$TARGET_USER" >/dev/null 2>&1; then
  TARGET_UID="$(id -u -- "$TARGET_USER")"
  TARGET_HOME="$(getent passwd -- "$TARGET_USER" | cut -d: -f6)"
  if ! id -nG -- "$TARGET_USER" | tr ' ' '\n' | grep -Fxq "aexdeck-fan"; then
    usermod -aG aexdeck-fan -- "$TARGET_USER"
    echo "Added $TARGET_USER to group aexdeck-fan (re-login if needed)."
  fi
fi

# 2. Cleanly retire any pre-rebrand omen-fan-guard services & files to prevent conflicts
systemctl disable --now omen-fan-guard.service 2>/dev/null || true
rm -f /etc/systemd/system/omen-fan-guard.service \
      /usr/local/lib/systemd/user/omen-fan-tray.service \
      /usr/local/bin/omen-fan-guard /usr/local/bin/ofg /usr/local/bin/omen-fan-tray /usr/local/bin/omen-fan-ui \
      /usr/local/libexec/omen-fan-guard /usr/local/libexec/omen-fan-tray /usr/local/libexec/omen-fan-ui \
      /usr/local/share/applications/dev.aexdeck.OmenFanGuard.desktop \
      /usr/local/share/icons/hicolor/scalable/apps/dev.aexdeck.OmenFanGuard.svg \
      /etc/udev/rules.d/65-omen-fan-guard.rules \
      /etc/modules-load.d/omen-fan-guard-ec.conf \
      /etc/modprobe.d/omen-fan-guard-ec.conf 2>/dev/null || true
rm -rf /usr/local/lib/omen-fan-guard 2>/dev/null || true

if [ -n "$TARGET_UID" ] && [ -S "/run/user/${TARGET_UID}/bus" ]; then
  su -s /bin/sh "$TARGET_USER" -c \
    "XDG_RUNTIME_DIR=/run/user/${TARGET_UID} DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${TARGET_UID}/bus systemctl --user disable --now omen-fan-guard.service omen-fan-tray.service 2>/dev/null || true"
fi
if [ -n "$TARGET_HOME" ] && [ -d "$TARGET_HOME" ] && [ ! -L "$TARGET_HOME" ]; then
  rm -f "${TARGET_HOME}/.config/systemd/user/omen-fan-guard.service" \
        "${TARGET_HOME}/.config/systemd/user/default.target.wants/omen-fan-guard.service" \
        "${TARGET_HOME}/.local/bin/omen-fan-guard" 2>/dev/null || true
fi

# 3. Install udev rule for hp-wmi pwm1_enable (shared cleanly with AEXDeck)
install -m 0644 -o root -g root "$SRC_UDEV" /etc/udev/rules.d/65-aexfan.rules
udevadm control --reload-rules || true
udevadm trigger --subsystem-match=hwmon || true
for pwm in /sys/devices/platform/hp-wmi/hwmon/hwmon*/pwm1_enable; do
  if [ -f "$pwm" ]; then
    chgrp aexdeck-fan "$pwm" || true
    chmod 0660 "$pwm" || true
  fi
done

# 4. Configure ec_sys autoload with write_support=1 (daemon still runs strict read-only probe before writing)
for modconf in /etc/modules-load.d/aexfan-ec.conf /etc/modprobe.d/aexfan-ec.conf; do
  if [ -L "$modconf" ]; then
    echo "ERROR: refusing to write symlink: $modconf" >&2
    exit 1
  fi
done
printf 'ec_sys\n' > /etc/modules-load.d/aexfan-ec.conf
printf 'options ec_sys write_support=1\n' > /etc/modprobe.d/aexfan-ec.conf
chmod 0644 /etc/modules-load.d/aexfan-ec.conf /etc/modprobe.d/aexfan-ec.conf
if ! lsmod | grep -q '^ec_sys '; then
  modprobe ec_sys write_support=1 2>/dev/null || echo "WARN: could not load ec_sys now; daemon will fall back safely to hp-wmi."
fi

# 5. Install Python package, executables, and CLI symlinks (aexfan, aexfan-tray, aexfan-ui)
rm -rf /usr/local/lib/aexfan/aexfan
install -d -m 0755 -o root -g root /usr/local/lib/aexfan/aexfan
install -d -m 0755 -o root -g root /usr/local/libexec
install -d -m 0750 -o root -g aexdeck-fan /etc/aexfan
install -d -m 0750 -o root -g aexdeck-fan /var/lib/aexfan

for pyfile in "$SRC_PKG"/*.py; do
  if [ ! -f "$pyfile" ] || [ -L "$pyfile" ]; then
    echo "ERROR: unsafe source python file: $pyfile" >&2
    exit 1
  fi
  install -m 0644 -o root -g root "$pyfile" /usr/local/lib/aexfan/aexfan/
done

install -m 0755 -o root -g root "$SRC_BIN" /usr/local/libexec/aexfan
install -m 0755 -o root -g root "$SRC_TRAY" /usr/local/libexec/aexfan-tray
install -m 0755 -o root -g root "$SRC_UI" /usr/local/libexec/aexfan-ui
ln -sfn /usr/local/libexec/aexfan /usr/local/bin/aexfan
ln -sfn /usr/local/libexec/aexfan-tray /usr/local/bin/aexfan-tray
ln -sfn /usr/local/libexec/aexfan-ui /usr/local/bin/aexfan-ui

# Install GNOME App Grid desktop entry & scalable AEX icon
install -d -m 0755 -o root -g root /usr/local/share/applications
install -d -m 0755 -o root -g root /usr/local/share/icons/hicolor/scalable/apps
install -m 0644 -o root -g root "$SRC_DESKTOP" /usr/local/share/applications/dev.aexdeck.AexFan.desktop
install -m 0644 -o root -g root "$SRC_ICON" /usr/local/share/icons/hicolor/scalable/apps/dev.aexdeck.AexFan.svg
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database /usr/local/share/applications 2>/dev/null || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f -t /usr/local/share/icons/hicolor 2>/dev/null || true

if [ -L /etc/aexfan/config.json ]; then
  echo "ERROR: refusing unsafe symlink at /etc/aexfan/config.json" >&2
  exit 1
fi
if [ ! -f /etc/aexfan/config.json ]; then
  install -m 0640 -o root -g aexdeck-fan "$SRC_CFG" /etc/aexfan/config.json
else
  chown root:aexdeck-fan /etc/aexfan/config.json
  chmod 0640 /etc/aexfan/config.json
  echo "Kept existing /etc/aexfan/config.json (compare with $SRC_CFG if updating)."
fi

# 6. Validate config strictly before starting daemon
/usr/bin/python3 -I -B /usr/local/libexec/aexfan --config /etc/aexfan/config.json --validate-config

# 7. Run read-only EC probe diagnostic (never fails install; daemon falls back cleanly if unverified)
echo ""
echo "=== Read-Only EC Probe ==="
/usr/bin/python3 -I -B /usr/local/libexec/aexfan probe-ec || true

# 8. Install system service & optional user tray unit
install -m 0644 -o root -g root "$SRC_UNIT" /etc/systemd/system/aexfan.service
install -d -m 0755 -o root -g root /usr/local/lib/systemd/user
install -m 0644 -o root -g root "$SRC_TRAY_UNIT" /usr/local/lib/systemd/user/aexfan-tray.service

systemctl daemon-reload
systemctl enable --now aexfan.service
systemctl restart aexfan.service

if [ -n "$TARGET_UID" ] && [ -S "/run/user/${TARGET_UID}/bus" ]; then
  su -s /bin/sh "$TARGET_USER" -c \
    "XDG_RUNTIME_DIR=/run/user/${TARGET_UID} DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${TARGET_UID}/bus systemctl --user daemon-reload && XDG_RUNTIME_DIR=/run/user/${TARGET_UID} DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${TARGET_UID}/bus systemctl --user try-restart aexfan-tray.service 2>/dev/null || true"
fi

echo ""
echo "=== System Service Status ==="
systemctl is-active --quiet aexfan.service && echo "SERVICE ACTIVE (OK)" || echo "WARN: service is not active!"
systemctl status aexfan.service --no-pager || true
echo ""
echo "=== Systemd Security Score ==="
systemd-analyze security aexfan.service 2>/dev/null | tail -n 5 || true
echo ""
echo "=== Live Status (aexfan status) ==="
sleep 1
/usr/local/bin/aexfan status || true
echo ""
echo "AEXFan GNOME Dashboard UI installed (launch from App Grid, Tray, or 'aexfan ui' / 'aexfan-ui')."
echo "Optional Top Bar System Tray: enable for your desktop user with:"
echo "  systemctl --user daemon-reload && systemctl --user enable --now aexfan-tray.service"
