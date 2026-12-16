#!/usr/bin/env python3
"""Offline controller recovery checks. No real installs, SMTP, SSH or Proxmox."""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ensure_environment as runner


class EnvironmentChecks(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.active = self.root / ".venv"
        self.store = self.root / ".ansible/environments"
        settings = patch.multiple(runner, ROOT=self.root, ACTIVE=self.active, STORE=self.store)
        settings.start()
        self.addCleanup(settings.stop)
        self.log = io.StringIO()

    def run_check(self):
        with contextlib.redirect_stdout(self.log):
            runner.ensure()

    def fake_build(self, candidate):
        self.assertFalse(candidate.exists())
        candidate.mkdir()
        (candidate / "ready").touch()
        return "Python 3.14, Ansible 2.20.5"

    def test_repair_preserves_previous_directory_and_validates_before_switch(self):
        self.active.mkdir()
        (self.active / "old").touch()

        def validate(candidate, *, bootstrap):
            self.assertFalse(bootstrap)
            self.assertTrue((self.active / "old").exists())
            self.assertTrue((candidate / "ready").exists())

        with patch.object(runner, "build", self.fake_build), patch.object(runner, "validate", validate):
            self.run_check()
        self.assertTrue((self.active / "ready").is_file())
        self.assertTrue((self.active.resolve().parent / "previous/old").is_file())
        self.assertIn("Runner repair succeeded", self.log.getvalue())

    def test_missing_environment_and_broken_link(self):
        with patch.object(runner, "build", self.fake_build), patch.object(runner, "validate"):
            self.run_check()
            self.assertTrue((self.active / "ready").exists())
            old = self.active.resolve()
            self.run_check()  # Fake candidate lacks an interpreter, forcing one more repair.
            self.assertEqual((self.active.resolve().parent / "previous").resolve(), old)
            self.active.unlink()
            self.active.symlink_to(self.root / "missing")
            self.run_check()
            self.assertTrue((self.active / "ready").exists())

    def test_failed_install_or_validation_keeps_existing_environment(self):
        self.active.mkdir()
        (self.active / "old").touch()
        for stage in ("install", "inventory"):
            error = runner.RunnerError(stage)
            with patch.object(runner, "build", side_effect=error if stage == "install" else self.fake_build), \
                    patch.object(runner, "validate", side_effect=error), self.assertRaisesRegex(runner.RepairError, stage):
                self.run_check()
            self.assertTrue((self.active / "old").exists())
            self.assertFalse(list(self.store.glob("runtime-*")))

    def test_failed_promotion_restores_existing_directory(self):
        self.active.mkdir()
        (self.active / "old").touch()
        with patch.object(runner, "build", self.fake_build), patch.object(runner, "validate"), \
                patch.object(Path, "replace", side_effect=OSError("swap failed")), \
                self.assertRaisesRegex(runner.RepairError, "swap failed"):
            self.run_check()
        self.assertTrue((self.active / "old").is_file())

    def test_healthy_install_is_never_rebuilt_for_bad_inventory(self):
        with patch.object(runner, "check_python", return_value="ok"), patch.object(runner, "check_collection"), \
                patch.object(runner, "build") as build, patch.object(runner, "command", return_value="{}"):
            with self.assertRaisesRegex(runner.RunnerError, "no usable hosts"):
                self.run_check()
            build.assert_not_called()
            runner.ensure(bootstrap=True)
            build.assert_not_called()

    def test_wrong_minor_version_precedes_imports(self):
        (self.root / "pyvenv.cfg").write_text("version = 3.7.0\n")
        with patch.object(sys, "prefix", str(self.root)), self.assertRaisesRegex(runner.RunnerError, "3.7.0"):
            runner.probe()

    def test_dependency_version_drift(self):
        (self.root / "pyvenv.cfg").write_text("version = 3.14.4\n")
        with patch.object(sys, "prefix", str(self.root)), patch.object(sys, "version_info") as version, \
                patch("importlib.metadata.version", return_value="0.0.1"):
            version.major, version.minor = 3, 14
            version.__getitem__.return_value = (3, 14)
            with self.assertRaisesRegex(runner.RunnerError, "ansible-core is 0.0.1"):
                runner.probe()

    def test_bad_collection_is_reinstalled_and_checked(self):
        with patch.object(runner, "check_python", return_value="ok"), \
                patch.object(runner, "check_collection", side_effect=[runner.RunnerError("missing"), None]) as check, \
                patch.object(runner, "command") as command, patch.object(shutil, "which", return_value="/usr/bin/python3.14"):
            runner.build(self.root / "candidate")
        self.assertEqual(check.call_count, 2)
        self.assertIn("ansible-galaxy", str(command.call_args.args[0][0]))
        self.assertIn("requirements.yml", command.call_args.args[0])

    def test_failure_does_not_disclose_subprocess_output(self):
        failure = subprocess.CompletedProcess([], 1, "inventory secret", "package index secret")
        with patch.object(subprocess, "run", return_value=failure), self.assertRaises(runner.RunnerError) as caught:
            runner.command(["test"], {}, label="inventory failed")
        self.assertNotIn("secret", str(caught.exception))


class WrapperChecks(unittest.TestCase):
    def test_run_email_and_exit_status_without_a_working_venv(self):
        for outcome in ("success", "install-error", "inventory-error"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                scripts = root / "scripts"
                scripts.mkdir()
                shutil.copy2(ROOT / "scripts/run_updates.sh", scripts)
                (root / ".env").write_text("ALERT_EMAIL_TO=test@example.invalid\nSSH_COMPATIBILITY_MODE=never\n")
                # Exercise the real email builder with an in-process SMTP recorder.
                (scripts / "send_run_email.py").write_text(
                    "import runpy, smtplib\nfrom unittest.mock import MagicMock\n"
                    "from pathlib import Path\n"
                    "smtplib.SMTP = MagicMock()\n"
                    f"mail = runpy.run_path({str(ROOT / 'scripts/send_run_email.py')!r})\n"
                    "assert mail['main']() == 0\n"
                    "message = smtplib.SMTP.return_value.__enter__.return_value.send_message.call_args.args[0]\n"
                    "Path('email').write_text(message['Subject']+'\\n'+message.get_body().get_content())\n"
                )
                (scripts / "seed_known_hosts.sh").write_text("#!/bin/sh\ntouch seeded\n")
                (scripts / "seed_known_hosts.sh").chmod(0o755)
                if outcome == "success":
                    executable = root / ".venv/bin/ansible-playbook"
                    executable.parent.mkdir(parents=True)
                    executable.write_text("#!/bin/sh\necho 'TASK [Safely upgrade packages]'\necho 'changed: [example]'\n")
                    executable.chmod(0o755)
                    report = "Runner repair succeeded: Python 3.14, Ansible 2.20.5."
                elif outcome == "install-error":
                    report = "Runner repair failed: Pinned package installation failed."
                else:
                    report = "Runner preflight failed: Inventory discovery failed."
                (scripts / "ensure_environment.py").write_text(
                    f"print({report!r})\nraise SystemExit({0 if outcome == 'success' else 7})\n"
                )
                env = {"PATH": os.environ["PATH"], "HOME": directory}
                result = subprocess.run(["bash", str(scripts / "run_updates.sh"), "--check"], cwd=root,
                                        env=env, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0 if outcome == "success" else 7, result.stdout + result.stderr)
                body = (root / "email").read_text()
                self.assertIn(report, body)
                self.assertEqual((root / "seeded").exists(), outcome == "success")
                if outcome == "success":
                    self.assertIn("[SUCCESS] [DRY RUN]", body)
                    self.assertIn("example would be updated", body)
                else:
                    self.assertIn("[FAILED] [DRY RUN]", body)
                    self.assertIn("No hosts were updated", body)
                    self.assertNotIn("Running Ansible playbook", result.stdout)


if __name__ == "__main__":
    unittest.main()
