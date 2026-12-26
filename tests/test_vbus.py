"""Opt-in uhubctl VBUS gating: window order, locks, udev, CLI no-ops."""
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

import helpers
from helpers import SN1, make_log
from dx8offload import cli, common, copier, vbus

ROOT = helpers.ROOT
BIN = os.path.join(ROOT, "bin", "dx8-offload")


def _vbus_extra(**kw):
    v = {
        "enabled": "true",
        "hub": "1-1",
        "ports": "",
        "settle_seconds": "0.3",
        "quiet_seconds": "0.05",
        "off_dwell_seconds": "0",
        "max_window_seconds": "30",
    }
    v.update(kw)
    return {"vbus": v}


class VbusTests(helpers.Env):
    def enable_vbus(self, **kw):
        self.write_conf(_vbus_extra(**kw))

    def uhubctl_actions(self):
        acts = []
        for line in self.shim_calls():
            if not line.startswith("uhubctl "):
                continue
            if " -a on" in line or line.endswith("-a on"):
                acts.append("on")
            elif " -a off" in line or line.endswith("-a off"):
                acts.append("off")
        return acts

    def power_state(self):
        with open(self.uhubctl_state) as f:
            return f.read().strip()

    def test_shipped_conf_vbus_defaults_unquoted_and_no_inline_comments(self):
        path = os.path.join(ROOT, "etc", "dx8-offload.conf")
        cfg = common.load_config(path)
        self.assertFalse(common.getbool(cfg, "vbus", "enabled"))
        self.assertEqual(cfg.get("vbus", "hub"), "1-1")
        self.assertEqual(cfg.get("vbus", "ports"), "")
        self.assertEqual(cfg.get("vbus", "settle_seconds"), "15")
        self.assertEqual(cfg.get("commands", "uhubctl"), "uhubctl")
        with open(path) as f:
            for i, line in enumerate(f, 1):
                s = line.strip()
                if not s or s.startswith("#") or s.startswith("["):
                    continue
                self.assertNotIn("#", s, "inline comment on active value line %d: %s" % (i, s))
                if "=" in s:
                    val = s.split("=", 1)[1].strip()
                    self.assertFalse(val[:1] in ("'", '"'), "quoted value on line %d: %s" % (i, s))

    def test_render_udev_omits_systemd_wants_when_vbus_enabled(self):
        self.write_conf()
        rule = copier.render_udev(common.load_config(self.conf))
        self.assertIn('UDISKS_IGNORE', rule)
        self.assertIn('UDISKS_AUTO', rule)
        self.assertIn('SYSTEMD_WANTS}+="dx8-offload@%k.service"', rule)
        self.enable_vbus()
        rule = copier.render_udev(common.load_config(self.conf))
        self.assertIn("UDISKS_IGNORE", rule)
        self.assertIn("UDISKS_AUTO", rule)
        self.assertNotIn("SYSTEMD_WANTS", rule)
        self.assertNotIn('TAG+="systemd"', rule)

    def test_handle_from_udev_is_noop_when_vbus_enabled(self):
        c = self.card("a")
        c.set_files([make_log(SN1, 1, 1)])
        self.enable_vbus()
        rc, out = self.cli("handle", "--from-udev", c.dev)
        self.assertEqual(rc, 0, out)
        self.assertIn("VBUS gating enabled; scan owns offload", out)
        self.assertFalse(os.path.exists(self.archived(SN1)))
        self.assertEqual([x for x in self.shim_calls() if x.startswith("mount ")], [])

    def test_handle_from_udev_still_offloads_when_vbus_disabled(self):
        c = self.card("a")
        c.set_files([make_log(SN1, 1, 1)])
        rc, out = self.cli("handle", "--from-udev", c.dev)
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.exists(self.archived(SN1, make_log(SN1, 1, 1)[0])))

    def test_window_order_vbus_on_then_offload_then_vbus_off(self):
        c = self.card("a")
        files = [make_log(SN1, 1, 1)]
        c.set_files(files)
        self.enable_vbus()
        fake = [{"dev": c.dev, "mounted": False, "usage": "filesystem",
                 "vendor_id": "", "product_id": "", "serial": "", "manufacturer": "",
                 "product": "", "fstype": "", "label": ""}]
        with mock.patch("dx8offload.copier.list_usb_block_devices", return_value=fake):
            rc = cli.main(["-c", self.conf, "scan"])
        self.assertEqual(rc, 0)
        self.assertEqual(helpers.rd(self.archived(SN1, files[0][0])), files[0][1])
        calls = self.shim_calls()
        on_at = next(i for i, x in enumerate(calls) if x.startswith("uhubctl ") and "-a on" in x)
        mount_at = next(i for i, x in enumerate(calls) if x.startswith("mount "))
        off_at = next(i for i, x in enumerate(calls) if x.startswith("uhubctl ") and "-a off" in x)
        self.assertLess(on_at, mount_at)
        self.assertLess(mount_at, off_at)
        self.assertEqual(self.power_state(), "off")
        st = json.loads(helpers.rd(os.path.join(self.run_dir, "vbus.state"), "r"))
        self.assertEqual(st["power"], "off")

    def test_scan_without_vbus_does_not_call_uhubctl(self):
        rc, out = self.cli("scan")
        self.assertEqual(rc, 0, out)
        self.assertEqual([x for x in self.shim_calls() if x.startswith("uhubctl ")], [])

    def test_refuses_vbus_off_if_mnt_still_in_mountinfo(self):
        self.enable_vbus()
        os.makedirs(self.run_dir, exist_ok=True)
        mp = os.path.join(self.run_dir, "mnt-sda1")
        os.makedirs(mp, exist_ok=True)
        mi = os.path.join(self.tmp, "mountinfo")
        with open(mi, "w") as f:
            f.write("36 25 8:17 / %s ro,nosuid,nodev,noexec,noatime shared:1 - vfat /dev/sda1 ro\n" % mp)
        cfg = common.load_config(self.conf)
        log = common.setup_logging("", name="dx8vbus")
        log.setLevel(50)
        self.assertEqual(vbus.active_mnt_mounts(self.run_dir, mi), [mp])
        self.assertFalse(vbus.power_off_if_safe(cfg, log, mountinfo=mi))
        self.assertEqual(self.power_state(), "on")
        self.assertEqual(self.uhubctl_actions(), [])

    def test_cli_vbus_off_if_idle_refuses_live_mount(self):
        self.enable_vbus()
        os.makedirs(self.run_dir, exist_ok=True)
        mp = os.path.join(self.run_dir, "mnt-sdb1")
        mi = os.path.join(self.tmp, "mountinfo")
        with open(mi, "w") as f:
            f.write("36 25 8:17 / %s ro,relatime - vfat /dev/sdb1 ro\n" % mp)
        rc, out = self.cli("vbus-off", "--if-idle", env={"DX8_OFFLOAD_MOUNTINFO": mi})
        self.assertEqual(rc, 1, out)
        self.assertIn("refusing VBUS OFF", out)
        self.assertEqual(self.power_state(), "on")

    def test_sigterm_mid_window_still_turns_vbus_off(self):
        self.enable_vbus(settle_seconds="8", quiet_seconds="8")
        env = dict(os.environ)
        proc = subprocess.Popen(
            [sys.executable, BIN, "-c", self.conf, "scan"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True, env=env)
        deadline = time.time() + 5
        saw_on = False
        while time.time() < deadline:
            if any("-a on" in x for x in self.shim_calls()):
                saw_on = True
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        self.assertTrue(saw_on, "scan never turned VBUS on; output pending")
        proc.send_signal(signal.SIGTERM)
        try:
            out, _ = proc.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
            self.fail("scan did not exit after SIGTERM: %s" % out)
        self.assertIn("off", self.uhubctl_actions(), out)
        self.assertEqual(self.power_state(), "off", out)

    def test_missing_uhubctl_logs_error_and_falls_back_to_always_on_scan(self):
        self.write_conf({
            "vbus": _vbus_extra()["vbus"],
            "commands": {"uhubctl": os.path.join(self.tmp, "no-such-uhubctl")},
        })
        rc, out = self.cli("scan")
        self.assertEqual(rc, 0, out)
        self.assertIn("ERROR", out)
        self.assertIn("falling back to always-on scan", out)
        self.assertEqual([x for x in self.shim_calls() if x.startswith("uhubctl ")], [])

    def test_hub_probe_fail_falls_back_to_always_on_scan(self):
        self.enable_vbus()
        rc, out = self.cli("scan", env={"SHIM_UHUBCTL_PROBE_FAIL": "1"})
        self.assertEqual(rc, 0, out)
        self.assertIn("ERROR", out)
        self.assertIn("falling back to always-on scan", out)
        self.assertNotIn("on", self.uhubctl_actions())

    def test_vbus_init_and_vbus_off_are_noop_when_disabled(self):
        rc, out = self.cli("vbus-init")
        self.assertEqual(rc, 0, out)
        rc, out = self.cli("vbus-off", "--if-idle")
        self.assertEqual(rc, 0, out)
        self.assertEqual([x for x in self.shim_calls() if x.startswith("uhubctl ")], [])
        self.assertEqual(self.power_state(), "on")

    def test_vbus_init_powers_off_when_enabled(self):
        self.enable_vbus()
        rc, out = self.cli("vbus-init")
        self.assertEqual(rc, 0, out)
        self.assertIn("off", self.uhubctl_actions())
        self.assertEqual(self.power_state(), "off")

    def test_vbus_init_fail_open_when_uhubctl_missing(self):
        self.write_conf({
            "vbus": _vbus_extra()["vbus"],
            "commands": {"uhubctl": os.path.join(self.tmp, "no-such-uhubctl")},
        })
        rc, out = self.cli("vbus-init", env={"DX8_VBUS_INIT_WAIT": "0.2"})
        self.assertEqual(rc, 0, out)
        self.assertIn("ERROR", out)
        self.assertIn("fail-open", out)

    def test_vbus_off_if_idle_powers_off_when_enabled_and_idle(self):
        self.enable_vbus()
        rc, out = self.cli("vbus-off", "--if-idle")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.power_state(), "off")

    def test_status_shows_vbus_config_and_state(self):
        rc, out = self.cli("status")
        self.assertEqual(rc, 0, out)
        self.assertIn("vbus: disabled", out)
        self.enable_vbus()
        self.cli("vbus-init")
        rc, out = self.cli("status")
        self.assertEqual(rc, 0, out)
        self.assertIn("vbus: enabled", out)
        self.assertIn("hub=1-1", out)
        self.assertIn("vbus state:", out)
        self.assertIn('"power": "off"', out)

    def test_manual_handle_takes_shared_vbus_lock(self):
        c = self.card("a")
        c.set_files([make_log(SN1, 1, 1)])
        rc, out = self.cli("handle", c.dev)
        self.assertEqual(rc, 0, out)
        self.assertTrue(os.path.exists(os.path.join(self.run_dir, "vbus.lock")))

    def test_apply_vbus_writes_and_removes_dropins(self):
        root = os.path.join(self.tmp, "root")
        os.makedirs(root)
        self.enable_vbus()
        rc, out = self.cli("apply-vbus", "--root", root, "--no-reload")
        self.assertEqual(rc, 0, out)
        timer = os.path.join(root, "etc/systemd/system/dx8-offload-scan.timer.d/10-vbus.conf")
        service = os.path.join(root, "etc/systemd/system/dx8-offload-scan.service.d/10-vbus.conf")
        self.assertTrue(os.path.isfile(timer), out)
        self.assertIn("OnUnitActiveSec=10min", helpers.rd(timer, "r"))
        self.assertIn("OnUnitActiveSec=\n", helpers.rd(timer, "r"))
        self.assertIn("OnActiveSec=2min", helpers.rd(timer, "r"))
        self.assertIn("TimeoutStartSec=5min", helpers.rd(service, "r"))
        self.write_conf()
        rc, out = self.cli("apply-vbus", "--root", root, "--no-reload")
        self.assertEqual(rc, 0, out)
        self.assertFalse(os.path.exists(timer))
        self.assertFalse(os.path.exists(service))

    def test_apply_dropins_keeps_initial_trigger_after_onunitactivesec_reset(self):
        """Empty OnUnitActiveSec= clears OnBootSec= from the base timer (Issue #9)."""
        root = os.path.join(self.tmp, "root")
        os.makedirs(root)
        self.enable_vbus()
        cfg = common.load_config(self.conf)
        self.assertTrue(vbus.apply_dropins(cfg, root=root))
        timer = os.path.join(root, "etc/systemd/system/dx8-offload-scan.timer.d/10-vbus.conf")
        text = helpers.rd(timer, "r")
        lines = [ln.strip() for ln in text.splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
        reset_at = None
        for i, ln in enumerate(lines):
            if ln == "OnUnitActiveSec=":
                reset_at = i
                break
        self.assertIsNotNone(reset_at, "drop-in must reset OnUnitActiveSec= before setting 10min")
        after = lines[reset_at + 1:]
        initial = [
            ln for ln in after
            if (ln.startswith("OnActiveSec=") or ln.startswith("OnBootSec="))
            and ln.split("=", 1)[1].strip()
        ]
        self.assertTrue(
            initial,
            "after OnUnitActiveSec= the drop-in must re-declare a non-empty "
            "OnActiveSec= or OnBootSec= trigger; got %r" % after)
        self.assertIn("OnUnitActiveSec=10min", after)

    def test_unit_files_and_from_udev_flag(self):
        scan = helpers.rd(os.path.join(ROOT, "systemd", "dx8-offload-scan.service"), "r")
        self.assertIn("ExecStopPost=-/usr/local/sbin/dx8-offload vbus-off --if-idle", scan)
        inst = helpers.rd(os.path.join(ROOT, "systemd", "dx8-offload@.service"), "r")
        self.assertIn("handle --from-udev /dev/%I", inst)
        init = helpers.rd(os.path.join(ROOT, "systemd", "dx8-vbus-init.service"), "r")
        self.assertIn("Type=oneshot", init)
        self.assertIn("RemainAfterExit=yes", init)
        self.assertIn("Before=dx8-offload-scan.timer dx8-offload-scan.service", init)
        self.assertIn("WantedBy=multi-user.target", init)
        self.assertIn("/usr/local/sbin/dx8-offload vbus-init", init)
        timer = helpers.rd(os.path.join(ROOT, "systemd", "dx8-offload-scan.timer"), "r")
        self.assertIn("OnBootSec=2min", timer)
        self.assertIn("OnUnitActiveSec=5min", timer)

    def test_power_off_retries_then_errors(self):
        self.enable_vbus()
        os.environ["SHIM_UHUBCTL_OFF_FAIL"] = "1"
        cfg = common.load_config(self.conf)
        log = common.setup_logging("", name="dx8vbus")
        log.setLevel(50)
        self.assertFalse(vbus.power_off(cfg, log, retries=3))
        offs = [x for x in self.shim_calls() if "-a off" in x]
        self.assertGreaterEqual(len(offs), 3)
        self.assertEqual(self.power_state(), "on")


if __name__ == "__main__":
    unittest.main()
