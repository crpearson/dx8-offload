# Open questions

## For the bench test (all are config values, discovered at runtime where possible)
1. **USB vendor:product IDs of the DX8.** `dx8-offload discover` shows them. Blank config = react to any USB drive with a filesystem and a `Junsi/DX8/Log` folder (others are mounted read-only, rejected, unmounted). Narrow the udev rule once known (`usb_vendor_id`, `usb_product_id`, then `regen-udev`).
2. **Filesystem type** of the card (manual says FAT/FAT32/exFAT). Blank `fstype` lets mount auto-detect. If exFAT, confirm the Pi OS kernel mounts it read-only without an extra package.
3. **How the serial number shows up.** The program uses the `SN:` field in each log's first line (the 11-14 sample header has `SN:2604012839`). Question: does the USB descriptor serial equal that SN? It is only logged and used for the `_unassigned/` fallback folder. Also: are the two chargers' SNs `DX8-1` = ?, `DX8-2` = ?.
4. **Folder layout on the card.** Expected `Junsi/DX8/Log` (case-insensitive). Are there log files other than `LiPo[...].txt` (other chemistries/programs)? The default `include = *.txt` copies them all.
5. **Does the file keep growing while the drive is exposed?** If the charger exposes the drive only when idle, logs are always complete. If a log can end on a newline but still be open, we can copy a prefix and re-copy later (handled as UPDATED), but a stability check (size/mtime unchanged for N seconds) may be wanted.
6. **Does the charger tolerate the drive being mounted when a program starts?** (Ted's bench test Part 4.) Our mount is short (seconds) and read-only, but this is the unverified risk.
7. **How long the drive stays exposed after a charge ends, and whether it re-appears by itself** (decides whether the 5-minute timer matters; 10 minutes when VBUS gating is on).
8. **Does `blockdev --setro` and a read-only vfat mount behave on the Pi kernel** (expected yes; only simulated here).
9. **Pi 4 VL805 VBUS gating (opt-in).** Hub `1-1` power is ganged: nothing else may be plugged into that hub. Confirm `uhubctl -l 1-1` is the VL805 hub on this Pi (some kernels show `2-1`). Leave `[vbus] enabled = false` until this is checked.
10. **Mid-charge VBUS window + recovery cycle.** With gating on, let a scan window open while a charge is running. The charger must keep charging. After the charge ends and the DX8 is idle again, the next window must enumerate the drive and copy the new logs. Also cold-boot with the DX8 already plugged in: `dx8-vbus-init.service` should power VBUS off, and the first scan window should enumerate and offload.

## For Clifford (decisions / setup before the upload can go live)
1. **Approve the destination**: Cloudflare R2 (recommended), or Vercel Blob (no new vendor, see docs/DESTINATION.md), or a syslog service.
2. **Create (this software creates none of it):** a Cloudflare account, one R2 bucket (e.g. `wtfpv-dx8-logs`), one API token scoped to that bucket with *Object Read & Write* for the Pi, and a second *Object Read only* token for the puller. I did not verify whether R2 needs a payment method on file even for the free tier; confirm at sign-up.
3. **Who runs the puller and where** (Lary's validation step on the box? a scheduled job?), and where the read-only token is stored.
4. **Is the shimwidget Vercel team on Hobby or Pro?** Only matters if you pick Vercel Blob (Hobby is free but hard-stops at its limits; Hobby is for non-commercial use).
5. **Pi networking:** will it be on Wi-Fi/Ethernet with internet? (Uploads queue offline either way.)
6. **One Pi for both chargers or one each?** The code handles both on one Pi (serials from headers); two chargers on one Pi need a hub and are untested. If VBUS gating is on, that hub must be the only device tree on VL805 hub `1-1`.
7. **Retention:** the Pi archive grows ~16 MB/month at 5 logs/day (a 32 GB card lasts decades). Delete nothing automatically; OK?
8. **Go-live approval** for the whole package (nothing is installed anywhere).
