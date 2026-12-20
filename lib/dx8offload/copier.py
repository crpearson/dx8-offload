"""Read-only offload of DX8 logs from the charger's USB-exposed card to the local archive.

Hard rules implemented here:
  * the card is only ever mounted ro,noexec,nosuid,nodev,noatime (and the block device is set read-only);
  * nothing is ever written to, renamed on, deleted from or fsck'd on the card;
  * a log is installed only if its last byte is a newline; a growing log is copied again later;
  * copy -> temp file in <archive>/.staging -> sha256 check -> fsync -> rename into place;
  * if the drive vanishes mid-mount or mid-copy: temp files are removed, the mount is lazily
    unmounted, exit status is 75 and the next plug event / timer run retries.
"""
import errno
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import time

from . import common

EX_TEMPFAIL = 75
CHUNK = 1 << 20

NEW, UPDATED, UNCHANGED, PARTIAL, EMPTY, CONFLICT, UNASSIGNED = (
    "NEW", "UPDATED", "UNCHANGED", "PARTIAL", "EMPTY", "CONFLICT", "UNASSIGNED")


class DriveGone(Exception):
    """The source disappeared or errored while we were using it (retry later)."""


class MountFailed(DriveGone):
    pass


class NotADx8Card(Exception):
    pass


# ----------------------------------------------------------------------------- USB / device info

def block_name(dev):
    return os.path.basename(os.path.realpath(dev)) if os.path.exists(dev) else os.path.basename(dev)


def usb_info(dev, sysfs="/sys"):
    """Vendor/product/serial of the USB device a block device hangs off, or {} (discovered at runtime)."""
    name = os.path.basename(dev)
    p = os.path.join(sysfs, "class", "block", name)
    if not os.path.exists(p):
        return {}
    p = os.path.realpath(p)
    while p and p != os.path.dirname(p) and p != os.path.realpath(sysfs):
        if os.path.exists(os.path.join(p, "idVendor")):
            def rd(n):
                try:
                    with open(os.path.join(p, n)) as f:
                        return f.read().strip()
                except OSError:
                    return ""
            return {"vendor_id": rd("idVendor").lower(), "product_id": rd("idProduct").lower(),
                    "serial": rd("serial"), "manufacturer": rd("manufacturer"), "product": rd("product")}
        p = os.path.dirname(p)
    return {}


def parse_mountinfo(text, mountpoint):
    """Return (per-mount options, super options) for mountpoint from /proc/self/mountinfo text, or None."""
    mp = os.path.realpath(mountpoint)
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 10 or "-" not in parts:
            continue
        if parts[4].replace("\\040", " ") == mp:
            sep = parts.index("-")
            return parts[5].split(","), parts[sep + 3].split(",")
    return None


# ----------------------------------------------------------------------------- mounting

class Mounter:
    def __init__(self, cfg, log):
        self.cfg, self.log = cfg, log
        self.opts = cfg.get("device", "mount_options")
        for need in ("ro", "noexec", "nosuid", "nodev", "noatime"):
            if need not in self.opts.split(","):
                raise SystemExit("mount_options must contain %s (hard rule), got %r" % (need, self.opts))
        for bad in ("rw", "remount", "sync"):
            if bad in self.opts.split(","):
                raise SystemExit("mount_options must not contain %s" % bad)
        self.verify_ro = common.getbool(cfg, "device", "verify_mountinfo")

    def _run(self, argv):
        return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, timeout=60)

    def mount(self, dev):
        c = self.cfg
        run_dir = c.get("general", "run_dir")
        mp = os.path.join(run_dir, "mnt-" + os.path.basename(dev))
        os.makedirs(mp, exist_ok=True)
        blockdev = c.get("commands", "blockdev")
        for target in self._block_targets(dev):
            r = self._run([blockdev, "--setro", target])
            if r.returncode != 0:
                self._rmdir(mp)
                raise MountFailed("blockdev --setro %s failed (%s); refusing to mount: %s"
                                  % (target, r.returncode, r.stdout.strip()))
        argv = [c.get("commands", "mount"), "-o", self.opts]
        fst = c.get("device", "fstype").strip()
        if fst:
            argv += ["-t", fst]
        argv += [dev, mp]
        tries = int(c.get("device", "mount_retries"))
        delay = float(c.get("device", "mount_retry_delay"))
        last = ""
        for i in range(tries):
            if not os.path.exists(dev):
                self._rmdir(mp)
                raise MountFailed("device node %s is gone" % dev)
            r = self._run(argv)
            if r.returncode == 0:
                break
            last = "mount exit %d: %s" % (r.returncode, r.stdout.strip())
            self.log.warning("[%s] mount attempt %d/%d failed: %s", os.path.basename(dev), i + 1, tries, last)
            if i + 1 < tries:
                time.sleep(delay)
        else:
            self._rmdir(mp)
            raise MountFailed(last)
        if self.verify_ro:
            try:
                with open("/proc/self/mountinfo") as f:
                    got = parse_mountinfo(f.read(), mp)
            except OSError:
                got = None
            if got is None or "ro" not in got[0] or "ro" not in got[1]:
                self.log.error("[%s] mount at %s is NOT read-only (%r); unmounting and aborting",
                               os.path.basename(dev), mp, got)
                self.unmount(mp)
                raise MountFailed("mount was not read-only")
        return mp

    def _block_targets(self, dev):
        """The partition itself and, if it is a partition, its whole disk (both set read-only)."""
        out = [dev]
        name = os.path.basename(dev)
        p = os.path.join("/sys/class/block", name, "partition")
        if os.path.exists(p):
            parent = os.path.basename(os.path.dirname(os.path.realpath(os.path.join("/sys/class/block", name))))
            out.append(os.path.join(os.path.dirname(dev), parent))
        return out

    def unmount(self, mp):
        """Lazy unmount: safe even if the device already vanished. Never fsck."""
        try:
            r = self._run([self.cfg.get("commands", "umount"), "-l", mp])
            if r.returncode != 0 and os.path.ismount(mp):
                self.log.warning("umount -l %s: exit %d %s", mp, r.returncode, r.stdout.strip())
        except (OSError, subprocess.SubprocessError) as e:
            self.log.warning("umount -l %s failed: %s", mp, e)
        self._rmdir(mp)

    @staticmethod
    def _rmdir(mp):
        try:
            os.rmdir(mp)
        except OSError:
            pass


# ----------------------------------------------------------------------------- the offloader

class Lock:
    def __init__(self, path, wait=300):
        self.path, self.wait, self.fd = path, wait, None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        end = time.time() + self.wait
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() > end:
                    raise DriveGone("another offload run held the lock for %ds" % self.wait)
                time.sleep(1)

    def __exit__(self, *a):
        os.close(self.fd)


class Offloader:
    def __init__(self, cfg, log, mounter=None, lock_wait=300):
        self.cfg, self.log = cfg, log
        self.archive = cfg.get("general", "archive_dir")
        self.state = cfg.get("general", "state_dir")
        self.staging = os.path.join(self.archive, ".staging")
        self.mounter = mounter or Mounter(cfg, log)
        self.lock_wait = lock_wait
        self.sysfs = "/sys"
        self.names = {}
        for n, sn in cfg["chargers"].items():
            if sn.strip():
                self.names[sn.strip()] = n
        self.includes = [p for p in re.split(r"[,\s]+", cfg.get("device", "include")) if p]
        self._seq = 0

    # --- public entry points -------------------------------------------------

    def handle_device(self, dev):
        """Mount dev read-only, offload, unmount. Returns summary dict; raises DriveGone on trouble."""
        tag = os.path.basename(dev)
        info = usb_info(dev, self.sysfs)
        want_v = self.cfg.get("device", "usb_vendor_id").strip().lower()
        want_p = self.cfg.get("device", "usb_product_id").strip().lower()
        if info:
            self.log.info("[%s] USB %s:%s serial=%r manufacturer=%r product=%r", tag, info["vendor_id"],
                          info["product_id"], info["serial"], info["manufacturer"], info["product"])
        if want_v and info and info["vendor_id"] != want_v:
            self.log.info("[%s] vendor %s != configured %s, ignoring", tag, info["vendor_id"], want_v)
            return {"ignored": True}
        if want_p and info and info["product_id"] != want_p:
            self.log.info("[%s] product %s != configured %s, ignoring", tag, info["product_id"], want_p)
            return {"ignored": True}
        with Lock(os.path.join(self.cfg.get("general", "run_dir"), "lock"), self.lock_wait):
            self._sweep_staging()
            mp = self.mounter.mount(dev)
            self.log.info("[%s] mounted read-only at %s", tag, mp)
            try:
                return self.offload_dir(mp, tag=tag, usb_serial=(info or {}).get("serial") or "")
            finally:
                self.mounter.unmount(mp)
                self.log.info("[%s] unmounted (lazy)", tag)

    def offload_dir(self, mp, tag="dir", usb_serial=""):
        """Offload an already-mounted card (also used by tests and for a manually mounted reader)."""
        logdir = self._find_log_dir(mp)
        if logdir is None:
            if common.getbool(self.cfg, "device", "require_log_dir"):
                self.log.info("[%s] no %s folder: not a DX8 card, nothing copied", tag,
                              self.cfg.get("device", "log_dir"))
                raise NotADx8Card(tag)
            logdir = mp
        summary = {"counts": {}, "files": [], "sn": set()}
        try:
            names = self._list(logdir)
            self.log.info("[%s] %d candidate log file(s) in %s", tag, len(names), logdir)
            for name in names:
                res = self._one(os.path.join(logdir, name), name, tag, usb_serial)
                summary["counts"][res[0]] = summary["counts"].get(res[0], 0) + 1
                summary["files"].append(res)
                if res[1]:
                    summary["sn"].add(res[1])
        finally:
            self._sweep_staging()
        summary["sn"] = sorted(summary["sn"])
        self.log.info("[%s] done: %s", tag, ", ".join("%s=%d" % kv for kv in sorted(summary["counts"].items())) or "no files")
        self._write_status(summary, tag)
        return summary

    # --- internals -----------------------------------------------------------

    def _find_log_dir(self, mp):
        cur = mp
        for comp in [c for c in self.cfg.get("device", "log_dir").split("/") if c]:
            try:
                hit = [e for e in os.listdir(cur) if e.lower() == comp.lower()]
            except OSError as e:
                raise DriveGone("cannot list %s: %s" % (cur, e))
            if not hit:
                return None
            cur = os.path.join(cur, sorted(hit)[0])
        return cur

    def _list(self, logdir):
        out = []
        try:
            for e in os.scandir(logdir):
                if e.name.startswith("."):
                    continue
                if not e.is_file(follow_symlinks=False):
                    continue
                if any(fnmatch.fnmatchcase(e.name.lower(), p.lower()) for p in self.includes):
                    out.append(e.name)
        except OSError as e:
            raise DriveGone("cannot list %s: %s" % (logdir, e))
        return sorted(out)

    def _sweep_staging(self):
        try:
            for n in os.listdir(self.staging):
                try:
                    os.unlink(os.path.join(self.staging, n))
                except OSError:
                    pass
        except OSError:
            pass

    def _index_path(self, sn):
        return os.path.join(self.state, "index", sn + ".json")

    def _load_index(self, sn):
        try:
            with open(self._index_path(sn)) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_index(self, sn, idx):
        common.atomic_write(self._index_path(sn), json.dumps(idx, indent=1, sort_keys=True))

    def _write_manifest(self, sn_dir, idx):
        lines = ["%s  %s" % (v["sha256"], n) for n, v in sorted(idx.items()) if os.path.exists(os.path.join(self.archive, sn_dir, n))]
        common.atomic_write(os.path.join(self.archive, sn_dir, "MANIFEST.sha256"), "\n".join(lines) + ("\n" if lines else ""))

    def _read_src(self, path, n):
        try:
            with open(path, "rb") as f:
                return f.read(n)
        except OSError as e:
            raise DriveGone("read %s: %s" % (path, e))

    def _one(self, src, name, tag, usb_serial):
        """Process one log. Returns (status, sn_dir, name, detail)."""
        try:
            st = os.stat(src)
        except OSError as e:
            raise DriveGone("stat %s: %s" % (src, e))
        if st.st_size == 0:
            self.log.info("[%s] EMPTY    %s (0 bytes, skipped)", tag, name)
            return (EMPTY, None, name, "")
        head = self._read_src(src, 4096)
        sn = common.parse_header_sn(head.split(b"\n", 1)[0])
        if sn:
            sn_dir = sn
        else:
            key = common.safe_component(usb_serial) or "unknown-usb"
            sn_dir = os.path.join("_unassigned", key)
            self.log.warning("[%s] UNASSIGNED %s: no SN: field in header, filed under %s (never merged with a charger)",
                             tag, name, sn_dir)
        if sn and sn not in self.names:
            self.log.warning("[%s] serial %s is not in [chargers] of the config (DX8-1/DX8-2 map); archiving anyway", tag, sn)
            if common.getbool(self.cfg, "serials", "strict"):
                sn_dir = os.path.join("_unmapped", sn)
        idx_key = sn_dir.replace("/", "__")
        idx = self._load_index(idx_key)
        dest_dir = os.path.join(self.archive, sn_dir)
        dest = os.path.join(dest_dir, name)
        prev = idx.get(name)
        if prev and prev["size"] == st.st_size and prev["mtime_ns"] == st.st_mtime_ns and os.path.exists(dest) \
                and os.path.getsize(dest) == prev["size"]:
            self.log.debug("[%s] UNCHANGED %s/%s (size+mtime match index)", tag, sn_dir, name)
            return (UNCHANGED, sn_dir, name, "index")

        os.makedirs(self.staging, exist_ok=True)
        self._seq += 1
        stage = os.path.join(self.staging, "%d-%d-%s" % (os.getpid(), self._seq, hashlib.sha1(name.encode()).hexdigest()[:8]))
        try:
            h = hashlib.sha256()
            size = 0
            last = b""
            try:
                fi = open(src, "rb")
            except OSError as e:
                raise DriveGone("open %s: %s" % (name, e))
            with fi, open(stage, "wb") as fo:
                while True:
                    try:
                        b = fi.read(CHUNK)
                    except OSError as e:  # EIO/ENODEV/... : the drive went away mid-copy
                        raise DriveGone("read %s after %d bytes: %s" % (name, size, e))
                    if not b:
                        break
                    h.update(b)
                    fo.write(b)  # destination errors (ENOSPC...) are real errors, not DriveGone
                    size += len(b)
                    last = b[-1:]
                fo.flush()
                os.fsync(fo.fileno())
            if size == 0:
                return (EMPTY, sn_dir, name, "")
            if last != b"\n":
                self.log.info("[%s] PARTIAL  %s/%s (%d bytes, last line incomplete; will retry later)", tag, sn_dir, name, size)
                return (PARTIAL, sn_dir, name, "")
            digest = h.hexdigest()
            if common.sha256_file(stage) != digest:
                raise OSError("sha256 of staged copy of %s does not match what was read; not installing" % name)
            os.makedirs(dest_dir, exist_ok=True)
            status, detail = self._install(stage, dest, dest_dir, name, digest, size)
            if status in (NEW, UPDATED, UNCHANGED):
                idx[name] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": digest}
                self._save_index(idx_key, idx)
                if status != UNCHANGED:
                    self._write_manifest(sn_dir, idx)
                    self._alias(sn)
            self.log.info("[%s] %-9s %s/%s %d bytes sha256=%s%s", tag, status, sn_dir, name, size, digest[:16],
                          (" " + detail) if detail else "")
            return (status, sn_dir, name, detail)
        finally:
            try:
                os.unlink(stage)
            except OSError:
                pass

    def _install(self, stage, dest, dest_dir, name, digest, size):
        if not os.path.exists(dest):
            os.chmod(stage, 0o644)
            os.replace(stage, dest)
            common.fsync_dir(dest_dir)
            return NEW, ""
        old_sha = common.sha256_file(dest)
        if old_sha == digest:
            return UNCHANGED, "archive already has it"
        old_size = os.path.getsize(dest)
        if size > old_size and self._is_prefix(dest, stage, old_size):
            os.chmod(stage, 0o644)
            os.replace(stage, dest)
            common.fsync_dir(dest_dir)
            return UPDATED, "grew %d -> %d bytes" % (old_size, size)
        cdir = os.path.join(dest_dir, "_conflicts", digest[:12])
        cdest = os.path.join(cdir, name)
        os.makedirs(cdir, exist_ok=True)
        if not os.path.exists(cdest):
            os.chmod(stage, 0o644)
            os.replace(stage, cdest)
            common.fsync_dir(cdir)
        self.log.warning("same file name but different content (not an extension of the archived file): kept both; new copy in %s", cdest)
        return CONFLICT, "see _conflicts/" + digest[:12]

    @staticmethod
    def _is_prefix(old, new, n):
        with open(old, "rb") as a, open(new, "rb") as b:
            left = n
            while left:
                x, y = a.read(min(CHUNK, left)), b.read(min(CHUNK, left))
                if x != y or not x:
                    return False
                left -= len(x)
        return True

    def _alias(self, sn):
        """by-name/DX8-1 -> ../<SN> convenience symlinks (never inside a serial's folder)."""
        name = self.names.get(sn) if sn else None
        if not name:
            return
        d = os.path.join(self.archive, "by-name")
        os.makedirs(d, exist_ok=True)
        link = os.path.join(d, name)
        if os.path.islink(link) and os.readlink(link) == "../" + sn:
            return
        tmp = link + ".tmp"
        try:
            os.unlink(tmp)
        except OSError:
            pass
        os.symlink("../" + sn, tmp)
        os.replace(tmp, link)

    def _write_status(self, summary, tag):
        try:
            common.atomic_write(os.path.join(self.state, "last-run.json"), json.dumps({
                "time": time.strftime("%Y-%m-%d %H:%M:%S"), "device": tag,
                "counts": summary["counts"], "serials": summary["sn"]}, indent=1))
        except OSError:
            pass


# ----------------------------------------------------------------------------- discovery / udev

def list_usb_block_devices(sysfs="/sys"):
    out = []
    base = os.path.join(sysfs, "class", "block")
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return out
    mounted = set()
    try:
        with open("/proc/mounts") as f:
            mounted = {l.split()[0] for l in f}
    except OSError:
        pass
    for n in names:
        info = usb_info("/dev/" + n, sysfs)
        if not info:
            continue
        dev = "/dev/" + n
        d = {"dev": dev, "mounted": dev in mounted, **info}
        try:
            r = subprocess.run(["blkid", "-p", "-o", "export", dev], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, universal_newlines=True, timeout=20)
            kv = dict(l.split("=", 1) for l in r.stdout.splitlines() if "=" in l)
            d["fstype"], d["label"] = kv.get("TYPE", ""), kv.get("LABEL", "")
            d["usage"] = kv.get("USAGE", "")
        except (OSError, subprocess.SubprocessError):
            d["fstype"] = d["label"] = d["usage"] = ""
        out.append(d)
    return out


UDEV_TEMPLATE = """# Generated by dx8-offload regen-udev from {conf}. Do not edit; edit the config and re-run.
# 1. Keep desktop automounters (udisks2/gvfs/usbmount-style) away from the charger's card.
# 2. {trigger}
# Matching: USB block devices that carry a filesystem{vp}.
ACTION!="add|change", GOTO="dx8_end"
SUBSYSTEM!="block", GOTO="dx8_end"
ENV{{ID_BUS}}!="usb", GOTO="dx8_end"
ENV{{ID_FS_USAGE}}!="filesystem", GOTO="dx8_end"
{vendor}{product}ENV{{UDISKS_IGNORE}}="1"
ENV{{UDISKS_AUTO}}="0"
{systemd}LABEL="dx8_end"
"""


def render_udev(cfg):
    v = cfg.get("device", "usb_vendor_id").strip().lower()
    p = cfg.get("device", "usb_product_id").strip().lower()
    vendor = 'ENV{ID_VENDOR_ID}!="%s", GOTO="dx8_end"\n' % v if v else ""
    product = 'ENV{ID_MODEL_ID}!="%s", GOTO="dx8_end"\n' % p if p else ""
    vp = " (vendor:product %s:%s)" % (v or "any", p or "any")
    gated = cfg.has_section("vbus") and common.getbool(cfg, "vbus", "enabled")
    if gated:
        trigger = "VBUS gating is on: the scan timer owns offload (udev does not start dx8-offload@)."
        systemd = ""
    else:
        trigger = "Start dx8-offload@<dev>.service when the charger's drive appears."
        systemd = 'TAG+="systemd", ENV{SYSTEMD_WANTS}+="dx8-offload@%k.service"\n'
    return UDEV_TEMPLATE.format(conf=getattr(cfg, "conf_path", "config"), vendor=vendor, product=product,
                                vp=vp, trigger=trigger, systemd=systemd)
