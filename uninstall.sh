#!/usr/bin/env bash
# Remove dx8-offload. Keeps your config, logs and archive unless told otherwise.
#   sudo ./uninstall.sh                 remove programs, units, udev rule
#   sudo ./uninstall.sh --purge         ... and also config, state, and /var/log/dx8-offload
#   sudo ./uninstall.sh --purge-archive ... and ALSO delete the log archive (asks to type YES)
set -euo pipefail
D="${DESTDIR:-}"
ARCHIVE="${DX8_ARCHIVE_DIR:-/srv/dx8-logs}"
PURGE=0; PURGE_ARCH=0
for a in "$@"; do case "$a" in --purge) PURGE=1;; --purge-archive) PURGE=1; PURGE_ARCH=1;; *) echo "unknown option $a" >&2; exit 2;; esac; done
if [[ -z "$D" && $EUID -ne 0 ]]; then echo "Run as root: sudo ./uninstall.sh" >&2; exit 1; fi

if [[ -z "$D" ]]; then
  systemctl disable --now dx8-offload-scan.timer dx8-upload.timer dx8-vbus-init.service 2>/dev/null || true
  systemctl stop 'dx8-offload@*.service' dx8-offload-scan.service dx8-upload.service dx8-vbus-init.service 2>/dev/null || true
fi
rm -f "$D"/etc/systemd/system/dx8-offload@.service "$D"/etc/systemd/system/dx8-offload-scan.{service,timer} \
      "$D"/etc/systemd/system/dx8-upload.{service,timer} "$D"/etc/systemd/system/dx8-vbus-init.service \
      "$D"/etc/systemd/system/dx8-offload-scan.timer.d/10-vbus.conf \
      "$D"/etc/systemd/system/dx8-offload-scan.service.d/10-vbus.conf \
      "$D"/etc/udev/rules.d/99-dx8-offload.rules
rmdir "$D"/etc/systemd/system/dx8-offload-scan.timer.d "$D"/etc/systemd/system/dx8-offload-scan.service.d 2>/dev/null || true
rm -f "$D"/usr/local/sbin/dx8-offload "$D"/usr/local/sbin/dx8-upload "$D"/usr/local/sbin/dx8-make-tarball
rm -rf "$D"/usr/local/lib/dx8-offload "$D"/usr/local/share/doc/dx8-offload
if [[ -z "$D" ]]; then systemctl daemon-reload; udevadm control --reload; fi
if [[ $PURGE -eq 1 ]]; then
  rm -rf "$D"/etc/dx8-offload "$D"/var/lib/dx8-offload "$D"/var/log/dx8-offload "$D"/run/dx8-offload
  echo "purged config, state and logs of the tool"
fi
if [[ $PURGE_ARCH -eq 1 ]]; then
  read -r -p "Really delete the log archive $D$ARCHIVE ? Type YES: " ans
  [[ "$ans" == "YES" ]] && rm -rf "${D:?}${ARCHIVE}" && echo "archive deleted" || echo "archive kept"
else
  echo "kept the log archive $ARCHIVE (never touched by uninstall unless --purge-archive)"
fi
echo "dx8-offload removed. The charger's card was never modified."
