"""Upload archived logs to S3-compatible object storage (Cloudflare R2 or AWS S3).

Design:
  * The local archive (/srv/dx8-logs/<SN>/) stays the source of truth; this only pushes copies.
  * Object keys are immutable and content-addressed per file:
        <prefix>/<SN>/<sha256>/<original name>                  (the log, byte-identical)
        <prefix>/<SN>/<sha256>/<original name>.manifest.json    (commit marker, written LAST)
    A log that later grew gets a new sha256 -> new key. Re-uploading identical content is a no-op,
    so retries never duplicate. The manifest PUT (If-None-Match: *) is the acknowledgement.
    412 Precondition Failed means that key is already stored (success, not retried). AWS may
    return 409 ConditionalRequestConflict for a race; that is retried.
  * A puller treats a file as complete only if the manifest exists and the file's size and sha256
    match the manifest.
  * Switched off until configured: needs DX8_UPLOAD_ENABLED=1 plus credentials in a root-only env file.
"""
import argparse
import datetime
import hashlib
import json
import os
import socket
import sys
import time

from . import common, s3

DEFAULT_ENV = "/etc/dx8-offload/upload.env"
REQUIRED = ("DX8_S3_ENDPOINT", "DX8_S3_BUCKET", "DX8_S3_ACCESS_KEY_ID", "DX8_S3_SECRET_ACCESS_KEY")
MAX_FILE = 64 * 1024 * 1024


def read_env_file(path):
    env = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            env[k.strip()] = v
    return env


def load_env(path, log, need_enabled=True):
    """Return env dict, or None if upload is not configured/enabled (reason is logged)."""
    if not os.path.exists(path):
        log.info("upload not configured (%s missing): nothing to do", path)
        return None
    st = os.stat(path)
    if st.st_mode & 0o077:
        log.error("%s must not be readable by group/others (chmod 600, owner root); refusing to use it", path)
        raise SystemExit(1)
    env = read_env_file(path)
    if need_enabled and env.get("DX8_UPLOAD_ENABLED", "0").strip() not in ("1", "true", "yes"):
        log.info("upload is switched off (DX8_UPLOAD_ENABLED is not 1 in %s): nothing to do", path)
        return None
    missing = [k for k in REQUIRED if not env.get(k) or env[k].startswith("CHANGE_ME")]
    if missing:
        log.error("upload enabled but %s not set in %s", ", ".join(missing), path)
        raise SystemExit(1)
    return env


def client_from_env(env):
    """Shared by the uploader and the puller so region and addressing stay in one place."""
    return s3.S3Client(env["DX8_S3_ENDPOINT"], env["DX8_S3_BUCKET"], env["DX8_S3_ACCESS_KEY_ID"],
                       env["DX8_S3_SECRET_ACCESS_KEY"], env.get("DX8_S3_REGION", "auto"),
                       addressing=env.get("DX8_S3_ADDRESSING_STYLE", "auto"))


def archive_files(archive):
    """Yield (relative dir, name, path) for log files in the archive; skips dot-dirs, by-name, _conflicts."""
    for root, dirs, files in os.walk(archive):
        rel = os.path.relpath(root, archive)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in ("by-name", "_conflicts"))
        if rel == ".":
            continue
        for n in sorted(files):
            if n.startswith(".") or not n.lower().endswith(".txt"):
                continue
            yield rel, n, os.path.join(root, n)


def keys_for(prefix, rel, name, sha):
    base = "/".join([p for p in (prefix.strip("/"), rel, sha, name) if p])
    return base, base + ".manifest.json"


def build_manifest(rel, name, data, sha, charger_names):
    sn = rel.split(os.sep)[0]
    m = {"schema": 1, "sn": sn, "charger": charger_names.get(sn, ""), "name": name,
         "bytes": len(data), "lines": data.count(b"\n"), "sha256": sha,
         "complete": data.endswith(b"\n"), "archive_dir": rel.replace(os.sep, "/"),
         "uploaded_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "source_host": socket.gethostname()}
    m.update(common.parse_log_name(name))
    return m


class Uploader:
    def __init__(self, cfg, log, client, prefix="dx8", retries=3, backoff=2.0):
        self.cfg, self.log, self.c = cfg, log, client
        self.prefix, self.retries, self.backoff = prefix, retries, backoff
        self.archive = cfg.get("general", "archive_dir")
        self.state_path = os.path.join(cfg.get("general", "state_dir"), "upload-acked.json")
        try:
            with open(self.state_path) as f:
                self.acked = json.load(f)
        except (OSError, ValueError):
            self.acked = {}
        self.names = {sn.strip(): n for n, sn in cfg["chargers"].items() if sn.strip()}

    def _save(self):
        common.atomic_write(self.state_path, json.dumps(self.acked, indent=1, sort_keys=True), 0o600)

    def _retry(self, fn):
        for i in range(self.retries):
            try:
                return fn()
            except s3.NetworkError as e:
                err = e
            except s3.S3Error as e:
                # 429 throttling, 5xx, and 409 ConditionalRequestConflict (AWS If-None-Match race)
                # are worth another try. 412 never arrives here: put() returns "exists".
                if e.status < 500 and e.status not in (429, 409):
                    raise  # credentials/permissions/config problem: do not hammer
                err = e
            if i + 1 < self.retries:
                self.log.warning("retry %d/%d after: %s", i + 1, self.retries, err)
                time.sleep(self.backoff * (i + 1))
        raise err

    def run(self, dry_run=False):
        """Returns dict(uploaded, skipped, failed). Stops at first network/auth failure (retry next run)."""
        res = {"uploaded": 0, "skipped": 0, "failed": 0}
        for rel, name, path in archive_files(self.archive):
            st = os.stat(path)
            if st.st_size > MAX_FILE:
                self.log.error("%s/%s is %d bytes, over the %d byte safety limit; skipped", rel, name, st.st_size, MAX_FILE)
                res["failed"] += 1
                continue
            with open(path, "rb") as f:
                data = f.read()
            if not data.endswith(b"\n"):
                self.log.warning("%s/%s does not end on a newline (should not be in the archive); not uploading", rel, name)
                res["failed"] += 1
                continue
            sha = hashlib.sha256(data).hexdigest()
            key, mkey = keys_for(self.prefix, rel.replace(os.sep, "/"), name, sha)
            if mkey in self.acked:
                res["skipped"] += 1
                continue
            if dry_run:
                self.log.info("DRY-RUN would upload %s (%d bytes)", key, len(data))
                res["uploaded"] += 1
                continue
            try:
                if self._retry(lambda: self.c.head(mkey)) is not None:
                    self.log.info("already on remote: %s", key)
                    self.acked[mkey] = sha
                    self._save()
                    res["skipped"] += 1
                    continue
                self._retry(lambda: self.c.put(key, data, "text/plain", if_none_match=True))
                man = json.dumps(build_manifest(rel, name, data, sha, self.names), indent=1, sort_keys=True).encode()
                self._retry(lambda: self.c.put(mkey, man, "application/json", if_none_match=True))
            except s3.NetworkError as e:
                self.log.warning("network problem, stopping; will retry next run: %s", e)
                res["failed"] += 1
                break
            except s3.S3Error as e:
                self.log.error("remote refused %s: %s (check credentials/permissions); stopping", key, e)
                res["failed"] += 1
                break
            self.acked[mkey] = sha
            self._save()
            self.log.info("UPLOADED %s (%d bytes) sha256=%s", key, len(data), sha[:16])
            res["uploaded"] += 1
        self.log.info("upload done: %s", ", ".join("%s=%d" % kv for kv in res.items()))
        return res


def main(argv=None):
    ap = argparse.ArgumentParser(prog="dx8-upload", description="Push archived DX8 logs to S3-compatible storage (off until configured).")
    ap.add_argument("-c", "--config")
    ap.add_argument("--env", default=os.environ.get("DX8_UPLOAD_ENV", DEFAULT_ENV), help="root-only env file with credentials")
    ap.add_argument("--check", action="store_true", help="validate configuration and test the connection (lists 1 object), upload nothing")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)
    cfg = common.load_config(a.config)
    log = common.setup_logging(cfg.get("general", "log_file"), name="dx8-upload", verbose=a.verbose)
    env = load_env(a.env, log, need_enabled=not a.check)
    if env is None:
        return 0
    try:
        c = client_from_env(env)
    except ValueError as e:
        log.error("bad S3 configuration: %s", e)
        return 1
    if a.check:
        try:
            n = len(list(zip(range(1), c.list(env.get("DX8_S3_PREFIX", "dx8").strip("/") + "/"))))
            print("OK: authenticated, bucket reachable (%d object(s) seen under prefix)" % n)
            return 0
        except (s3.S3Error, s3.NetworkError) as e:
            print("FAILED:", e)
            return 1
    up = Uploader(cfg, log, c, prefix=env.get("DX8_S3_PREFIX", "dx8"))
    res = up.run(dry_run=a.dry_run)
    return 75 if res["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
