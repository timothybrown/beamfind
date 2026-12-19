#!/bin/sh
set -eu

deploy=$(CDPATH='' cd "$(dirname "$0")" && pwd)
cd "$deploy/.."
. "$deploy/lib.sh"

base="$HOME/.local/share/beamfind"
current="$base/current"
bench="$HOME/.config/beamfind/bench.toml"
if ! uv=$(command -v uv); then
    printf '%s\n' "uv isn't on PATH: install it, or put its directory on PATH, then rerun install.sh" >&2
    exit 1
fi
uv_dir=$(dirname "$uv")

mkdir -p "$base"
(umask 077; : >> "$base/deploy.lock")
exec 9>>"$base/deploy.lock"
flock -x 9
release=$(build_release HEAD)

if links_to "$current" "$release"; then
    say_already_current "$release"
elif [ -e "$current" ] || [ -L "$current" ]; then
    switch_link "$base/pending" "$release"
    printf '%s\n' 'run `beamfind restart` to promote it'
else
    switch_link "$current" "$release"
    units="$HOME/.config/systemd/user"
    if ! mkdir -p "$units" ||
        ! cp "$release/deploy/systemd/beamfind.socket" \
            "$release/deploy/systemd/beamfind.service" "$units/"; then
        # A retry needs to take the first-install path again.
        rm -f "$current"
        exit 1
    fi
fi
cp "$release/deploy/lib.sh" "$base/lib.sh.new"
mv -T "$base/lib.sh.new" "$base/lib.sh"

bin="$HOME/.local/bin"
mkdir -p "$bin"
cat > "$bin/beamfind-bridge.new" <<'EOF'
#!/bin/sh
exec "$HOME/.local/share/beamfind/current/.venv/bin/python" -I -m beamfind.bridge "$@"
EOF
for name in beamfind beamfindd; do
    cat > "$bin/$name.new" <<EOF
#!/bin/sh
exec "\$HOME/.local/share/beamfind/current/.venv/bin/$name" "\$@"
EOF
done
for name in beamfind-bridge beamfind beamfindd; do
    chmod +x "$bin/$name.new"
    mv -T "$bin/$name.new" "$bin/$name"
done

hook=.git/hooks/post-receive
mkdir -p "$(dirname "$hook")"
# Write the directory as a shell literal before the hook body.
uv_dir_shell=$(printf '%s\n' "$uv_dir" | sed "s/'/'\\\\''/g")
{
    printf "#!/bin/sh\nuv_dir='%s'\n" "$uv_dir_shell"
    sed '1d' "$deploy/git/post-receive"
} > "$hook.new"
chmod 0755 "$hook.new"
mv -T "$hook.new" "$hook"

systemctl --user daemon-reload
if [ ! -e "$bench" ] && [ ! -L "$bench" ]; then
    (
        umask 077
        mkdir -p "$(dirname "$bench")"
        set -C
        cat > "$bench" <<'EOF'
# To set up the bench, ask Claude or copy and adapt deploy/bench.example.toml.
[units]
EOF
    )
fi
if "$current/.venv/bin/beamfindd" --check --config "$bench"; then
    systemctl --user enable --now beamfind.socket
else
    printf '%s failed its check (above), so beamfind.socket was not enabled: fix it, then rerun install.sh\n' "$bench" >&2
    exit 1
fi
