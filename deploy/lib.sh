#!/bin/sh

smoke_release() (
    release=$1
    bench=$2
    cd / || exit 1
    if ! "$release/.venv/bin/beamfindd" --check --config "$bench"; then
        printf 'beamfindd --check failed for %s\n' "$bench" >&2
        exit 1
    fi
    if ! "$release/.venv/bin/python" -I -m beamfind.bridge --help; then
        printf 'beamfind.bridge --help failed for %s\n' "$release" >&2
        exit 1
    fi
)

# Call from the Git repository with deploy.lock held. stdout names the release.
build_release() (
    if ! commit=$(git rev-parse --verify "$1^{commit}"); then
        # Git has said what's wrong, unless this isn't a clone at all.
        [ -e .git ] || printf '%s\n' "Beamfind installs from a git clone, not from a zip download. In a new folder:" \
            "  git clone https://github.com/timothybrown/beamfind.git" >&2
        exit 1
    fi
    base="$HOME/.local/share/beamfind"
    release="$base/releases/$commit"
    example="$release/deploy/bench.example.toml"
    if [ -f "$release/COMPLETE" ] && smoke_release "$release" "$example" >&2; then
        printf '%s\n' "$release"
        exit
    fi

    # Compare physical paths even when a deployment link's target is missing.
    physical_release=$(realpath -m "$release") || exit 1
    links=
    for link in current pending; do
        [ -L "$base/$link" ] || continue
        target=$(realpath -m "$base/$link") || exit 1
        if [ "$target" = "$physical_release" ]; then
            links="${links:+$links, }$link"
        fi
    done
    if [ -n "$links" ]; then
        printf 'cannot build release %s in place: referenced by %s\n' "$commit" "$links" >&2
        exit 1
    fi
    if [ -f "$release/COMPLETE" ]; then
        printf 'smoke test failed for complete release %s; rebuilding\n' "$commit" >&2
    fi

    rm -rf "$release" && mkdir -p "$release" || exit 1

    # In POSIX sh a pipeline reports only tar's status. Check Git separately.
    archive=$(mktemp "$release/.archive.XXXXXX") || exit 1
    trap 'rm -f "$archive"' 0
    git archive "$commit" > "$archive" || exit 1
    tar -x -C "$release" -f "$archive" >&2 || exit 1
    rm -f "$archive" || exit 1
    trap - 0
    printf '%s\n' "$commit" > "$release/RELEASE" || exit 1

    if ! UV_PYTHON_PREFERENCE=only-managed uv sync --frozen --no-dev --project "$release" >&2; then
        printf 'could not install release %s\n' "$commit" >&2
        exit 1
    fi

    bench="$HOME/.config/beamfind/bench.toml"
    if [ ! -e "$bench" ]; then
        bench=$example
    fi
    if ! smoke_release "$release" "$bench" >&2; then
        printf 'smoke test failed for release %s\n' "$commit" >&2
        exit 1
    fi

    touch "$release/COMPLETE" || exit 1
    printf '%s\n' "$release"
)

# Whether the link $1 reaches the folder $2, comparing physical paths.
links_to() (
    [ -L "$1" ] || exit 1
    link=$(realpath -m "$1") && folder=$(realpath -m "$2") || exit 1
    [ "$link" = "$folder" ]
)

# Call with deploy.lock held, when current already names the release $1. pending is
# left alone; if it names another release, a later restart would promote that.
say_already_current() (
    pending="$HOME/.local/share/beamfind/pending"
    printf 'release %s is already current\n' "${1##*/}"
    if [ -L "$pending" ] && ! links_to "$pending" "$1"; then
        printf 'pending still names %s: `beamfind restart` would promote it\n' \
            "$(readlink "$pending")"
    fi
)

# Call with deploy.lock held, so an interrupted deployment's .new is safe to remove.
switch_link() (
    new="$1.new"
    rm -f "$new" &&
        ln -s "$2" "$new" &&
        mv -T "$new" "$1"
)
