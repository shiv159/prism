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
