# Developing Beamfind

How to work on Beamfind itself. To install and use it, start with the [README](README.md). The conventions for a change (tests first, what may be copied from a manual, how commits read) are in [CLAUDE.md](CLAUDE.md), which Claude Code reads too.

You can develop in your clone on the lab machine itself, or on any other computer: the test suite needs no instruments, and runs on macOS and Linux. It needs [uv](https://docs.astral.sh/uv/).

## Checks

```sh
uv sync
uv run pytest                              # the whole suite
uv run pytest -W error                     # again, with warnings as errors
uv run python tools/safety_mutants.py      # the mutation check; --list shows the mutants
uv run ruff check
uv run ruff format --check
```

Those five are the checks for any change. Use uv for everything: dependencies are locked in `uv.lock`. The whole suite takes several minutes. No test touches real hardware.

Other tools:
- `uv run python tools/coverage.py catalogs/keithley2230.json` prints the catalog's coverage matrix: what each command form can do.
- `uv run python tools/build_index.py <manual.pdf> <out.index.json>` regenerates a command index (header, group and page) from your own copy of the programmer manual. It needs `pdftotext` from poppler (`poppler-utils` on Debian, Ubuntu and Fedora; `poppler` on Arch and Homebrew).
- `tools/probe_2230.py` is bench-verification tooling. It checks which catalog queries a 2230's firmware answers, in their exact form, with the outputs off. It reads the unit from your bench file (`--config`, `--unit`), takes `--firmware` for the firmware the unit reports, and `--dry-run` prints everything it would send and opens nothing. It talks to the instrument directly, so stop the service first (`systemctl --user stop beamfind.socket beamfind.service`; `systemctl --user start beamfind.socket` afterwards), leave the panel alone, and read its docstring before running it.

## Trying a change on the bench

On the lab machine, commit the change in your clone, then deploy it:

```sh
sh deploy/install.sh
beamfind restart
```

`install.sh` builds the clone's committed `HEAD`, so uncommitted changes aren't included. `beamfind restart` switches to the new release only when the bench is idle.

### Push to deploy

To develop on another computer and deploy by pushing, let the lab machine's clone accept pushes to its checked-out branch:

```sh
git config receive.denyCurrentBranch updateInstead   # in the lab machine's clone
```

Then, from your working copy:

```sh
git remote add lab lab-host:beamfind    # the clone's path on the lab machine
git push lab main                        # or HEAD:main from a branch
```

- **The hook** builds whatever `main` points at, smoke-tests it, points `pending` at it and runs `beamfind restart`, which promotes it only if the bench is idle.
- **A busy bench** (a lease, an output on, a call running) leaves the release pending, and the push still succeeds. Run `beamfind restart` on the lab machine once the bench is idle.
- **A failed build** also leaves the push accepted, with `current` and `pending` unchanged. The reasons are in the push's `remote:` lines.
- **An instrument switched off or unplugged** is never idle, so `beamfind restart` needs `--force`. Check the bench first.
- **Pushing an unchanged `main`** runs nothing. To rebuild, run `sh deploy/install.sh` in the lab clone, then `beamfind restart`.
- **After changing `deploy/lib.sh` or the hook,** run `sh deploy/install.sh` on the lab machine again. The installed copies don't update themselves.
- **Don't edit in the lab clone:** `updateInstead` refuses a push while its working tree has changes.
- **Builds work offline** once uv's cache holds everything `uv.lock` names.

## Writing a driver

A fuller guide, with shared conformance tests, comes with 1.0. Until then, the 2230 driver (`src/beamfind/instruments/keithley2230.py`) is the worked example. Open an issue before starting one.

- **A driver is a `Driver` subclass** (`src/beamfind/instruments/base.py`), one per instrument model. Its class attributes give its model name, the identity its `*IDN?` must show (maker, model, accepted firmware), its USB IDs, its catalog file and whether it has outputs. Its hooks frame write sequences, enter and leave remote mode, identify the instrument, recover after a fault, turn every output off and verify it, and take a snapshot of its state.
- **Tools are `async` methods declared with `@tool(name=..., title=..., effect=...)`.** The effect is the only place a tool's class comes from; its mark and read-only hint follow from it. Inputs subclass `ToolInput`, which refuses unknown keys.
- **The base fails closed.** Its `recover` quarantines without touching the instrument; its `check_limits` refuses every argument that bears on safety. An output-bearing driver must implement turning off, snapshots, error collection and write framing itself.
- **`check_driver`** checks every driver class whole before any is used: attributes, hooks, tools and their models.
- **A catalog** in `catalogs/`, written by hand in your own words, with every query verified on the bench before the driver may send it.
- **A simulator** (the driver's `simulator`) that `--simulate` and the tests run against, modeling only what the bench has shown, with its open assumptions listed.
- **A tool name that has shipped unmarked never becomes marked** (`deploy/unmarked-tools.txt`). Claude Code may keep an older tool list across a restart, so a tool that starts to energize gets a new name.
