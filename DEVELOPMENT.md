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

Pytest uses pytest-xdist with up to four workers by default, one for each
full-length safety machine. Set `PYTEST_XDIST_AUTO_NUM_WORKERS` to choose
fewer or more workers. An explicit count such as `-n 2` overrides the variable.
Use `-n 0` for a serial run or to avoid starting workers for a small selection.
Stepwise needs `-n 0` to detect selection changes. The default uses it for `--sw` and `--sw-skip`.
Under workers, `-x` may report multiple failures. Use `-n 0` to stop at the first failure.

```sh
uv run pytest -n 0
uv run pytest -n 0 tests/catalog/test_index.py
uv run pytest -n 0 tests/test_cli.py::test_socket_resolution
```

Use `-n 0` for live output with `-s` or to populate the node ID cache for
`--nf` (new tests first). Workers do neither. To disable the plugin itself,
remove its options too with `uv run pytest -p no:xdist -o addopts=--basetemp=.pytest-tmp`.

Workers get separate directories under `.pytest-tmp`. Run one pytest session at
a time per checkout because each session clears the base directory. Keep the
Hypothesis database across runs. Each safety machine has its own example files
and can replay them on any worker.

The mutation check passes a plugin to `pytest.main` to inspect exceptions in
the same process. The automatic worker count is zero for those calls. Leave
explicit worker counts out of `PYTEST_ADDOPTS` when running the check.

Other tools:
- `uv run python tools/coverage.py catalogs/keithley2230.json` prints the catalog's coverage matrix: what each command form can do.
- `uv run python tools/build_index.py [--layout tek2000] <manual.pdf> <out.index.json>` regenerates a command index (header, group and page) from your own copy of the programmer manual. The default layout reads Keithley's Series 2200 manual; `--layout tek2000` reads Tektronix's MSO2000B/DPO2000B manual. It needs `pdftotext` from poppler (`poppler-utils` on Debian, Ubuntu and Fedora; `poppler` on Arch and Homebrew).
- `tools/probe_2230.py` checks which exact catalog queries a Keithley 2220 or 2230 answers, with its outputs off. `--config PATH` defaults to `~/.config/beamfind/bench.toml`. `--unit NAME` defaults to the file's only unit using `keithley2230`. `--firmware VERSION` adds an annotation alongside the version read from `*IDN?`. `--dry-run` prints the plan without opening a device. It uses the bench file's layout when you give `--config` or `--unit`, and shows the three-channel plan otherwise. The JSON report goes to stdout and to a file. Use `--report PATH` to set the file path. The default is `probe-2230-<UTC time>.json` in the working directory. The report and progress blank serials by default, and show the home directory as `~`. `--keep-serials` includes the serials for local use.

For a live probe, read its docstring, [turn the outputs off](README.md#bench-safety-rules) and leave the panel alone. Stop the service first with `systemctl --user stop beamfind.socket beamfind.service`. Run `systemctl --user start beamfind.socket` afterwards.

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

A fuller guide comes after the other instrument drivers. The Keithley 2220/2230 driver (`src/beamfind/instruments/keithley2230.py`) is the worked example. Open an issue before starting a driver.

- **A driver is a `Driver` subclass** (`src/beamfind/instruments/base.py`). Its `model` names the driver in the bench file. Its `models` table holds one `ModelRow` per instrument model, with the maker and model as `*IDN?` reports them, a USB product ID (`pid`) where applicable, `name_seen` and `bench_checked`. The Keithley driver's `SupplyRow` adds a channel `layout`. `vid` is the USB vendor ID and is required whenever a row has a `pid`. `catalog_file` names the catalog and `output_bearing` says whether the instrument has outputs. Driver hooks frame writes, enter and leave remote mode, identify the instrument, recover from faults, turn off and verify outputs, and take state snapshots.
- **Identity is checked before writes.** `check_identity` validates the reply against the table and the configured serial. The `parse_firmware` classmethod reads the version from the fourth field. The base accepts any nonempty version. `row_problem` is an instance hook for a mismatch with the unit's configuration. The Keithley driver uses `self.layout` to check the row's channels.
- **The `untested` classmethod** uses `family_label`, `checked_text` and `untested_sentence` to build a notice for an accepted model and firmware absent from `bench_checked`. `checked_text` lists all checked model and firmware combinations, or is `None` if there are none. The `connection_notes` instance hook supplies notes for the first result on each connection, such as the Keithley Output Recall note.
- **Tools are `async` methods declared with `@tool(name=..., title=..., effect=...)`.** The effect is the only place a tool's class comes from; its mark and read-only hint follow from it. Inputs subclass `ToolInput`, which refuses unknown keys.
- **The base fails closed.** Its `recover` quarantines without touching the instrument; its `check_limits` refuses every argument that bears on safety. An output-bearing driver must implement turning off, snapshots, error collection and write framing itself.
- **`check_driver`** checks every driver class whole before any is used: attributes, hooks, tools and their models.
- **A catalog** in `catalogs/`, written by hand in your own words, with every query verified on the bench before the driver may send it.
- **Keep what Claude reads short and in the right place.** A driver's `instructions_paragraph` joins the server's instructions, which Claude Code cuts at 4,096 characters. Keep it to 600 characters, saying only what Claude must know before choosing the family's tools; a test holds every shipped driver to that. Step-by-step detail goes in the tools' descriptions. A catalog's optional `notes`, at most 300 characters, say what holds for every direct command on the model; `command_search` shows them once with any hit from the catalog. Where a catalog's reason, description or notes name one of a unit's tools, write the unit as `<unit>`, as in `<unit>_set_live`. The tools show it with the unit's own name, and a test refuses a shipped catalog that writes `supply_`, `scope_`, `meter_` or `generator_` instead.
- **A simulator** (the driver's `simulator`) that `--simulate` and the tests run against, modeling only what the bench has shown, with its open assumptions listed.
- **A tool name that has shipped unmarked never becomes marked** (`deploy/unmarked-tools.txt`). Claude Code may keep an older tool list across a restart, so a tool that starts to energize gets a new name.
- **A second scope family runs the shared conformance suite first** (`tests/scope/conformance.py`). It was written against one family, so expect to fix assumptions in it; the module's docstring lists them.

When a report comes in, use its serial-blanked `*IDN?` and probe report to check the maker, model and layout in `KEITHLEY_ROWS`. Add or correct a row if the hardware reports a different name or USB product ID. Set `name_seen` when a real unit reports that name. Add a firmware version to `bench_checked` after bench verification and update `checked_text` to match. If the row introduces a new USB product ID, add its udev rule and test discovery for it.
