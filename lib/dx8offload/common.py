"""Shared helpers: config, logging, hashing, header/name parsing. Python 3.9+ stdlib only."""
import configparser
import hashlib
import logging
import logging.handlers
import os
import re
import sys

DEFAULT_CONFIG = "/etc/dx8-offload/dx8-offload.conf"

DEFAULTS = {
    "general": {
        "archive_dir": "/srv/dx8-logs",
        "state_dir": "/var/lib/dx8-offload",
        "run_dir": "/run/dx8-offload",
        "log_file": "/var/log/dx8-offload/dx8-offload.log",
    },
    "device": {
        # BENCH-TEST VALUES: blank means "discover at runtime / match anything".
        "usb_vendor_id": "",
        "usb_product_id": "",
        "fstype": "",
        "mount_options": "ro,noexec,nosuid,nodev,noatime",
        "log_dir": "Junsi/DX8/Log",
        "include": "*.txt",
        "require_log_dir": "true",
        "verify_mountinfo": "true",
        "mount_retries": "3",
        "mount_retry_delay": "2",
    },
    "serials": {
        # "header": SN from the `SN:` field in each log's first line (authoritative).
        # Logs with no readable SN go to _unassigned/ and are never guessed.
        "sn_source": "header",
        "strict": "false",
    },
    "chargers": {
        # Friendly name = serial number. Fill in after the bench test shows the SNs.
        "DX8-1": "",
        "DX8-2": "",
    },
    "commands": {
        "mount": "mount",
        "umount": "umount",
        "blockdev": "blockdev",
        "uhubctl": "uhubctl",
    },
    "vbus": {
        # Opt-in USB VBUS gating (Pi 4 cold-boot enumeration hang). Off by default.
        "enabled": "false",
        "hub": "1-1",
        "ports": "",
        "settle_seconds": "15",
        "quiet_seconds": "3",
        "off_dwell_seconds": "3",
        "max_window_seconds": "240",
    },
}


def load_config(path=None):
    path = path or os.environ.get("DX8_OFFLOAD_CONF") or DEFAULT_CONFIG
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str  # keep DX8-1 case
    for sec, kv in DEFAULTS.items():
        cp[sec] = dict(kv)
    if os.path.exists(path):
        read = cp.read(path)
        if not read:
            raise SystemExit("cannot read config %s" % path)
    cp.conf_path = path
    return cp


def getbool(cp, sec, key):
    return cp.get(sec, key).strip().lower() in ("1", "true", "yes", "on")


def setup_logging(log_file, name="dx8", verbose=False):
    """Human-readable log to stderr (journal) and, when writable, a rotating file."""
    log = logging.getLogger(name)
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in list(log.handlers):
        log.removeHandler(h)
    fmt = logging.Formatter("%(asctime)s %(levelname)-5s %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    if log_file:
        try:
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            fh = logging.handlers.RotatingFileHandler(log_file, maxBytes=1000000, backupCount=5)
            fh.setFormatter(fmt)
            log.addHandler(fh)
        except OSError as e:
            log.warning("cannot open log file %s (%s); logging to stderr only", log_file, e)
    log.propagate = False
    return log


def sha256_file(path, bufsize=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path, data, mode=0o644):
    """Write bytes/str to path via temp file + rename (same directory)."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, ".tmp-%d-%s" % (os.getpid(), os.path.basename(path)))
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    fsync_dir(d)


_SN_RE = re.compile(rb"\bSN:\s*([A-Za-z0-9._-]{1,64})")
_NAME_RE = re.compile(r"^(?P<chem>[^\[\]]+)\[(?P<prog>.+)_(?P<nnn>\d+)_CH(?P<ch>\d+)\]\.txt$", re.I)


def parse_header_sn(first_line):
    """SN from a header like b'@Model:DX8; Fireware:V1.18; Hardware:V1.00; SN:2603000001'."""
    m = _SN_RE.search(first_line)
    return m.group(1).decode("ascii") if m else None


def parse_log_name(name):
    """Return dict(chem, program, nnn, channel) or {} when the name has another shape.

    Informational only (manifests). File names are never changed."""
    m = _NAME_RE.match(name)
    if not m:
        return {}
    return {"chem": m.group("chem"), "program": m.group("prog"),
            "nnn": int(m.group("nnn")), "channel": int(m.group("ch"))}


def safe_component(s):
    """A string safe to use as one path component, or None."""
    if s and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", s) and s not in (".", ".."):
        return s
    return None
