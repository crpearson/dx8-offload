"""dx8-offload --version, independent of the card harness."""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

from dx8offload import __version__  # noqa: E402


class VersionTests(unittest.TestCase):
    def test_package_version_is_0_3_1(self):
        self.assertEqual(__version__, "0.3.1")

    def test_cli_version_flag(self):
        r = subprocess.run(
            [sys.executable, os.path.join(ROOT, "bin", "dx8-offload"), "--version"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "dx8-offload 0.3.1\n")
        self.assertEqual(r.stderr, "")

    def test_help_lists_version_and_subcommand_is_still_required(self):
        help_run = subprocess.run(
            [sys.executable, os.path.join(ROOT, "bin", "dx8-offload"), "--help"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(help_run.returncode, 0, help_run.stderr)
        self.assertIn("--version", help_run.stdout)
        missing = subprocess.run(
            [sys.executable, os.path.join(ROOT, "bin", "dx8-offload")],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("required", missing.stderr.lower())
