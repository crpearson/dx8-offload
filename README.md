# dx8-offload: copy iCharger DX8 charge logs off the charger over USB

Status: **v0.3.0, built and tested on a simulated card only. Not yet run against a real DX8 or a Pi.**
Treat the first real-hardware run as a bench test: confirm USB IDs, serials, and that the charger stays idle while the
drive is mounted read-only.

A Raspberry Pi 4 sits next to the chargers. When a DX8 is idle (USB PD Off, Communication On) it shows up as a
USB drive. The Pi mounts it **read-only**, copies new `LiPo[Storage_NNN_CHx].txt` logs (and other `*.txt` logs) into a
local archive, verifies them with sha256, unmounts, and optionally pushes them to object storage. No more microSD pulling.

## Quickstart

A Raspberry Pi and one or more Junsi iCharger DX8s can go from a fresh install to local offload like this.

1. **Configure each DX8.** On the charger: `SYSTEM MENU → 5. USB PD → 1. USB PD Off, Communication On`.
   DX8 firmware V1.17 can hang USB enumeration if the charger is already plugged in when a Raspberry Pi 4 boots.
   Optional Pi 4 `uhubctl` VBUS gating (step 4) covers that case; it is off by default.

2. **Install the latest release** (no GitHub token needed):

```bash
curl -fsSL https://github.com/crpearson/dx8-offload/releases/latest/download/install-release.sh | bash
```

3. **Verify.** Run `sudo dx8-offload status`, then look in `/srv/dx8-logs/<SERIAL>/` for copied logs.
   Use `sudo dx8-offload discover` to confirm USB IDs and serials, or to fill in friendly names under `[chargers]`
   in `/etc/dx8-offload/dx8-offload.conf`.

4. **Optional next steps.**
   - S3/R2 upload: copy and edit `/etc/dx8-offload/upload.env` (see [Turning on the upload](#turning-on-the-upload-after-the-bucket-is-set-up-this-program-creates-no-accounts-buckets-or-tokens)).
   - Pi 4 VBUS gating: `sudo apt install uhubctl`, set `[vbus] enabled = true` in `/etc/dx8-offload/dx8-offload.conf`, then
     `sudo dx8-offload regen-udev && sudo dx8-offload apply-vbus && sudo systemctl enable --now dx8-vbus-init.service`.

## What it guarantees

| Rule | How |
|---|---|
| Never write to the card | `mount -o ro,noexec,nosuid,nodev,noatime`, `blockdev --setro` on the disk and partition first, mount checked read-only in `/proc/self/mountinfo` or abort. The program refuses a config that lacks those options or adds `rw`. No `fsck`, no delete, no rename, no `touch` anywhere on the card. udev tells udisks-style automounters to ignore the drive. |
| Only complete logs | A log is installed only if its last byte is `\n`. If it still ends mid-line it is skipped and picked up again on a later plug/timer run once it has grown. |
| Safe copy | read to a temp file in `<archive>/.staging/`, sha256 of what was read, re-hash the temp file, fsync, atomic `rename` into place. |
| Drive vanishes | Read/mount errors abort the run (exit 75), temp files are deleted, mount is lazily unmounted (`umount -l`), files already completed are kept, the rest is retried on the next plug event or the scan timer (5 minutes by default; 10 minutes when VBUS gating is on). |
| Two chargers never merge | Each log's own header (`@Model:DX8; ...; SN:2603000001`) decides its folder: `/srv/dx8-logs/<SN>/<original file name>`. Same NNN on two chargers = two different folders. Logs with no readable SN go to `_unassigned/<usb serial>/`, never guessed. Same name but different content (not an extension) is kept in `<SN>/_conflicts/<sha12>/`, never overwritten. |
| Name map | `[chargers] DX8-1 = <SN>` in the config (blank until the bench test shows the SNs). Creates `/srv/dx8-logs/by-name/DX8-1 -> ../<SN>` and tags uploads with the friendly name. |

## Install (on the Pi, Raspberry Pi OS Lite Bookworm 64-bit)

Needs only what Lite already has: python3 (3.11), util-linux, systemd, udev, curl. No apt packages, no pip.

`install.sh` installs to `/usr/local/{sbin,lib/dx8-offload}`, config to `/etc/dx8-offload/`, systemd units, generates
the udev rule, reloads udev and systemd, enables the fallback scan timer and `dx8-vbus-init.service` (a fast no-op
while `[vbus] enabled = false`), and warns about automounters/fstab entries that could touch the card. It is safe to
re-run, and re-running is the upgrade: an existing `/etc/dx8-offload/dx8-offload.conf` is kept and the new defaults
are written beside it as `dx8-offload.conf.new`.
**It does not enable or start `dx8-upload.timer` or `dx8-upload.service`.** Uploading stays off.
The last line it prints is the installed version (`dx8-offload 0.3.0`). Check again with `sudo dx8-offload --version`.

### Public GitHub Releases (no token)

The installer is a release asset. No GitHub token is needed:

```bash
curl -fsSL https://github.com/crpearson/dx8-offload/releases/latest/download/install-release.sh | bash
sudo dx8-offload --version
```

Pin a release (the same command is an upgrade):

```bash
curl -fsSL -o install-release.sh https://github.com/crpearson/dx8-offload/releases/download/v0.3.0/install-release.sh
DX8_VERSION=v0.3.0 bash install-release.sh
sudo dx8-offload --version
```

`DX8_VERSION` accepts `latest` (the default), `v0.3.0`, or `0.3.0`. `DX8_REPO` defaults to `crpearson/dx8-offload`.
The installer downloads `dx8-offload-<version>.tar.gz` and `dx8-offload-<version>.tar.gz.sha256` from the GitHub
Release and runs `sha256sum -c` before it unpacks anything.

### Private forks or mirrors (optional)

A private fork or mirror needs a fine-grained personal access token with Contents: Read-only. `read -rsp` keeps the
token out of shell history. The installer sends it only as an `Authorization` header and does not write it to disk.

```bash
read -rsp 'GH_TOKEN: ' GH_TOKEN; echo
export GH_TOKEN
curl -fsSL \
  -H "Authorization: Bearer $GH_TOKEN" \
  -H "Accept: application/vnd.github.raw" \
  -o install-release.sh \
  "https://api.github.com/repos/crpearson/dx8-offload/contents/install-release.sh"
bash install-release.sh
sudo dx8-offload --version
unset GH_TOKEN
```

Pin a release on a private fork or mirror:

```bash
read -rsp 'GH_TOKEN: ' GH_TOKEN; echo
export GH_TOKEN
curl -fsSL \
  -H "Authorization: Bearer $GH_TOKEN" \
  -H "Accept: application/vnd.github.raw" \
  -o install-release.sh \
  "https://api.github.com/repos/crpearson/dx8-offload/contents/install-release.sh?ref=v0.3.0"
DX8_VERSION=v0.3.0 bash install-release.sh
sudo dx8-offload --version
unset GH_TOKEN
```

With a token, the script reads `https://api.github.com/repos/$DX8_REPO/releases/latest` (or `releases/tags/vX.Y.Z`) and
downloads the tarball and checksum from each asset's API URL (`Accept: application/octet-stream`). If the public
`curl` above gets a 404, the repository is still private: set `GH_TOKEN` as here and re-run. The installer prints the
same hint.

### Opt-in USB VBUS gating (Raspberry Pi 4 cold-boot hang)

Junsi DX8 firmware V1.17 can hang USB enumeration if the charger is already plugged in when the Pi 4 boots.
Opt-in gating keeps hub VBUS **off** except for a short scan window. It is **off by default**, so a non-Pi4 or
non-`uhubctl` install is unchanged.

**Pi 4 VL805 warning:** USB power on hub `1-1` is ganged. Enabling gating cuts VBUS to **every** port on that hub.
Nothing else may be plugged into hub `1-1` (keyboard, disk, other USB devices). Confirm the hub location with
`uhubctl` before turning this on.

Enable it only after the rest of the offload path works:

```bash
sudo apt install uhubctl
sudo nano /etc/dx8-offload/dx8-offload.conf    # set  [vbus] enabled = true   (unquoted)
sudo dx8-offload regen-udev
sudo dx8-offload apply-vbus                   # 10-minute scan timer, TimeoutStartSec=5min
sudo systemctl enable --now dx8-vbus-init.service
sudo dx8-offload status
```

`install.sh` does **not** `apt install uhubctl`. If `[vbus] enabled = true` and `uhubctl` is missing, it prints a
warning. Re-running `install.sh` after the config change also regenerates udev and applies the drop-ins.

With gating on, `dx8-offload scan` turns VBUS on, waits up to `settle_seconds` (and `quiet_seconds` after the last
enumeration), offloads every DX8 it finds, then turns VBUS off. udev still ignores the drive for automounters but
does not start `dx8-offload@`. A stale udev unit that still fires exits 0 with `VBUS gating enabled; scan owns offload`.
If `uhubctl` is missing or the hub probe fails, scan logs `ERROR` and falls back to the always-on scan so copies are
not skipped silently. If VBUS OFF fails after retries, scan exits non-zero so `systemctl --failed` shows it; the next
window tries again.

`dx8-upload.service` only reads the local archive and talks to the network. It does not touch USB and runs the same
while VBUS is off.

Bench check before leaving gating on: start a charge, let a VBUS window open mid-charge, confirm the charger keeps
charging and the next idle window copies the new logs (recovery cycle). Also confirm a cold boot with the DX8 already
plugged in enumerates after `vbus-init` powers the hub off and the first scan window turns it back on.

### Manual tarball (no curl)

```bash
# from your computer
scp dx8-offload-0.3.0.tar.gz dx8-offload-0.3.0.tar.gz.sha256 pi@<pi-address>:
# on the Pi
sha256sum -c dx8-offload-0.3.0.tar.gz.sha256
tar xzf dx8-offload-0.3.0.tar.gz && cd dx8-offload-0.3.0 && sudo ./install.sh
sudo dx8-offload --version
```

### Bench-test follow-up (fills in the open values)

1. Charger idle, PD Off / Communication On, data cable to the Pi:  `sudo dx8-offload discover`
   prints `usb VID:PID serial=... fstype=... label=...`.
2. Edit `/etc/dx8-offload/dx8-offload.conf`: `usb_vendor_id`, `usb_product_id` (optional, narrows the udev rule),
   `fstype` (optional), `log_dir` if the folder differs, and `DX8-1` / `DX8-2` = the SNs (the `SN:` field on the first
   line of any log, e.g. `head -1 /srv/dx8-logs/<SN>/*.txt`). Then `sudo dx8-offload regen-udev`.
3. Plug and watch: `journalctl -u 'dx8-offload@*' -f` and `tail -f /var/log/dx8-offload/dx8-offload.log`.
   Manual run: `sudo dx8-offload handle /dev/sda1`. `sudo dx8-offload status` shows the map, archive counts, and VBUS state.
   With `[vbus] enabled = true`, watch `journalctl -u dx8-offload-scan.service -f` instead; udev no longer starts the `@` unit.

Log lines look like: `2026-12-05 22:10:03 INFO  [sda1] NEW       2603000001/LiPo[Storage_112_CH1].txt 108123 bytes sha256=ab12cd34ef56a7b8`.
Statuses: NEW, UPDATED (grew), UNCHANGED, PARTIAL (skipped, retry later), EMPTY, CONFLICT, UNASSIGNED.

## Where the logs go (see docs/DESTINATION.md for the comparison and pricing)

* **Source of truth and offline buffer:** `/srv/dx8-logs/<SN>/` on the Pi, original names, plus `MANIFEST.sha256` per serial.
* **Recommended push target (optional, OFF by default): Cloudflare R2** (S3-compatible object storage), about $0/month
  at a handful of logs a day. `dx8-upload` pushes whole files; the manifest object is written last as the acknowledgement;
  retried every 10 minutes until acknowledged; idempotent (immutable content-addressed keys, `If-None-Match: *`).
* **AWS S3** uses the same uploader and puller. Set the regional API endpoint and region
  (`https://s3.us-west-2.amazonaws.com` and `us-west-2`; `us-east-1` for US East).
  `DX8_S3_ADDRESSING_STYLE=auto` uses virtual-hosted-style on `*.amazonaws.com` and path-style on R2.
  Least-privilege IAM and R2 token permissions are in `etc/upload.env.example`. The upload stays off
  (`DX8_UPLOAD_ENABLED=0`, and `install.sh` does not enable `dx8-upload.timer`).
* **Pull side:** `tools/dx8-pull` (reference puller, runs on the analysis or validation host) rebuilds the exact files, checks each
  one against its manifest (size, sha256, ends on a newline), and writes `<out>/<SN>/<original name>`. Its output feeds
  mapping and validation; nothing is published from it directly.
* **Manual fallback:** `sudo dx8-make-tarball` builds a dated tar.gz (`<SN>/<original names>`) of logs not yet packed, for
  an existing upload flow. Not used automatically.

### Turning on the upload (after the bucket is set up; this program creates no accounts, buckets or tokens)

```bash
sudo install -m 600 -o root /etc/dx8-offload/upload.env.example /etc/dx8-offload/upload.env
sudo nano /etc/dx8-offload/upload.env        # AWS S3 or R2 examples are in the file; set DX8_UPLOAD_ENABLED=1
sudo dx8-upload --check                      # authenticates and lists the bucket; uploads nothing
sudo dx8-upload --dry-run                    # shows what would be sent
sudo systemctl enable --now dx8-upload.timer
```
Off means off: without `upload.env` the service has a failed `ConditionPathExists`, with `DX8_UPLOAD_ENABLED=0` the
program exits without a network call, the timer is never enabled by the installer, and a group/world-readable
`upload.env` is refused. Secrets live only in that root-only file and are never in the repo or tarball.

Object layout: `<prefix>/<SN>/<sha256>/<original name>` (+ `.manifest.json` with sn, charger, name, nnn, channel, bytes,
lines, sha256, complete). A log that grew gets a new sha256 key; the puller takes the newest.

Puller (anywhere with python3; read-only credentials, ideally a separate read-only token):
```bash
DX8_S3_ENDPOINT=... DX8_S3_BUCKET=... DX8_S3_ACCESS_KEY_ID=... DX8_S3_SECRET_ACCESS_KEY=... \
  python3 tools/dx8-pull --out ./pulled          # or: --env /path/to/pull.env --sn 2603000001
```
Exit 3 if any object failed verification or conflicts exist; see `./pulled/PULL_REPORT.json`.

## Uninstall

`sudo ./uninstall.sh` removes programs, units (including `dx8-vbus-init.service` and VBUS drop-ins) and the udev rule and keeps config, logs and the archive.
`--purge` also removes config/state/tool logs. `--purge-archive` also deletes the archive (asks you to type YES).
The charger's card is never touched either way.

## Cutting a release

Pushing a tag `vX.Y.Z` that matches `__version__` in `lib/dx8offload/__init__.py` runs `.github/workflows/release.yml`.
The workflow runs the tests, `./build-release.sh`, checks `dist/dx8-offload-X.Y.Z.tar.gz` against
`dist/dx8-offload-X.Y.Z.tar.gz.sha256`, and publishes a GitHub Release with those two files and `install-release.sh`.
The uploader is not turned on by that release.

## Tests

`tests/run-tests.sh` (no root, hardware or network needed). See docs/TEST_REPORT.md for what it covers and what it cannot.

## License

MIT. See [LICENSE](LICENSE).
