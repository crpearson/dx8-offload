"""dx8-offload command line."""
import argparse
import json
import os
import subprocess
import sys

from . import __version__, common, copier


def main(argv=None):
    ap = argparse.ArgumentParser(prog="dx8-offload", description="Copy iCharger DX8 logs off the charger's USB drive (read-only).")
    ap.add_argument("-c", "--config", help="config file (default %s)" % common.DEFAULT_CONFIG)
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--version", action="version", version="dx8-offload %s" % __version__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("handle", help="mount DEVICE read-only, copy new logs, unmount (used by the udev-triggered unit)")
    s.add_argument("device")
    sub.add_parser("scan", help="handle every unmounted USB block device that matches the config (timer fallback)")
    s = sub.add_parser("offload-dir", help="copy from an already-mounted card directory (e.g. a reader you mounted read-only by hand)")
    s.add_argument("directory")
    sub.add_parser("discover", help="list USB block devices with vendor:product, serial, filesystem (bench test helper)")
    s = sub.add_parser("regen-udev", help="rewrite the udev rule from the config (vendor:product filter) and reload udev")
    s.add_argument("--path", default="/etc/udev/rules.d/99-dx8-offload.rules")
    s.add_argument("--no-reload", action="store_true")
    sub.add_parser("status", help="show serial map, last run and archive contents")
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

    if a.cmd == "status":
        arch = cfg.get("general", "archive_dir")
        print("config:", cfg.conf_path)
        for name, sn in cfg["chargers"].items():
            print("  %-6s -> %s" % (name, sn or "(not set: fill in after the bench test)"))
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

    off = copier.Offloader(cfg, log)
    try:
        if a.cmd == "handle":
            r = off.handle_device(a.device)
        elif a.cmd == "offload-dir":
            with copier.Lock(os.path.join(cfg.get("general", "run_dir"), "lock")):
                r = off.offload_dir(a.directory)
        elif a.cmd == "scan":
            rc = 0
            for d in copier.list_usb_block_devices():
                if d["mounted"] or d["usage"] != "filesystem":
                    continue
                try:
                    off.handle_device(d["dev"])
                except copier.NotADx8Card:
                    pass
                except copier.DriveGone as e:
                    log.warning("[%s] drive went away: %s (will retry on next plug event / timer)", d["dev"], e)
                    rc = copier.EX_TEMPFAIL
            return rc
    except copier.NotADx8Card:
        return 0
    except copier.DriveGone as e:
        log.warning("drive went away or could not be used: %s (nothing partial was kept; will retry on next plug event / timer)", e)
        return copier.EX_TEMPFAIL
    except OSError as e:
        log.error("error: %s", e)
        return 1
    return 0
