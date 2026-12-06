"""MANUAL FALLBACK: build a dated tar.gz of archived logs not yet tarred, original names kept.

    dx8-make-tarball [--all] [--out DIR]

Layout inside the tar.gz (what Lary's tar.gz upload flow expects, one folder per serial):
    <SN>/LiPo[Storage_112_CH1].txt ...
State of "already tarred" is kept in <state_dir>/tarred.json (sha256 per file), so a re-run only
packs new or grown logs. Nothing is uploaded.
"""
import argparse
import json
import os
import sys
import tarfile
import time

from . import common, uploader


def main(argv=None):
    ap = argparse.ArgumentParser(prog="dx8-make-tarball")
    ap.add_argument("-c", "--config")
    ap.add_argument("--all", action="store_true", help="include everything, ignore tarred state")
    ap.add_argument("--out", help="output directory (default <archive>/_tarballs)")
    a = ap.parse_args(argv)
    cfg = common.load_config(a.config)
    arch = cfg.get("general", "archive_dir")
    out = a.out or os.path.join(arch, "_tarballs")
    sp = os.path.join(cfg.get("general", "state_dir"), "tarred.json")
    try:
        with open(sp) as f:
            done = json.load(f)
    except (OSError, ValueError):
        done = {}
    todo = []
    for rel, name, path in uploader.archive_files(arch):
        if rel.startswith("_tarballs"):
            continue
        sha = common.sha256_file(path)
        k = rel + "/" + name
        if a.all or done.get(k) != sha:
            todo.append((k, path, sha))
    if not todo:
        print("nothing new to pack")
        return 0
    os.makedirs(out, exist_ok=True)
    tar_path = os.path.join(out, "dx8-logs-%s.tar.gz" % time.strftime("%Y%m%d-%H%M%S"))
    tmp = tar_path + ".part"
    with tarfile.open(tmp, "w:gz") as t:
        for k, path, sha in todo:
            ti = t.gettarinfo(path, arcname=k)
            ti.uid = ti.gid = 0
            ti.uname = ti.gname = ""
            with open(path, "rb") as f:
                t.addfile(ti, f)
    os.replace(tmp, tar_path)
    for k, path, sha in todo:
        done[k] = sha
    common.atomic_write(sp, json.dumps(done, indent=1, sort_keys=True))
    print("%s (%d file(s), sha256 %s)" % (tar_path, len(todo), common.sha256_file(tar_path)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
