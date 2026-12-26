"""Opt-in USB VBUS gating via uhubctl.

When [vbus] enabled = true, scan owns offload: it turns hub VBUS on, waits for USB
block devices, copies logs, then turns VBUS off. udev-triggered handle runs are a
no-op. When enabled = false this module is unused except for fast no-op CLI paths.

Locks:
  * run_dir/lock        existing exclusive offload lock (unchanged)
  * run_dir/vbus.lock   shared during any offload; exclusive before VBUS OFF
  * run_dir/vbus-window.lock  non-blocking exclusive so only one scan window runs

vbus.lock is separate from lock so scan -> handle_device cannot self-deadlock.
"""
import errno
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import time
from contextlib import contextmanager

from . import common, copier

STATE_NAME = "vbus.state"
LOCK_NAME = "vbus.lock"
WINDOW_LOCK_NAME = "vbus-window.lock"
OFF_RETRIES = 3
INIT_HUB_WAIT = 30
EX_LOCK_WAIT = 120
SH_LOCK_WAIT = 300
MOUNTINFO_DEFAULT = "/proc/self/mountinfo"

_PORT_RE = re.compile(r"^\s*Port\s+(\d+):\s+([0-9a-fA-F]+)\s+(\S+)", re.I)

# Set while a scan window is open so the scan loop can honour max_window_seconds.
_window_deadline = None


class VbusError(Exception):
    """uhubctl or hub probe failed."""


class PowerOffFailed(Exception):
    """VBUS could not be turned off after retries (scan should exit non-zero)."""


class LockTimeout(Exception):
    pass


def enabled(cfg):
    if not cfg.has_section("vbus"):
        return False
    return common.getbool(cfg, "vbus", "enabled")


def run_dir(cfg):
    return cfg.get("general", "run_dir")


def lock_path(cfg):
    return os.path.join(run_dir(cfg), LOCK_NAME)


def window_lock_path(cfg):
    return os.path.join(run_dir(cfg), WINDOW_LOCK_NAME)


def state_path(cfg):
    return os.path.join(run_dir(cfg), STATE_NAME)


def mountinfo_path():
    return os.environ.get("DX8_OFFLOAD_MOUNTINFO") or MOUNTINFO_DEFAULT


def _float(cfg, key, default):
    try:
        return float(cfg.get("vbus", key))
    except (TypeError, ValueError):
        return float(default)


def hub(cfg):
    return cfg.get("vbus", "hub").strip() or "1-1"


def ports(cfg):
    raw = cfg.get("vbus", "ports").strip()
    if not raw:
        return []
    return [p for p in re.split(r"[,\s]+", raw) if p]


def uhubctl_bin(cfg):
    return cfg.get("commands", "uhubctl").strip() or "uhubctl"


def window_expired():
    return _window_deadline is not None and time.time() >= _window_deadline


def _which(binary):
    if os.path.isabs(binary) or os.sep in binary:
        return binary if os.path.isfile(binary) and os.access(binary, os.X_OK) else None
    return shutil.which(binary)


class Flock:
    """fcntl lock on path. exclusive=False is LOCK_SH; exclusive=True is LOCK_EX."""

    def __init__(self, path, exclusive=True, wait=EX_LOCK_WAIT, blocking=True):
        self.path = path
        self.exclusive = exclusive
        self.wait = wait
        self.blocking = blocking
        self.fd = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        flag = fcntl.LOCK_EX if self.exclusive else fcntl.LOCK_SH
        if not self.blocking:
            try:
                fcntl.flock(self.fd, flag | fcntl.LOCK_NB)
                return self
            except OSError as e:
                os.close(self.fd)
                self.fd = None
                if e.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise LockTimeout("lock %s is held" % self.path)
                raise
        end = time.time() + self.wait
        while True:
            try:
                fcntl.flock(self.fd, flag | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() > end:
                    os.close(self.fd)
                    self.fd = None
                    raise LockTimeout("lock %s held for %ds" % (self.path, self.wait))
                time.sleep(0.2)

    def __exit__(self, *a):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(self.fd)
            self.fd = None


@contextmanager
def offload_guard(cfg, wait=SH_LOCK_WAIT):
    """Shared vbus.lock so a manual or active offload blocks VBUS power-off."""
    with Flock(lock_path(cfg), exclusive=False, wait=wait, blocking=True):
        yield


def parse_port_power(output):
    """Return {port: True if powered} from uhubctl -l output. Last line per port wins."""
    states = {}
    for line in output.splitlines():
        m = _PORT_RE.match(line)
        if not m:
            continue
        port = int(m.group(1))
        flag = m.group(3).lower()
        states[port] = flag == "power"
    return states


def _wanted_ports(cfg, states):
    want = ports(cfg)
    if want:
        return [int(p) for p in want]
    return sorted(states)


def power_matches(cfg, output, want_on):
    states = parse_port_power(output)
    wanted = _wanted_ports(cfg, states)
    if not wanted:
        return False
    for p in wanted:
        if p not in states:
            return False
        if bool(states[p]) != bool(want_on):
            return False
    return True


def active_mnt_mounts(run_dir_path, mountinfo=None):
    """Mountpoints named mnt-* under run_dir that are still mounted."""
    path = mountinfo or mountinfo_path()
    try:
        with open(path) as f:
            text = f.read()
    except OSError:
        return []
    root = os.path.realpath(run_dir_path)
    prefix = root.rstrip(os.sep) + os.sep
    found = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        mp = parts[4].replace("\\040", " ")
        real = mp
        try:
            real = os.path.realpath(mp)
        except OSError:
            pass
        for candidate in (mp, real):
            base = os.path.basename(candidate.rstrip(os.sep) or candidate)
            under = candidate == root or candidate.startswith(prefix)
            if under and base.startswith("mnt-"):
                found.append(candidate)
                break
    return found


def _run(cfg, argv, timeout=30):
    try:
        return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              universal_newlines=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        raise VbusError("uhubctl failed: %s" % e)


def _uhubctl_argv(cfg, action=None):
    argv = [uhubctl_bin(cfg), "-l", hub(cfg)]
    plist = ports(cfg)
    if plist:
        argv += ["-p", ",".join(plist)]
    if action:
        argv += ["-a", action]
    return argv


def probe(cfg):
    """Return (ok, output). ok is False if the binary is missing or the hub probe fails."""
    binary = _which(uhubctl_bin(cfg))
    if not binary:
        return False, "uhubctl not found (%s)" % uhubctl_bin(cfg)
    try:
        r = _run(cfg, [binary, "-l", hub(cfg)])
    except VbusError as e:
        return False, str(e)
    if r.returncode != 0:
        return False, "uhubctl -l %s exit %d: %s" % (hub(cfg), r.returncode, (r.stdout or "").strip())
    return True, r.stdout or ""


def available(cfg):
    ok, _ = probe(cfg)
    return ok


def wait_for_hub(cfg, log, timeout=INIT_HUB_WAIT):
    """Poll until uhubctl can see the configured hub, or timeout. Returns (ok, detail)."""
    end = time.time() + timeout
    last = "uhubctl not probed"
    while True:
        ok, detail = probe(cfg)
        if ok:
            return True, detail
        last = detail
        if time.time() >= end:
            return False, last
        time.sleep(min(0.5, max(0.05, end - time.time())))


def _write_state(cfg, power, action):
    payload = {
        "power": power,
        "hub": hub(cfg),
        "ports": cfg.get("vbus", "ports").strip(),
        "action": action,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        common.atomic_write(state_path(cfg), json.dumps(payload, indent=1, sort_keys=True) + "\n")
    except OSError:
        pass


def read_state(cfg):
    try:
        with open(state_path(cfg)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _list_status(cfg):
    r = _run(cfg, _uhubctl_argv(cfg))
    return r.returncode, r.stdout or ""


def power_on(cfg, log):
    ok, detail = probe(cfg)
    if not ok:
        log.error("VBUS ON refused: %s", detail)
        return False
    try:
        r = _run(cfg, _uhubctl_argv(cfg, "on"))
    except VbusError as e:
        log.error("VBUS ON failed: %s", e)
        return False
    if r.returncode != 0:
        log.error("VBUS ON: uhubctl exit %d: %s", r.returncode, (r.stdout or "").strip())
        return False
    rc, out = _list_status(cfg)
    if rc != 0 or not power_matches(cfg, out, True):
        log.error("VBUS ON: hub %s did not report power on: %s", hub(cfg), out.strip())
        return False
    _write_state(cfg, "on", "on")
    log.info("VBUS ON hub %s ports %s", hub(cfg), ",".join(ports(cfg)) or "all")
    return True


def power_off(cfg, log, retries=OFF_RETRIES):
    """Turn VBUS off, retrying and verifying via uhubctl -l. Does not check mounts."""
    last = ""
    for attempt in range(1, retries + 1):
        try:
            r = _run(cfg, _uhubctl_argv(cfg, "off"))
        except VbusError as e:
            last = str(e)
            log.warning("VBUS OFF attempt %d/%d failed: %s", attempt, retries, last)
            time.sleep(0.3)
            continue
        if r.returncode != 0:
            last = "uhubctl exit %d: %s" % (r.returncode, (r.stdout or "").strip())
            log.warning("VBUS OFF attempt %d/%d failed: %s", attempt, retries, last)
            time.sleep(0.3)
            continue
        try:
            rc, out = _list_status(cfg)
        except VbusError as e:
            last = str(e)
            log.warning("VBUS OFF verify attempt %d/%d failed: %s", attempt, retries, last)
            time.sleep(0.3)
            continue
        if rc == 0 and power_matches(cfg, out, False):
            dwell = _float(cfg, "off_dwell_seconds", 3)
            if dwell > 0:
                time.sleep(dwell)
            _write_state(cfg, "off", "off")
            log.info("VBUS OFF hub %s ports %s", hub(cfg), ",".join(ports(cfg)) or "all")
            return True
        last = "hub still reports power on: %s" % out.strip()
        log.warning("VBUS OFF attempt %d/%d: %s", attempt, retries, last)
        time.sleep(0.3)
    log.error("VBUS OFF failed after %d attempts: %s", retries, last)
    return False


def refuse_if_mounted(cfg, log, mountinfo=None):
    mounts = active_mnt_mounts(run_dir(cfg), mountinfo or mountinfo_path())
    if mounts:
        log.error("refusing VBUS OFF: DX8 mount still active: %s", ", ".join(mounts))
        return True
    return False


def power_off_if_safe(cfg, log, mountinfo=None, lock_wait=EX_LOCK_WAIT):
    """Exclusive vbus.lock, mountinfo check, then VBUS OFF. Returns True on success."""
    try:
        with Flock(lock_path(cfg), exclusive=True, wait=lock_wait, blocking=True):
            if refuse_if_mounted(cfg, log, mountinfo):
                return False
            return power_off(cfg, log)
    except LockTimeout as e:
        log.error("refusing VBUS OFF: %s (an offload still holds vbus.lock)", e)
        return False


def _usb_block_devs():
    try:
        return {d["dev"] for d in copier.list_usb_block_devices()}
    except Exception:
        return set()


def wait_for_devices(cfg, log):
    """After VBUS ON: wait up to settle_seconds, then quiet_seconds after last enumeration."""
    settle = _float(cfg, "settle_seconds", 15)
    quiet = _float(cfg, "quiet_seconds", 3)
    start = time.time()
    deadline = start + settle
    if _window_deadline is not None:
        deadline = min(deadline, _window_deadline)
    seen = set()
    quiet_until = None
    while True:
        now = time.time()
        current = _usb_block_devs()
        new = current - seen
        if new:
            seen |= current
            quiet_until = now + quiet
            log.info("VBUS window: USB block device(s) %s", ", ".join(sorted(new)))
        if seen and quiet_until is not None and now >= quiet_until:
            break
        if now >= deadline:
            break
        time.sleep(min(0.2, max(0.05, deadline - now)))
    if not seen:
        log.info("VBUS window: no USB block device within settle_seconds=%.1f", settle)
    elif quiet_until is not None:
        log.info("VBUS window: enumeration quiet; %d USB block device(s)", len(seen))


def _raise_exit(signum, _frame):
    raise SystemExit(128 + signum)


@contextmanager
def scan_window(cfg, log, mountinfo=None):
    """VBUS ON, wait for devices, yield, then exclusive lock + mount check + VBUS OFF.

    Yields:
      "gated"     window is open, caller should scan
      "fail-open" uhubctl missing or hub probe failed; caller should scan always-on
      "busy"      another window holds the scan lock; caller should skip
    """
    global _window_deadline
    ok, detail = probe(cfg)
    if not ok:
        log.error("VBUS gating enabled but uhubctl/hub probe failed (%s); "
                  "falling back to always-on scan so offloads are not skipped", detail)
        yield "fail-open"
        return

    try:
        window_lock = Flock(window_lock_path(cfg), exclusive=True, wait=0, blocking=False)
        window_lock.__enter__()
    except LockTimeout:
        log.info("VBUS window already running; skipping this scan")
        yield "busy"
        return

    old_term = signal.getsignal(signal.SIGTERM)
    old_int = signal.getsignal(signal.SIGINT)
    powered = False
    off_ok = True
    max_window = _float(cfg, "max_window_seconds", 240)
    _window_deadline = time.time() + max_window
    try:
        signal.signal(signal.SIGTERM, _raise_exit)
        signal.signal(signal.SIGINT, _raise_exit)
        if not power_on(cfg, log):
            log.error("VBUS ON failed; falling back to always-on scan for this run")
            yield "fail-open"
            return
        powered = True
        wait_for_devices(cfg, log)
        yield "gated"
    finally:
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)
        try:
            if powered:
                if not power_off_if_safe(cfg, log, mountinfo=mountinfo):
                    off_ok = False
        finally:
            _window_deadline = None
            window_lock.__exit__(None, None, None)
        if powered and not off_ok:
            raise PowerOffFailed("VBUS OFF failed")


TIMER_DROPIN = """# OnUnitActiveSec= clears every prior monotonic timer, including OnBootSec=2min
# from the base unit. Re-declare OnActiveSec=2min so the scan still fires 2
# minutes after boot activation and 2 minutes after a manual timer restart.
[Timer]
OnUnitActiveSec=
OnActiveSec=2min
OnUnitActiveSec=10min
"""

SERVICE_DROPIN = """[Service]
TimeoutStartSec=5min
"""


def dropin_paths(root="/"):
    base = os.path.join(root, "etc/systemd/system")
    return (
        os.path.join(base, "dx8-offload-scan.timer.d", "10-vbus.conf"),
        os.path.join(base, "dx8-offload-scan.service.d", "10-vbus.conf"),
    )


def apply_dropins(cfg, root="/", log=None):
    """Write or remove the 10-minute / 5-minute systemd drop-ins. Returns True if gating is on."""
    timer_path, service_path = dropin_paths(root)
    if enabled(cfg):
        common.atomic_write(timer_path, TIMER_DROPIN)
        common.atomic_write(service_path, SERVICE_DROPIN)
        if log:
            log.info("wrote VBUS systemd drop-ins under %s", os.path.join(root, "etc/systemd/system"))
        return True
    for p in (timer_path, service_path):
        try:
            os.unlink(p)
        except OSError:
            pass
        d = os.path.dirname(p)
        try:
            os.rmdir(d)
        except OSError:
            pass
    if log:
        log.info("VBUS gating disabled; removed systemd drop-ins if present")
    return False
