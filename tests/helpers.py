import configparser
import hashlib
import http.server
import json
import os
import shutil
import socketserver
import stat
import sys
import tempfile
import threading
import unittest
import xml.sax.saxutils as xs
from urllib.parse import urlparse, parse_qs, unquote

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "lib"))

from dx8offload import common, s3  # noqa: E402

SN1, SN2 = "2603000001", "2604000002"


def make_log(sn, nnn, ch=1, rows=40, complete=True, prog="Storage"):
    """Return (name, bytes) for a DX8-looking log (CRLF, header with SN)."""
    name = "LiPo[%s_%d_CH%d].txt" % (prog, nnn, ch)
    body = "@Model:DX8; Fireware:V1.18; Hardware:V1.00; SN:%s\r\n\r\n" % sn
    for i in range(rows):
        body += "$%d;1;%d;1;0;0;28123;22299;0;299;0;3710;3714;3714;3723;3714;3726;0;0;37\r\n" % (ch, i * 1000)
    body += "$%d;130;%d;437;442;441;443;442;428;0;0;15;31\r\n" % (ch, rows * 1000)
    data = body.encode()
    if not complete:
        data = data[:-7]  # cut in the middle of the last line: no trailing newline
    return name, data


def tree_digest(root):
    """Checksum of a directory tree: names, types, modes, sizes, mtimes and file contents."""
    h = hashlib.sha256()
    for d, dirs, files in os.walk(root):
        dirs.sort()
        for n in sorted(dirs + files):
            p = os.path.join(d, n)
            st = os.lstat(p)
            h.update(("%s|%o|%d|%d\n" % (os.path.relpath(p, root), st.st_mode, st.st_size, st.st_mtime_ns)).encode())
            if stat.S_ISREG(st.st_mode):
                h.update(common.sha256_file(p).encode())
    return h.hexdigest()


def rd(path, mode="rb"):
    with open(path, mode) as f:
        return f.read()


class Card:
    """A fake charger card: a read-only directory tree Junsi/DX8/Log/*.txt (plus a 'device node' stub)."""

    def __init__(self, tmp, label):
        self.root = os.path.join(tmp, "card-" + label)
        self.log = os.path.join(self.root, "Junsi", "DX8", "Log")
        os.makedirs(self.log)
        self.dev = os.path.join(tmp, "dev-" + label)
        with open(self.dev, "w") as f:
            f.write(self.root)
        self.freeze()

    def _w(self, on):
        for d, dirs, files in os.walk(self.root):
            for n in dirs:
                os.chmod(os.path.join(d, n), 0o755 if on else 0o555)
            for n in files:
                os.chmod(os.path.join(d, n), 0o644 if on else 0o444)
        os.chmod(self.root, 0o755 if on else 0o555)

    def freeze(self):
        self._w(False)

    def set_files(self, files, mtime=1700000000):
        """Test-side only: (re)build the card content, as if the charger wrote it. Then freeze again."""
        self._w(True)
        for n, data in files:
            p = os.path.join(self.log, n)
            with open(p, "wb") as f:
                f.write(data)
            os.utime(p, (mtime, mtime))
        self.freeze()

    def digest(self):
        return tree_digest(self.root)

    def cleanup(self):
        self._w(True)


class Env(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dx8test-")
        self.cards = []
        self.addCleanup(self._cleanup)
        self.archive = os.path.join(self.tmp, "srv")
        self.state = os.path.join(self.tmp, "state")
        self.run_dir = os.path.join(self.tmp, "run")
        self.shim_log = os.path.join(self.tmp, "shim.log")
        open(self.shim_log, "w").close()
        self.uhubctl_state = os.path.join(self.tmp, "uhubctl.state")
        with open(self.uhubctl_state, "w") as f:
            f.write("on\n")
        self.conf = os.path.join(self.tmp, "dx8.conf")
        self.write_conf()
        os.environ["SHIM_LOG"] = self.shim_log
        os.environ["SHIM_UHUBCTL_STATE"] = self.uhubctl_state

    def _cleanup(self):
        for c in self.cards:
            c.cleanup()
        shutil.rmtree(self.tmp, ignore_errors=True)
        os.environ.pop("SHIM_LOG", None)
        os.environ.pop("SHIM_MOUNT_FAIL", None)
        os.environ.pop("SHIM_UHUBCTL_STATE", None)
        os.environ.pop("SHIM_UHUBCTL_PROBE_FAIL", None)
        os.environ.pop("SHIM_UHUBCTL_OFF_FAIL", None)
        os.environ.pop("DX8_OFFLOAD_MOUNTINFO", None)
        os.environ.pop("DX8_VBUS_INIT_WAIT", None)

    def write_conf(self, extra=None):
        cp = configparser.ConfigParser(interpolation=None)
        cp.optionxform = str
        shims = os.path.join(HERE, "shims")
        cp["general"] = {"archive_dir": self.archive, "state_dir": self.state, "run_dir": self.run_dir, "log_file": ""}
        cp["device"] = {"verify_mountinfo": "false", "mount_retries": "1", "mount_retry_delay": "0"}
        cp["chargers"] = {"DX8-1": SN1, "DX8-2": SN2}
        cp["commands"] = {"mount": shims + "/mount", "umount": shims + "/umount", "blockdev": shims + "/blockdev",
                          "uhubctl": shims + "/uhubctl"}
        for sec, kv in (extra or {}).items():
            if sec not in cp:
                cp[sec] = {}
            cp[sec].update(kv)
        with open(self.conf, "w") as f:
            cp.write(f)

    def card(self, label):
        c = Card(self.tmp, label)
        self.cards.append(c)
        return c

    def offloader(self):
        from dx8offload import copier
        cfg = common.load_config(self.conf)
        log = common.setup_logging("", name="dx8test")
        import logging
        log.setLevel(logging.CRITICAL)
        return copier.Offloader(cfg, log, lock_wait=2)

    def cli(self, *args, env=None):
        import subprocess
        e = dict(os.environ)
        e.update(env or {})
        r = subprocess.run([sys.executable, os.path.join(ROOT, "bin", "dx8-offload"), "-c", self.conf] + list(args),
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, env=e)
        return r.returncode, r.stdout

    def archived(self, *parts):
        return os.path.join(self.archive, *parts)

    def staging_empty(self):
        d = self.archived(".staging")
        return (not os.path.isdir(d)) or os.listdir(d) == []

    def leftovers(self):
        """Any temp/partial files anywhere in the archive?"""
        bad = []
        for d, dirs, files in os.walk(self.archive):
            for n in files:
                if n.startswith(".tmp") or n.endswith(".part") or d.endswith(".staging"):
                    bad.append(os.path.join(d, n))
        return bad

    def shim_calls(self):
        with open(self.shim_log) as f:
            return f.read().splitlines()


# ---------------------------------------------------------------- fake S3 server

class FakeS3(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, ak="AKTEST", sk="SKTEST/secret"):
        http.server.HTTPServer.__init__(self, ("127.0.0.1", 0), _H)
        self.objs = {}
        self.ak, self.sk = ak, sk
        self.log = []          # (method, key) of every request that reached the store logic
        self.puts = []         # keys of PUTs that were stored
        self.drop = []         # list of ("put"|"put-after-store", predicate(key)) one-shot fault injections
        self.scripted = []     # list of (method, predicate(key), status) one-shot responses after auth
        self.saw_412 = []      # keys that got If-None-Match 412
        self.put_meta = []     # (key, signed_headers, if-none-match) for every authenticated PUT
        self.lock = threading.Lock()

    @property
    def endpoint(self):
        return "http://127.0.0.1:%d" % self.server_address[1]

    def start(self):
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self

    def stop(self):
        self.shutdown()
        self.server_close()


class _H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _reply(self, code, body=b"", headers=None):
        self.send_response(code)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _auth_ok(self, body):
        srv = self.server
        a = self.headers.get("Authorization", "")
        try:
            cred = a.split("Credential=")[1].split(",")[0]
            signed = a.split("SignedHeaders=")[1].split(",")[0]
            got = a.split("Signature=")[1]
        except IndexError:
            return False
        ak, scope = cred.split("/", 1)
        if ak != srv.ak:
            return False
        if self.headers.get("x-amz-content-sha256") != hashlib.sha256(body).hexdigest():
            return False
        hdrs = {n: self.headers.get(n) for n in signed.split(";")}
        u = urlparse(self.path)
        q = s3.canonical_query({k: v[0] for k, v in parse_qs(u.query, keep_blank_values=True).items()})
        amzdate = self.headers["x-amz-date"]
        region = scope.split("/")[1]
        want, _, _ = s3.signature(self.command, u.path, q, hdrs, self.headers["x-amz-content-sha256"], srv.sk, region, "s3", amzdate)
        return want == got

    def _handle(self):
        srv = self.server
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else b""
        if not self._auth_ok(body):
            return self._reply(403, b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
        u = urlparse(self.path)
        parts = unquote(u.path).lstrip("/").split("/", 1)
        key = parts[1] if len(parts) > 1 else ""
        with srv.lock:
            srv.log.append((self.command, key))
            if self.command == "PUT":
                auth = self.headers.get("Authorization", "")
                signed = auth.split("SignedHeaders=")[1].split(",")[0] if "SignedHeaders=" in auth else ""
                srv.put_meta.append((key, signed, self.headers.get("If-None-Match")))
            for i, (method, pred, status) in enumerate(srv.scripted):
                if method == self.command and pred(key):
                    srv.scripted.pop(i)
                    return self._reply(status, b"<Error><Code>ConditionalRequestConflict</Code></Error>")
            if self.command == "PUT":
                for i, (mode, pred) in enumerate(srv.drop):
                    if pred(key):
                        srv.drop.pop(i)
                        if mode == "put-after-store" and key not in srv.objs:
                            srv.objs[key] = body
                            srv.puts.append(key)
                        self.close_connection = True
                        self.connection.close()
                        return
                if self.headers.get("If-None-Match") == "*" and key in srv.objs:
                    srv.saw_412.append(key)
                    return self._reply(412, b"<Error><Code>PreconditionFailed</Code></Error>")
                srv.objs[key] = body
                srv.puts.append(key)
                return self._reply(200, b"", {"ETag": '"x"'})
            if self.command in ("GET", "HEAD") and key:
                if key in srv.objs:
                    return self._reply(200, srv.objs[key])
                return self._reply(404, b"<Error><Code>NoSuchKey</Code></Error>")
            if self.command == "GET":  # list
                q = parse_qs(u.query)
                prefix = q.get("prefix", [""])[0]
                keys = sorted(k for k in srv.objs if k.startswith(prefix))
                tok = q.get("continuation-token", [None])[0]
                start = int(tok) if tok else 0
                page = keys[start:start + 2]  # tiny pages to exercise pagination
                more = start + 2 < len(keys)
                xml = "<ListBucketResult xmlns='http://s3.amazonaws.com/doc/2006-03-01/'><IsTruncated>%s</IsTruncated>" % str(more).lower()
                if more:
                    xml += "<NextContinuationToken>%d</NextContinuationToken>" % (start + 2)
                for k in page:
                    xml += "<Contents><Key>%s</Key><Size>%d</Size></Contents>" % (xs.escape(k), len(srv.objs[k]))
                xml += "</ListBucketResult>"
                return self._reply(200, xml.encode(), {"Content-Type": "application/xml"})
        self._reply(405)

    do_GET = do_PUT = do_HEAD = _handle
