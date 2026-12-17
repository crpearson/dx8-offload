#!/usr/bin/env bash
# Run the whole harness: unit/integration tests, packaging checks. No root, no hardware, no network needed.
set -uo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-python3}"
fail=0
echo "### python: $($PY --version 2>&1)"
echo "### 1. unit + integration tests (fake card, fake S3)"
$PY -W error::ResourceWarning -m unittest discover -s tests -v 2>&1 | tail -45 || fail=1
[[ ${PIPESTATUS[0]} -eq 0 ]] || fail=1

echo "### 2. shell syntax"
for f in install.sh uninstall.sh install-release.sh build-release.sh tests/run-tests.sh tests/test_install_release.sh tests/shims/*; do
  bash -n "$f" && echo "ok  $f" || { echo "BAD $f"; fail=1; }
done

echo "### 3. install into a staging root, check, uninstall"
S="$(mktemp -d)"
if DESTDIR="$S" ./install.sh >/dev/null 2>&1; then
  for p in usr/local/sbin/dx8-offload usr/local/sbin/dx8-upload usr/local/lib/dx8-offload/dx8offload/copier.py \
           etc/dx8-offload/dx8-offload.conf etc/dx8-offload/upload.env.example etc/udev/rules.d/99-dx8-offload.rules \
           etc/systemd/system/dx8-offload@.service etc/systemd/system/dx8-upload.timer srv/dx8-logs; do
    [[ -e "$S/$p" ]] && echo "ok  $p" || { echo "MISSING $p"; fail=1; }
  done
  [[ "$(stat -c %a "$S/etc/dx8-offload/upload.env.example")" == 600 ]] && echo "ok  upload.env.example is 0600" || { echo "BAD perms"; fail=1; }
  [[ ! -e "$S/etc/dx8-offload/upload.env" ]] && echo "ok  no upload.env created (upload stays off)" || fail=1
  ver="$(python3 -c 'import re;print(re.search(r"__version__ = \"(.+?)\"", open("lib/dx8offload/__init__.py").read()).group(1))')"
  [[ "$("$S/usr/local/sbin/dx8-offload" --version)" == "dx8-offload $ver" ]] && echo "ok  staged dx8-offload --version" || { echo "BAD staged version"; fail=1; }
  printf '\n# hand-edited\n' >> "$S/etc/dx8-offload/dx8-offload.conf"
  re="$(DESTDIR="$S" ./install.sh 2>&1)" || { echo "BAD reinstall"; fail=1; }
  grep -q hand-edited "$S/etc/dx8-offload/dx8-offload.conf" && echo "ok  re-install keeps edited config" || { echo "BAD: config overwritten"; fail=1; }
  [[ -f "$S/etc/dx8-offload/dx8-offload.conf.new" ]] && ! grep -q hand-edited "$S/etc/dx8-offload/dx8-offload.conf.new" \
    && echo "ok  new defaults written to dx8-offload.conf.new" || { echo "BAD conf.new"; fail=1; }
  grep -q "dx8-offload $ver" <<<"$re" && echo "ok  install.sh prints installed version" || { echo "BAD version line"; fail=1; }
  ! grep -q 'systemctl enable --now dx8-upload' install.sh && echo "ok  install.sh does not enable dx8-upload" || { echo "BAD upload enable"; fail=1; }
  mkdir -p "$S/srv/dx8-logs/123"; echo x > "$S/srv/dx8-logs/123/keep.txt"
  DESTDIR="$S" ./uninstall.sh >/dev/null 2>&1
  [[ ! -e "$S/usr/local/sbin/dx8-offload" && ! -e "$S/etc/udev/rules.d/99-dx8-offload.rules" ]] && echo "ok  uninstall removed program, units, rule" || { echo "BAD uninstall"; fail=1; }
  [[ -e "$S/srv/dx8-logs/123/keep.txt" && -e "$S/etc/dx8-offload/dx8-offload.conf" ]] && echo "ok  uninstall kept archive and config" || { echo "BAD: uninstall deleted data"; fail=1; }
else
  echo "install into staging root FAILED"; fail=1
fi
rm -rf "$S"

echo "### 4. systemd unit syntax (only if systemd-analyze can run unprivileged here)"
if command -v systemd-analyze >/dev/null; then
  out="$(systemd-analyze verify --man=no systemd/dx8-offload-scan.service systemd/dx8-upload.service systemd/dx8-offload-scan.timer systemd/dx8-upload.timer 2>&1)"
  if echo "$out" | grep -q "Permission denied"; then echo "skipped (systemd-analyze needs /run/systemd): units NOT verified by systemd here"
  elif [[ -z "$out" ]]; then echo "ok  units verified"; else echo "$out" | head; fi
fi
echo "### 5. release installer (offline)"
bash tests/test_install_release.sh || fail=1
echo
[[ $fail -eq 0 ]] && echo "ALL CHECKS PASSED" || echo "SOME CHECKS FAILED"
exit $fail
