"""dx8-offload command line."""
import argparse
import json
import os
import subprocess
import sys

from . import __version__, common, copier, vbus


def _scan_devices(off, log):
    rc = 0
    for d in copier.list_usb_block_devices():
        if vbus.window_expired():
            log.warning("VBUS window reached max_window_seconds; stopping this scan")
            break
        if d["mounted"] or d["usage"] != "filesystem":
            continue
        try:
            with vbus.offload_guard(off.cfg):
                off.handle_device(d["dev"])
        except copier.NotADx8Card:
            pass
        except copier.DriveGone as e:
            log.warning("[%s] drive went away: %s (will retry on next plug event / timer)", d["dev"], e)
            rc = copier.EX_TEMPFAIL
    return rc


def main(argv=None):
    ap = argparse.ArgumentParser(prog="dx8-offload", description="Copy iCharger DX8 logs off the charger's USB drive (read-only).")
    ap.add_argument("-c", "--config", help="config file (default %s)" % common.DEFAULT_CONFIG)
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--version", action="version", version="dx8-offload %s" % __version__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("handle", help="mount DEVICE read-only, copy new logs, unmount (used by the udev-triggered unit)")
    s.add_argument("device")
    s.add_argument("--from-udev", action="store_true",
                   help="invoked by dx8-offload@.service; no-op when [vbus] enabled = true")
    sub.add_parser("scan", help="handle every unmounted USB block device that matches the config (timer fallback)")
    s = sub.add_parser("offload-dir", help="copy from an already-mounted card directory (e.g. a reader you mounted read-only by hand)")
    s.add_argument("directory")
    sub.add_parser("discover", help="list USB block devices with vendor:product, serial, filesystem (bench test helper)")
    s = sub.add_parser("regen-udev", help="rewrite the udev rule from the config (vendor:product filter) and reload udev")
    s.add_argument("--path", default="/etc/udev/rules.d/99-dx8-offload.rules")
    s.add_argument("--no-reload", action="store_true")
    sub.add_parser("status", help="show serial map, last run and archive contents")
    sub.add_parser("vbus-init", help="at boot: if VBUS gating is enabled, power the hub off (no-op when disabled)")
    s = sub.add_parser("vbus-off", help="power VBUS off when gating is enabled (no-op when disabled)")
    s.add_argument("--if-idle", action="store_true",
                   help="only power off when no DX8 mnt-* is mounted and vbus.lock can be taken exclusively")
    s = sub.add_parser("apply-vbus", help="write or remove VBUS systemd drop-ins from [vbus] enabled")
    s.add_argument("--root", default="/", help="filesystem root (DESTDIR staging); default /")
    s.add_argument("--no-reload", action="store_true")
    a = ap.parse_args(argv)

    cfg = common.load_config(a.config)
    log = common.setup_logging(cfg.get("general", "log_file"), verbose=a.verbose)

    if a.cmd == "discover":
        devs = copier.list_usb_block_devices()
        if not devs:
            print("no USB block devices found (is the DX8 idle, USB PD Off / Communication On, cable is a data cable?)")
        for d in devs:
            print("%-12s usb %s:%s serial=%r mfr=%r product=%r fstype=%r label=%r mounted=%s" % (
                d["dev"], d["vendor_id"], d["product_id"], d["serial"], d["manufacturer"], d["product"],
                d["fstype"], d["label"], d["mounted"]))
        return 0

    if a.cmd == "regen-udev":
        common.atomic_write(a.path, copier.render_udev(cfg))
        if not a.no_reload:
            subprocess.call(["udevadm", "control", "--reload"])
        print("wrote", a.path)
        return 0

    if a.cmd == "apply-vbus":
        gated = vbus.apply_dropins(cfg, root=a.root, log=log)
        if not a.no_reload and os.path.realpath(a.root) == "/":
            subprocess.call(["systemctl", "daemon-reload"])
        print("vbus drop-ins:", "applied (10min scan, TimeoutStartSec=5min)" if gated else "removed (gating off)")
        return 0

    if a.cmd == "status":
        arch = cfg.get("general", "archive_dir")
        print("config:", cfg.conf_path)
        for name, sn in cfg["chargers"].items():
            print("  %-6s -> %s" % (name, sn or "(not set: fill in after the bench test)"))
        if vbus.enabled(cfg):
            print("vbus: enabled hub=%s ports=%s settle=%ss quiet=%ss max_window=%ss" % (
                vbus.hub(cfg), cfg.get("vbus", "ports").strip() or "all",
                cfg.get("vbus", "settle_seconds"), cfg.get("vbus", "quiet_seconds"),
                cfg.get("vbus", "max_window_seconds")))
        else:
            print("vbus: disabled (USB stays powered; udev + scan as usual)")
        st = vbus.read_state(cfg)
        if st:
            print("vbus state:", json.dumps(st, sort_keys=True))
        elif os.path.exists(vbus.state_path(cfg)):
            print("vbus state: unreadable")
        else:
            print("vbus state: none")
        try:
            with open(os.path.join(cfg.get("general", "state_dir"), "last-run.json")) as f:
                print("last run:", json.dumps(json.load(f)))
        except (OSError, ValueError):
            print("last run: none")
        if os.path.isdir(arch):
            for d in sorted(os.listdir(arch)):
                p = os.path.join(arch, d)
                if d.startswith(".") or d == "by-name" or not os.path.isdir(p):
                    continue
                n = len([f for f in os.listdir(p) if f.endswith(".txt")])
                print("  archive %-24s %d log file(s)" % (d, n))
        return 0

    if a.cmd == "vbus-init":
        if not vbus.enabled(cfg):
            return 0
        try:
            init_wait = float(os.environ.get("DX8_VBUS_INIT_WAIT", vbus.INIT_HUB_WAIT))
        except ValueError:
            init_wait = vbus.INIT_HUB_WAIT
        ok, detail = vbus.wait_for_hub(cfg, log, timeout=init_wait)
        if not ok:
            log.error("VBUS init: uhubctl/hub not available (%s); leaving USB as-is (fail-open)", detail)
            return 0
        if not vbus.power_off_if_safe(cfg, log):
            log.error("VBUS init: could not power hub %s off", vbus.hub(cfg))
            return 1
        return 0

    if a.cmd == "vbus-off":
        if not vbus.enabled(cfg):
            return 0
        # --if-idle is the systemd ExecStopPost path; without it we still refuse a live mount.
        if not vbus.power_off_if_safe(cfg, log):
            return 1
        return 0

    off = copier.Offloader(cfg, log)
    try:
        if a.cmd == "handle":
            if a.from_udev and vbus.enabled(cfg):
                log.info("VBUS gating enabled; scan owns offload")
                return 0
            with vbus.offload_guard(cfg):
                r = off.handle_device(a.device)
        elif a.cmd == "offload-dir":
            with vbus.offload_guard(cfg):
                with copier.Lock(os.path.join(cfg.get("general", "run_dir"), "lock")):
                    r = off.offload_dir(a.directory)
        elif a.cmd == "scan":
            if not vbus.enabled(cfg):
                return _scan_devices(off, log)
            try:
                with vbus.scan_window(cfg, log) as mode:
                    if mode == "busy":
                        return 0
                    return _scan_devices(off, log)
            except vbus.PowerOffFailed:
                return 1
    except copier.NotADx8Card:
        return 0
    except copier.DriveGone as e:
        log.warning("drive went away or could not be used: %s (nothing partial was kept; will retry on next plug event / timer)", e)
        return copier.EX_TEMPFAIL
    except vbus.LockTimeout as e:
        log.error("error: %s", e)
        return 1
    except OSError as e:
        log.error("error: %s", e)
        return 1
    return 0
