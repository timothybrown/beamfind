#!/bin/sh
# Installs or updates benchtop for this account, from this folder. --remove takes it away.
set -eu

here=$(CDPATH='' cd "$(dirname "$0")" && pwd)
base="$HOME/.local/share/benchtop"
settings="$HOME/.config/benchtop/benchtop.toml"
units="$HOME/.config/systemd/user"

case "${1:-}" in
    '') ;;
    --remove)
        systemctl --user disable --now benchtop.service 2>/dev/null || :
        rm -rf "$units/benchtop.service" "$base"
        systemctl --user daemon-reload
        echo "benchtop is gone. Your settings are still in $settings, and your whiteboard is in"
        echo "~/.local/state/benchtop. If Claude used it: claude mcp remove --scope user benchtop"
        exit ;;
    *) echo "usage: sh benchtop/install.sh [--remove]" >&2; exit 2 ;;
esac

uv=$(command -v uv) || uv="$HOME/.local/bin/uv"
if [ ! -x "$uv" ]; then
    echo "benchtop needs uv, as Beamfind does. Install Beamfind first: sh deploy/install.sh" >&2
    exit 1
fi
# The last one is for the whiteboard. Without it systemd would put the sheets in with the settings.
mkdir -p "$base" "$units" "$(dirname "$settings")" "$HOME/.local/state/benchtop"
UV_PROJECT_ENVIRONMENT="$base/venv" "$uv" sync --project "$here" --locked --no-dev --no-editable --reinstall-package benchtop --quiet
[ -e "$settings" ] || cp "$here/benchtop.example.toml" "$settings"
if systemd-run --user --quiet --wait -p PrivateDevices=yes true 2>/dev/null; then
    cp "$here/benchtop.service" "$units/benchtop.service"
else
    sed '/^PrivateDevices=/d' "$here/benchtop.service" > "$units/benchtop.service"
    echo "This system doesn't let benchtop be closed off from your files and Beamfind's main socket."
    echo "It runs all the same. A fault in it could then do more than look, read and stop."
fi
systemctl --user daemon-reload
systemctl --user enable --quiet benchtop.service
systemctl --user restart benchtop.service
sleep 1
if ! systemctl --user is-active --quiet benchtop.service; then
    echo "benchtop didn't start. This says why: journalctl --user -u benchtop -n 20" >&2
    exit 1
fi
"$base/venv/bin/benchtop" --check || :
echo "Settings: $settings"
echo "To let Claude use the whiteboard, run this where Claude Code is:"
echo "  claude mcp add --scope user benchtop -- \"$base/venv/bin/benchtop-mcp\""
echo "On another computer, see benchtop/README.md."
