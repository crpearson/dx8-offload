"""Reference puller: fetch DX8 logs from the bucket, verify them, rebuild the original files.

Runs wherever Lary's validation step runs (NOT on the Pi, NOT in the site build). It needs only
READ credentials. Output is a plain folder per charger serial with the original file names:

    <out>/<SN>/LiPo[Storage_112_CH1].txt
    <out>/<SN>/MANIFEST.sha256
    <out>/PULL_REPORT.json

That folder is what goes into Lary's mapping and validation; nothing here publishes anything.
A file is written only if its manifest exists AND the downloaded bytes match the manifest's
size and sha256 AND it ends on a newline.
"""
import argparse
import hashlib
import json
import os
import sys

from . import common, s3, uploader


def common_read(path):
    if not os.path.exists(path):
        return b""
    with open(path, "rb") as f:
        return f.read()


def client(env):
    return s3.S3Client(env["DX8_S3_ENDPOINT"], env["DX8_S3_BUCKET"], env["DX8_S3_ACCESS_KEY_ID"],
                       env["DX8_S3_SECRET_ACCESS_KEY"], env.get("DX8_S3_REGION", "auto"))


def pull(c, prefix, out, only_sn=None, log=print):
    prefix = prefix.strip("/")
    keys = {k: size for k, size in c.list(prefix + "/")}
    manifests = sorted(k for k in keys if k.endswith(".manifest.json"))
    report = {"ok": [], "bad": [], "incomplete": [], "conflicts": [], "superseded": [], "unchanged": []}
    state_path = os.path.join(out, ".pull-state.json")
    try:
        with open(state_path) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}

    for k in sorted(keys):
        if not k.endswith(".manifest.json") and k + ".manifest.json" not in keys:
            report["incomplete"].append({"key": k, "why": "no manifest yet (upload not acknowledged)"})

    versions = {}  # (rel, name) -> [dict(manifest, data)]
    for mk in manifests:
        fk = mk[:-len(".manifest.json")]
        try:
            man = json.loads(c.get(mk))
            parts = fk[len(prefix) + 1:].split("/")
            rel, sha, name = "/".join(parts[:-2]), parts[-2], parts[-1]
            if only_sn and man.get("sn") != only_sn:
                continue
            if (man.get("sha256"), man.get("name"), man.get("archive_dir")) != (sha, name, rel):
                raise ValueError("manifest does not match its key")
            if fk not in keys:
                report["incomplete"].append({"key": fk, "why": "manifest without file"})
                continue
            if state.get(mk) == sha and os.path.exists(os.path.join(out, rel, name)) \
                    and common.sha256_file(os.path.join(out, rel, name)) == sha:
                report["unchanged"].append(fk)
                versions.setdefault((rel, name), []).append({"man": man, "data": None, "key": fk, "mk": mk})
                continue
            data = c.get(fk)
            if len(data) != man["bytes"]:
                raise ValueError("size %d != manifest %d" % (len(data), man["bytes"]))
            if hashlib.sha256(data).hexdigest() != sha:
                raise ValueError("sha256 mismatch")
            if not data.endswith(b"\n"):
                raise ValueError("does not end on a complete line")
            if data.count(b"\n") != man.get("lines", data.count(b"\n")):
                raise ValueError("line count mismatch")
            versions.setdefault((rel, name), []).append({"man": man, "data": data, "key": fk, "mk": mk})
        except (ValueError, KeyError, s3.S3Error) as e:
            report["bad"].append({"key": mk, "why": str(e)})
            log("BAD  %s: %s" % (mk, e))

    for (rel, name), vs in sorted(versions.items()):
        vs.sort(key=lambda v: v["man"]["bytes"])
        best = vs[-1]
        dest = os.path.join(out, rel, name)
        if best["data"] is not None:
            common.atomic_write(dest, best["data"])
            log("OK   %s/%s (%d bytes)" % (rel, name, best["man"]["bytes"]))
            report["ok"].append({"sn": best["man"]["sn"], "name": name, "sha256": best["man"]["sha256"]})
        state[best["mk"]] = best["man"]["sha256"]
        full = common_read(dest)
        for v in vs[:-1]:
            if v["data"] is not None and not full.startswith(v["data"]):
                cdir = os.path.join(out, rel, "_conflicts", v["man"]["sha256"][:12])
                common.atomic_write(os.path.join(cdir, name), v["data"])
                report["conflicts"].append({"sn": v["man"]["sn"], "name": name, "sha256": v["man"]["sha256"]})
                log("CONFLICT %s/%s: older version is not a prefix of the newest" % (rel, name))
            else:
                report["superseded"].append({"name": name, "sha256": v["man"]["sha256"]})

    for rel in sorted({r for r, _ in versions}):
        d = os.path.join(out, rel)
        lines = []
        for n in sorted(os.listdir(d)):
            p = os.path.join(d, n)
            if os.path.isfile(p) and n.lower().endswith(".txt"):
                lines.append("%s  %s" % (common.sha256_file(p), n))
        common.atomic_write(os.path.join(d, "MANIFEST.sha256"), "\n".join(lines) + "\n")
    common.atomic_write(state_path, json.dumps(state, indent=1, sort_keys=True))
    common.atomic_write(os.path.join(out, "PULL_REPORT.json"), json.dumps(report, indent=1))
    return report


def main(argv=None):
    ap = argparse.ArgumentParser(prog="dx8-pull", description="Fetch + verify DX8 logs from the bucket into a plain folder per serial.")
    ap.add_argument("--out", required=True)
    ap.add_argument("--env", help="env file with DX8_S3_* (read-only credentials); default: process environment")
    ap.add_argument("--prefix", default=None)
    ap.add_argument("--sn", help="only this serial number")
    a = ap.parse_args(argv)
    env = dict(os.environ)
    if a.env:
        env.update(uploader.read_env_file(a.env))
    missing = [k for k in uploader.REQUIRED if not env.get(k)]
    if missing:
        print("missing:", ", ".join(missing), file=sys.stderr)
        return 2
    r = pull(client(env), a.prefix or env.get("DX8_S3_PREFIX", "dx8"), a.out, a.sn)
    print("pulled ok=%d unchanged=%d bad=%d incomplete=%d conflicts=%d (report: %s/PULL_REPORT.json)" % (
        len(r["ok"]), len(r["unchanged"]), len(r["bad"]), len(r["incomplete"]), len(r["conflicts"]), a.out))
    return 3 if (r["bad"] or r["conflicts"]) else 0


if __name__ == "__main__":
    sys.exit(main())
