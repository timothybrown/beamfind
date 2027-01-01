# Developing Beamfind

How to work on Beamfind itself. To install and use it, start with the [README](README.md). The conventions for a change (tests first, what may be copied from a manual, how commits read) are in [CLAUDE.md](CLAUDE.md), which Claude Code reads too.

You can develop in your clone on the lab machine itself, or on any other computer: the test suite needs no instruments, and runs on macOS and Linux. It needs [uv](https://docs.astral.sh/uv/).

## Checks

```sh
uv sync
uv run pytest -W error                     # the whole suite, with warnings as errors
uv run python tools/safety_mutants.py      # the mutation check; --list shows the mutants
uv run ruff check
uv run ruff format --check
```

Those four are the checks for any change. Use uv for everything: dependencies are locked in `uv.lock`. The whole suite takes several minutes. No test touches real hardware.

The property machines in `tests/test_safety_property.py` and `tests/test_scope_property.py` take the most time. `BEAMFIND_PROPERTY` sets how deep they go:

```sh
BEAMFIND_PROPERTY=light uv run pytest -W error   # while working: a fifth of each machine's examples
BEAMFIND_PROPERTY=full uv run pytest -W error    # before a merge or a release (also the default)
```

- **While you work,** the light setting is enough. Every machine still runs, with the same 40 steps.
- **Before a merge or a release,** run all four checks with `BEAMFIND_PROPERTY=full`, and check that pytest prints `property machines: full`. It prints the setting at the start of the run and again at the end, so `-q` still shows it. Any value other than `full` or `light` stops the run.
- **Never change `SETTINGS`.** The mutation check builds its machine runs from it, so the setting never changes what the mutation check runs.

Pytest uses pytest-xdist with up to four workers by default, one for each
full-length safety machine. Set `PYTEST_XDIST_AUTO_NUM_WORKERS` to choose
fewer or more workers. An explicit count such as `-n 2` overrides the variable.
Use `-n 0` for a serial run or to avoid starting workers for a small selection.
Stepwise needs `-n 0` to detect selection changes. The default uses it for `--sw` and `--sw-skip`.
Under workers, `-x` may report multiple failures. Use `-n 0` to stop at the first failure.

```sh
uv run pytest -n 0
uv run pytest -n 0 tests/catalog/test_index.py
uv run pytest -n 0 tests/test_cli.py::test_usage_errors_exit_2
```

Use `-n 0` for live output with `-s` or to populate the node ID cache for
`--nf` (new tests first). Workers do neither. To disable the plugin itself,
remove its options too with `uv run pytest -p no:xdist -o addopts=--basetemp=.pytest-tmp`.

Workers get separate directories under `.pytest-tmp`. Run one pytest session at
a time per checkout because each session clears the base directory. Keep the
Hypothesis database across runs. Each safety machine has its own example files
and can replay them on any worker.

The mutation check runs up to `min(4, os.cpu_count() or 1)` mutants at once by
default. Use `uv run python tools/safety_mutants.py --jobs N` to set the limit
to any positive integer. Use `--jobs 1` for a serial run. Results print in
selection order. Each mutant's groups and layouts run serially.

The mutation check passes a plugin to `pytest.main` to inspect exceptions in
the same process. The automatic worker count is zero for those calls. Leave
explicit worker counts out of `PYTEST_ADDOPTS` when running the check.

### On GitHub

Every pull request, and every push to `main`, runs the four checks at the light setting (`.github/workflows/checks.yml`). They run in parts, side by side. On pull requests, and by hand before a release, the demo's test also runs on macOS, in a workflow of its own (`demo-macos.yml`): GitHub sometimes has no Mac free and cancels it. Run it again then. If you're contributing, wait for **All checks** to pass; a maintainer may have to approve your first run. To run them at full on a branch, open **Actions**, **Checks**, **Run workflow** and choose `full`. If you name a test file or folder in one part of the tests, ignore it in the last part, which takes everything the others don't.

### Checking a meter change

Run `BEAMFIND_PROPERTY=light uv run pytest -W error -q tests/meter tests/instruments/test_fluke45.py tests/sim/test_sim_fluke45.py tests/e2e/test_example_bench.py`, and the test files of any other meter driver that your change reaches.
The [conformance checks](drivers/meter.md#a-meters-tests) exercise a worker over the serial simulator. The bridge test uses the example bench. For a manual trial, `--simulate` with the example bench adds a DMM4020. Its state lasts for the process.

The scope property machine shares the example bench, meter included, and separates meter traffic from scope commands. One rule drives the meter there, in short random episodes of its calls and of changes at its panel, power switch, lead and link. `tests/meter_check.py` checks the meter's safety rules (K2 to K6) from the simulator's own log and a log of what crossed the link, without using the meter's code. It runs over the scope machine's meter at every step, and over each `meter_rig` test in `tests/meter/` and `tests/instruments/test_fluke45.py` that finishes without an error. It knows only the Fluke 45 family's identities (DMM4020, 8808A, Fluke 45). `tests/test_meter_check.py` shows it failing each rule on hand-written logs.

### Checking a generator change

Run `BEAMFIND_PROPERTY=light uv run pytest -W error -n 2 -q tests/generator tests/instruments/test_tek_afg*.py tests/instruments/test_siglent_sdg*.py tests/instruments/test_rigol_dg1000z.py tests/sim/test_sim_tek_afg.py tests/e2e/test_example_bench.py`. The family tests run the [generator conformance checks](drivers/generator.md#generator-families). The bridge test uses the example bench with the simulated daemon.

With [`--simulate` and the example bench](guide/simulator.md#run-all-five-instruments), `afg` is a `SimTekAFG` from `src/beamfind/sim/tek_afg.py`. The worker uses `TekAFGTransport` over a simulated USBTMC port, so a timed-out read can leave a request pending and exercise the same resync as a real connection.

Use `real_output()` for the simulated open-circuit signal and `shown_at_load()` to compare levels at the display load. Check `trigger_out()` separately, including with CH1 off. The simulator models load scaling, panel changes, waveform memory and interrupted transfers. Its log distinguishes commands from panel and power changes. Read its `SIM_ASSUMPTIONS` (`tests/sim/assumptions/tek_afg.txt`) before relying on a particular behavior. The simulator omits switching transients and external modulation and trigger inputs.

### Checking a load change

Run `BEAMFIND_PROPERTY=light uv run pytest -W error -n 2 -q tests/load tests/test_load_*.py tests/instruments/test_owon_oel.py tests/instruments/test_owon_oel_catalog.py tests/instruments/test_bk_8500.py tests/sim/test_sim_owon_oel.py tests/transports/test_owon_oel_transport.py tests/e2e/test_example_bench.py`. The family tests run the [load conformance checks](drivers/load.md#load-families). The service timer, the cover, the limits frame and `src/beamfind/output/` are shared with the generator, so a change to one also needs `tests/test_service_timer.py`, `tests/test_output_readings.py`, `tests/test_approved.py`, `tests/test_cover.py`, `tests/test_limit_changes.py` and [the generator's tests](#checking-a-generator-change).

With `--simulate` and the example bench, `load` is a `SimOwonOEL` from `src/beamfind/sim/owon_oel.py`: an OEL1520 on firmware V1.5.0. The worker uses `OwonOELTransport` over a simulated serial port. The load starts in local with its input off and nothing connected.

Connect a source with `set_source(volts, current_limit)`, and use 0 V to take it away. `input_on` and `trip` give the real state, whatever Beamfind believes. The panel has methods such as `panel_on_off()`, `panel_shift_on_off()` and `panel_short()`. `switch_off()` and `switch_on()` work its power switch, `gone` unplugs the cable and `lose_next_reply()` drops one reply. The log tells the service's commands from panel actions and the load's own shutoffs (`trip`). A shutoff stands until `power_cycle()`, and `INP?` reads on for 1.2 s after it.

The simulator models settling and shutoff times, the fault message a shutoff sends, and the lines a load prints as it starts. It leaves out dynamic mode, the test programs, remote sense, reverse voltage and over-temperature. An OEL85 answers only `*IDN?`. Read its `SIM_ASSUMPTIONS` (`tests/sim/assumptions/owon_oel.txt`) before relying on a behavior: several, such as what SHORT does with the input on, are guesses.

### Clocks and other tools

**The simulated daemon's clock.** On a host without Linux `CLOCK_BOOTTIME`, such as a Mac, `--simulate` counts arming grants and service timers on the monotonic clock, which stops while the computer sleeps; nothing real is energized there. The real service refuses to start without `CLOCK_BOOTTIME`, and tests that start an `App` or arm anything pass `boot=` themselves.

Other tools:
- `uv run python tools/coverage.py catalogs/keithley2230.json` prints the catalog's coverage matrix: what each command form can do.
- `uv run python tools/build_index.py [--layout NAME] <manual.pdf> <out.index.json>` regenerates a command index (header, group and page) from your own copy of the programmer manual. The default layout reads Keithley's Series 2200 manual. Use `--layout tek2000` for Tektronix's MSO2000B/DPO2000B manual or `--layout tekafg` for the AFG2021 manual. It needs `pdftotext` from poppler (`poppler-utils` on Debian, Ubuntu and Fedora; `poppler` on Arch and Homebrew).
- `tools/probe_2230.py` checks which exact catalog queries a Keithley 2220 or 2230 answers, with its outputs off. `--config PATH` defaults to `~/.config/beamfind/bench.toml`. `--unit NAME` defaults to the file's only instrument using `keithley2230`. `--firmware VERSION` adds an annotation alongside the version read from `*IDN?`. `--dry-run` prints the plan without opening a device. It uses the bench file's layout when you give `--config` or `--unit`, and shows the three-channel plan otherwise. The JSON report goes to stdout and to a file. Use `--report PATH` to set the file path. The default is `probe-2230-<UTC time>.json` in the working directory. The report and progress blank serials by default, and show the home directory as `~`. `--keep-serials` includes the serials for local use.

For a live probe, read its docstring, [turn the outputs off](guide/safety.md#bench-safety-rules) and leave the panel alone. Stop the service first with `systemctl --user stop beamfind.socket beamfind.service`. Run `systemctl --user start beamfind.socket` afterwards.

### The mutation check

Each mutant in `tools/safety_mutants.py` breaks one safety guard. Make sure the test reaches that guard on both supply layouts. M1 removes the check against enabling a channel with the master on. M8 lets a direct command change a live setpoint. In either case an earlier refusal, such as a voltage above a cap, can hide the bug.

- In a rule aimed at a refusal, arrange inputs that pass the earlier checks. Assert both that the call failed and that the message contains the reason specific to the guard under test. An error flag alone can't tell you which guard fired.
- Judge a mutant by a test that reaches the guard every time. A property machine finds a fault only if Hypothesis draws the right examples, and one full run can miss it. Set `machine=None`, put its pytest node IDs in `tests=` and set `expect=` to the text of the plain `assert` that catches the mutant. Use `_on_each_layout(...)` for tests parametrized by layout.
- A few mutants, listed in `BY_MACHINE`, repeat a guard's fault for a property machine to find. They show that every machine still reaches a fault and that its safety checks still notice it. Keep them judged by the machine. To replace one, measure the new one first: 12 finds of 12, the slowest within about a tenth of the machine's full run.
- Before adding a refusal ahead of existing checks, find every existing aimed rule it could intercept. Run each one, verify which refusal it reaches and name the rules you rechecked in the change description.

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
- **After a deploy that changes a tool's arguments, results or description,** reconnect Beamfind through `/mcp` in each Claude Code session. Until it reconnects, each session shows its old tool list.
- **A busy bench** (a lease, an output that Beamfind turned on, a call running) leaves the release pending, and the push still succeeds. Run `beamfind restart` on the lab machine once the bench is idle.
- **A failed build** also leaves the push accepted, with `current` and `pending` unchanged. The reasons are in the push's `remote:` lines.
- **An instrument that's switched off or unplugged** keeps the bench busy only if a timer is pending or a stop is under way there. Then check at the instrument that its outputs are off, and do the whole-bench checks before [forcing the restart](guide/install.md#forcing-a-restart) with `beamfind restart --force`. Otherwise the restart goes ahead and names the instrument. An output that the user turned on never keeps the bench busy.
- **Pushing an unchanged `main`** runs nothing. To rebuild, run `sh deploy/install.sh` in the lab clone, then `beamfind restart`.
- **After changing `deploy/lib.sh` or the hook,** run `sh deploy/install.sh` on the lab machine again. The installed copies don't update themselves.
- **Don't edit in the lab clone:** `updateInstead` refuses a push while its working tree has changes.
- **Builds work offline** once uv's cache holds everything `uv.lock` names.

## Releasing

A release is a version tag on `main` that passed all four checks at full.

**What you do:**

1. Set the new version in `pyproject.toml`, `src/beamfind/__init__.py` and `README.md`, under "Is my instrument supported?", then run `uv lock`.
2. If you want to say something about the release, write it in `.github/release-notes/v0.2.0.md`, named for the tag. It goes above GitHub's generated notes, which list only merged pull requests.
3. Merge to `main`, push it, and wait for its checks to pass. Start the demo's test on macOS too, and wait for it: `gh workflow run demo-macos.yml --ref main`.
4. Tag that commit and push the tag:

   ```sh
   git tag -a v0.2.0 -m "Beamfind 0.2.0"
   git push origin v0.2.0
   ```

**What GitHub does** (`.github/workflows/release.yml`): it checks that the tag matches `version` in `pyproject.toml` and is on `main`, runs all four checks with `BEAMFIND_PROPERTY=full`, and publishes the release only if everything passed and the tag hasn't moved. A failure publishes nothing.

**When a check fails,** open the failed job from the **Actions** tab.

- **The tag is wrong,** or the code needs a fix: delete the tag with `git push origin :refs/tags/v0.2.0` and `git tag -d v0.2.0`. Put the fix on `main`, then tag again. The version can stay the same, because nothing was released.
- **GitHub had a problem,** such as a failed download or a lost runner: use **Re-run failed jobs**.
- **A test failed that passes elsewhere:** find out why before running it again. The property machines draw new examples on each run, so a failure there can be a real bug that earlier runs missed. Copy the falsifying example from the log.

Never move or reuse a tag once its release is published. Fix the problem in a new version.

## Bench file edits

`bench_file_read` uses `unit_tables` in `src/beamfind/benchfile.py` to show the settings Beamfind last loaded or wrote. Each instrument's name is its table key. `bench_file_edit` uses the same writer as the limits tools. `add_unit` appends the instrument, its limits and its wiring. `set_unit_field` changes a single value and `set_wiring` updates one channel. `remove_unit` leaves an empty `[units]` table when the last instrument goes. The writer checks the proposed file before replacing the original.

A removal with outputs runs on the instrument's worker before taking the file lock. `outputs_not_off(ctx)` reads the outputs afresh without changing them. Return an empty list only if every switchable output reads off. Report each on or unknown output, store what was read as the snapshot, and let read failures propagate. An output that reads on refuses the removal.

If the outputs can't be read, or the driver lacks this hook, the instrument can go only with `without_reading_outputs`: what Beamfind last knew of each output, in the text that `bench_file_read` or the refusal gave (`_unread_words` in `src/beamfind/setup_tools.py`). `_retire_unread` checks it again just before the rename. There `App.retire_if` retires the instrument under the worker's lock, and no turn-on commits after that (`UnitState.left_unread`). Until the restart it only reads and turns off, and it doesn't hold up that restart unless an output that Beamfind turned on has read on since.

A change of `instrument_serial` reads no outputs. It needs `_check_never_controlled` in `src/beamfind/setup_tools.py` to find that Beamfind never controlled the instrument. That check runs first and again just before the rename. There `App.retire_if` retires the instrument under the worker's lock, unless it has passed identity (`UnitState.ever_identified`). One that passes later finds itself retired, so it only reads and turns off until the restart. An operation without a serial is judged by its name's entry.

The loader checks every driver's tool suffix, the name after the instrument's prefix. A suffix must be marked in every driver that uses it or unmarked in all of them. Otherwise, removing an instrument and adding another with the same name could give an old allow rule to a newly marked tool. The writer's check runs the loader too.

See [supported instruments](INSTRUMENTS.md) for model coverage and [the setup instructions](guide/install.md#5-set-up-the-bench-with-claude) for applying edits with `bench_restart`.

## Writing a driver

Follow [Writing a Beamfind driver](DRIVERS.md) from the first bench check
through the tests, limits and pull request.

## Sources and acknowledgments

**Instrument documentation.** The catalogs' facts (command headers, syntax, ranges, page numbers and error codes) come from the makers' manuals, which each driver's file and its page in `guide/` name, and from tests on real instruments. For the first ones those are Keithley's *Series 2200 Programming Technical Reference* (2220S-907-01 Rev B), Tektronix's *MSO2000B and DPO2000B Series Programmer Manual* (077-0738-00), the *AFG2021 Programmer Manual* (077-0587-01), the *DMM4020 Users Manual* (077-0364-02), the *Fluke 45 Users Manual* (PN 855981 Rev 4), and OWON's *OEL15/30/60 Series Programming Manual* (V1.0.2), *OEL15/30/60 Series User Manual* (V1.0.5) and *OEL85 Series User Manual* (V1.1.0). The repository doesn't copy the manuals' prose: the catalogs' descriptions, the comments and the test fixtures paraphrase it in the project's own words, citing the page. `tools/build_index.py` builds the 2230's, MSO2000's and AFG2021's indexes from your own manuals. The others were [built or checked by hand](DRIVERS.md#5-write-the-catalog-and-verify-the-queries). Command syntax and headers, the instrument's error messages and the manual's title appear as they are.

**Acknowledgments.** Beamfind is built on the official [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) and [Pydantic](https://docs.pydantic.dev/), managed with [uv](https://docs.astral.sh/uv/), and tested with [pytest](https://pytest.org/) and [Hypothesis](https://hypothesis.readthedocs.io/).
