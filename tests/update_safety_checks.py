#!/usr/bin/env python3
"""Exercise production Ansible retry/rescue rules with local, harmless commands.

Only the relevant tasks are retained, in production order. Package, SSH, and
Proxmox operations are replaced with recording stubs; no real hosts are used.
Run with the same Python environment as Ansible.
"""

from __future__ import annotations

import copy
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import yaml


ROOT = Path(__file__).resolve().parent.parent


def stub(events_path: str, scenario: str, stage: str, host: str) -> int:
    path = Path(events_path)
    events = path.read_text().splitlines() if path.exists() else []
    with path.open("a") as output:
        output.write(f"{host}:{stage}\n")
    if stage == "lock_check":
        if scenario == "recovered":
            print("APT recovery: stop requested for apt-daily.service, lock held by PID 27 (apt-get)")
        if scenario == "daily_timeout":
            print("APT recovery: systemd timed out the last daily APT download. Locks are clear.")
        if scenario == "lock_probe_error":
            return 1
        if scenario == "package_manager_busy" or (
            scenario == "lock_clears" and f"{host}:{stage}" not in events
        ):
            print("Package locks still held after 600s: /var/lib/apt/lists/lock held by PID 27 (apt-get)")
            return os.EX_TEMPFAIL
    if stage == "prune":
        if scenario == "prune_timeout":
            print("Snapshot prune error: Timed out waiting for task UPID:test", file=sys.stderr)
            return 1
        print('{"deleted": []}')
    if stage == "snapshot" and scenario == "snapshot_error":
        return 1
    if stage == "clean":
        if scenario == "lock_exhausted" or (scenario == "lock_once" and f"{host}:{stage}" not in events):
            print("E: Could not get lock /var/lib/apt/lists/lock", file=sys.stderr)
            return 100
        if scenario == "clean_error":
            print("E: Permission denied", file=sys.stderr)
            return 100
    if stage == "hold" and scenario == "hold_error":
        return 1
    if stage == "upgrade" and scenario in {"upgrade_error", "static_error", "rollback_error"}:
        return 1
    if stage == "health" and scenario == "health_error":
        return 1
    if stage == "unhold" and scenario == "unhold_error":
        return 1
    if stage == "rollback" and scenario == "rollback_error":
        print("403 Forbidden: Permission check failed (/vms/403, VM.PowerMgmt)", file=sys.stderr)
        return 1
    return 0


def recording_task(task: dict, stage: str, events: Path) -> dict:
    task = copy.deepcopy(task)
    for key in list(task):
        if key.startswith(("ansible.builtin.", "community.proxmox.")):
            del task[key]
    task["ansible.builtin.command"] = {
        "argv": [sys.executable, str(Path(__file__).resolve()), "--stub", str(events),
                 "{{ test_scenario }}", stage, "{{ inventory_hostname }}"]
    }
    return task


def run_case(passes: list[dict], defaults: dict, scenario: str) -> None:
    production, retry = passes
    for key in ("hosts", "pre_tasks", "tasks", "strategy", "gather_facts"):
        assert production[key] == retry[key], key
    with tempfile.TemporaryDirectory(prefix="update-safety-") as directory:
        temp = Path(directory)
        events_path = temp / "events"
        update = copy.deepcopy(next(t for t in production["tasks"] if "block" in t))
        stages = {
            "Clean apt package archive cache before upgrade": "clean",
            "Hold packages that have not yet met the minimum age requirement": "hold",
            "Safely upgrade packages": "upgrade",
            "Verify apt package database health": "health",
        }
        retained = {"Fail early when apt archive filesystem is too full"}
        block = []
        for task in update["block"]:
            if task["name"] in stages:
                task = recording_task(task, stages[task["name"]], events_path)
                if scenario == "check_error" and task["name"] == "Safely upgrade packages":
                    # Simulate apt failing during check mode without executing a command.
                    del task["ansible.builtin.command"]
                    task["ansible.builtin.fail"] = {"msg": "simulated check-mode failure"}
                    task["when"] = "test_scenario == 'check_error'"
                block.append(task)
            elif task["name"] in retained or "ansible.builtin.set_fact" in task and (
                "update_package_changes_started" in task["ansible.builtin.set_fact"]
            ):
                block.append(task)
        update["block"] = block
        for index, task in enumerate(update["rescue"]):
            if task["name"] == "Roll back Proxmox VM to pre-update snapshot":
                update["rescue"][index] = recording_task(task, "rollback", events_path)
            elif task["name"] == "Wait for SSH after rollback":
                update["rescue"][index] = recording_task(task, "wait", events_path)
        update["always"] = [
            recording_task(task, "unhold", events_path) for task in update["always"]
        ]
        variables = {
            **defaults,
            "ansible_python_interpreter": sys.executable,
            "ansible_remote_tmp": str(temp / "remote-tmp"),
            "update_package_changes_started": True,
            "apt_retries": 2,
            "apt_retry_delay": 0,
            "apt_archive_free_mb": "{{ 0 if test_scenario == 'disk_error' else 4096 }}",
            "age_held_packages": ["test-package"],
            "proxmox_node": "test-node",
            "update_snapshot_name": "test-snapshot",
        }
        # Include production initialization to ensure state is reset per run.
        tasks = [copy.deepcopy(t) for t in production["tasks"] if "block" not in t] + [update]
        pre_tasks = []
        for task in production["pre_tasks"]:
            if "ansible.builtin.setup" in task:
                pre_tasks.append({"name": "Simulate fact-gathering connection", "test_connection": {}})
            elif ("ansible.builtin.meta" in task or "ansible.builtin.debug" in task
                  or task["name"] == "Require one worker for sequential host updates"):
                pre_tasks.append(copy.deepcopy(task))
            elif task["name"] == "Wait for active apt and dpkg locks before starting updates":
                pre_tasks.append(recording_task(task, "lock_check", events_path))
            elif task["name"] == "Create Proxmox pre-update snapshot":
                pre_tasks.append(recording_task(task, "snapshot", events_path))
            elif task.get("register") == "prune_snapshots":
                pre_tasks.append(recording_task(task, "prune", events_path))
        # Simulate a lost connection without connecting to any real machine.
        plugins = temp / "action_plugins"
        plugins.mkdir()
        (plugins / "test_connection.py").write_text(
            "from ansible.plugins.action import ActionBase\n"
            "class ActionModule(ActionBase):\n"
            "    def run(self, tmp=None, task_vars=None):\n"
            "        if task_vars['test_scenario'] == 'unreachable':\n"
            "            return {'unreachable': True, 'msg': 'simulated lost SSH connection'}\n"
            "        return {'changed': False}\n"
        )
        inventory = temp / "inventory.yml"
        first_host = {"test_scenario": scenario}
        if scenario != "static_error":
            first_host["proxmox_vmid"] = "403"
        inventory.write_text(yaml.safe_dump({"all": {"hosts": {
            "first-host": first_host,
            "healthy-host": {"test_scenario": "success", "proxmox_vmid": "404"},
        }}}))
        playbook = temp / "playbook.yml"
        play = {
            "hosts": "all", "connection": "local", "gather_facts": False,
            "become": False, "vars": variables, "pre_tasks": pre_tasks, "tasks": tasks,
            "post_tasks": [{"ansible.builtin.debug": {"msg": "Host completed: {{ inventory_hostname }}"}}],
        }
        # Exercise the production scheduler; serial: 1 would fail these continuation checks.
        for key in ("strategy", "serial", "order", "any_errors_fatal", "max_fail_percentage"):
            if key in production:
                play[key] = production[key]
        plays = [dict(play, vars={**variables, **p["vars"]}) for p in passes]
        playbook.write_text(yaml.safe_dump(plays, sort_keys=False))
        env = {
            **os.environ,
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_STDOUT_CALLBACK": "default",
            "ANSIBLE_INVENTORY_ENABLED": "yaml",
            "ANSIBLE_ACTION_PLUGINS": str(plugins),
        }
        command = [sys.executable, "-m", "ansible.cli.playbook", "-i", str(inventory), str(playbook)]
        if scenario == "unsafe_forks":
            command.extend(["--forks", "2"])
        if scenario == "check_error":
            command.append("--check")
        result = subprocess.run(command, cwd=ROOT, env=env, text=True, capture_output=True, timeout=90)
        output = result.stdout + result.stderr
        events = events_path.read_text().splitlines() if events_path.exists() else []
        expected = {
            "recovered": ["clean", "hold", "upgrade", "health", "unhold"],
            "daily_timeout": ["clean", "hold", "upgrade", "health", "unhold"],
            "package_manager_busy": [],
            "lock_clears": [],
            "lock_probe_error": [],
            "prune_timeout": [],
            "lock_once": ["clean", "clean", "hold", "upgrade", "health", "unhold"],
            "lock_exhausted": ["clean"] * 3 + ["unhold"],
            "clean_error": ["clean", "unhold"],
            "disk_error": ["clean", "unhold"],
            "hold_error": ["clean", "hold", "unhold"],
            "upgrade_error": ["clean", "hold", "upgrade", "rollback", "wait", "unhold"],
            "health_error": ["clean", "hold", "upgrade", "health", "rollback", "wait", "unhold"],
            "static_error": ["clean", "hold", "upgrade", "unhold"],
            "rollback_error": ["clean", "hold", "upgrade", "rollback", "unhold"],
            "unhold_error": ["clean", "hold", "upgrade", "health", "unhold"],
            "check_error": [],
            "snapshot_error": [],
            "unreachable": [],
            "unsafe_forks": [],
        }[scenario]
        if scenario not in {"static_error", "check_error", "unreachable", "unsafe_forks",
                            "package_manager_busy", "lock_clears", "lock_probe_error"}:
            if scenario != "snapshot_error":
                expected.insert(0, "prune")
            expected.insert(0, "snapshot")
        if scenario not in {"check_error", "unreachable", "unsafe_forks"}:
            expected.insert(0, "lock_check")
        expected = [f"first-host:{stage}" for stage in expected]
        success = ("lock_check", "snapshot", "prune", "clean", "hold", "upgrade", "health", "unhold")
        if scenario not in {"check_error", "unsafe_forks"}:
            expected += [f"healthy-host:{stage}" for stage in success]
        if scenario == "lock_clears":
            expected += [f"first-host:{stage}" for stage in success]
        if scenario == "package_manager_busy":
            expected.append("first-host:lock_check")
        # Exact order proves the second host starts only after the first finishes.
        assert events == expected, f"{scenario}: {events} != {expected}\n{output}"
        success_cases = {"lock_once", "lock_clears", "recovered", "daily_timeout"}
        expected_status = 0 if scenario in success_cases else 4 if scenario == "unreachable" else 2
        assert result.returncode == expected_status, output
        if scenario != "unsafe_forks":
            assert "Host completed: healthy-host" in output, output
            # Verify that the real email parser still identifies both hosts' outcomes.
            spec = importlib.util.spec_from_file_location("send_run_email", ROOT / "scripts/send_run_email.py")
            email = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(email)
            _, recap = email.parse_ansible_log(output)
            assert recap["healthy-host"]["failed"] == 0, output
            assert recap["healthy-host"]["unreachable"] == 0, output
            if expected_status:
                assert recap["first-host"]["failed"] + recap["first-host"]["unreachable"] > 0, output
            summary = email.build_summary(output, "update", [])
            for case, text in (("recovered", "APT locks cleared after"),
                               ("daily_timeout", "Systemd timed out the last daily APT download")):
                matches = [line for line in summary if text in line]
                assert len(matches) == int(case == scenario), summary
                if matches:
                    assert matches[0].startswith("first-host "), summary
            if scenario in {"lock_clears", "package_manager_busy"}:
                retried = [line for line in summary if "Retried at the end" in line]
                assert len(retried) == 1 and retried[0].startswith("first-host "), summary
            if scenario == "lock_clears":
                assert not email.build_failure_details(output), output
            if scenario == "package_manager_busy":
                assert "PID 27 (apt-get)" in "\n".join(email.build_failure_details(output)), output
            if scenario == "prune_timeout":
                assert "changed_when_result" not in output, output
                assert "UPID:test" in "\n".join(email.build_failure_details(output)), output
        if scenario in {"lock_exhausted", "clean_error", "disk_error", "hold_error", "check_error"}:
            assert "No package upgrade or removal was attempted" in output, output
        if scenario == "rollback_error":
            assert "VM.PowerMgmt" in output, output
            assert "Rolled back Proxmox VM" not in output, output
        print(f"passed: {scenario}", flush=True)


def check_snapshot_create_timeout(production: dict, defaults: dict) -> None:
    """Render the production timeout without calling the Proxmox API."""
    validate = next(t for t in production["pre_tasks"] if t["name"] == "Validate Proxmox snapshot creation timeout")
    create = next(t for t in production["pre_tasks"] if "community.proxmox.proxmox_snap" in t)
    timeout = create["community.proxmox.proxmox_snap"]["timeout"]
    with tempfile.TemporaryDirectory() as directory:
        playbook = Path(directory) / "check.yml"
        play = {
            "hosts": "localhost", "gather_facts": False, "connection": "local", "become": False,
            "vars": {**defaults, "proxmox_vmid": "403"},
            "tasks": [
                validate,
                {"ansible.builtin.debug": {"msg": {"timeout": timeout}}, "register": "rendered"},
                {"ansible.builtin.assert": {"that": "rendered.msg == expected"}},
            ],
        }
        for value in (None, "", "900", "45", "0", "-1", "oops"):
            env = {**os.environ, "PROXMOX_PRUNE_TIMEOUT": "1800"}
            env.pop("PROXMOX_SNAPSHOT_CREATE_TIMEOUT", None)
            if value is not None:
                env["PROXMOX_SNAPSHOT_CREATE_TIMEOUT"] = value
            valid = value in (None, "", "900", "45")
            play["vars"]["expected"] = {"timeout": int(value)} if valid and value else {}
            playbook.write_text(yaml.safe_dump([play], sort_keys=False))
            result = subprocess.run([sys.executable, "-m", "ansible.cli.playbook", "-i", "localhost,",
                                     str(playbook)], cwd=ROOT, env=env, text=True, capture_output=True, timeout=30)
            output = result.stdout + result.stderr
            assert result.returncode == (0 if valid else 2), output
            if not valid:
                assert "Set PROXMOX_SNAPSHOT_CREATE_TIMEOUT" in output, output
    print("passed: Proxmox snapshot creation timeout", flush=True)


def check_daily_download_timeout(production: dict) -> None:
    """Run the real override tasks against fixture unit properties and temporary paths."""
    inspect = next(t for t in production["pre_tasks"] if t.get("register") == "apt_daily_unit")
    configure = next(t for t in production["pre_tasks"] if "block" in t)
    stock = """LoadState=loaded
Type=oneshot
TimeoutStartUSec=infinity
FragmentPath=/usr/lib/systemd/system/apt-daily.service
DropInPaths=
ExecStart={ path=/usr/lib/apt/apt.systemd.daily ; argv[]=/usr/lib/apt/apt.systemd.daily update ; }
"""
    managed = stock.replace("DropInPaths=", "DropInPaths=" + configure["block"][1]["ansible.builtin.copy"]["dest"])
    managed = managed.replace("infinity", "6h")
    cases = {
        "stock": stock,
        "managed_6h": managed,
        "managed_2h": managed.replace("6h", "2h"),
        "managed_override": managed.replace("6h", "2h"),
        "managed_override_current": managed.replace("6h", "30min"),
        "managed_and_custom": managed.replace(".conf\n", ".conf /etc/systemd/custom.conf\n"),
        "finite_timeout": stock.replace("infinity", "1h"),
        "customized": stock.replace("DropInPaths=", "DropInPaths=/etc/systemd/custom.conf"),
        "missing": "LoadState=not-found",
        "install": stock.replace("daily update ;", "daily install ;"),
        "non_systemd": stock,
    }
    with tempfile.TemporaryDirectory() as directory:
        temp = Path(directory)
        plays = []
        for case, properties in cases.items():
            fixture = temp / (case + ".txt")
            fixture.write_text(properties)
            probe = copy.deepcopy(inspect)
            probe["ansible.builtin.command"]["argv"] = ["cat", str(fixture)]
            config = copy.deepcopy(configure)
            mkdir, write, reload = config["block"]
            mkdir["ansible.builtin.file"]["path"] = str(temp / case)
            filename = Path(write["ansible.builtin.copy"]["dest"]).name
            if case.startswith("managed"):
                (temp / case).mkdir()
                before = properties.split("TimeoutStartUSec=")[1].splitlines()[0]
                (temp / case / filename).write_text(f"[Service]\nTimeoutStartSec={before}\n")
            write["ansible.builtin.copy"]["dest"] = str(temp / case / filename)
            assert reload.pop("ansible.builtin.systemd_service") == {"daemon_reload": True}
            reload["ansible.builtin.command"] = {"argv": ["touch", str(temp / case / "reloaded")]}
            plays.append({
                "hosts": "localhost", "connection": "local", "gather_facts": False, "become": False,
                "vars": {"ansible_facts": {"service_mgr": "sysvinit" if case == "non_systemd" else "systemd"},
                         "ansible_remote_tmp": str(temp / "remote-tmp"),
                         "ansible_python_interpreter": sys.executable},
                "tasks": [probe, config],
            })
            if case.startswith("managed_override"):
                plays[-1]["vars"]["apt_daily_timeout"] = "30min"
        playbook = temp / "check.yml"
        playbook.write_text(yaml.safe_dump(plays, sort_keys=False))
        result = subprocess.run([sys.executable, "-m", "ansible.cli.playbook", "-i", "localhost,",
                                 str(playbook)], cwd=ROOT, text=True, capture_output=True, timeout=90)
        assert result.returncode == 0, result.stdout + result.stderr
        for case in ("stock", "managed_6h", "managed_2h", "managed_and_custom",
                     "managed_override", "managed_override_current"):
            expected = "6h" if case == "managed_and_custom" else "2h"
            if case.startswith("managed_override"):
                expected = "30min"
            assert (temp / case / filename).read_text() == f"[Service]\nTimeoutStartSec={expected}\n", case
        for case in cases:
            assert (temp / case / "reloaded").exists() == (case in {"stock", "managed_6h", "managed_override"}), case
            if case != "stock" and not case.startswith("managed"):
                assert not (temp / case).exists(), case
    print("passed: daily APT download timeout", flush=True)


def main() -> None:
    passes = yaml.safe_load((ROOT / "playbooks/update_ubuntu.yml").read_text())
    defaults = yaml.safe_load((ROOT / "group_vars/all.yml").read_text())
    check_snapshot_create_timeout(passes[0], defaults)
    check_daily_download_timeout(passes[0])
    for scenario in (
        "recovered", "daily_timeout",
        "lock_clears", "package_manager_busy", "lock_probe_error", "prune_timeout",
        "lock_once", "lock_exhausted", "clean_error", "disk_error", "hold_error",
        "upgrade_error", "health_error", "static_error", "rollback_error", "check_error",
        "snapshot_error", "unreachable", "unhold_error", "unsafe_forks",
    ):
        run_case(passes, defaults, scenario)
    print("update safety checks passed")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--stub":
        sys.exit(stub(*sys.argv[2:]))
    main()
