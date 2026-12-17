#!/usr/bin/env bash
# Download a dx8-offload GitHub Release, verify its sha256, and run install.sh.
# The same command is a fresh install or an upgrade. install.sh keeps an existing
# /etc/dx8-offload/dx8-offload.conf and does not enable or start the uploader.
#
#   DX8_VERSION   latest (default), or v0.2.0, or 0.2.0
#   DX8_REPO      owner/name (default crpearson/dx8-offload)
#   GH_TOKEN      fine-grained PAT with Contents: Read-only (or GITHUB_TOKEN)
#   DESTDIR       passed through to install.sh (staging root; no systemctl)
#   DX8_LOCAL_TARBALL
#                 skip the network: use this dx8-offload-X.Y.Z.tar.gz and the
#                 checksum beside it (path + .sha256, or DX8_LOCAL_SHA256)
#
#   --check-only  verify the checksum and stop
#   --version VER --repo OWNER/NAME --destdir PATH
#
# The token is sent only as an Authorization header. It is not written to disk
# and this script does not echo it.
set -euo pipefail

# xtrace would print the Authorization header.
case "$-" in
  *x*) set +x ;;
esac

DX8_VERSION="${DX8_VERSION:-latest}"
DX8_REPO="${DX8_REPO:-crpearson/dx8-offload}"
CHECK_ONLY=0

usage() {
  cat <<'EOF'
Usage: install-release.sh [--check-only] [--version VER] [--repo OWNER/NAME] [--destdir PATH]

Downloads dx8-offload-<version>.tar.gz and its .sha256 from GitHub Releases,
checks sha256sum, unpacks in a temp directory, and runs install.sh.

  DX8_VERSION=latest|vX.Y.Z|X.Y.Z    default: latest
  DX8_REPO=owner/name                default: crpearson/dx8-offload
  GH_TOKEN or GITHUB_TOKEN           required when the repository is private
  DESTDIR=/staging/root              install.sh staging root (no systemctl)

A private repository returns 404 until GH_TOKEN is a fine-grained personal
access token with Contents: Read-only. The token is not saved or printed.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check-only) CHECK_ONLY=1; shift ;;
    --version)
      [[ $# -ge 2 ]] || { echo "missing value for --version" >&2; exit 2; }
      DX8_VERSION="$2"; shift 2 ;;
    --version=*) DX8_VERSION="${1#*=}"; shift ;;
    --repo)
      [[ $# -ge 2 ]] || { echo "missing value for --repo" >&2; exit 2; }
      DX8_REPO="$2"; shift 2 ;;
    --repo=*) DX8_REPO="${1#*=}"; shift ;;
    --destdir)
      [[ $# -ge 2 ]] || { echo "missing value for --destdir" >&2; exit 2; }
      DESTDIR="$2"; export DESTDIR; shift 2 ;;
    --destdir=*) DESTDIR="${1#*=}"; export DESTDIR; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

# Prefer GH_TOKEN so an ambient GITHUB_TOKEN (CI) can be overridden.
TOKEN="${GH_TOKEN:-${GITHUB_TOKEN:-}}"

die() { printf '%s\n' "$*" >&2; exit 1; }

normalize_version() {
  local v="$1"
  if [[ "$v" == "latest" ]]; then
    printf '%s\n' latest
  else
    printf '%s\n' "${v#v}"
  fi
}

private_hint() {
  cat >&2 <<EOF
GitHub returned 404 for:
  $1
If ${DX8_REPO} is private, set GH_TOKEN (or GITHUB_TOKEN) to a fine-grained
personal access token with Contents: Read-only, then re-run.
A public repository with no such release returns the same 404.
EOF
}

# Download URL to DEST. Extra arguments are curl options (headers). On 404, print
# the private-repo hint and exit. The body is the file; the status is stdout.
download() {
  local url="$1" dest="$2" code
  shift 2
  code="$(curl -q -sS -L -o "$dest" -w '%{http_code}' "$@" -- "$url")" || {
    rm -f "$dest"
    die "download failed: $url"
  }
  if [[ "$code" == "404" ]]; then
    rm -f "$dest"
    private_hint "$url"
    exit 1
  fi
  if [[ "$code" == "401" || "$code" == "403" ]]; then
    rm -f "$dest"
    die "GitHub refused the request (HTTP ${code}). If the repository is private, set GH_TOKEN to a fine-grained PAT with Contents: Read-only. The token was not saved."
  fi
  if [[ "$code" != "200" ]]; then
    rm -f "$dest"
    die "download failed (HTTP ${code}): $url"
  fi
}

resolve_latest_version() {
  local line code url tag
  line="$(curl -q -sS -L -o /dev/null -w '%{http_code} %{url_effective}' -- "https://github.com/${DX8_REPO}/releases/latest")" \
    || die "could not reach GitHub to read the latest release"
  code="${line%% *}"
  url="${line#* }"
  if [[ "$code" == "404" ]]; then
    private_hint "https://github.com/${DX8_REPO}/releases/latest"
    exit 1
  fi
  if [[ "$code" != "200" ]]; then
    die "could not read the latest release (HTTP ${code})"
  fi
  tag="${url%%\?*}"
  tag="${tag%/}"
  tag="${tag##*/}"
  [[ "$tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "unexpected latest release URL: ${url}"
  printf '%s\n' "${tag#v}"
}

fetch_public() {
  local ver="$1" base
  base="https://github.com/${DX8_REPO}/releases/download/v${ver}"
  asset_tar="$workdir/dx8-offload-${ver}.tar.gz"
  asset_sum="$workdir/dx8-offload-${ver}.tar.gz.sha256"
  printf 'Downloading dx8-offload %s from %s\n' "$ver" "$DX8_REPO"
  download "${base}/dx8-offload-${ver}.tar.gz" "$asset_tar"
  download "${base}/dx8-offload-${ver}.tar.gz.sha256" "$asset_sum"
}

fetch_private() {
  local want="$1" meta_url
  if [[ "$want" == "latest" ]]; then
    meta_url="https://api.github.com/repos/${DX8_REPO}/releases/latest"
    printf 'Downloading the latest dx8-offload release from %s (authenticated)\n' "$DX8_REPO"
  else
    meta_url="https://api.github.com/repos/${DX8_REPO}/releases/tags/v${want}"
    printf 'Downloading dx8-offload %s from %s (authenticated)\n' "$want" "$DX8_REPO"
  fi
  command -v python3 >/dev/null || die "python3 is required to read GitHub release JSON"
  download "$meta_url" "$workdir/release.json" \
    -H "Accept: application/vnd.github+json" \
    -H "Authorization: Bearer ${TOKEN}" \
    -H "X-GitHub-Api-Version: 2022-11-28"

  local parsed=() line tar_url sha_url
  while IFS= read -r line; do
    parsed+=("$line")
  done < <(python3 - "$workdir/release.json" <<'PY'
import json, sys
rel = json.load(open(sys.argv[1], encoding="utf-8"))
tag = rel.get("tag_name") or ""
if len(tag) < 2 or not tag.startswith("v"):
    sys.stderr.write("release JSON has no vX.Y.Z tag_name\n")
    sys.exit(1)
ver = tag[1:]
assets = {}
for item in rel.get("assets") or []:
    name, url = item.get("name"), item.get("url")
    if name and url:
        assets[name] = url
tar = "dx8-offload-%s.tar.gz" % ver
sha = tar + ".sha256"
if tar not in assets or sha not in assets:
    sys.stderr.write("release %s is missing %s or %s\n" % (tag, tar, sha))
    sys.exit(1)
print(ver)
print(assets[tar])
print(assets[sha])
PY
)
  [[ "${#parsed[@]}" -eq 3 ]] || die "could not parse the GitHub release"
  ver="${parsed[0]}"
  tar_url="${parsed[1]}"
  sha_url="${parsed[2]}"
  [[ "$ver" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "release tag is not vX.Y.Z"
  if [[ "$want" != "latest" && "$ver" != "$want" ]]; then
    die "release tag v${ver} does not match requested version ${want}"
  fi
  asset_tar="$workdir/dx8-offload-${ver}.tar.gz"
  asset_sum="$workdir/dx8-offload-${ver}.tar.gz.sha256"
  download "$tar_url" "$asset_tar" \
    -H "Accept: application/octet-stream" \
    -H "Authorization: Bearer ${TOKEN}"
  download "$sha_url" "$asset_sum" \
    -H "Accept: application/octet-stream" \
    -H "Authorization: Bearer ${TOKEN}"
}

use_local_tarball() {
  local base sumfile
  [[ -f "$DX8_LOCAL_TARBALL" ]] || die "DX8_LOCAL_TARBALL not found"
  base="$(basename "$DX8_LOCAL_TARBALL")"
  [[ "$base" =~ ^dx8-offload-([0-9]+\.[0-9]+\.[0-9]+)\.tar\.gz$ ]] \
    || die "DX8_LOCAL_TARBALL must be named dx8-offload-X.Y.Z.tar.gz"
  ver="${BASH_REMATCH[1]}"
  local want
  want="$(normalize_version "$DX8_VERSION")"
  if [[ "$want" != "latest" && "$want" != "$ver" ]]; then
    die "DX8_LOCAL_TARBALL is ${ver} but DX8_VERSION is ${DX8_VERSION}"
  fi
  sumfile="${DX8_LOCAL_SHA256:-${DX8_LOCAL_TARBALL}.sha256}"
  [[ -f "$sumfile" ]] || die "checksum file not found: ${sumfile}"
  asset_tar="$workdir/$base"
  asset_sum="$workdir/${base}.sha256"
  cp "$DX8_LOCAL_TARBALL" "$asset_tar"
  cp "$sumfile" "$asset_sum"
  printf 'Using local tarball dx8-offload %s\n' "$ver"
}

want_ver="$(normalize_version "$DX8_VERSION")"
if [[ "$want_ver" != "latest" && ! "$want_ver" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  die "DX8_VERSION must be latest or X.Y.Z (optional leading v)"
fi

command -v sha256sum >/dev/null || die "sha256sum is required"
command -v tar >/dev/null || die "tar is required"

workdir="$(mktemp -d)"
trap '[[ -n "${workdir:-}" ]] && rm -rf "$workdir"' EXIT

asset_tar=""
asset_sum=""
ver=""

if [[ -n "${DX8_LOCAL_TARBALL:-}" ]]; then
  use_local_tarball
else
  [[ "$DX8_REPO" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] \
    || die "DX8_REPO must look like owner/name"
  command -v curl >/dev/null || die "curl is required"
  if [[ -n "$TOKEN" ]]; then
    fetch_private "$want_ver"
  else
    if [[ "$want_ver" == "latest" ]]; then
      ver="$(resolve_latest_version)"
    else
      ver="$want_ver"
    fi
    fetch_public "$ver"
  fi
fi

[[ -s "$asset_tar" && -s "$asset_sum" ]] || die "release asset is missing or empty"

# Check the checksum before unpacking or running install.sh. The .sha256 file
# must name the tarball basename (the form build-release.sh writes).
(
  cd "$workdir"
  sha256sum --strict -c "$(basename "$asset_sum")"
) || die "checksum mismatch for $(basename "$asset_tar"); not unpacking"

printf 'checksum ok: dx8-offload-%s.tar.gz\n' "$ver"

if [[ "$CHECK_ONLY" -eq 1 ]]; then
  exit 0
fi

tar -xzf "$asset_tar" -C "$workdir"
src="$workdir/dx8-offload-${ver}"
[[ -f "$src/install.sh" ]] || die "tarball is missing dx8-offload-${ver}/install.sh"

# DESTDIR installs do not need root, and sudo would drop DESTDIR. A real install
# runs ./install.sh as root, or under sudo when we are not root.
if [[ "$EUID" -eq 0 ]]; then
  (cd "$src" && ./install.sh)
elif [[ -n "${DESTDIR:-}" ]]; then
  (cd "$src" && ./install.sh)
else
  (cd "$src" && sudo ./install.sh)
fi
