# Private OCI mock workspace

This is a manual install for an Ubuntu ARM64 VM with Git, uv and systemd user services. Use a dedicated unprivileged user without trading credentials. Use private SSH connectivity. Leave port 8731 closed on the VM network. The app is for one trusted user and has no login.

From the VM user shell, for a new installation only:

```bash
git clone https://github.com/shiv159/prism.git "$HOME/prism"
cd "$HOME/prism"
git rev-parse HEAD
uv sync --frozen --python 3.12
uv run --frozen pytest -q
mkdir -p ~/.config/systemd/user
install -m 0644 deploy/prism-mock.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now prism-mock
curl --retry 10 --retry-connrefused --retry-delay 2 -fsS http://127.0.0.1:8731/health
```

Check the revision against the green Actions run before starting. Expect mock mode and ok status. For startup after reboot without login, an administrator can enable lingering for this dedicated user with `sudo loginctl enable-linger "$USER"`. Check the user service after reboot.

From the local workstation replace USER and HOST and keep the SSH session open:

```bash
ssh -N -L 127.0.0.1:8732:127.0.0.1:8731 USER@HOST
```

Open http://127.0.0.1:8732 and run a mock backtest. Port 8731 on your workstation still points to the local app. Each host has independent history.

For maintenance, inspect `journalctl --user -u prism-mock`. Stop with `systemctl --user stop prism-mock` and back up ~/.local/share/prism before updating. Record the current Git revision. Only update a clean checkout. To roll back, check out the recorded revision, repeat frozen sync, reinstall its service unit, reload systemd and restart. Verify health and reopen a saved run. The per-run ZIP is a local export, not off-host disaster recovery.


## Prepared mock automation

On an approved private Ubuntu host, the local operator can run `bash deploy/install-mock.sh APPROVED_FULL_COMMIT_SHA` from a clean checkout at `$HOME/prism`. The script checks the revision against the operator's input, installs locked dependencies, runs the tests and installs the mock user units. Approval is external. No CI SSH credentials or cloud permissions are used. Check `systemctl --user list-timers` and the application health after startup. The timers run a local health and market-calendar check every five minutes and a verified backup at 17:20 Asia/Kolkata. A busy backup retries in 30 minutes. Missed timer events are persistent. Local journald output is the alert destination. The calendar reminder is informational and never logs into a broker.

For a manual local verification with the mock app running:

```bash
uv run --frozen python -m src.prism.maintenance check
uv run --frozen python -m src.prism.maintenance backup
```

Backups are saved under the configured data root in `backups/`. Monitor free space and retain independent off-host copies under approved controls. Snapshots are never automatically purged. To rehearse recovery, choose a trusted ZIP from that directory and a new, nonexistent sibling directory.

```bash
uv run --frozen python -m src.prism.maintenance restore "$ZIP" "$NEW_DATA_ROOT"
```

The restore verifies the allowlist, ZIP metadata, file digests and SQLite cache integrity before publishing a new directory. Checksums detect corruption but cannot authenticate an untrusted archive. Stop the old service before switching roots. Use a temporary user-service override for PRISM_DATA_DIR and check stored sessions and paper ownership before resuming. Revert the override to return to the original workspace. Retain the original data and the previously approved release until validation is complete.

The rollback rehearsal runs the previous and current local revisions with the same locked environment, forces a failing canary and validates the original saved run on the previous revision. It does not exercise an actual VM, replace host packages or prove IAM isolation. Timers, restart after reboot, access controls, monitoring delivery and rollback on OCI remain external checks.
