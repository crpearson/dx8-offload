#!/usr/bin/env bash
# Build dist/dx8-offload-<version>.tar.gz from the committed tree (git archive), deterministic, and print its sha256.
set -euo pipefail
cd "$(dirname "$0")"
V="$(python3 -c 'import re;print(re.search(r"__version__ = \"(.+?)\"", open("lib/dx8offload/__init__.py").read()).group(1))')"
git diff --quiet && git diff --cached --quiet || { echo "commit your changes first" >&2; exit 1; }
mkdir -p dist
name="dx8-offload-$V.tar.gz"
OUT="dist/$name"
git archive --format=tar --prefix="dx8-offload-$V/" HEAD | gzip -n -9 > "$OUT"
# Basename only, so `sha256sum -c dx8-offload-<version>.tar.gz.sha256` works in the
# directory the release was downloaded into (install-release.sh and a manual check).
(cd dist && sha256sum "$name") | tee "$OUT.sha256"
