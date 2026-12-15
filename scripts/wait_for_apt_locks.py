#!/usr/bin/env python3
"""Wait for package locks and optionally recover an overdue daily APT download."""

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple


DAILY_UNIT = "apt-daily.service"
DAILY_GROUP = "/system.slice/apt-daily.service"
MANAGED_OVERRIDE = "/etc/systemd/system/apt-daily.service.d/50-linux-update-timeout.conf"
MIN_DOWNLOAD_AGE = 30 * 60


class Lock(NamedTuple):
    path: Path
    pid: int
    name: str

    def __str__(self):
        owner = f"PID {self.pid}" if self.pid > 0 else "open file description (PID unavailable)"
        if self.name:
            owner += f" ({self.name})"
        return f"{self.path} held by {owner}"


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
        name = ""
        if pid != "-1":
            try:
                name = (proc / pid / "comm").read_text(errors="replace").strip()
            except OSError:
                pass  # Unknown owners are never eligible for recovery.
        holders.append(Lock(files[key], int(pid), name))
    return holders


def daily_unit():
    """Return properties only for the stock download job or our managed override."""
    properties = (
        "LoadState,Type,FragmentPath,DropInPaths,ExecStart,KillMode,NeedDaemonReload,"
        "ActiveState,SubState,ControlGroup,InvocationID,ExecMainStartTimestampMonotonic,"
        "Result,InactiveEnterTimestamp"
    )
    try:
        raw = subprocess.check_output(
            ["systemctl", "show", DAILY_UNIT, "--property=" + properties],
            stderr=subprocess.DEVNULL, timeout=5, universal_newlines=True,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    unit = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
    command = unit.get("ExecStart", "")
    if (unit.get("LoadState") == "loaded" and unit.get("Type") == "oneshot"
            and unit.get("KillMode") == "control-group" and unit.get("NeedDaemonReload") == "no"
            and unit.get("FragmentPath") in ("/lib/systemd/system/apt-daily.service",
                                             "/usr/lib/systemd/system/apt-daily.service")
            and unit.get("DropInPaths") in ("", MANAGED_OVERRIDE)
            and command.count("argv[]=") == 1
            and "argv[]=/usr/lib/apt/apt.systemd.daily update ;" in command):
        return unit
    return {}


def overdue_download(holders, unit, proc=Path("/proc")):
    """Require a single download lock, a matching service cgroup and a known argv."""
    if (len(holders) != 1 or unit.get("ActiveState") != "activating"
            or unit.get("SubState") != "start" or unit.get("ControlGroup") != DAILY_GROUP
            or not unit.get("InvocationID")):
        return False
    holder = holders[0]
    if holder.pid <= 0 or holder.name != "apt-get":
        return False
    process = proc / str(holder.pid)
    try:
        started = int(unit.get("ExecMainStartTimestampMonotonic", "0")) / 1_000_000
        if started <= 0 or time.monotonic() - started < MIN_DOWNLOAD_AGE:
            return False
        if os.readlink(process / "exe") != "/usr/bin/apt-get":
            return False
        groups = [line.split(":", 2) for line in (process / "cgroup").read_text().splitlines()]
        if not any(group == DAILY_GROUP and (controller == "name=systemd" or (key, controller) == ("0", ""))
                   for key, controller, group in groups):
            return False
        args = (process / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")[1:]
    except (OSError, ValueError):
        return False
    # Match apt.systemd.daily's two apt-get download commands, never an install.
    if args[:1] == [b"-qq"]:
        args = args[1:]
    if args[:1] == [b"-y"]:
        args = args[1:]
    return ((holder.path == Path("/var/lib/apt/lists/lock") and args == [b"update"])
            or (holder.path == Path("/var/cache/apt/archives/lock")
                and args in ([b"-d", b"dist-upgrade"], [b"--download-only", b"dist-upgrade"])))


def request_stop(paths, holders):
    if len(holders) != 1 or holders[0].name != "apt-get":
        return False
    if not {Path("/var/lib/dpkg/lock"), Path("/var/lib/dpkg/lock-frontend")}.issubset(paths):
        return False
    unit = daily_unit()
    if not overdue_download(holders, unit):
        return False
    # Recheck the invocation and all four locks immediately before requesting
    # a normal systemd stop. Never signal an arbitrary PID or remove a file.
    current = daily_unit()
    if (current.get("InvocationID") != unit["InvocationID"]
            or lock_holders(paths) != holders or not overdue_download(holders, current)):
        return False
    try:
        subprocess.run(["systemctl", "stop", "--no-block", DAILY_UNIT], check=True,
                       timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"APT recovery: stop request failed for {DAILY_UNIT}: {exc}", flush=True)
    else:
        print(f"APT recovery: stop requested for {DAILY_UNIT}, {holders[0]}", flush=True)
    return True  # At most one attempt per lock wait, including a failed request.


def wait_for_locks(paths, timeout, recover_daily=False):
    deadline = time.monotonic() + timeout
    attempted = False
    next_check = 0
    while True:
        holders = lock_holders(paths)
        if not holders:
            if recover_daily and not attempted:
                unit = daily_unit()
                if unit.get("ActiveState") == "failed" and unit.get("Result") == "timeout":
                    print("APT recovery: systemd timed out the last daily APT download "
                          f"at {unit.get('InactiveEnterTimestamp', 'unknown time')}. Locks are clear.")
            return 0
        now = time.monotonic()
        if recover_daily and not attempted and now >= next_check and now < deadline:
            attempted = request_stop(paths, holders)
            next_check = now + 30
            if attempted:
                continue  # A stop request is never proof that a lock was released.
        remaining = deadline - now
        if remaining <= 0:
            print(f"Package locks still held after {timeout}s: " + ", ".join(map(str, holders)),
                  file=sys.stderr)
            return os.EX_TEMPFAIL
        time.sleep(min(5, remaining))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=int, required=True)
    parser.add_argument("--recover-daily", action="store_true",
                        help="Stop a verified daily download after 30 minutes")
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    if args.timeout < 0:
        parser.error("--timeout must be nonnegative")
    sys.exit(wait_for_locks(args.paths, args.timeout, args.recover_daily))
