#!/usr/bin/env bash
# Offline checks for install-release.sh: checksum gate, upgrade keeps an existing
# config, private-repo 404 hint, and token handling via a curl stand-in.
# No network, no root.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"

fail() {
  printf 'FAIL: %s\n' "$*" >&2
  if [[ -f "$tmp/out.txt" ]]; then
    printf '--- output ---\n' >&2
    cat "$tmp/out.txt" >&2
  fi
  if [[ -f "$tmp/curl.log" ]]; then
    printf '--- curl log ---\n' >&2
    cat "$tmp/curl.log" >&2
  fi
  exit 1
}
ok() { printf 'ok  %s\n' "$*"; }

ver="$(python3 -c 'import re;print(re.search(r"__version__ = \"(.+?)\"", open("lib/dx8offload/__init__.py").read()).group(1))')"
[[ "$ver" == "0.2.0" ]] || fail "expected __version__ 0.2.0, got $ver"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# --- release policy locked in the installer and the workflow --------------------
enables="$(grep -n 'systemctl enable' install.sh || true)"
[[ "$(grep -c 'systemctl enable' install.sh)" == "1" ]] || fail "expected one systemctl enable, got: $enables"
grep -q 'systemctl enable --now dx8-offload-scan.timer' install.sh || fail "scan timer is not enabled"
if grep -E 'systemctl (enable|start).*dx8-upload' install.sh; then
  fail "install.sh enables or starts the uploader"
fi
grep -q 'udevadm control --reload' install.sh || fail "udev is not reloaded"
grep -q 'systemctl daemon-reload' install.sh || fail "systemd is not reloaded"
grep -q 'dx8-offload.conf.new' install.sh || fail "existing config is not preserved as .new"
ok "install.sh reloads udev and systemd, enables only the scan timer, keeps config"

grep -q 'cd dist && sha256sum' build-release.sh || fail "checksum file is not basename-only"
ok "build-release.sh writes a basename checksum"

wf=".github/workflows/release.yml"
grep -q 'tags:' "$wf" && grep -q '"v\*"' "$wf" || fail "workflow is not on v* tags"
grep -q 'contents: write' "$wf" || fail "workflow missing contents: write"
grep -q 'tests/run-tests.sh' "$wf" || fail "workflow does not run tests"
grep -q '__version__' "$wf" || fail "workflow does not compare the tag to __version__"
grep -q 'build-release.sh' "$wf" || fail "workflow does not build the tarball"
grep -q 'sha256sum --strict -c' "$wf" || fail "workflow does not verify the checksum"
grep -q 'dx8-offload-\${ver}.tar.gz' "$wf" || fail "workflow does not attach the tarball"
grep -q 'install-release.sh' "$wf" || fail "workflow does not attach install-release.sh"
grep -q -- '--verify-tag' "$wf" || fail "workflow might create a tag; it must require one"
ok "release workflow builds, verifies, and publishes the three assets"

# The installer must not echo or redirect the token.
if grep -E 'echo .*(GH_TOKEN|GITHUB_TOKEN|\$TOKEN)' install-release.sh; then
  fail "install-release.sh echoes the token"
fi
grep -q 'set -euo pipefail' install-release.sh || fail "install-release.sh missing set -euo pipefail"
grep -q 'sha256sum --strict -c' install-release.sh || fail "install-release.sh does not sha256sum -c before unpack"
grep -q 'application/octet-stream' install-release.sh || fail "private download missing octet-stream"
grep -q 'Authorization: Bearer' install-release.sh || fail "private download missing bearer auth"
ok "install-release.sh verifies the checksum and does not echo the token"

# --- a real-layout tarball of this tree (not git archive; the tree may be dirty) -
tarball="$tmp/dx8-offload-${ver}.tar.gz"
tar -C "$ROOT" -czf "$tarball" \
  --exclude '__pycache__' --exclude '*.pyc' \
  --transform "s,^,dx8-offload-${ver}/," \
  install.sh uninstall.sh README.md lib bin etc systemd tools docs
(cd "$tmp" && sha256sum "dx8-offload-${ver}.tar.gz") > "${tarball}.sha256"
tar -tzf "$tarball" > "$tmp/listing"
grep -qx "dx8-offload-${ver}/install.sh" "$tmp/listing" || fail "tarball layout"
ok "packed a local dx8-offload-${ver}.tar.gz"

cat > "$tmp/release.json" <<EOF
{
  "tag_name": "v${ver}",
  "assets": [
    {"name": "dx8-offload-${ver}.tar.gz", "url": "https://api.github.com/repos/crpearson/dx8-offload/releases/assets/1"},
    {"name": "dx8-offload-${ver}.tar.gz.sha256", "url": "https://api.github.com/repos/crpearson/dx8-offload/releases/assets/2"}
  ]
}
EOF

mkdir -p "$tmp/bin"
cat > "$tmp/bin/curl" <<'SHIM'
#!/usr/bin/env bash
# Stand-in for curl. Speaks just enough of the install-release.sh command line.
set -euo pipefail
out="/dev/null"
write_out=""
url=""
accept=""
auth=""
expect=""
for a in "$@"; do
  if [[ -n "$expect" ]]; then
    case "$expect" in
      o) out="$a" ;;
      w) write_out="$a" ;;
      H)
        case "$a" in
          "Accept: "*) accept="${a#Accept: }" ;;
          "Authorization: "*) auth="${a#Authorization: }" ;;
        esac
        ;;
      url) url="$a" ;;
    esac
    expect=""
    continue
  fi
  case "$a" in
    -o|--output) expect=o ;;
    -w|--write-out) expect=w ;;
    -H|--header) expect=H ;;
    --) expect=url ;;
    http://*|https://*) url="$a" ;;
  esac
done

log="${DX8_TEST_CURL_LOG:?}"
auth_state=absent
if [[ -n "$auth" ]]; then
  if [[ -n "${DX8_TEST_EXPECT_TOKEN:-}" && "$auth" == "Bearer ${DX8_TEST_EXPECT_TOKEN}" ]]; then
    auth_state=match
  else
    auth_state=other
  fi
fi
printf 'url=%s accept=%s auth=%s\n' "$url" "$accept" "$auth_state" >> "$log"

code=200
effective="$url"
mode="${DX8_TEST_CURL_MODE:?}"
write_file() {
  [[ "$out" == "/dev/null" ]] && return 0
  cp "$1" "$out"
}
write_text() {
  [[ "$out" == "/dev/null" ]] && return 0
  printf '%s' "$1" > "$out"
}

case "$mode" in
  404)
    code=404
    write_text "not found"
    ;;
  public-ok)
    if [[ -n "$auth" ]]; then
      echo "public mode must not send Authorization" >> "$log"
      code=500
    elif [[ "$url" == */releases/latest ]]; then
      effective="https://github.com/${DX8_TEST_REPO}/releases/tag/v${DX8_TEST_VER}"
      write_text ""
    elif [[ "$url" == */dx8-offload-"${DX8_TEST_VER}".tar.gz ]]; then
      write_file "$DX8_TEST_TARBALL"
    elif [[ "$url" == */dx8-offload-"${DX8_TEST_VER}".tar.gz.sha256 ]]; then
      write_file "$DX8_TEST_SHA"
    else
      code=404
      write_text "not found"
    fi
    ;;
  private-ok)
    if [[ "$auth" != "Bearer ${DX8_TEST_EXPECT_TOKEN}" ]]; then
      code=401
      write_text "unauthorized"
    elif [[ "$url" == *"/releases/latest" || "$url" == *"/releases/tags/v${DX8_TEST_VER}" ]]; then
      [[ "$accept" == "application/vnd.github+json" ]] || echo "bad accept for metadata: [$accept]" >> "$log"
      write_file "$DX8_TEST_RELEASE_JSON"
    elif [[ "$url" == *"/releases/assets/1" ]]; then
      [[ "$accept" == "application/octet-stream" ]] || echo "bad accept for tarball: [$accept]" >> "$log"
      write_file "$DX8_TEST_TARBALL"
    elif [[ "$url" == *"/releases/assets/2" ]]; then
      [[ "$accept" == "application/octet-stream" ]] || echo "bad accept for checksum: [$accept]" >> "$log"
      write_file "$DX8_TEST_SHA"
    else
      code=404
      write_text "not found"
    fi
    ;;
  *)
    echo "curl shim: unexpected mode $mode" >&2
    exit 1
    ;;
esac

if [[ -n "$write_out" ]]; then
  local_fmt="$write_out"
  local_fmt=${local_fmt//'%{http_code}'/$code}
  local_fmt=${local_fmt//'%{url_effective}'/$effective}
  printf '%s' "$local_fmt"
fi
exit 0
SHIM
chmod +x "$tmp/bin/curl"

TOKEN="sentineltoken-DO-NOT-PRINT"
: > "$tmp/out.txt"
: > "$tmp/curl.log"

# Run install-release.sh with a clean token environment. Extra KEY=VAL pairs
# are exported inside the child only. The sentinel token must not show up in output.
run_installer() {
  local mode="$1"
  shift
  : > "$tmp/curl.log"
  : > "$tmp/out.txt"
  set +e
  (
    unset GH_TOKEN GITHUB_TOKEN
    export PATH="$tmp/bin:${PATH}"
    export DX8_TEST_CURL_LOG="$tmp/curl.log"
    export DX8_TEST_CURL_MODE="$mode"
    export DX8_TEST_REPO="crpearson/dx8-offload"
    export DX8_TEST_VER="$ver"
    export DX8_TEST_TARBALL="$tarball"
    export DX8_TEST_SHA="${tarball}.sha256"
    export DX8_TEST_RELEASE_JSON="$tmp/release.json"
    export DX8_TEST_EXPECT_TOKEN="$TOKEN"
    while [[ $# -gt 0 && "$1" == *=* ]]; do
      export "$1"
      shift
    done
    bash "$ROOT/install-release.sh" "$@"
  ) >"$tmp/out.txt" 2>&1
  rc=$?
  set -e
}

assert_no_token() {
  if grep -F "$TOKEN" "$tmp/out.txt" "$tmp/curl.log" >/dev/null 2>&1; then
    fail "token leaked into output or the curl log"
  fi
  if [[ -n "${1:-}" && -d "$1" ]]; then
    if grep -R -F "$TOKEN" "$1" >/dev/null 2>&1; then
      fail "token written under $1"
    fi
  fi
}

# public 404, pinned version: download() prints the private-repo hint
run_installer 404 DX8_VERSION="v${ver}" --check-only
[[ "$rc" -ne 0 ]] || fail "public 404 should fail"
grep -q 'GitHub returned 404' "$tmp/out.txt" || fail "missing 404 line"
grep -q 'is private' "$tmp/out.txt" || fail "missing private hint"
grep -q 'GH_TOKEN' "$tmp/out.txt" || fail "missing GH_TOKEN hint"
grep -q 'Contents: Read-only' "$tmp/out.txt" || fail "missing token scope hint"
grep -q "https://github.com/crpearson/dx8-offload/releases/download/v${ver}/dx8-offload-${ver}.tar.gz" "$tmp/curl.log" \
  || fail "public path did not use the release download URL"
assert_no_token
ok "public 404 tells you the repo is private and a GH_TOKEN is required"

# public 404 on /releases/latest uses the redirect lookup, not the API
run_installer 404 --check-only
[[ "$rc" -ne 0 ]] || fail "latest 404 should fail"
grep -q 'releases/latest' "$tmp/curl.log" || fail "latest lookup did not hit /releases/latest"
grep -q 'api.github.com' "$tmp/curl.log" && fail "no-token path must not call the API"
grep -q 'Contents: Read-only' "$tmp/out.txt" || fail "latest 404 missing hint"
ok "public latest 404 uses github.com and prints the hint"

# public success: checksum checked, nothing installed
run_installer public-ok --check-only
[[ "$rc" -eq 0 ]] || fail "public --check-only failed"
grep -q "checksum ok: dx8-offload-${ver}.tar.gz" "$tmp/out.txt" || fail "missing checksum ok"
grep -q "Downloading dx8-offload ${ver} from crpearson/dx8-offload" "$tmp/out.txt" \
  || fail "did not resolve the latest tag to ${ver}"
grep -q "url=https://github.com/crpearson/dx8-offload/releases/download/v${ver}/dx8-offload-${ver}.tar.gz accept=" "$tmp/curl.log" \
  || fail "did not download the public tarball URL"
grep -q 'auth=match' "$tmp/curl.log" && fail "public download sent a token"
grep -q 'auth=other' "$tmp/curl.log" && fail "public download sent an unexpected Authorization header"
assert_no_token
ok "public latest download verifies the checksum and sends no token"

# private success via GH_TOKEN, including a pinned tag
run_installer private-ok GH_TOKEN="$TOKEN" DX8_VERSION="v${ver}" --check-only
[[ "$rc" -eq 0 ]] || fail "private --check-only failed"
grep -q "api.github.com/repos/crpearson/dx8-offload/releases/tags/v${ver}" "$tmp/curl.log" \
  || fail "token path did not read the tag API"
grep -q 'accept=application/vnd.github+json auth=match' "$tmp/curl.log" || fail "metadata request was not authenticated JSON"
grep -q 'releases/assets/1 accept=application/octet-stream auth=match' "$tmp/curl.log" || fail "tarball asset was not octet-stream"
grep -q 'releases/assets/2 accept=application/octet-stream auth=match' "$tmp/curl.log" || fail "checksum asset was not octet-stream"
grep -q "checksum ok: dx8-offload-${ver}.tar.gz" "$tmp/out.txt" || fail "private checksum did not pass"
assert_no_token
ok "private tag download uses the asset API and does not print the token"

# GITHUB_TOKEN is accepted when GH_TOKEN is unset
run_installer private-ok GITHUB_TOKEN="$TOKEN" --check-only
[[ "$rc" -eq 0 ]] || fail "GITHUB_TOKEN was not accepted"
grep -q '/releases/latest accept=application/vnd.github+json auth=match' "$tmp/curl.log" \
  || fail "GITHUB_TOKEN did not authenticate /releases/latest"
assert_no_token
ok "GITHUB_TOKEN is used when GH_TOKEN is unset"

# bad checksum aborts before install.sh runs
bad="$tmp/bad"
mkdir -p "$bad"
cp "$tarball" "$bad/dx8-offload-${ver}.tar.gz"
printf '0000000000000000000000000000000000000000000000000000000000000000  dx8-offload-%s.tar.gz\n' "$ver" \
  > "$bad/dx8-offload-${ver}.tar.gz.sha256"
dest_bad="$tmp/dest-bad"
mkdir -p "$dest_bad"
run_installer unused \
  DX8_LOCAL_TARBALL="$bad/dx8-offload-${ver}.tar.gz" \
  DESTDIR="$dest_bad"
[[ "$rc" -ne 0 ]] || fail "bad checksum should fail"
grep -q 'checksum mismatch' "$tmp/out.txt" || fail "missing checksum mismatch"
grep -q 'checksum ok' "$tmp/out.txt" && fail "bad checksum reported ok"
[[ ! -e "$dest_bad/usr/local/sbin/dx8-offload" ]] || fail "install.sh ran after a bad checksum"
ok "checksum mismatch aborts before unpacking or installing"

# --check-only with a good local tarball does not install
dest_check="$tmp/dest-check"
mkdir -p "$dest_check"
run_installer unused \
  DX8_LOCAL_TARBALL="$tarball" \
  DESTDIR="$dest_check" \
  --check-only
[[ "$rc" -eq 0 ]] || fail "local --check-only failed"
grep -q "checksum ok: dx8-offload-${ver}.tar.gz" "$tmp/out.txt" || fail "local check did not pass"
[[ ! -e "$dest_check/usr/local/sbin/dx8-offload" ]] || fail "--check-only installed files"
[[ ! -s "$tmp/curl.log" ]] || fail "local tarball should not call curl"
ok "--check-only verifies a local tarball and does not install"

# Upgrade of an already-configured tree: conf, archive, uploader left alone.
dest="$tmp/dest"
mkdir -p "$dest/etc/dx8-offload" "$dest/srv/dx8-logs/2604012839"
marker="kept-by-upgrade-lipologger"
cp "$ROOT/etc/dx8-offload.conf" "$dest/etc/dx8-offload/dx8-offload.conf"
printf '\n# %s\n' "$marker" >> "$dest/etc/dx8-offload/dx8-offload.conf"
cp "$dest/etc/dx8-offload/dx8-offload.conf" "$tmp/conf-before"
printf 'keep\n' > "$dest/srv/dx8-logs/2604012839/keep.txt"
run_installer unused DX8_LOCAL_TARBALL="$tarball" DESTDIR="$dest"
[[ "$rc" -eq 0 ]] || fail "upgrade install failed"
cmp -s "$tmp/conf-before" "$dest/etc/dx8-offload/dx8-offload.conf" || fail "upgrade replaced dx8-offload.conf"
cmp -s "$ROOT/etc/dx8-offload.conf" "$dest/etc/dx8-offload/dx8-offload.conf.new" || fail "conf.new is not the new defaults"
grep -q "$marker" "$dest/etc/dx8-offload/dx8-offload.conf" || fail "marker missing after upgrade"
! grep -q "$marker" "$dest/etc/dx8-offload/dx8-offload.conf.new" || fail "marker leaked into conf.new"
cmp -s "$dest/srv/dx8-logs/2604012839/keep.txt" <(printf 'keep\n') || fail "archive file was modified"
[[ -f "$dest/etc/systemd/system/dx8-offload-scan.timer" ]] || fail "scan timer unit missing"
[[ -f "$dest/etc/systemd/system/dx8-upload.timer" ]] || fail "upload unit file missing (it is installed, not enabled)"
[[ ! -e "$dest/etc/systemd/system/timers.target.wants/dx8-upload.timer" ]] || fail "upload timer was enabled"
[[ ! -e "$dest/etc/systemd/system/timers.target.wants/dx8-offload-scan.timer" ]] \
  || fail "DESTDIR install must not call systemctl (no wants symlink)"
[[ ! -e "$dest/etc/dx8-offload/upload.env" ]] || fail "upload.env was created"
[[ "$("$dest/usr/local/sbin/dx8-offload" --version)" == "dx8-offload ${ver}" ]] || fail "installed --version"
grep -q "dx8-offload ${ver}" "$tmp/out.txt" || fail "install.sh did not print the version"
grep -q 'were not enabled or started' "$tmp/out.txt" || fail "install did not say the uploader stayed off"
# second run is still an upgrade, not a reset
run_installer unused DX8_LOCAL_TARBALL="$tarball" DESTDIR="$dest"
[[ "$rc" -eq 0 ]] || fail "second upgrade failed"
cmp -s "$tmp/conf-before" "$dest/etc/dx8-offload/dx8-offload.conf" || fail "second upgrade replaced the config"
cmp -s "$dest/srv/dx8-logs/2604012839/keep.txt" <(printf 'keep\n') || fail "second upgrade touched the archive"
assert_no_token "$dest"
ok "upgrade keeps dx8-offload.conf and the archive, writes conf.new, leaves the uploader off"

# help
run_installer unused --help
[[ "$rc" -eq 0 ]] || fail "--help failed"
grep -q 'GH_TOKEN' "$tmp/out.txt" || fail "--help should mention GH_TOKEN"
ok "install-release.sh --help"

printf 'release installer checks passed\n'
