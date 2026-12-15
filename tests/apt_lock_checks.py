#!/usr/bin/env python3
"""Check package-lock detection with a temporary lock table and lock file."""

import contextlib
import fcntl
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import wait_for_apt_locks as locks


class AptLockChecks(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "linux", "requires Linux /proc/locks")
    def test_live_posix_lock(self):
        with tempfile.NamedTemporaryFile() as lock_file:
            path = Path(lock_file.name)
            fcntl.lockf(lock_file, fcntl.LOCK_EX)
            holders = locks.lock_holders([path])
            self.assertEqual(len(holders), 1)
            self.assertIn(f"{path} held by PID {os.getpid()} ", str(holders[0]))
            fcntl.lockf(lock_file, fcntl.LOCK_UN)
            self.assertEqual(locks.lock_holders([path]), [])

    def test_only_current_owners_of_matching_files_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            path = proc / "lock"
            path.touch()
            stat = path.stat()
            key = f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}"
            (proc / "1658915").mkdir()
            (proc / "1658915" / "comm").write_text("apt-get\n")
            table = proc / "locks"
            table.write_text(
                f"1: POSIX ADVISORY WRITE 1658915 {key} 0 EOF\n"
                f"1: -> POSIX ADVISORY WRITE 42 {key} 0 EOF\n"
                f"2: FLOCK ADVISORY WRITE 43 {key} 0 EOF\n"
                "3: POSIX ADVISORY WRITE 44 00:ff:1 0 EOF\n"
            )
            paths = [path, proc / "missing"]
            self.assertEqual(locks.lock_holders(paths, proc), [locks.Lock(path, 1658915, "apt-get")])
            table.write_text("")
            self.assertEqual(locks.lock_holders(paths, proc), [])
            self.assertTrue(path.exists())

    def test_proceeds_automatically_after_release(self):
        with patch.object(locks, "lock_holders", side_effect=[["busy"], []]), \
                patch.object(locks.time, "sleep") as sleep:
            self.assertEqual(locks.wait_for_locks([], 600), 0)
            sleep.assert_called_once_with(5)

    def test_timeout_reports_the_current_holder(self):
        error = io.StringIO()
        with patch.object(locks, "lock_holders", side_effect=[["first owner"], ["PID 27 (apt-get)"]]), \
                patch.object(locks.time, "monotonic", side_effect=[10, 10, 11]), \
                patch.object(locks.time, "sleep") as sleep, contextlib.redirect_stderr(error):
            self.assertEqual(locks.wait_for_locks([], 1), os.EX_TEMPFAIL)
            sleep.assert_called_once_with(1)
        self.assertIn("PID 27 (apt-get)", error.getvalue())


class DailyRecoveryChecks(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.proc = Path(directory.name)
        self.pid = self.proc / "27"
        self.pid.mkdir()
        (self.pid / "exe").symlink_to("/usr/bin/apt-get")
        (self.pid / "cgroup").write_text("0::/system.slice/apt-daily.service\n")
        (self.pid / "cmdline").write_bytes(b"apt-get\0-qq\0-y\0update\0")
        self.paths = [Path("/var/lib/apt/lists/lock"), Path("/var/cache/apt/archives/lock"),
                      Path("/var/lib/dpkg/lock-frontend"), Path("/var/lib/dpkg/lock")]
        self.holders = [locks.Lock(self.paths[0], 27, "apt-get")]
        self.properties = """LoadState=loaded
Type=oneshot
KillMode=control-group
NeedDaemonReload=no
FragmentPath=/usr/lib/systemd/system/apt-daily.service
DropInPaths=/etc/systemd/system/apt-daily.service.d/50-linux-update-timeout.conf
ExecStart={ path=/usr/lib/apt/apt.systemd.daily ; argv[]=/usr/lib/apt/apt.systemd.daily update ; }
ActiveState=activating
SubState=start
ControlGroup=/system.slice/apt-daily.service
InvocationID=abc
ExecMainStartTimestampMonotonic=1000000
"""
        with patch.object(locks.subprocess, "check_output", return_value=self.properties):
            self.unit = locks.daily_unit()
        self.assertTrue(self.unit)

    def test_only_verified_download_commands_and_locks(self):
        with patch.object(locks.time, "monotonic", return_value=1801):
            self.assertTrue(locks.overdue_download(self.holders, self.unit, self.proc))
            for field, value in (("ExecMainStartTimestampMonotonic", "2000000"),
                                 ("ExecMainStartTimestampMonotonic", "0"),
                                 ("ExecMainStartTimestampMonotonic", "invalid"),
                                 ("InvocationID", ""), ("ControlGroup", "/user.slice"),
                                 ("ActiveState", "inactive"), ("SubState", "stop")):
                self.assertFalse(locks.overdue_download(self.holders, {**self.unit, field: value}, self.proc))
            for lock in (locks.Lock(self.paths[0], -1, ""), locks.Lock(self.paths[0], 27, "other"),
                         locks.Lock(self.paths[2], 27, "apt-get"), locks.Lock(self.paths[3], 27, "dpkg")):
                self.assertFalse(locks.overdue_download([lock], self.unit, self.proc))
                self.assertFalse(locks.overdue_download(self.holders + [lock], self.unit, self.proc))
            archive = [locks.Lock(self.paths[1], 27, "apt-get")]
            for args in (b"install\0pkg", b"upgrade", b"dist-upgrade", b"remove\0pkg", b""):
                (self.pid / "cmdline").write_bytes(b"apt-get\0-y\0" + args + b"\0")
                self.assertFalse(locks.overdue_download(archive, self.unit, self.proc))
                self.assertFalse(locks.overdue_download(self.holders, self.unit, self.proc))
            (self.pid / "cmdline").write_bytes(b"apt-get\0-y\0-d\0dist-upgrade\0")
            self.assertTrue(locks.overdue_download(archive, self.unit, self.proc))
            (self.pid / "cgroup").write_text("0::/system.slice/apt-daily-upgrade.service\n")
            self.assertFalse(locks.overdue_download(archive, self.unit, self.proc))
            (self.pid / "cgroup").write_text("1:name=systemd:/system.slice/apt-daily.service\n")
            self.assertTrue(locks.overdue_download(archive, self.unit, self.proc))
            (self.pid / "exe").unlink()
            self.assertFalse(locks.overdue_download(archive, self.unit, self.proc))

    def test_custom_units_and_inspection_errors_are_left_alone(self):
        for before, after in (("daily update ;", "daily install ;"), ("oneshot", "simple"),
                              ("control-group", "process"), ("NeedDaemonReload=no", "NeedDaemonReload=yes"),
                              ("timeout.conf", "timeout.conf other.conf"), ("/usr/lib/systemd", "/etc/systemd")):
            with patch.object(locks.subprocess, "check_output", return_value=self.properties.replace(before, after)):
                self.assertFalse(locks.daily_unit(), after)
        with patch.object(locks.subprocess, "check_output", side_effect=OSError):
            self.assertFalse(locks.daily_unit())

    def test_changed_invocation_or_lock_prevents_stop(self):
        with patch.object(locks, "overdue_download", return_value=True), \
                patch.object(locks.subprocess, "run") as stop:
            with patch.object(locks, "daily_unit", side_effect=[self.unit, {**self.unit, "InvocationID": "new"}]):
                self.assertFalse(locks.request_stop(self.paths, self.holders))
            with patch.object(locks, "daily_unit", return_value=self.unit), \
                    patch.object(locks, "lock_holders", return_value=[locks.Lock(self.paths[0], 28, "apt-get")]):
                self.assertFalse(locks.request_stop(self.paths, self.holders))
            self.assertFalse(locks.request_stop(self.paths[:2], self.holders))
            stop.assert_not_called()

    def test_stop_is_followed_by_fresh_lock_check(self):
        output = io.StringIO()
        with patch.object(locks, "daily_unit", return_value=self.unit), \
                patch.object(locks, "overdue_download", return_value=True), \
                patch.object(locks, "lock_holders", side_effect=[self.holders, self.holders, []]) as probe, \
                patch.object(locks.subprocess, "run") as stop, contextlib.redirect_stdout(output):
            self.assertEqual(locks.wait_for_locks(self.paths, 600, True), 0)
            self.assertEqual(probe.call_count, 3)
            stop.assert_called_once()
            self.assertEqual(stop.call_args[0][0], ["systemctl", "stop", "--no-block", "apt-daily.service"])
        self.assertIn("APT recovery: stop requested", output.getvalue())

    def test_persistent_lock_defers_even_after_recovery_attempt(self):
        for error in (None, OSError("stop denied")):
            output = io.StringIO()
            with patch.object(locks, "daily_unit", return_value=self.unit), \
                    patch.object(locks, "overdue_download", return_value=True), \
                    patch.object(locks, "lock_holders", return_value=self.holders), \
                    patch.object(locks.time, "monotonic", side_effect=[0, 0, 5, 600]), \
                    patch.object(locks.time, "sleep"), patch.object(locks.subprocess, "run", side_effect=error) as stop, \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                self.assertEqual(locks.wait_for_locks(self.paths, 600, True), os.EX_TEMPFAIL)
                stop.assert_called_once()
            self.assertIn("stop request failed" if error else "stop requested", output.getvalue())
            self.assertIn("Package locks still held", output.getvalue())

    def test_systemd_timeout_reported_when_already_clear(self):
        output = io.StringIO()
        with patch.object(locks, "lock_holders", return_value=[]), \
                patch.object(locks, "daily_unit", return_value={"ActiveState": "failed", "Result": "timeout"}), \
                patch.object(locks.subprocess, "run") as stop, contextlib.redirect_stdout(output):
            self.assertEqual(locks.wait_for_locks(self.paths, 600, True), 0)
            stop.assert_not_called()
        self.assertIn("APT recovery: systemd timed out", output.getvalue())


if __name__ == "__main__":
    unittest.main()
