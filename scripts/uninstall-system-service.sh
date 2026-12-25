#!/bin/bash
set -euo pipefail
umask 022
export PATH="/usr/sbin:/usr/bin:/sbin:/bin"

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "Please run with sudo: sudo $0" >&2
  exit 1
fi

TARGET_USER="${SUDO_USER:-}"
if [ -n "$TARGET_USER" ] && [ "$TARGET_USER" != "root" ] && id -- "$TARGET_USER" >/dev/null 2>&1; then
  TARGET_UID="$(id -u -- "$TARGET_USER")"
  if [ -S "/run/user/${TARGET_UID}/bus" ]; then
    su -s /bin/sh "$TARGET_USER" -c \
      "XDG_RUNTIME_DIR=/run/user/${TARGET_UID} DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${TARGET_UID}/bus systemctl --user disable --now aexfan-tray.service 2>/dev/null || true"
  fi
fi

systemctl disable --now aexfan.service 2>/dev/null || true
rm -f /etc/systemd/system/aexfan.service
rm -f /usr/local/lib/systemd/user/aexfan-tray.service
systemctl daemon-reload

if [ -n "$TARGET_USER" ] && [ "$TARGET_USER" != "root" ] && id -- "$TARGET_USER" >/dev/null 2>&1; then
  TARGET_UID="$(id -u -- "$TARGET_USER")"
  if [ -S "/run/user/${TARGET_UID}/bus" ]; then
    su -s /bin/sh "$TARGET_USER" -c \
      "XDG_RUNTIME_DIR=/run/user/${TARGET_UID} DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/${TARGET_UID}/bus systemctl --user daemon-reload 2>/dev/null || true"
  fi
fi

rm -f /usr/local/bin/aexfan /usr/local/bin/aexfan-tray /usr/local/bin/aexfan-ui
rm -f /usr/local/libexec/aexfan /usr/local/libexec/aexfan-tray /usr/local/libexec/aexfan-ui
rm -f /usr/local/share/applications/dev.aexdeck.AexFan.desktop
rm -f /usr/local/share/icons/hicolor/scalable/apps/dev.aexdeck.AexFan.svg
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database /usr/local/share/applications 2>/dev/null || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f -t /usr/local/share/icons/hicolor 2>/dev/null || true
rm -rf /usr/local/lib/aexfan
rm -rf /etc/aexfan
rm -rf /var/lib/aexfan
rm -f /etc/udev/rules.d/65-aexfan.rules
rm -f /etc/modules-load.d/aexfan-ec.conf /etc/modprobe.d/aexfan-ec.conf
udevadm control --reload-rules || true

echo "AEXFan system service, GNOME UI, and optional tray removed cleanly."
