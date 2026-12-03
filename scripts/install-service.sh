#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_SRC="$PROJECT_DIR/systemd/flight-tracker.service"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_DST="$UNIT_DIR/flight-tracker.service"

mkdir -p "$UNIT_DIR"
cp "$UNIT_SRC" "$UNIT_DST"

systemctl --user daemon-reload
systemctl --user enable --now flight-tracker.service

echo ""
systemctl --user status flight-tracker.service --no-pager || true
echo ""
echo "Useful commands:"
echo "  View live logs:  journalctl --user -u flight-tracker -f"
echo "  Restart service: systemctl --user restart flight-tracker.service"
echo "  Stop service:    systemctl --user stop flight-tracker.service"
