# Changelog

## v0.3.1

- Fix the VBUS scan-timer drop-in so `dx8-offload-scan.timer` still fires after reboot when `[vbus] enabled = true` (Issue #9). An empty `OnUnitActiveSec=` clears every prior monotonic timer, including `OnBootSec=2min` from the base unit. The drop-in now re-declares `OnActiveSec=2min` alongside `OnUnitActiveSec=10min`.

## v0.3.0

- Add opt-in `uhubctl` VBUS gating for the Raspberry Pi 4 DX8 cold-boot hang (`[vbus] enabled = true`). Scan owns offload: VBUS on, settle, copy, VBUS off. Default remains off.
- Accept AWS S3 virtual-hosted-style requests beside Cloudflare R2 (`DX8_S3_ADDRESSING_STYLE=auto`).
- Prepare the public MIT release: placeholder serials, docs tidy, and version bump to 0.3.0.
