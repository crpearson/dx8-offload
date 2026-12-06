import datetime
import json
import logging
import os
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


if __name__ == "__main__":
    unittest.main()
