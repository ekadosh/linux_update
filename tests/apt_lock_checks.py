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
            self.assertIn(f"{path} held by PID {os.getpid()} ", holders[0])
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
            self.assertEqual(locks.lock_holders(paths, proc), [f"{path} held by PID 1658915 (apt-get)"])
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
            self.assertEqual(locks.wait_for_locks([], 1), 1)
            sleep.assert_called_once_with(1)
        self.assertIn("PID 27 (apt-get)", error.getvalue())


if __name__ == "__main__":
    unittest.main()
