#!/usr/bin/env bash
# Local user installation only. No SSH, cloud API or privilege changes.
set -euo pipefail
cd "$HOME/prism"
[[ "$(git rev-parse --verify HEAD)" == "${1:-}" && -z "$(git status --porcelain)" ]] || { echo "Expected a clean checkout at the approved commit" >&2; exit 1; }
uv sync --frozen --python 3.12
uv run --frozen pytest -q
units=(prism-mock.service prism-backup.service prism-backup.timer prism-check.service prism-check.timer)
dir="$HOME/.config/systemd/user"
mkdir -p "$dir"
for unit in "${units[@]}"; do install -m 0644 "deploy/$unit" "$dir/$unit"; done
systemctl --user daemon-reload
systemctl --user enable --now prism-mock.service prism-backup.timer prism-check.timer
systemctl --user restart prism-mock.service
curl --retry 12 --retry-connrefused --retry-delay 2 -fsS http://127.0.0.1:8731/health
uv run --frozen python -m src.prism.maintenance check
