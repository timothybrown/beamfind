#!/bin/sh
set -eu

deploy=$(CDPATH='' cd "$(dirname "$0")" && pwd)
cd "$deploy/.."
. "$deploy/lib.sh"

base="$HOME/.local/share/beamfind"
current="$base/current"
bench="$HOME/.config/beamfind/bench.toml"
bin="$HOME/.local/bin"

# $1 as it can be pasted into a shell: in quotes only if it needs them.
pasted() {
    case $1 in
        *[!A-Za-z0-9_./@%+=:,-]*)
            printf "'%s'" "$(printf '%s\n' "$1" | sed "s/'/'\\\\''/g")"
            ;;
        *) printf '%s' "$1" ;;
    esac
}
again="sh $(pasted "$deploy/install.sh")"

if ! uv=$(command -v uv); then
    # uv's own installer puts it here. A shell that was open already may not look here.
    uv="$bin/uv"
    if [ ! -x "$uv" ]; then
        get='curl -LsSf'
        if ! command -v curl >/dev/null && command -v wget >/dev/null; then
            get='wget -qO-'
        fi
        printf '%s\n' "Beamfind needs uv, which isn't on this computer or isn't on PATH." \
            "This line from uv's makers installs it for your account, without sudo:" '' \
            "  $get https://astral.sh/uv/install.sh | sh" '' 'Then run this again:' '' "  $again" >&2
        exit 1
    fi
fi
uv_dir=$(dirname "$uv")

mkdir -p "$base"
(umask 077; : >> "$base/deploy.lock")
exec 9>>"$base/deploy.lock"
flock -x 9
# Only the build looks for uv there: the check at the end must see the shell's own PATH.
if ! release=$(PATH="$PATH:$bin"; build_release HEAD); then
    [ ! -L "$current" ] || printf '%s\n' 'The release that you had stays installed: nothing was changed.' >&2
    exit 1
fi
update=

if links_to "$current" "$release"; then
    say_already_current "$release"
elif [ -e "$current" ] || [ -L "$current" ]; then
    switch_link "$base/pending" "$release"
    update=yes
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

if ! systemctl --user daemon-reload; then
    # As after su or sudo, which don't start the account's own systemd.
    printf '%s\n' "This shell can't reach your account's services (above). Log in as the account" \
        "Beamfind will run as, not through su or sudo, then run: $again" >&2
    exit 1
fi
if [ ! -e "$bench" ] && [ ! -L "$bench" ]; then
    (
        umask 077
        mkdir -p "$(dirname "$bench")"
        set -C
        cat > "$bench" <<'EOF'
# To set up the bench, run /mcp__beamfind__setup in Claude Code, or copy and adapt
# deploy/bench.example.toml.
[units]
EOF
    )
fi
ready='The new release is ready, but the older one still runs.
Turn every output off, then switch to the new one:'
if "$current/.venv/bin/beamfindd" --check --config "$bench"; then
    systemctl --user enable --now beamfind.socket
elif [ -n "$update" ] && "$release/.venv/bin/beamfindd" --check --config "$bench"; then
    # Only the new one knows an instrument or a driver there. The socket stays as it is: it
    # would start the older one.
    ready="The new release is ready. The older one can't start again with this bench file or these
drivers (above). So turn every output off now, then switch to the new one:"
else
    printf '%s failed its check (above), so beamfind.socket was not enabled. Fix it, then run: %s\n' "$bench" "$again" >&2
    exit 1
fi
# Let go of the deploy lock. What runs from here on doesn't get its descriptor either.
exec 9>&-

command=$(pasted "$bin/beamfind")
if [ -n "$update" ]; then
    # The commands still run the older release, which may not have the check.
    printf '%s\n' '' "$ready" '' "  $command restart" '' \
        'When that has worked, check it:' '' "  $command doctor"
else
    printf '\n%s\n\n' 'Beamfind is installed.'
    # What it finds to fix isn't a failed install, and it says what to do.
    "$bin/beamfind" doctor || :
fi
