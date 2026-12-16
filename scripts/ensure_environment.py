#!/usr/bin/env python3
"""Check and, when needed, replace the controller venv using only system Python."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
ACTIVE = ROOT / ".venv"
STORE = ROOT / ".ansible" / "environments"
COLLECTIONS = ROOT / ".ansible" / "collections"
REQUIREMENTS = ROOT / "requirements.txt"


class RunnerError(RuntimeError):
    """A safe, operator-facing diagnostic. Never include inventory JSON or credentials."""


class RepairError(RunnerError):
    """The replacement could not be built, verified or installed."""


def probe() -> None:
    """Executed with the venv interpreter, never imported by the system interpreter."""
    from importlib.metadata import PackageNotFoundError, version

    cfg = (Path(sys.prefix) / "pyvenv.cfg").read_text().splitlines()
    created = next((s.split("=", 1)[1].strip() for s in cfg if s.startswith("version =")), "")
    running = f"{sys.version_info.major}.{sys.version_info.minor}"
    if not created.startswith(running + "."):
        raise RunnerError(f"venv created for Python {created or 'unknown'}, running Python {running}")
    if not (3, 12) <= sys.version_info[:2] <= (3, 14):
        raise RunnerError(f"Python {running} is outside the supported 3.12–3.14 range")
    for line in REQUIREMENTS.read_text().splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, required = line.strip().split("==")
        try:
            installed = version(name)
        except PackageNotFoundError:
            raise RunnerError(f"{name} is missing") from None
        if installed != required:
            raise RunnerError(f"{name} is {installed}, expected {required}")
    # Metadata may survive a partial upgrade even when imports are broken.
    import ansible.cli.inventory
    import ansible.cli.playbook
    import proxmoxer
    import requests
    import yaml
    from cryptography.hazmat.primitives import hashes

    print(f"Python {running}, Ansible {ansible.__version__}")


def command(args, env, *, label, timeout=60):
    """Capture subprocess output; installer URLs and inventory can contain secrets."""
    try:
        result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True,
                                text=True, timeout=timeout, errors="replace")
    except subprocess.TimeoutExpired:
        raise RunnerError(f"{label} timed out after {timeout}s") from None
    except OSError as exc:
        raise RunnerError(f"{label}: {exc.strerror}") from None
    if result.returncode:
        if "--probe" in args and result.stdout.startswith("Probe failed: "):
            raise RunnerError(result.stdout.splitlines()[0].removeprefix("Probe failed: "))
        raise RunnerError(f"{label} (exit {result.returncode})")
    return result.stdout


def environment(venv):
    return {
        **os.environ,
        "PATH": str(venv / "bin") + os.pathsep + os.environ["PATH"],
        "VIRTUAL_ENV": str(venv),
        "ANSIBLE_COLLECTIONS_PATH": os.pathsep.join(map(str, (venv / "collections", COLLECTIONS))),
        "ANSIBLE_INVENTORY_ANY_UNPARSED_IS_FAILED": "true",
    }


def check_python(venv):
    bin_dir = venv / "bin"
    if not (venv / "pyvenv.cfg").is_file() or not all(
        os.access(bin_dir / name, os.X_OK) for name in ("python", "python3")
    ):
        raise RunnerError("missing virtual environment or Python interpreter")
    if not (bin_dir / "python").samefile(bin_dir / "python3"):
        raise RunnerError("python and python3 point to different interpreters")
    env = environment(venv)
    info = command([bin_dir / "python", "-I", __file__, "--probe"], env,
                   label="Python package or import check failed").strip()
    command([bin_dir / "python", "-I", "-m", "pip", "check"], env,
            label="Python dependencies are inconsistent")
    for tool in ("ansible", "ansible-inventory", "ansible-playbook"):
        command([bin_dir / tool, "--version"], env, label=f"{tool} failed to start")
    return info


def check_collection(venv):
    env = environment(venv)
    expected = command([venv / "bin/python", "-I", "-c",
                        "import yaml; print(yaml.safe_load(open('requirements.yml'))['collections'][0]['version'])"],
                       env, label="cannot read the pinned Proxmox collection version").strip()
    module = "community.proxmox.proxmox_snap"
    output = command([venv / "bin/ansible-doc", "-j", module], env,
                     label="Proxmox collection check failed")
    try:
        source = Path(json.loads(output)[module]["doc"]["filename"])
        manifest = json.loads((source.parents[2] / "MANIFEST.json").read_text())
        actual = manifest["collection_info"]["version"]
    except (OSError, ValueError, TypeError, IndexError, KeyError):
        raise RunnerError("Proxmox snapshot module or collection manifest missing") from None
    if actual != expected:
        raise RunnerError(f"community.proxmox is {actual}, expected {expected}")


def validate(venv, *, bootstrap):
    # Configuration, playbook and API failures must never trigger dependency churn.
    env = environment(venv)
    command([venv / "bin/ansible-playbook", "-i", "tests/syntax_inventory.yml",
             "--syntax-check", "playbooks/update_ubuntu.yml"], env,
            label="Playbook syntax check failed. Run make syntax-check")
    if bootstrap:
        return
    output = command([venv / "bin/ansible-inventory", "-i", "inventory/static_hosts.yml",
                      "-i", "inventory/proxmox_guest_agent.py", "--list"], env, timeout=300,
                     label="Inventory discovery failed. Check the Proxmox connection and inventory")
    try:
        hosts = json.loads(output)["_meta"]["hostvars"]
        if not any(host.get("ansible_host") for host in hosts.values()):
            raise ValueError
    except (ValueError, AttributeError, KeyError, TypeError):
        raise RunnerError("Inventory returned no usable hosts. Check VM tags and addresses") from None


def build(venv):
    # Explicit minor-version executables avoid a silent change via /usr/bin/python3.
    python = next((path for minor in (14, 13, 12)
                   if (path := shutil.which(f"python3.{minor}"))), None)
    if not python:
        raise RunnerError("Install Python 3.12–3.14 with its venv package, then run make bootstrap")
    command([python, "-I", "-m", "venv", str(venv)], os.environ,
            label="Cannot create a venv. Check python3-venv and free disk space", timeout=120)
    env = environment(venv)
    command([venv / "bin/python", "-I", "-m", "pip", "--disable-pip-version-check",
             "install", "--only-binary=:all:", "--no-deps", "-r", REQUIREMENTS], env,
            label="Pinned package installation failed. Check the package index and Python wheel availability",
            timeout=300)
    info = check_python(venv)
    try:
        check_collection(venv)
    except RunnerError:
        command([venv / "bin/ansible-galaxy", "collection", "install", "-r", "requirements.yml",
                 "-p", venv / "collections", "--force"], env, timeout=300,
                label="Proxmox collection install failed. Check access to Ansible Galaxy")
        check_collection(venv)
    return info


def promote(venv):
    # Console scripts have absolute shebangs. Keep the validated directory in
    # place and change only the project's pointer to it.
    link = venv.parent / "new-link"
    backup = venv.parent / "previous"
    link.symlink_to(venv, target_is_directory=True)
    if ACTIVE.is_symlink():
        backup.symlink_to(ACTIVE.resolve(), target_is_directory=True)
    elif ACTIVE.exists():
        ACTIVE.rename(backup)
    try:
        link.replace(ACTIVE)
    except OSError:
        if backup.exists() and not ACTIVE.is_symlink():
            backup.rename(ACTIVE)
        raise
    return backup if backup.exists() or backup.is_symlink() else None


def ensure(*, bootstrap=False):
    STORE.mkdir(parents=True, exist_ok=True)
    with (STORE / "repair.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            info = check_python(ACTIVE)
            check_collection(ACTIVE)
        except RunnerError as exc:
            print(f"Runner repair needed: {exc}", flush=True)
        else:
            validate(ACTIVE, bootstrap=bootstrap)
            print(f"Runner environment ready: {info}")
            return
        directory = Path(tempfile.mkdtemp(dir=STORE, prefix="runtime-"))
        candidate = directory / "venv"
        try:
            info = build(candidate)
            validate(candidate, bootstrap=bootstrap)
        except (RunnerError, OSError) as exc:
            shutil.rmtree(directory, ignore_errors=True)
            raise RepairError(str(exc)) from exc
        try:
            backup = promote(candidate)
        except OSError as exc:
            raise RepairError(f"Cannot activate the replacement: {exc}") from exc
        note = f" Previous environment saved at {backup}." if backup else ""
        print(f"Runner repair succeeded: {info}.{note}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootstrap", action="store_true", help="prepare dependencies without live inventory")
    parser.add_argument("--probe", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.probe:
            probe()
        else:
            ensure(bootstrap=args.bootstrap)
    except RepairError as exc:
        print(f"Runner repair failed: {exc}", flush=True)
        sys.exit(1)
    except (RunnerError, OSError, ImportError) as exc:
        print(f"{'Probe' if args.probe else 'Runner preflight'} failed: {exc}", flush=True)
        sys.exit(1)
