import datetime
import hashlib
import hmac
import json
import logging
import os
import re
import subprocess
import sys
import tarfile
import unittest

import helpers
from helpers import SN1, SN2, make_log
from dx8offload import common, copier, puller, s3, uploader


class UploadBase(helpers.Env):
    def setUp(self):
        helpers.Env.setUp(self)
        self.srv = helpers.FakeS3().start()
        self.addCleanup(self.srv.stop)
        self.cfg = common.load_config(self.conf)
        self.log = common.setup_logging("", name="dx8up")
        self.log.setLevel(logging.CRITICAL)
        self.files = {SN1: [make_log(SN1, 112, 1), make_log(SN1, 113, 2)], SN2: [make_log(SN2, 112, 1, rows=7)]}
        c = self.card("a")
        c.set_files(self.files[SN1])
        d = self.card("b")
        d.set_files(self.files[SN2])
        o = self.offloader()
        o.offload_dir(c.root)
        o.offload_dir(d.root)

    def client(self, **kw):
        a = dict(ak=self.srv.ak, sk=self.srv.sk)
        a.update(kw)
        return s3.S3Client(self.srv.endpoint, "bkt", a["ak"], a["sk"], "auto", timeout=5)

    def up(self, **kw):
        return uploader.Uploader(common.load_config(self.conf), self.log, self.client(**kw), backoff=0.01)

    def keys(self):
        return sorted(self.srv.objs)


class UploadTests(UploadBase):
    def test_sigv4_matches_aws_published_test_vector(self):
        sig, signed, scope = s3.signature(
            "GET", "/", "", {"host": "example.amazonaws.com", "x-amz-date": "20150830T123600Z"}, s3.EMPTY_SHA256,
            "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY", "us-east-1", "service", "20150830T123600Z")
        self.assertEqual(sig, "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31")

    def test_uploads_files_then_manifests_and_rerun_is_noop(self):
        r = self.up().run()
        self.assertEqual(r, {"uploaded": 3, "skipped": 0, "failed": 0})
        self.assertEqual(len(self.srv.objs), 6)           # 3 logs + 3 manifests
        name, data = self.files[SN1][0]
        import hashlib
        sha = hashlib.sha256(data).hexdigest()
        key = "dx8/%s/%s/%s" % (SN1, sha, name)
        self.assertEqual(self.srv.objs[key], data)         # byte-identical, original name kept in the key
        man = json.loads(self.srv.objs[key + ".manifest.json"])
        self.assertEqual((man["sn"], man["charger"], man["name"], man["nnn"], man["channel"], man["sha256"], man["bytes"], man["complete"]),
                         (SN1, "DX8-1", name, 112, 1, sha, len(data), True))
        self.assertEqual(man["lines"], data.count(b"\n"))
        # manifest is the commit marker: written after its file, for every file
        order = self.srv.puts
        for k in order:
            if k.endswith(".manifest.json"):
                self.assertLess(order.index(k[:-len(".manifest.json")]), order.index(k))
        puts = len(self.srv.puts)
        self.assertEqual(self.up().run(), {"uploaded": 0, "skipped": 3, "failed": 0})
        self.assertEqual(len(self.srv.puts), puts, "re-run must not PUT again")
        # lost local state: remote HEAD makes it a no-op, still no duplicates
        os.unlink(os.path.join(self.state, "upload-acked.json"))
        self.assertEqual(self.up().run(), {"uploaded": 0, "skipped": 3, "failed": 0})
        self.assertEqual(len(self.srv.puts), puts)
        self.assertEqual(len(self.srv.objs), 6)

    def test_connection_drops_mid_upload_retries_until_acknowledged_without_duplicates(self):
        # first PUT of a log: connection dies before it is stored
        self.srv.drop.append(("put", lambda k: k.endswith("_CH2].txt")))
        # first manifest PUT: stored, but the ack is lost
        self.srv.drop.append(("put-after-store", lambda k: k.endswith("manifest.json")))
        r = self.up().run()                          # retries inside the run succeed
        self.assertEqual(r["failed"], 0, r)
        self.assertEqual(self.srv.drop, [], "both injected faults must actually have fired")
        self.assertEqual(len(self.srv.objs), 6)
        self.assertEqual(self.up().run()["uploaded"], 0)
        self.assertEqual(len(self.srv.objs), 6, "no duplicates")

    def test_network_down_leaves_nothing_acked_then_next_run_completes(self):
        dead = s3.S3Client("http://127.0.0.1:9", "bkt", "a", "b", timeout=1)
        u = uploader.Uploader(common.load_config(self.conf), self.log, dead, retries=2, backoff=0.01)
        r = u.run()
        self.assertEqual(r["uploaded"], 0)
        self.assertEqual(r["failed"], 1)             # stops at first network failure
        self.assertFalse(os.path.exists(os.path.join(self.state, "upload-acked.json")))
        self.assertEqual(self.up().run(), {"uploaded": 3, "skipped": 0, "failed": 0})

    def test_bad_credentials_stop_immediately_without_retry_storm(self):
        r = self.up(sk="wrong").run()
        self.assertEqual(r["uploaded"], 0)
        self.assertEqual(len(self.srv.log), 0, "bad signature must be rejected before store logic")
        self.assertEqual(r["failed"], 1)

    def test_grown_log_gets_new_immutable_key_old_version_untouched(self):
        self.up().run()
        name, data = self.files[SN1][0]
        grown = data + b"$1;1;99000;1;0;0;28123;22299;0;299;0;3710;3714;3714;3723;3714;3726;0;0;37\r\n"
        c = self.cards[0]
        c.set_files([(name, grown)], mtime=1700009999)
        self.offloader().offload_dir(c.root)
        r = self.up().run()
        self.assertEqual(r["uploaded"], 1)
        self.assertEqual(len(self.srv.objs), 8)
        self.assertEqual(sum(1 for k in self.srv.objs if k.startswith("dx8/%s/" % SN1) and k.endswith("/" + name)), 2)

    def test_disabled_until_configured_and_env_must_be_private(self):
        envf = os.path.join(self.tmp, "upload.env")
        # no env file: off
        self.assertIsNone(uploader.load_env(envf, self.log))
        # present but ENABLED=0: off, makes no request
        with open(envf, "w") as f:
            f.write("DX8_UPLOAD_ENABLED=0\nDX8_S3_ENDPOINT=%s\nDX8_S3_BUCKET=bkt\nDX8_S3_ACCESS_KEY_ID=AKTEST\nDX8_S3_SECRET_ACCESS_KEY=SKTEST/secret\n" % self.srv.endpoint)
        os.chmod(envf, 0o600)
        self.assertIsNone(uploader.load_env(envf, self.log))
        self.assertEqual(self.srv.log, [])
        # world-readable credentials are refused
        os.chmod(envf, 0o644)
        with self.assertRaises(SystemExit):
            uploader.load_env(envf, self.log)
        # CHANGE_ME placeholders are refused when enabled
        os.chmod(envf, 0o600)
        with open(envf, "w") as f:
            f.write("DX8_UPLOAD_ENABLED=1\nDX8_S3_ENDPOINT=CHANGE_ME\nDX8_S3_BUCKET=b\nDX8_S3_ACCESS_KEY_ID=a\nDX8_S3_SECRET_ACCESS_KEY=s\n")
        with self.assertRaises(SystemExit):
            uploader.load_env(envf, self.log)

    def test_cli_end_to_end_uploads_only_when_enabled(self):
        envf = os.path.join(self.tmp, "upload.env")
        body = "DX8_S3_ENDPOINT=%s\nDX8_S3_BUCKET=bkt\nDX8_S3_ACCESS_KEY_ID=AKTEST\nDX8_S3_SECRET_ACCESS_KEY=SKTEST/secret\nDX8_S3_PREFIX=dx8\n" % self.srv.endpoint
        def run(*a):
            return subprocess.run([sys.executable, os.path.join(helpers.ROOT, "bin", "dx8-upload"), "-c", self.conf, "--env", envf] + list(a),
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        with open(envf, "w") as f:
            f.write("DX8_UPLOAD_ENABLED=0\n" + body)
        os.chmod(envf, 0o600)
        r = run()
        self.assertEqual((r.returncode, len(self.srv.objs)), (0, 0), r.stdout)
        self.assertIn("switched off", r.stdout)
        r = run("--check")
        self.assertEqual(r.returncode, 0, r.stdout)
        with open(envf, "w") as f:
            f.write("DX8_UPLOAD_ENABLED=1\n" + body)
        os.chmod(envf, 0o600)
        r = run("--dry-run")
        self.assertEqual(len(self.srv.objs), 0)
        r = run()
        self.assertEqual((r.returncode, len(self.srv.objs)), (0, 6), r.stdout)

    def test_existing_object_412_is_success_and_is_not_retried(self):
        name, data = self.files[SN1][0]
        sha = hashlib.sha256(data).hexdigest()
        key = "dx8/%s/%s/%s" % (SN1, sha, name)
        self.srv.objs[key] = data  # previous PUT landed; manifest never did
        r = self.up().run()
        self.assertEqual(r["failed"], 0, r)
        self.assertEqual(self.srv.saw_412, [key])
        self.assertNotIn(key, self.srv.puts)
        self.assertIn(key + ".manifest.json", self.srv.puts)
        self.assertEqual(self.srv.objs[key], data)
        meta = [m for m in self.srv.put_meta if m[0] == key]
        self.assertEqual(len(meta), 1, "412 must not be retried")
        self.assertEqual(meta[0][2], "*")
        self.assertIn("if-none-match", meta[0][1].split(";"))
        self.assertEqual(len(self.srv.objs), 6)

    def test_aws_409_conditional_conflict_is_retried_once(self):
        self.srv.scripted.append(("PUT", lambda k: k.endswith(".txt"), 409))
        r = self.up().run()
        self.assertEqual(r, {"uploaded": 3, "skipped": 0, "failed": 0})
        self.assertEqual(self.srv.scripted, [])
        self.assertEqual(len(self.srv.objs), 6)
        txt_puts = {}
        for key, signed, inm in self.srv.put_meta:
            if key.endswith(".txt"):
                txt_puts[key] = txt_puts.get(key, 0) + 1
                self.assertEqual(inm, "*")
                self.assertIn("if-none-match", signed.split(";"))
        self.assertEqual(sorted(txt_puts.values()), [1, 1, 2])


class PullTests(UploadBase):
    def pull(self, out, **kw):
        return puller.pull(self.client(), "dx8", out, log=lambda *a: None, **kw)

    def test_pull_rebuilds_exact_files_per_serial_and_is_incremental(self):
        self.up().run()
        out = os.path.join(self.tmp, "pulled")
        rep = self.pull(out)
        self.assertEqual((len(rep["ok"]), rep["bad"], rep["incomplete"]), (3, [], []))
        for sn, files in self.files.items():
            for n, data in files:
                self.assertEqual(helpers.rd(os.path.join(out, sn, n)), data)
                self.assertEqual(helpers.rd(os.path.join(self.archive, sn, n)), data)
        self.assertTrue(os.path.exists(os.path.join(out, SN1, "MANIFEST.sha256")))
        rep = self.pull(out)
        self.assertEqual((len(rep["ok"]), len(rep["unchanged"])), (0, 3))
        self.assertEqual(len(self.pull(os.path.join(self.tmp, "p2"), only_sn=SN2)["ok"]), 1)

    def test_incomplete_corrupt_and_truncated_objects_are_not_published(self):
        self.up().run()
        k1 = [k for k in self.srv.objs if k.startswith("dx8/%s/" % SN1) and k.endswith("_CH1].txt")][0]
        k2 = [k for k in self.srv.objs if k.startswith("dx8/%s/" % SN1) and k.endswith("_CH2].txt")][0]
        self.srv.objs[k1] = self.srv.objs[k1][:-1] + b"X"            # bit rot / tampering: same size, bad sha
        self.srv.objs[k2] = self.srv.objs[k2][:-100]                  # truncated object
        k3 = "dx8/%s/%s/LiPo[Storage_999_CH1].txt" % (SN2, "ab" * 32)  # file whose manifest never arrived
        self.srv.objs[k3] = b"x\n"
        out = os.path.join(self.tmp, "pulled")
        rep = self.pull(out)
        self.assertEqual(len(rep["bad"]), 2, rep)
        self.assertEqual(len(rep["incomplete"]), 1)
        self.assertEqual(len(rep["ok"]), 1)
        self.assertFalse(os.path.exists(os.path.join(out, SN1, os.path.basename(k1))))
        self.assertFalse(os.path.exists(os.path.join(out, SN1, os.path.basename(k2))))
        self.assertFalse(os.path.exists(os.path.join(out, SN2, "LiPo[Storage_999_CH1].txt")))

    def test_grown_versions_pull_the_newest_complete_one(self):
        self.up().run()
        name, data = self.files[SN1][0]
        grown = data + b"$1;1;99000;1;0;0;28123;22299;0;299;0;3710;3714;3714;3723;3714;3726;0;0;37\r\n"
        c = self.cards[0]
        c.set_files([(name, grown)], mtime=1700009999)
        self.offloader().offload_dir(c.root)
        self.up().run()
        out = os.path.join(self.tmp, "pulled")
        rep = self.pull(out)
        self.assertEqual(helpers.rd(os.path.join(out, SN1, name)), grown)
        self.assertEqual(len(rep["superseded"]), 1)


class TarballTests(UploadBase):
    def test_manual_fallback_tarball_has_original_names_per_serial_and_only_new_files(self):
        def run(*a):
            return subprocess.run([sys.executable, os.path.join(helpers.ROOT, "bin", "dx8-make-tarball"), "-c", self.conf] + list(a),
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        r = run()
        self.assertEqual(r.returncode, 0, r.stdout)
        tarp = r.stdout.split(" (")[0].strip()
        with tarfile.open(tarp) as t:
            names = sorted(t.getnames())
        want = sorted("%s/%s" % (sn, n) for sn, fs in self.files.items() for n, _ in fs)
        self.assertEqual(names, want)
        self.assertIn("nothing new", run().stdout)


def ref_sign(method, uri, query, headers, payload_hash, secret, region, service, amzdate):
    """Independent SigV4. Not the library function; pinned by AWS's published test vector."""
    norm = {k.lower(): " ".join(str(v).split()) for k, v in headers.items()}
    names = sorted(norm)
    canon = "".join("%s:%s\n" % (n, norm[n]) for n in names)
    signed = ";".join(names)
    creq = "\n".join([method, uri, query, canon, signed, payload_hash])
    datestamp = amzdate[:8]
    scope = "%s/%s/%s/aws4_request" % (datestamp, region, service)
    sts = "\n".join(["AWS4-HMAC-SHA256", amzdate, scope, hashlib.sha256(creq.encode("utf-8")).hexdigest()])
    k = hmac.new(("AWS4" + secret).encode("utf-8"), datestamp.encode("utf-8"), hashlib.sha256).digest()
    for part in (region, service, "aws4_request"):
        k = hmac.new(k, part.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(k, sts.encode("utf-8"), hashlib.sha256).hexdigest()
    return sig, signed, scope, creq


AWS_SECRET = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
PUBLISHED_SIG = "5fa00fa31553b73ebf1942676e86291e8372ff2a2260956d9b8aae1d763fbf31"
LOG_KEY = "dx8/2604012839/ab/LiPo[Storage_112_CH1].txt"
LOG_URI = "/dx8/2604012839/ab/LiPo%5BStorage_112_CH1%5D.txt"


class S3CompatibilityTests(unittest.TestCase):
    def test_reference_signer_matches_aws_published_vector(self):
        headers = {"host": "example.amazonaws.com", "x-amz-date": "20150830T123600Z"}
        sig, signed, scope, creq = ref_sign(
            "GET", "/", "", headers, s3.EMPTY_SHA256, AWS_SECRET, "us-east-1", "service", "20150830T123600Z")
        self.assertEqual(sig, PUBLISHED_SIG)
        self.assertEqual(creq, (
            "GET\n/\n\n"
            "host:example.amazonaws.com\n"
            "x-amz-date:20150830T123600Z\n"
            "\n"
            "host;x-amz-date\n"
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"))
        self.assertEqual(scope, "20150830/us-east-1/service/aws4_request")
        lib = s3.signature(
            "GET", "/", "", headers, s3.EMPTY_SHA256, AWS_SECRET, "us-east-1", "service", "20150830T123600Z")
        self.assertEqual(lib, (sig, signed, scope))

    def test_addressing_auto_virtual_and_path(self):
        virtual_eps = (
            "https://s3.us-west-2.amazonaws.com",
            "https://s3.us-east-1.amazonaws.com",
            "https://s3.amazonaws.com",
            "https://s3-us-west-2.amazonaws.com",
            "https://S3.US-WEST-2.amazonaws.com",
        )
        for ep in virtual_eps:
            c = s3.S3Client(ep, "example-bucket", "A", "s", "us-west-2")
            self.assertEqual(c.style, "virtual", ep)
        path_cases = (
            ("https://EXAMPLE_ACCOUNT_ID.r2.cloudflarestorage.com", "example-bucket"),
            ("http://127.0.0.1:9000", "bkt"),
            ("http://localhost:9000", "bkt"),
            ("http://minio.local:9000", "bkt"),
            ("http://[::1]:9000", "bkt"),
            ("https://s3.us-west-2.amazonaws.com", "example.bucket"),
            ("https://s3.us-west-2.amazonaws.com", "Example-Bucket"),
            ("https://s3.us-west-2.amazonaws.com", "ab"),
            ("https://s3.us-west-2.amazonaws.com", "has_underscore"),
            ("https://s3.cn-north-1.amazonaws.com.cn", "example-bucket"),
        )
        for ep, bucket in path_cases:
            c = s3.S3Client(ep, bucket, "A", "s", "auto")
            self.assertEqual(c.style, "path", "%s %s" % (ep, bucket))
        forced = s3.S3Client("https://s3.us-west-2.amazonaws.com", "example-bucket", "A", "s", "us-west-2", addressing="PATH")
        self.assertEqual(forced.style, "path")
        explicit = s3.S3Client("https://example.r2.cloudflarestorage.com", "example-bucket", "A", "s", "auto", addressing="VIRTUAL")
        self.assertEqual(explicit.style, "virtual")
        dotted = s3.S3Client("https://s3.us-west-2.amazonaws.com", "example.bucket", "A", "s", "us-west-2", addressing="virtual")
        self.assertEqual(dotted.style, "virtual")
        self.assertEqual(dotted.prepare("GET", "k")["host"], "example.bucket.s3.us-west-2.amazonaws.com")
        with self.assertRaises(ValueError):
            s3.S3Client("http://127.0.0.1:9000", "bkt", "A", "s", addressing="virtual")
        with self.assertRaises(ValueError):
            s3.S3Client("https://s3.us-west-2.amazonaws.com", "example-bucket", "A", "s", addressing="both")
        cased = s3.S3Client("https://s3.us-west-2.amazonaws.com", "example-bucket", "A", "s", "  US-WEST-2  ")
        self.assertEqual(cased.region, "us-west-2")

    def test_virtual_put_canonical_request_region_and_if_none_match(self):
        body = b"hello\n"
        phash = hashlib.sha256(body).hexdigest()
        now = datetime.datetime(2013, 5, 24, tzinfo=datetime.timezone.utc)
        amz = "20130524T000000Z"
        host = "example-bucket.s3.us-west-2.amazonaws.com"
        creq = (
            "PUT\n%s\n\n"
            "content-type:text/plain\n"
            "host:%s\n"
            "if-none-match:*\n"
            "x-amz-content-sha256:%s\n"
            "x-amz-date:%s\n"
            "\n"
            "content-type;host;if-none-match;x-amz-content-sha256;x-amz-date\n"
            "%s" % (LOG_URI, host, phash, amz, phash))
        c = s3.S3Client("https://s3.us-west-2.amazonaws.com:443", "example-bucket", "AKIAexample", AWS_SECRET, "us-west-2")
        self.assertEqual(c.style, "virtual")
        hdr = {"content-type": "text/plain", "if-none-match": "*"}
        prep = c.prepare("PUT", LOG_KEY, body, hdr, now=now)
        self.assertEqual(prep["canonical_request"], creq)
        self.assertEqual(prep["host"], host)
        self.assertEqual(prep["hostname"], host)
        self.assertEqual(prep["port"], None)
        self.assertEqual(prep["uri"], LOG_URI)
        self.assertEqual(prep["url"], "https://%s%s" % (host, LOG_URI))
        self.assertEqual(prep["payload_hash"], phash)
        self.assertEqual(prep["headers"]["x-amz-content-sha256"], phash)
        self.assertEqual(prep["headers"]["if-none-match"], "*")
        self.assertNotIn("content-length", prep["signed_headers"].split(";"))
        sig, _, _, _ = ref_sign("PUT", LOG_URI, "", {
            "content-type": "text/plain", "host": host, "if-none-match": "*",
            "x-amz-content-sha256": phash, "x-amz-date": amz,
        }, phash, AWS_SECRET, "us-west-2", "s3", amz)
        self.assertEqual(prep["signature"], sig)
        self.assertIn("Credential=AKIAexample/20130524/us-west-2/s3/aws4_request", prep["headers"]["authorization"])
        east = s3.S3Client("https://s3.us-east-1.amazonaws.com", "example-bucket", "AKIAexample", AWS_SECRET, "US-EAST-1")
        ep = east.prepare("PUT", LOG_KEY, body, hdr, now=now)
        self.assertEqual(ep["host"], "example-bucket.s3.us-east-1.amazonaws.com")
        self.assertEqual(ep["uri"], LOG_URI)
        self.assertEqual(ep["scope"], "20130524/us-east-1/s3/aws4_request")
        self.assertNotEqual(ep["signature"], prep["signature"])
        global_ep = s3.S3Client("https://s3.amazonaws.com", "example-bucket", "AKIAexample", AWS_SECRET, "us-east-1")
        gp = global_ep.prepare("PUT", LOG_KEY, body, hdr, now=now)
        self.assertEqual(gp["host"], "example-bucket.s3.amazonaws.com")
        self.assertIn("/us-east-1/s3/aws4_request", gp["scope"])
        sent = {}

        class Conn:
            def __init__(self, host, port=None, timeout=None):
                sent["hostname"] = host
                sent["port"] = port
            def request(self, method, url, body=None, headers=None):
                sent["method"] = method
                sent["url"] = url
                sent["body"] = body
                sent["headers"] = dict(headers)
            def getresponse(self):
                class R:
                    status = 200
                    def read(self):
                        return b""
                    def getheaders(self):
                        return []
                return R()
            def close(self):
                pass

        orig = s3.http.client.HTTPSConnection
        s3.http.client.HTTPSConnection = Conn
        try:
            st, _, _ = c.request("PUT", LOG_KEY, body, hdr, now=now)
        finally:
            s3.http.client.HTTPSConnection = orig
        self.assertEqual(st, 200)
        self.assertEqual(sent["hostname"], host)
        self.assertIsNone(sent["port"])
        self.assertEqual(sent["url"], LOG_URI)
        self.assertEqual(sent["body"], body)
        self.assertEqual(sent["headers"]["host"], host)
        self.assertEqual(sent["headers"]["if-none-match"], "*")
        self.assertEqual(sent["headers"]["authorization"], prep["headers"]["authorization"])

    def test_r2_path_style_and_forced_path_on_aws(self):
        body = b"hello\n"
        phash = hashlib.sha256(body).hexdigest()
        now = datetime.datetime(2013, 5, 24, tzinfo=datetime.timezone.utc)
        amz = "20130524T000000Z"
        hdr = {"content-type": "text/plain", "if-none-match": "*"}
        r2 = s3.S3Client("https://EXAMPLEACCOUNTID.r2.cloudflarestorage.com/", "example-bucket",
                         "AKIAexample", AWS_SECRET, "auto")
        self.assertEqual((r2.style, r2.region), ("path", "auto"))
        prep = r2.prepare("PUT", LOG_KEY, body, hdr, now=now)
        host = "exampleaccountid.r2.cloudflarestorage.com"
        uri = "/example-bucket" + LOG_URI
        self.assertEqual(prep["host"], host)
        self.assertEqual(prep["uri"], uri)
        self.assertEqual(prep["scope"], "20130524/auto/s3/aws4_request")
        self.assertIn("if-none-match:*\n", prep["canonical_request"])
        sig, _, _, _ = ref_sign("PUT", uri, "", {
            "content-type": "text/plain", "host": host, "if-none-match": "*",
            "x-amz-content-sha256": phash, "x-amz-date": amz,
        }, phash, AWS_SECRET, "auto", "s3", amz)
        self.assertEqual(prep["signature"], sig)
        self.assertNotEqual(prep["signature"], s3.S3Client(
            "https://s3.us-west-2.amazonaws.com", "example-bucket", "AKIAexample", AWS_SECRET, "us-west-2"
        ).prepare("PUT", LOG_KEY, body, hdr, now=now)["signature"])
        forced = s3.S3Client("https://s3.us-west-2.amazonaws.com", "example-bucket", "AKIAexample", AWS_SECRET,
                             "us-west-2", addressing="path")
        fp = forced.prepare("GET", "a/b", now=now)
        self.assertEqual(fp["host"], "s3.us-west-2.amazonaws.com")
        self.assertEqual(fp["uri"], "/example-bucket/a/b")
        self.assertEqual(fp["payload_hash"], s3.EMPTY_SHA256)
        ipv6 = s3.S3Client("http://[::1]:9000/s3", "bkt", "A", "s", "auto")
        ip = ipv6.prepare("GET", "k")
        self.assertEqual(ip["host"], "[::1]:9000")
        self.assertEqual(ip["hostname"], "::1")
        self.assertEqual(ip["port"], 9000)
        self.assertEqual(ip["uri"], "/s3/bkt/k")
        odd = s3.S3Client("https://s3.us-west-2.amazonaws.com:8443", "example-bucket", "A", "s", "us-west-2")
        op = odd.prepare("HEAD", "obj")
        self.assertEqual(op["addressing"], "virtual")
        self.assertEqual(op["host"], "example-bucket.s3.us-west-2.amazonaws.com:8443")
        self.assertEqual(op["port"], 8443)
        self.assertEqual(op["uri"], "/obj")
        self.assertEqual(op["payload_hash"], s3.EMPTY_SHA256)

    def test_list_query_encoding_virtual_host_and_xml(self):
        q = s3.canonical_query({"list-type": "2", "prefix": "dx8/a&b c", "continuation-token": "a+b/c=~"})
        self.assertEqual(q, "continuation-token=a%2Bb%2Fc%3D~&list-type=2&prefix=dx8%2Fa%26b%20c")
        calls = []

        class Conn:
            def __init__(self, host, port=None, timeout=None):
                self.info = {"hostname": host, "port": port}
                calls.append(self.info)
            def request(self, method, url, body=None, headers=None):
                self.info.update(method=method, url=url, headers=dict(headers or {}))
            def getresponse(self):
                url = self.info["url"]
                if "continuation-token" not in url:
                    xml = (
                        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
                        "<ListBucketResult xmlns=\"http://s3.amazonaws.com/doc/2006-03-01/\">"
                        "<IsTruncated>true</IsTruncated>"
                        "<NextContinuationToken>a+b/c=</NextContinuationToken>"
                        "<Contents><Key>dx8/a&amp;b [1].txt</Key><Size>4</Size></Contents>"
                        "</ListBucketResult>"
                    )
                else:
                    xml = (
                        "<ListBucketResult xmlns=\"http://s3.amazonaws.com/doc/2006-03-01/\">"
                        "<IsTruncated>false</IsTruncated>"
                        "<Contents><Key>dx8/next.txt</Key><Size>1</Size></Contents>"
                        "</ListBucketResult>"
                    )
                class R:
                    status = 200
                    def read(self_):
                        return xml.encode()
                    def getheaders(self_):
                        return [("Content-Type", "application/xml")]
                return R()
            def close(self):
                pass

        c = s3.S3Client("https://s3.us-west-2.amazonaws.com", "example-bucket", "AKIAexample", AWS_SECRET, "us-west-2")
        orig = s3.http.client.HTTPSConnection
        s3.http.client.HTTPSConnection = Conn
        try:
            got = list(c.list("dx8/"))
        finally:
            s3.http.client.HTTPSConnection = orig
        self.assertEqual(got, [("dx8/a&b [1].txt", 4), ("dx8/next.txt", 1)])
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["url"].split("?", 1)[0], "/")
        self.assertEqual(calls[0]["hostname"], "example-bucket.s3.us-west-2.amazonaws.com")
        self.assertNotIn("/example-bucket", calls[0]["url"])
        self.assertEqual(calls[1]["url"].split("?", 1)[1], "continuation-token=a%2Bb%2Fc%3D&list-type=2&prefix=dx8%2F")
        h = calls[1]["headers"]
        self.assertEqual(h["host"], calls[1]["hostname"])
        sig = h["authorization"].split("Signature=")[1]
        phash = h["x-amz-content-sha256"]
        self.assertEqual(phash, s3.EMPTY_SHA256)
        expect, _, _, _ = ref_sign("GET", "/", calls[1]["url"].split("?", 1)[1], {
            "host": "example-bucket.s3.us-west-2.amazonaws.com",
            "x-amz-content-sha256": phash,
            "x-amz-date": h["x-amz-date"],
        }, phash, AWS_SECRET, "us-west-2", "s3", h["x-amz-date"])
        self.assertEqual(sig, expect)
        signed = h["authorization"].split("SignedHeaders=")[1].split(",")[0]
        self.assertNotIn("content-length", signed.split(";"))

        class Once:
            n = 0
            def __init__(self, host, port=None, timeout=None):
                Once.n += 1
            def request(self, method, url, body=None, headers=None):
                pass
            def getresponse(self):
                xml = ("<ListBucketResult xmlns='http://s3.amazonaws.com/doc/2006-03-01/'>"
                       "<IsTruncated>true</IsTruncated>"
                       "<Contents><Key>only</Key><Size>1</Size></Contents></ListBucketResult>")
                class R:
                    status = 200
                    def read(self_):
                        return xml.encode()
                    def getheaders(self_):
                        return []
                return R()
            def close(self):
                pass

        Once.n = 0
        s3.http.client.HTTPSConnection = Once
        try:
            self.assertEqual(list(c.list("dx8/")), [("only", 1)])
            self.assertEqual(Once.n, 1, "missing continuation token must not loop")
            class Bad:
                def __init__(self, host, port=None, timeout=None):
                    pass
                def request(self, *a, **k):
                    pass
                def getresponse(self):
                    class R:
                        status = 200
                        def read(self_):
                            return b"not-xml"
                        def getheaders(self_):
                            return []
                    return R()
                def close(self):
                    pass
            s3.http.client.HTTPSConnection = Bad
            with self.assertRaises(s3.S3Error):
                list(c.list("dx8/"))
        finally:
            s3.http.client.HTTPSConnection = orig

    def test_path_style_r2_roundtrip_on_fake_s3(self):
        srv = helpers.FakeS3().start()
        self.addCleanup(srv.stop)
        srv.objs["dx8/a&b [1].txt"] = b"abcd"
        srv.objs["dx8/c+d.txt"] = b"z"
        srv.objs["dx8/e.txt"] = b"qq"
        c = s3.S3Client(srv.endpoint, "bkt", srv.ak, srv.sk, "auto", timeout=5)
        self.assertEqual(c.style, "path")
        self.assertEqual(dict(c.list("dx8/")), {"dx8/a&b [1].txt": 4, "dx8/c+d.txt": 1, "dx8/e.txt": 2})
        key = "dx8/LiPo[Storage_1_CH1].txt"
        self.assertEqual(c.put(key, b"hi\n", "text/plain", if_none_match=True), "created")
        self.assertEqual(srv.objs[key], b"hi\n")
        self.assertEqual(c.put(key, b"OTHER\n", "text/plain", if_none_match=True), "exists")
        self.assertEqual(srv.objs[key], b"hi\n")
        self.assertEqual(srv.saw_412, [key])
        meta = [m for m in srv.put_meta if m[0] == key]
        self.assertEqual(len(meta), 2)
        self.assertTrue(all(m[2] == "*" and "if-none-match" in m[1].split(";") for m in meta))
        srv.scripted.append(("PUT", lambda k: k == "fresh", 412))
        with self.assertRaises(s3.S3Error) as cm:
            c.put("fresh", b"x\n", if_none_match=False)
        self.assertEqual(cm.exception.status, 412)
        self.assertNotIn("fresh", srv.objs)

    def test_env_and_puller_share_addressing(self):
        path = os.path.join(helpers.ROOT, "etc", "upload.env.example")
        with open(path) as f:
            text = f.read()
        self.assertIn("unquoted", text)
        self.assertIn("https://s3.us-west-2.amazonaws.com", text)
        self.assertIn("us-west-2", text)
        self.assertIn("us-east-1", text)
        self.assertIn("https://EXAMPLE_ACCOUNT_ID.r2.cloudflarestorage.com", text)
        self.assertIn("DX8_S3_REGION=auto", text)
        self.assertIn("DX8_S3_ADDRESSING_STYLE=auto", text)
        for needle in ("s3:PutObject", "s3:GetObject", "s3:ListBucket", "HeadObject", "PutObject",
                       "ListObjectsV2", "GetObject", "If-None-Match", "Object Read & Write", "Object Read only",
                       "412", "409"):
            self.assertIn(needle, text, needle)
        self.assertIsNone(re.search(r"\b[0-9a-fA-F]{32}\b", text))
        self.assertIsNone(re.search(r"AKIA[0-9A-Z]{16}", text))
        for line in text.splitlines():
            if not line or line.startswith("#") or "=" not in line:
                continue
            _, value = line.split("=", 1)
            self.assertFalse(value[:1] in "\"'", line)
        env = uploader.read_env_file(path)
        self.assertEqual(env["DX8_UPLOAD_ENABLED"], "0")
        self.assertEqual(env["DX8_S3_ENDPOINT"], "CHANGE_ME")
        self.assertEqual(env["DX8_S3_BUCKET"], "CHANGE_ME")
        self.assertEqual(env["DX8_S3_ACCESS_KEY_ID"], "CHANGE_ME")
        self.assertEqual(env["DX8_S3_SECRET_ACCESS_KEY"], "CHANGE_ME")
        self.assertEqual(env["DX8_S3_REGION"], "auto")
        self.assertEqual(env["DX8_S3_ADDRESSING_STYLE"], "auto")
        self.assertEqual(env["DX8_S3_PREFIX"], "dx8")
        base = {
            "DX8_S3_ENDPOINT": "https://s3.us-west-2.amazonaws.com",
            "DX8_S3_BUCKET": "example-bucket",
            "DX8_S3_ACCESS_KEY_ID": "AKIAexample",
            "DX8_S3_SECRET_ACCESS_KEY": "secret",
            "DX8_S3_REGION": "us-west-2",
            "DX8_S3_ADDRESSING_STYLE": "path",
        }
        up = uploader.client_from_env(base)
        pl = puller.client(dict(base))
        self.assertEqual((up.style, pl.style, pl.region), ("path", "path", "us-west-2"))
        self.assertEqual(up.prepare("GET", "k")["uri"], pl.prepare("GET", "k")["uri"])
        base["DX8_S3_ADDRESSING_STYLE"] = "auto"
        self.assertEqual(uploader.client_from_env(base).style, "virtual")
        r2 = dict(base)
        r2["DX8_S3_ENDPOINT"] = "https://EXAMPLE_ACCOUNT_ID.r2.cloudflarestorage.com"
        r2["DX8_S3_REGION"] = "auto"
        del r2["DX8_S3_ADDRESSING_STYLE"]
        rc = puller.client(r2)
        self.assertEqual((rc.style, rc.region), ("path", "auto"))
        self.assertEqual(rc.prepare("GET", "k")["host"], "example_account_id.r2.cloudflarestorage.com")
        bad = dict(base)
        bad["DX8_S3_ADDRESSING_STYLE"] = "nope"
        with self.assertRaises(ValueError):
            uploader.client_from_env(bad)


if __name__ == "__main__":
    unittest.main()
