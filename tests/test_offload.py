import builtins
import errno
import os
import unittest
from unittest import mock

import helpers
from helpers import SN1, SN2, make_log
from dx8offload import common, copier


class OffloadTests(helpers.Env):

    # 1 ------------------------------------------------------------------------------------
    def test_new_logs_copied_byte_identical_with_manifest(self):
        c = self.card("a")
        files = [make_log(SN1, 112, 1), make_log(SN1, 113, 2), make_log(SN1, 114, 1)]
        c.set_files(files)
        before = c.digest()
        rc, out = self.cli("handle", c.dev)
        self.assertEqual(rc, 0, out)
        for n, data in files:
            with open(self.archived(SN1, n), "rb") as f:
                self.assertEqual(f.read(), data, n)  # original name, byte-identical (CRLF kept)
        man = helpers.rd(self.archived(SN1, "MANIFEST.sha256"), "r").splitlines()
        self.assertEqual(len(man), 3)
        self.assertTrue(any(l.endswith("  " + files[0][0]) for l in man))
        self.assertEqual(os.readlink(self.archived("by-name", "DX8-1")), "../" + SN1)
        self.assertEqual(before, c.digest(), "card changed")
        self.assertEqual(self.leftovers(), [])

    # 2 ------------------------------------------------------------------------------------
    def test_two_serials_kept_apart_even_with_same_log_number(self):
        a, b = self.card("a"), self.card("b")
        na, da = make_log(SN1, 112, 1, rows=10)
        nb, db = make_log(SN2, 112, 1, rows=25)       # same NNN, same channel, same file name
        self.assertEqual(na, nb)
        a.set_files([(na, da)])
        b.set_files([(nb, db)])
        self.assertEqual(self.cli("handle", a.dev)[0], 0)
        self.assertEqual(self.cli("handle", b.dev)[0], 0)
        self.assertEqual(helpers.rd(self.archived(SN1, na)), da)
        self.assertEqual(helpers.rd(self.archived(SN2, nb)), db)
        self.assertNotEqual(da, db)
        self.assertEqual(os.readlink(self.archived("by-name", "DX8-2")), "../" + SN2)
        self.assertFalse(os.path.exists(self.archived(SN1, "_conflicts")), "different serials must not conflict/merge")

    # 3 ------------------------------------------------------------------------------------
    def test_partial_last_line_skipped_then_copied_when_complete_and_when_grown(self):
        c = self.card("a")
        name, full = make_log(SN1, 120, 1, rows=50)
        part = full[:-9]                      # no newline at the end
        self.assertFalse(part.endswith(b"\n"))
        c.set_files([(name, part)], mtime=1700000000)
        o = self.offloader()
        r = o.offload_dir(c.root)
        self.assertEqual(r["counts"], {copier.PARTIAL: 1})
        self.assertFalse(os.path.exists(self.archived(SN1, name)), "partial log must not be copied")
        self.assertTrue(self.staging_empty())
        # charger finishes writing: now it ends on a newline
        c.set_files([(name, full)], mtime=1700000100)
        r = o.offload_dir(c.root)
        self.assertEqual(r["counts"], {copier.NEW: 1})
        self.assertEqual(helpers.rd(self.archived(SN1, name)), full)
        # a log that keeps growing (complete line each time) is copied again later, never truncated
        bigger = full + b"$1;1;99000;1;0;0;28123;22299;0;299;0;3710;3714;3714;3723;3714;3726;0;0;37\r\n"
        c.set_files([(name, bigger)], mtime=1700000200)
        r = o.offload_dir(c.root)
        self.assertEqual(r["counts"], {copier.UPDATED: 1})
        self.assertEqual(helpers.rd(self.archived(SN1, name)), bigger)
        self.assertEqual(self.leftovers(), [])

    # 4 ------------------------------------------------------------------------------------
    def test_reruns_are_idempotent(self):
        c = self.card("a")
        c.set_files([make_log(SN1, 1, 1), make_log(SN1, 2, 2)])
        o = self.offloader()
        o.offload_dir(c.root)
        snap = helpers.tree_digest(self.archive)
        mt = os.stat(self.archived(SN1, make_log(SN1, 1, 1)[0])).st_mtime_ns
        r = o.offload_dir(c.root)
        self.assertEqual(r["counts"], {copier.UNCHANGED: 2})
        self.assertEqual(snap, helpers.tree_digest(self.archive), "re-run changed the archive")
        # even if the index is lost, sha256 comparison still makes it a no-op
        import shutil
        shutil.rmtree(os.path.join(self.state, "index"))
        r = self.offloader().offload_dir(c.root)
        self.assertEqual(r["counts"], {copier.UNCHANGED: 2})
        self.assertEqual(mt, os.stat(self.archived(SN1, make_log(SN1, 1, 1)[0])).st_mtime_ns)

    # 5 ------------------------------------------------------------------------------------
    def test_drive_yanked_mid_copy_leaves_no_partial_files_and_retry_completes(self):
        c = self.card("a")
        files = [make_log(SN1, 1, 1, rows=30), make_log(SN1, 2, 2, rows=3000), make_log(SN1, 3, 1, rows=30)]
        c.set_files(files)
        before = c.digest()
        victim = files[1][0]
        real_open = builtins.open

        class Dying:
            def __init__(self, f):
                self.f, self.n = f, 0

            def read(self, k=-1):
                if self.n > 50000:
                    raise OSError(errno.EIO, "Input/output error")  # drive pulled
                b = self.f.read(min(k, 20000) if k > 0 else 20000)
                self.n += len(b)
                return b

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()

        def fake_open(path, mode="r", *a, **k):
            f = real_open(path, mode, *a, **k)
            if "rb" == mode and os.path.basename(str(path)) == victim and str(path).startswith(c.root):
                return Dying(f)
            return f

        o = self.offloader()
        with mock.patch("builtins.open", fake_open):
            with self.assertRaises(copier.DriveGone):
                o.offload_dir(c.root)
        self.assertEqual(self.leftovers(), [], "partial/temp files left in destination")
        self.assertTrue(self.staging_empty())
        self.assertTrue(os.path.exists(self.archived(SN1, files[0][0])), "file copied before the yank is kept")
        self.assertFalse(os.path.exists(self.archived(SN1, victim)))
        self.assertFalse(os.path.exists(self.archived(SN1, files[2][0])))
        # the drive comes back at the next plug event
        r = self.offloader().offload_dir(c.root)
        self.assertEqual(r["counts"], {copier.UNCHANGED: 1, copier.NEW: 2})
        for n, d in files:
            self.assertEqual(helpers.rd(self.archived(SN1, n)), d)
        self.assertEqual(before, c.digest())

    # 6 ------------------------------------------------------------------------------------
    def test_drive_gone_mid_mount_exit75_clean_and_retry_works(self):
        c = self.card("a")
        c.set_files([make_log(SN1, 1, 1)])
        rc, out = self.cli("handle", c.dev, env={"SHIM_MOUNT_FAIL": "1"})
        self.assertEqual(rc, 75, out)
        self.assertIn("will retry", out)
        self.assertFalse(os.path.exists(self.archived(SN1)))
        self.assertEqual(self.leftovers(), [])
        leftover = set(os.listdir(self.run_dir) if os.path.isdir(self.run_dir) else [])
        self.assertTrue(leftover <= {"lock", "vbus.lock"}, leftover)
        self.assertIn("lock", leftover)
        # device node vanished entirely before the mount
        gone = os.path.join(self.tmp, "dev-gone")
        rc, out = self.cli("handle", gone)
        self.assertEqual(rc, 75, out)
        # next plug event works
        rc, out = self.cli("handle", c.dev)
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.exists(self.archived(SN1, make_log(SN1, 1, 1)[0])))

    # 7 ------------------------------------------------------------------------------------
    def test_mount_is_readonly_lazy_unmounted_and_card_never_written(self):
        a, b = self.card("a"), self.card("b")
        a.set_files([make_log(SN1, 1, 1), make_log(SN1, 2, 2, complete=False)])
        b.set_files([make_log(SN2, 7, 1)])
        da, db = a.digest(), b.digest()
        for d in (a.dev, b.dev):
            self.assertEqual(self.cli("handle", d)[0], 0)
        self.assertEqual(self.cli("handle", a.dev)[0], 0)     # and again
        calls = self.shim_calls()
        mounts = [x for x in calls if x.startswith("mount ")]
        self.assertEqual(len(mounts), 3)
        for m in mounts:
            self.assertIn("-o ro,noexec,nosuid,nodev,noatime", m)
            self.assertNotIn(",rw", m)
        self.assertTrue(any(x.startswith("blockdev --setro") for x in calls), "block device must be set read-only")
        self.assertEqual(len([x for x in calls if x.startswith("umount -l ")]), 3, "lazy unmount every time")
        self.assertFalse([x for x in calls if "fsck" in x or "remount" in x])
        self.assertEqual(da, a.digest(), "card image A changed")
        self.assertEqual(db, b.digest(), "card image B changed")

    # 8 ------------------------------------------------------------------------------------
    def test_refuses_mount_that_is_not_readonly(self):
        self.write_conf({"device": {"verify_mountinfo": "true"}})
        c = self.card("a")
        c.set_files([make_log(SN1, 1, 1)])
        rc, out = self.cli("handle", c.dev)       # shim mount does not appear in mountinfo as ro
        self.assertEqual(rc, 75, out)
        self.assertIn("NOT read-only", out)
        self.assertFalse(os.path.exists(self.archived(SN1)))
        self.assertTrue(any(x.startswith("umount -l") for x in self.shim_calls()))

    def test_parse_mountinfo(self):
        txt = ("36 25 8:17 / /run/dx8/mnt-sdb1 ro,nosuid,nodev,noexec,noatime shared:1 - vfat /dev/sdb1 ro,fmask=0022\n"
               "37 25 8:33 / /run/dx8/mnt-sdc1 rw,relatime shared:2 - vfat /dev/sdc1 rw\n")
        self.assertEqual(copier.parse_mountinfo(txt, "/run/dx8/mnt-sdb1")[0][0], "ro")
        self.assertIn("ro", copier.parse_mountinfo(txt, "/run/dx8/mnt-sdb1")[1])
        self.assertEqual(copier.parse_mountinfo(txt, "/run/dx8/mnt-sdc1")[0][0], "rw")
        self.assertIsNone(copier.parse_mountinfo(txt, "/nope"))

    def test_config_with_rw_or_missing_ro_is_rejected(self):
        for bad in ("rw,noexec,nosuid,nodev,noatime", "ro,noexec,nosuid,nodev", "ro,noexec,nosuid,nodev,noatime,rw"):
            self.write_conf({"device": {"mount_options": bad}})
            with self.assertRaises(SystemExit):
                self.offloader()

    # 9 ------------------------------------------------------------------------------------
    def test_no_sn_goes_to_unassigned_never_guessed(self):
        c = self.card("a")
        c.set_files([("LiPo[Storage_5_CH1].txt", b"@Model:DX8; Fireware:V1.18\r\n$1;1;0;1\r\n")])
        r = self.offloader().offload_dir(c.root, usb_serial="USB123")
        self.assertEqual(r["counts"], {copier.NEW: 1})
        self.assertTrue(os.path.exists(self.archived("_unassigned", "USB123", "LiPo[Storage_5_CH1].txt")))
        self.assertEqual([d for d in os.listdir(self.archive) if d not in (".staging", "_unassigned")], [])

    def test_same_name_different_content_is_kept_both_never_overwritten(self):
        c = self.card("a")
        n, d1 = make_log(SN1, 9, 1, rows=10)
        c.set_files([(n, d1)])
        o = self.offloader()
        o.offload_dir(c.root)
        _, d2 = make_log(SN1, 9, 1, rows=10)
        d2 = d2.replace(b"28123", b"28999")      # same size, different content (e.g. counter reset)
        c.set_files([(n, d2)], mtime=1700001000)
        r = o.offload_dir(c.root)
        self.assertEqual(r["counts"], {copier.CONFLICT: 1})
        self.assertEqual(helpers.rd(self.archived(SN1, n)), d1)
        found = [os.path.join(d, f) for d, _, fs in os.walk(self.archived(SN1, "_conflicts")) for f in fs]
        self.assertEqual(len(found), 1)
        self.assertEqual(helpers.rd(found[0]), d2)

    def test_empty_and_non_log_files_and_not_a_dx8_card(self):
        c = self.card("a")
        c.set_files([("LiPo[Storage_1_CH1].txt", b""), ("notes.dat", b"x\n"), make_log(SN1, 2, 1)])
        r = self.offloader().offload_dir(c.root)
        self.assertEqual(r["counts"], {copier.EMPTY: 1, copier.NEW: 1})
        self.assertFalse(os.path.exists(self.archived(SN1, "notes.dat")))
        other = self.card("usb-stick")
        import shutil
        os.chmod(other.root, 0o755)
        for d, ds, fs in os.walk(other.root):
            for x in ds:
                os.chmod(os.path.join(d, x), 0o755)
        shutil.rmtree(os.path.join(other.root, "Junsi"))
        rc, out = self.cli("handle", other.dev)
        self.assertEqual(rc, 0, out)
        self.assertIn("not a DX8 card", out)

    def test_udev_rule_text_and_vendor_filter(self):
        self.write_conf({"device": {"usb_vendor_id": "ABCD", "usb_product_id": "1234"}})
        rule = copier.render_udev(common.load_config(self.conf))
        self.assertIn('ENV{ID_VENDOR_ID}!="abcd"', rule)
        self.assertIn('ENV{ID_MODEL_ID}!="1234"', rule)
        self.assertIn('UDISKS_IGNORE', rule)
        self.assertIn('SYSTEMD_WANTS}+="dx8-offload@%k.service"', rule)
        self.write_conf()
        rule = copier.render_udev(common.load_config(self.conf))
        self.assertNotIn("ID_VENDOR_ID", rule)

    def _fake_sysfs(self, name, vid, pid, serial):
        base = os.path.join(self.tmp, "sys")
        usbdev = os.path.join(base, "devices", "pci0", "usb1", "1-1")
        blk = os.path.join(usbdev, "1-1:1.0", "host0", "target0:0:0", "0:0:0:0", "block", "sdz", name)
        os.makedirs(blk)
        for n, v in (("idVendor", vid), ("idProduct", pid), ("serial", serial), ("manufacturer", "Junsi"), ("product", "iCharger DX8")):
            with open(os.path.join(usbdev, n), "w") as f:
                f.write(v + "\n")
        os.makedirs(os.path.join(base, "class", "block"))
        os.symlink(blk, os.path.join(base, "class", "block", name))
        return base

    def test_usb_ids_and_serial_are_discovered_from_sysfs_and_filter_works(self):
        base = self._fake_sysfs("dev-a", "0483", "5750", "ABC123")
        info = copier.usb_info("/dev/dev-a", base)
        self.assertEqual((info["vendor_id"], info["product_id"], info["serial"]), ("0483", "5750", "ABC123"))
        self.assertEqual(copier.usb_info("/dev/nonexistent", base), {})
        c = self.card("a")
        c.set_files([make_log(SN1, 1, 1)])
        os.replace(c.dev, os.path.join(self.tmp, "dev-a"))      # device node name must match the sysfs name
        dev = os.path.join(self.tmp, "dev-a")
        self.write_conf({"device": {"usb_vendor_id": "dead"}})
        o = self.offloader()
        o.sysfs = base
        self.assertEqual(o.handle_device(dev), {"ignored": True})
        self.assertFalse(os.path.exists(self.archived(SN1)))
        self.assertEqual([x for x in self.shim_calls() if x.startswith("mount")], [], "non-matching USB device must not even be mounted")
        self.write_conf({"device": {"usb_vendor_id": "0483", "usb_product_id": "5750"}})
        o = self.offloader()
        o.sysfs = base
        self.assertEqual(o.handle_device(dev)["counts"], {copier.NEW: 1})

    def test_header_and_name_parsing(self):
        self.assertEqual(common.parse_header_sn(b"@Model:DX8; Fireware:V1.18; Hardware:V1.00; SN:2604012839\r"), "2604012839")
        self.assertIsNone(common.parse_header_sn(b"@Model:DX8; no serial"))
        self.assertEqual(common.parse_log_name("LiPo[Storage_112_CH2].txt"),
                         {"chem": "LiPo", "program": "Storage", "nnn": 112, "channel": 2})
        self.assertEqual(common.parse_log_name("weird.txt"), {})


if __name__ == "__main__":
    unittest.main()
