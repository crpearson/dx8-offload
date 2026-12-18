#!/usr/bin/env bash
# Install dx8-offload on Raspberry Pi OS (Bookworm). Run from the unpacked release:  sudo ./install.sh
# Safe to re-run (keeps your config). DESTDIR=/some/dir installs into a staging root (no systemctl/udevadm).
set -euo pipefail

export PATH="$PATH:/usr/sbin:/sbin"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
D="${DESTDIR:-}"
LIB="$D/usr/local/lib/dx8-offload"
SBIN="$D/usr/local/sbin"
DOC="$D/usr/local/share/doc/dx8-offload"
CONF="$D/etc/dx8-offload"
UNITS="$D/etc/systemd/system"
ARCHIVE="${DX8_ARCHIVE_DIR:-/srv/dx8-logs}"

say() { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mWARNING:\033[0m %s\n' "$*" >&2; }

if [[ -z "$D" && $EUID -ne 0 ]]; then
  echo "Run as root:  sudo ./install.sh" >&2; exit 1
fi
command -v python3 >/dev/null || { echo "python3 is required (Raspberry Pi OS has it)" >&2; exit 1; }
python3 - <<'PY' || { echo "python3 >= 3.9 required" >&2; exit 1; }
import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)
PY
for c in mount umount blockdev; do
  command -v "$c" >/dev/null || { echo "missing command: $c (package util-linux)" >&2; exit 1; }
done
if [[ -z "$D" ]]; then
  command -v udevadm >/dev/null && command -v systemctl >/dev/null || { echo "systemd/udev required" >&2; exit 1; }
fi

say "Installing programs to $LIB and $SBIN"
install -d -m 755 "$LIB" "$SBIN" "$DOC" "$CONF" "$UNITS"
rm -rf "$LIB/dx8offload"
cp -r "$SRC/lib/dx8offload" "$LIB/dx8offload"
find "$LIB/dx8offload" -name __pycache__ -prune -exec rm -rf {} +
chmod -R go-w,a+rX "$LIB"
for b in dx8-offload dx8-upload dx8-make-tarball; do install -m 755 "$SRC/bin/$b" "$SBIN/$b"; done
install -m 755 "$SRC/tools/dx8-pull" "$DOC/dx8-pull"   # reference puller, runs elsewhere (see README)
install -m 644 "$SRC/README.md" "$DOC/README.md"
cp -r "$SRC/docs" "$DOC/"

say "Config in $CONF (existing config is kept)"
if [[ -e "$CONF/dx8-offload.conf" ]]; then
  install -m 644 "$SRC/etc/dx8-offload.conf" "$CONF/dx8-offload.conf.new"
  echo "    kept existing dx8-offload.conf (new defaults saved as dx8-offload.conf.new)"
else
  install -m 644 "$SRC/etc/dx8-offload.conf" "$CONF/dx8-offload.conf"
fi
install -m 600 "$SRC/etc/upload.env.example" "$CONF/upload.env.example"

say "Creating data directories"
install -d -m 755 "$D$ARCHIVE" "$D/var/lib/dx8-offload" "$D/var/log/dx8-offload"

say "systemd units"
for u in dx8-offload@.service dx8-offload-scan.service dx8-offload-scan.timer dx8-upload.service dx8-upload.timer; do
  install -m 644 "$SRC/systemd/$u" "$UNITS/$u"
done

say "udev rule (generated from the config; also tells desktop automounters to ignore USB drives)"
if [[ -n "$D" ]]; then
  install -d -m 755 "$D/etc/udev/rules.d"
  PYTHONPATH="$LIB" "$SBIN/dx8-offload" -c "$CONF/dx8-offload.conf" regen-udev --no-reload --path "$D/etc/udev/rules.d/99-dx8-offload.rules"
else
  "$SBIN/dx8-offload" regen-udev
  udevadm control --reload
  systemctl daemon-reload
  # Keep the fallback scan timer enabled across upgrades.
  # Never enable or start dx8-upload.timer or dx8-upload.service. A disabled uploader
  # stays disabled; one the operator already enabled is left as they set it.
  systemctl enable --now dx8-offload-scan.timer
fi

say "Checking for things that could touch the charger's card"
if [[ -z "$D" ]]; then
  for pkg in udisks2 usbmount udevil pmount autofs; do
    if dpkg -s "$pkg" >/dev/null 2>&1; then
      warn "$pkg is installed. Our udev rule sets UDISKS_IGNORE for USB drives, but for usbmount/udevil/autofs please remove it:  sudo apt purge $pkg"
    fi
  done
  if grep -Eqi 'usb|dx8|/dev/sd' /etc/fstab 2>/dev/null; then
    warn "/etc/fstab mentions USB/sd devices. Remove any entry for the charger: fstab entries get fsck'd at boot."
  fi
fi

INSTALLED_VERSION="$("$SBIN/dx8-offload" --version)"

cat <<MSG

Installed. Next steps (nothing has been copied yet):
  1. Plug the idle DX8 (USB PD Off, Communication On) into the Pi, then:   sudo dx8-offload discover
  2. Put the vendor:product, filesystem, log folder and the DX8-1/DX8-2 serials in
       /etc/dx8-offload/dx8-offload.conf        then:   sudo dx8-offload regen-udev
  3. Watch it work:   journalctl -u 'dx8-offload@*' -f      and      tail -f /var/log/dx8-offload/dx8-offload.log
Logs are archived under $ARCHIVE/<serial>/ . Upload to the internet is OFF; see README.
dx8-upload.timer and dx8-upload.service were not enabled or started.

${INSTALLED_VERSION}
MSG
