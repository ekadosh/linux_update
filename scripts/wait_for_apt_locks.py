#!/usr/bin/env python3
"""Wait for existing Linux package-manager locks before taking an update snapshot."""

import argparse
import os
import sys
import time
from pathlib import Path


def lock_holders(paths, proc=Path("/proc")):
    files = {}
    for path in paths:
        try:
            stat = path.stat()
        except FileNotFoundError:
            continue
        # /proc/locks identifies files by hex major:minor and decimal inode.
        key = f"{os.major(stat.st_dev):02x}:{os.minor(stat.st_dev):02x}:{stat.st_ino}"
        files[key] = path

    holders = []
    for line in (proc / "locks").read_text().splitlines():
        fields = line.split()
        # Blocked waiters have '->' in column 2. Only granted record locks
        # conflict with the POSIX locks that apt and dpkg request.
        if len(fields) < 8 or fields[1] not in ("POSIX", "OFDLCK"):
            continue
        pid, key = fields[4:6]
        if key not in files:
            continue
        if pid == "-1":
            owner = "open file description (PID unavailable)"
        else:
            owner = f"PID {pid}"
            try:
                name = (proc / pid / "comm").read_text(errors="replace").strip()
            except FileNotFoundError:
                pass  # The process may have just exited.
            else:
                owner += f" ({name})"
        holders.append(f"{files[key]} held by {owner}")
    return holders


def wait_for_locks(paths, timeout):
    deadline = time.monotonic() + timeout
    while True:
        holders = lock_holders(paths)
        if not holders:
            return 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            print(f"Package locks still held after {timeout}s: " + ", ".join(holders),
                  file=sys.stderr)
            return 1
        time.sleep(min(5, remaining))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=int, required=True)
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    if args.timeout < 0:
        parser.error("--timeout must be nonnegative")
    sys.exit(wait_for_locks(args.paths, args.timeout))
