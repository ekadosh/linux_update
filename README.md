# Proxmox Ansible Update System

This project updates Debian-family Linux hosts through Ansible. It discovers
tagged Ubuntu QEMU VMs from the Proxmox API, can also include manually listed
non-Proxmox Debian/Ubuntu servers, creates pre-update snapshots for Proxmox VMs,
applies safe apt upgrades, and reboots each host when the OS reports that a
reboot is required.

The update playbook uses the `host_pinned` strategy with one worker, so each
host finishes before the next starts. A failed or unreachable host does not
prevent the remaining hosts from being processed. Failures stay visible in the
recap and email, and the overall run still exits with a nonzero status.
The runner enforces `--forks 1`; direct playbook invocations also require one
worker, which is the default in `ansible.cfg`.

## Setup

The controller needs Bash, system Python 3, and an installed Python 3.12,
3.13, or 3.14 interpreter with `venv` support. On Ubuntu, install the matching
`python3-venv` package. Bootstrap chooses the newest supported interpreter
available on `PATH`. It leaves system Python and its packages untouched.

1. Create the control-node environment:

   ```bash
   make bootstrap
   ```

2. Create your local environment file:

   ```bash
   cp .env.example .env
   ```

3. Edit `.env` with your Proxmox API endpoint, token, and SSH user.

4. In Proxmox, tag each VM that may be updated:

   ```text
   ansible-update
   ```

   To update a VM but suppress automatic reboots, also add:

   ```text
   no-reboot
   ```

5. Make sure each target has:

   - Debian or Ubuntu installed.
   - QEMU guest agent installed and running for Proxmox VMs.
   - SSH reachable from this control node.
   - The configured SSH user allowed to run passwordless sudo.

## Controller environment recovery

Every `make update`, `make dry-run`, and scheduled run checks the controller
before refreshing SSH keys. The check compares the Python version with the
one that created the virtual environment, verifies pinned packages, imports
Ansible and Proxmox dependencies, and checks the command-line tools and the
snapshot module. It also validates the playbook and live inventory. An
inventory outage or playbook error stops the run without rebuilding a healthy
environment.

If the environment is missing or broken, the runner builds one replacement
under `.ansible/environments/` using the exact Python packages in
`requirements.txt` and the Proxmox collection in `requirements.yml`. It
reuses the matching project collection if available. Otherwise it installs
the collection into the replacement. Repairs need access to Python wheels
and, when the collection is missing, Ansible Galaxy. Keep both files under
review when upgrading dependencies, including transitive dependencies.

The runner switches `.venv` to the replacement only after validation passes.
The previous environment is retained at the path shown in the run log and
email. Keep the directory targeted by `.venv` when cleaning up old backups.
A failed repair stops before SSH or package changes. The normal email alert
uses system Python so a broken virtual environment can still be reported.
The controller still needs a working system Python, configured email settings
and a reachable relay.

After an OS upgrade, `make bootstrap` checks and repairs the controller
without contacting inventory hosts or requiring `.env`. The next update
checks live inventory before proceeding. `make environment-check` runs the
offline repair and email tests. Direct `ansible-playbook` calls bypass the
runner's checks.

## Add Non-Proxmox Debian Hosts

Add external Debian or Ubuntu servers to `inventory/static_hosts.yml`. They use
the same `ANSIBLE_SSH_USER` and `ANSIBLE_PRIVATE_KEY_FILE` values from `.env`.

Example:

```yaml
all:
  children:
    linux_update_targets:
      children:
        external_debian:
          hosts:
            debian-fileserver:
              ansible_host: debian-fileserver.domain.com
              no_reboot: true
```

Validate this file with:

```bash
make static-inventory-check
```

Non-Proxmox hosts are updated with apt like the Proxmox VMs, but snapshot and
snapshot-pruning tasks are skipped because they do not have Proxmox metadata.
Set `no_reboot: true` on a static host to suppress automatic reboots.

## Create the Ansible VM User

Create a dedicated SSH key for Ansible:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/ansible_ed25519 -C ansible-homelab
```

Then use your existing SSH account to create the `ansible` user on each VM:

```bash
scripts/create_ansible_user.sh --admin-user <your-current-user> --public-key ~/.ssh/ansible_ed25519.pub vm1 vm2 vm3
```

If you have many hosts, put one hostname or IP per line in a file:

```bash
scripts/create_ansible_user.sh --admin-user <your-current-user> --hosts-file hosts.txt
```

If your current SSH access uses a non-default private key:

```bash
scripts/create_ansible_user.sh --admin-user <your-current-user> --identity-file ~/.ssh/current_admin_key --hosts-file hosts.txt
```

The script is idempotent. It creates or updates the user, installs the public
key, adds the user to `sudo`, and writes `/etc/sudoers.d/90-ansible` with
passwordless sudo. It also tests `ssh -i ~/.ssh/ansible_ed25519 ansible@host
sudo -n true` after each host unless you pass `--skip-verify`. Afterward, set
these values in `.env`:

```text
ANSIBLE_SSH_USER=ansible
ANSIBLE_PRIVATE_KEY_FILE=/Users/you/.ssh/ansible_ed25519
```

Test one VM directly:

```bash
ssh -i ~/.ssh/ansible_ed25519 ansible@vm1 sudo -n true
```

If SSH connects but hangs during key exchange from this runner, leave
`SSH_COMPATIBILITY_MODE=auto` in `.env`. Update runs first check connectivity
with normal SSH options, then retry the preflight with:

```text
-o ControlMaster=no -o KexAlgorithms=curve25519-sha256 -o HostKeyAlgorithms=ssh-ed25519 -o IPQoS=none
```

When the fallback succeeds, the playbook runs once with those compatibility
options. To force the workaround for every scheduled run, set:

```text
SSH_COMPATIBILITY_MODE=always
```

The SSH preflight has its own timeouts so a key-exchange stall does not leave
the run looking frozen:

```text
SSH_PREFLIGHT_CONNECT_TIMEOUT=10
SSH_PREFLIGHT_WALL_TIMEOUT=45
```

### Unreachable Hosts

A host that fails the SSH preflight no longer cancels the run. The hosts that
answered the preflight are updated, and each host that did not is logged as:

```text
Skipping unreachable host: vm1 (SSH preflight [default] could not connect)
```

The run email then reports `[PARTIAL]` and names every skipped host along with
the SSH error that caused the skip, so a newly built VM that has not been
through `make create-user` yet does not block updates for the rest of the fleet.
The run still fails outright when no host is reachable. To restore the old
all-or-nothing behavior, set:

```text
SSH_PREFLIGHT_REQUIRE_ALL=true
```

### Changed Host Keys

Every run refreshes `known_hosts` from the inventory before the SSH preflight
(`scripts/refresh_known_hosts.py`, also run by `make known-hosts`). New hosts
are added. A host whose key no longer matches, which is what happens when a VM
is rebuilt, is handled like this:

1. For a Proxmox VM the script reads the guest's own
   `/etc/ssh/ssh_host_*_key.pub` through the QEMU guest agent. That path does
   not go over the SSH connection, so it cannot be spoofed by a
   man-in-the-middle. If the key inside the VM matches the key seen on the
   network, the old `known_hosts` entry is replaced and the run continues:

   ```text
   Host key changed: vm1 (10.0.0.9): verified through the Proxmox guest agent; known_hosts updated.
   ```

2. If the key inside the VM does not match, or the key cannot be verified (the
   API token lacks `VM.GuestAgent.FileRead`, or the host is not a Proxmox VM),
   `known_hosts` is left alone. The preflight then skips the host and the run
   email explains why, with the new fingerprint and the exact commands to
   accept it by hand once you have confirmed it on the console:

   ```text
   Host key changed: vm1 (10.0.0.9): NOT updated - could not be verified: ...
   ```

Set `KNOWN_HOSTS_TRUST_CHANGED_KEYS=true` in `.env` to accept unverifiable
changed keys automatically. That trades man-in-the-middle protection for
convenience, so prefer granting the guest-agent privilege instead. A key that
the guest itself disowns is never accepted, even with that flag.

## Proxmox Permissions

Use a Proxmox API token with the narrowest permissions that work for your
cluster. For Proxmox VE 8, the practical role for `/vms` is usually:

```text
VM.Audit VM.Snapshot VM.Monitor
```

For Proxmox VE 9, guest-agent privileges are more granular; use the guest-agent
audit privilege instead of `VM.Monitor` if your cluster rejects `VM.Monitor`.
Automatic rollback also needs `VM.Snapshot.Rollback`, and the default
post-rollback start behavior needs `VM.PowerMgmt`. Verifying a rebuilt VM's
new SSH host key through the guest agent needs `VM.GuestAgent.FileRead` (see
"Changed Host Keys"); without it a changed key is reported but not accepted.
On Proxmox VE 9 the full role therefore looks like:

```bash
pveum role modify Ansible -privs "Sys.Audit,VM.Audit,VM.GuestAgent.Audit,VM.GuestAgent.FileRead,VM.PowerMgmt,VM.Snapshot,VM.Snapshot.Rollback"
```

If the token lacks guest-agent privileges on a particular VM, the inventory
script now logs an `Inventory warning` for that VM, drops it from the run, and
keeps every other host. Grant `VM.GuestAgent.Audit` on that VM to bring it back
into the update rotation.

The inventory script accepts token auth through:

```text
PROXMOX_USER
PROXMOX_TOKEN_ID
PROXMOX_TOKEN_SECRET
```

For `PROXMOX_TOKEN_ID`, prefer only the token name, such as `ansible`. If you
paste a full `user@realm!token` value, the inventory script will use the part
after `!`.

## Commands

List discovered hosts:

```bash
make inventory
```

Check SSH connectivity:

```bash
make ping
```

Seed SSH host keys for all discovered VMs:

```bash
make known-hosts
```

Create the dedicated VM user with the helper script:

```bash
make create-user EXTRA_ARGS="--admin-user <your-current-user> --hosts-file hosts.txt"
```

Run a dry run:

```bash
make dry-run
```

Dry-run alert emails include `[DRY RUN]` in the subject and body so check-mode
failures are easy to distinguish from real update runs.

Run updates:

```bash
make update
```

Apt tasks run noninteractively and have a one-hour timeout by default. Change
`apt_task_timeout` in `group_vars/all.yml` if a slow host needs more or less
time.

### Daily APT downloads and lock recovery

Two protections apply on the next live run after deployment.

- **Between runs**, systemd limits the daily download service to two hours
  by default. Keep per-host values for `apt_daily_timeout` in the runner's
  cron arguments. A live run without the override reapplies the default.
  The playbook adds the timeout only to stock units with unlimited startup
  time and no local overrides, or updates its own existing override. The daily
  timer stays enabled. The separate `apt-daily-upgrade.service` is unchanged.
- **During a run**, the updater can request a normal systemd stop for an
  `apt-daily.service` download running for at least 30 minutes on any eligible
  host. This threshold applies even when that host's systemd limit is longer.
  A slow download that is still progressing can also reach the threshold.

The updater requires a single matching APT lock, a stock or updater-managed
service, and an `apt-get` process in that service's control group running a
recognized index refresh or download-only command. It checks the service
invocation and lock owner again before requesting a stop. Manual jobs,
unknown owners, installations, and dpkg locks are left alone. The updater
never deletes lock files and proceeds only after a fresh check finds no locks.
Check mode skips recovery and timeout changes.

Before taking a snapshot or cleaning the cache, each live update checks
the kernel for active locks on APT's package lists and archives and on dpkg's
frontend and database. The updater waits up to `apt_lock_timeout` (600 seconds
by default) and proceeds automatically when the locks clear. If the wait
expires, the playbook logs the lock and its owner, leaves the host untouched
by the snapshot and package tasks, and moves on. After the first pass, it
revisits only those hosts, one at a time, with a fresh lock wait of the same
length. A second timeout fails that host. Other errors do not trigger
this extra pass.

The email summary identifies retried hosts and automatic recovery attempts.
It also reports when systemd still shows the last daily download as timed out
and the locks have cleared. This status can repeat until the service runs
again. A successful retry counts as a success. If a lock persists, failure
details include its path and owner. The playbook runs `apt-get update` as a
separate task so repository errors appear in the run log.

Before upgrades, the playbook runs `apt-get clean`, checks free space under
`/var/cache/apt/archives`, and fails early if less than
`apt_min_archive_free_mb` is available. The default is 512 MB and can be
overridden globally in `group_vars/all.yml` or per host in inventory.
Cache cleanup retries APT lock conflicts using `apt_retries` and
`apt_retry_delay` (ten retries, 30 seconds apart by default); other cleanup
errors fail immediately. Preparation failures stop updates for that host
without rolling back the VM; the run continues with the remaining hosts.

Limit to one host:

```bash
make update LIMIT=my-vm-name
```

Or pass raw Ansible arguments:

```bash
make update EXTRA_ARGS="--limit my-vm-name"
scripts/run_updates.sh --limit my-vm-name
```

Install the update cron entry:

```bash
make install-cron
```

The installer prompts for daily, weekly, monthly, weekdays, or a custom cron
expression. Press Enter through the prompts to keep the default weekly Sunday
03:00 schedule. For noninteractive setup:

```bash
make install-cron EXTRA_ARGS="--preset daily --time 04:15"
make install-cron EXTRA_ARGS="--preset weekly --weekday mon --time 02:30"
make install-cron EXTRA_ARGS="--preset custom --cron-expression '*/20 * * * *'"
```

Logs are written to `logs/update-YYYYMMDD-HHMMSS.log`. Each scheduled run
re-runs the dynamic inventory and refreshes SSH `known_hosts` before applying
updates, so newly tagged Proxmox VMs are picked up automatically.

## Email Alerts

`scripts/run_updates.sh` sends an email after each run, including cron runs. It
uses the SMTP relay settings from `.env`. The body leads with the plain-English
per-host summary, then run metadata, then only the failing tasks and any
inventory warnings. The full Ansible log is attached rather than pasted inline
(gzipped when it is larger than 256 KB).

For your relay:

```text
ALERT_EMAIL_ENABLED=true
ALERT_EMAIL_TO=you@example.com
ALERT_EMAIL_FROM=ansible-updates@domain.com
SMTP_RELAY_HOST=smtp.domain.com
SMTP_RELAY_PORT=587
SMTP_RELAY_STARTTLS=false
```

If `ALERT_EMAIL_TO` is unset, the run still completes and email is skipped. If
email sending fails, the script prints `Email alert failed` but still exits with
the original Ansible status.

## Reboot Behavior

When Debian or Ubuntu creates `/var/run/reboot-required`, the playbook reboots
that host automatically after updates. If a Proxmox VM has the Proxmox tag
`no-reboot`, or a static host has `no_reboot: true`, Ansible does not reboot it
and writes a message to the run log instead.

## Snapshot Behavior

Each run creates snapshots named like:

```text
ansible-pre-update-YYYYMMDD-HHMMSS
```

Snapshots do not include RAM (`vmstate: false`). The playbook keeps the newest
three snapshots created by this automation and prunes only snapshots whose names
start with `ansible-pre-update-`.

Set `PROXMOX_SNAPSHOT_CREATE_TIMEOUT=900` in the runner's `.env` to allow
15 minutes for each pre-update snapshot. Use a positive whole number of
seconds. An empty or unset value keeps the Proxmox module's default.
This setting does not change the deletion, rollback, or API request timeouts.

Set `PROXMOX_PRUNE_TIMEOUT=1800` in the runner's `.env` to wait up to 30 minutes
per snapshot deletion. The script defaults to 120 seconds if unset. On timeout,
the updater stops before upgrading that host and reports the Proxmox task ID
in the email. Check that task in Proxmox before retrying because the deletion
may still be running.

## Rollback Behavior

After package updates and any required reboot, the playbook verifies that SSH
recovers, passwordless sudo still works, `apt-get check` succeeds, and
`dpkg --audit` reports no interrupted package operations. Once the package
upgrade task is about to run, any update or verification failure on a
Proxmox-discovered VM causes Ansible to roll that VM back to its pre-update
snapshot and start it afterward by default.

Failures before that point (including cache cleanup, disk-space checks, and
package-index refresh) stop that host's update without attempting rollback.
The boundary is set before invoking the upgrade, since a failed upgrade can leave partial
package changes. Check mode never enables rollback. Temporary package holds
are still released by the cleanup task.

Static non-Proxmox hosts run the same verification checks, but they cannot be
rolled back automatically because they have no Proxmox snapshot metadata.

Rollback settings live in `group_vars/all.yml`:

```yaml
post_update_health_timeout: 300
proxmox_rollback_start: true
proxmox_rollback_timeout: 300
```

## Notes

- This is for package updates, not Ubuntu release upgrades.
- Host key checking is enabled. If a VM is new, run `make known-hosts` before
  `make ping` or `make update`. A rebuilt VM's changed key is verified through
  the Proxmox guest agent; see "Changed Host Keys".
- The cron job runs from this project directory and uses `.env`, so keep that
  file readable only by the account running cron.
