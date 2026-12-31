#!/usr/bin/env bash
set -euo pipefail
umask 022
cd "$(dirname "$0")/.."

DEFAULT_VERSION="$(sed -n 's/^VERSION = "\([^"]*\)"/\1/p' aexfan/__init__.py | head -n1)"
VERSION="${AEXFAN_VERSION:-${DEFAULT_VERSION}}"
VERSION="${VERSION#v}"
if [[ ! "$VERSION" =~ ^[0-9A-Za-z.+~-]+$ ]]; then
  echo "Invalid VERSION: ${VERSION}" >&2
  exit 1
fi
# Map first SemVer prerelease hyphen to Debian '~' so 1.2.0~rc.1 < 1.2.0 in dpkg.
DEB_VERSION="${VERSION/-/~}"

mkdir -p dist
ROOT="packaging/root"
rm -rf "${ROOT}"
trap 'rm -rf "${ROOT}"' EXIT

mkdir -p \
  "${ROOT}/DEBIAN" \
  "${ROOT}/etc/aexfan" \
  "${ROOT}/usr/bin" \
  "${ROOT}/usr/lib/aexfan/aexfan" \
  "${ROOT}/usr/libexec" \
  "${ROOT}/usr/lib/systemd/system" \
  "${ROOT}/usr/lib/systemd/user" \
  "${ROOT}/usr/lib/udev/rules.d" \
  "${ROOT}/usr/lib/modules-load.d" \
  "${ROOT}/usr/lib/modprobe.d" \
  "${ROOT}/usr/share/applications" \
  "${ROOT}/usr/share/icons/hicolor/scalable/apps" \
  "${ROOT}/usr/share/doc/aexfan"

# 1. Python package (zero external pip dependencies)
for pyfile in aexfan/*.py; do
  if [ ! -f "${pyfile}" ] || [ -L "${pyfile}" ]; then
    echo "ERROR: unsafe source python file: ${pyfile}" >&2
    exit 1
  fi
  install -m 0644 "${pyfile}" "${ROOT}/usr/lib/aexfan/aexfan/"
done

# Stamp VERSION into packaged package when overridden via AEXFAN_VERSION
sed -i "s/^VERSION = \".*\"/VERSION = \"${VERSION}\"/" "${ROOT}/usr/lib/aexfan/aexfan/__init__.py"

# 2. Entrypoint binaries & /usr/bin symlinks
install -m 0755 bin/aexfan "${ROOT}/usr/libexec/aexfan"
install -m 0755 bin/aexfan-tray "${ROOT}/usr/libexec/aexfan-tray"
install -m 0755 bin/aexfan-ui "${ROOT}/usr/libexec/aexfan-ui"
ln -sfn /usr/libexec/aexfan "${ROOT}/usr/bin/aexfan"
ln -sfn /usr/libexec/aexfan-tray "${ROOT}/usr/bin/aexfan-tray"
ln -sfn /usr/libexec/aexfan-ui "${ROOT}/usr/bin/aexfan-ui"

# 3. Default configuration (conffile preserved on upgrade)
install -m 0640 config.json "${ROOT}/etc/aexfan/config.json"

# 4. Systemd units (pointing to /usr/libexec for packaged install)
sed 's|/usr/local/libexec/aexfan|/usr/libexec/aexfan|g' \
  systemd/aexfan.service > "${ROOT}/usr/lib/systemd/system/aexfan.service"
sed 's|/usr/local/libexec/aexfan-tray|/usr/libexec/aexfan-tray|g' \
  systemd/aexfan-tray.user.service > "${ROOT}/usr/lib/systemd/user/aexfan-tray.service"
chmod 0644 \
  "${ROOT}/usr/lib/systemd/system/aexfan.service" \
  "${ROOT}/usr/lib/systemd/user/aexfan-tray.service"

# 5. Desktop entry & scalable SVG icon
sed 's|Exec=/usr/local/bin/aexfan-ui|Exec=/usr/bin/aexfan-ui|g' \
  desktop/dev.aexdeck.AexFan.desktop > "${ROOT}/usr/share/applications/dev.aexdeck.AexFan.desktop"
chmod 0644 "${ROOT}/usr/share/applications/dev.aexdeck.AexFan.desktop"
install -m 0644 desktop/dev.aexdeck.AexFan.svg \
  "${ROOT}/usr/share/icons/hicolor/scalable/apps/dev.aexdeck.AexFan.svg"

if command -v desktop-file-validate >/dev/null 2>&1; then
  desktop-file-validate "${ROOT}/usr/share/applications/dev.aexdeck.AexFan.desktop"
fi

# 6. Udev rule & ec_sys kernel module config
install -m 0644 udev/65-aexfan.rules "${ROOT}/usr/lib/udev/rules.d/65-aexfan.rules"
printf 'ec_sys\n' > "${ROOT}/usr/lib/modules-load.d/aexfan-ec.conf"
printf 'options ec_sys write_support=1\n' > "${ROOT}/usr/lib/modprobe.d/aexfan-ec.conf"
chmod 0644 \
  "${ROOT}/usr/lib/modules-load.d/aexfan-ec.conf" \
  "${ROOT}/usr/lib/modprobe.d/aexfan-ec.conf"

# 7. License & changelog docs
install -m 0644 LICENSE "${ROOT}/usr/share/doc/aexfan/copyright"
install -m 0644 CHANGELOG.md "${ROOT}/usr/share/doc/aexfan/CHANGELOG.md"

# 8. DEBIAN metadata & maintainer scripts
cat > "${ROOT}/DEBIAN/conffiles" <<'EOF'
/etc/aexfan/config.json
EOF
chmod 0644 "${ROOT}/DEBIAN/conffiles"

cat > "${ROOT}/DEBIAN/postinst" <<'EOF'
#!/bin/sh
set -e

case "$1" in
  configure)
    if ! getent group aexdeck-fan >/dev/null 2>&1; then
      groupadd --system aexdeck-fan || true
    fi

    if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ] && id -- "${SUDO_USER}" >/dev/null 2>&1; then
      if ! id -nG -- "${SUDO_USER}" | tr ' ' '\n' | grep -Fxq "aexdeck-fan"; then
        usermod -aG aexdeck-fan -- "${SUDO_USER}" || true
        echo "Added ${SUDO_USER} to group aexdeck-fan (log out and back in if needed)."
      fi
    fi

    install -d -m 0750 -o root -g aexdeck-fan /etc/aexfan
    install -d -m 0750 -o root -g aexdeck-fan /var/lib/aexfan
    if [ -f /etc/aexfan/config.json ] && [ ! -L /etc/aexfan/config.json ]; then
      chown root:aexdeck-fan /etc/aexfan/config.json
      chmod 0640 /etc/aexfan/config.json
    fi

    if command -v modprobe >/dev/null 2>&1; then
      if ! lsmod 2>/dev/null | grep -q '^ec_sys '; then
        modprobe ec_sys write_support=1 2>/dev/null || true
      fi
    fi

    if command -v udevadm >/dev/null 2>&1; then
      udevadm control --reload-rules || true
      udevadm trigger --subsystem-match=hwmon || true
    fi
    for pwm in /sys/devices/platform/hp-wmi/hwmon/hwmon*/pwm1_enable; do
      if [ -f "$pwm" ]; then
        chgrp aexdeck-fan "$pwm" || true
        chmod 0660 "$pwm" || true
      fi
    done

    if command -v update-desktop-database >/dev/null 2>&1; then
      update-desktop-database -q /usr/share/applications || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
      gtk-update-icon-cache -f -t -q /usr/share/icons/hicolor || true
    fi

    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
      systemctl daemon-reload || true
      systemctl enable --now aexfan.service || true
      systemctl restart aexfan.service || true
    fi

    echo "AEXFan installed. Run 'aexfan doctor' to verify hardware & IPC."
    echo "Optional Top Bar tray: systemctl --user daemon-reload && systemctl --user enable --now aexfan-tray.service"
    ;;
esac
exit 0
EOF

cat > "${ROOT}/DEBIAN/prerm" <<'EOF'
#!/bin/sh
set -e

case "$1" in
  remove|deconfigure)
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
      systemctl disable --now aexfan.service 2>/dev/null || true
    fi
    ;;
esac
exit 0
EOF

cat > "${ROOT}/DEBIAN/postrm" <<'EOF'
#!/bin/sh
set -e

case "$1" in
  remove|purge|upgrade|disappear)
    if [ -d /run/systemd/system ] && command -v systemctl >/dev/null 2>&1; then
      systemctl daemon-reload || true
    fi
    if command -v udevadm >/dev/null 2>&1; then
      udevadm control --reload-rules || true
    fi
    if command -v update-desktop-database >/dev/null 2>&1; then
      update-desktop-database -q /usr/share/applications || true
    fi
    if command -v gtk-update-icon-cache >/dev/null 2>&1; then
      gtk-update-icon-cache -f -t -q /usr/share/icons/hicolor || true
    fi
    ;;
esac

if [ "$1" = "purge" ]; then
  rm -rf /etc/aexfan /var/lib/aexfan
fi
exit 0
EOF

chmod 0755 \
  "${ROOT}/DEBIAN/postinst" \
  "${ROOT}/DEBIAN/prerm" \
  "${ROOT}/DEBIAN/postrm"

sed "s/^Version: .*/Version: ${DEB_VERSION}/" \
  packaging/debian/control > "${ROOT}/DEBIAN/control"
chmod 0644 "${ROOT}/DEBIAN/control"

find "${ROOT}" -type d -exec chmod 0755 {} +
chmod 0750 "${ROOT}/etc/aexfan"

DEB_PATH="dist/aexfan_${DEB_VERSION}_all.deb"
dpkg-deb --root-owner-group --build "${ROOT}" "${DEB_PATH}"
echo "Built package: ${DEB_PATH}"
