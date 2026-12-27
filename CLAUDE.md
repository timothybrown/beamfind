# Beamfind

Beamfind is an MCP server that lets Claude Code drive Keithley 2220/2230, Rigol DP800, Korad KA3005P and HP 66xx supplies, Tektronix MSO/DPO2000 and 2000B, TDS 540C, 754C and 784C, TDS1000B to TBS1000B, and analog 2445B, 2455B, 2465B and 2467B oscilloscopes, Rigol DS1000Z and DHO800, and Siglent SDS800X HD oscilloscopes, Fluke 45 family serial meters, the Keysight 34461A, the HP 34401A and 3456A, the HP 5335A counter, Tektronix AFG2021 and AFG3021B generators and OWON OEL electronic loads on a Linux lab machine. Claude Code's permission prompt covers marked calls, subject to the approval rules below. Read `README.md` first, then `guide/safety.md`: the safety model and the bench safety rules.

## Layout

- `src/beamfind/`: the service (`daemon.py`, `app.py`, `server.py`, `registry.py`, `workers.py`, `leases.py`, `arming.py`, `journal.py`, `connection.py`), the bench and direct-command tools (`bench_tools.py`, `command_tools.py`), the bench file (`config.py`), effect classes (`effects.py`), the bridge (`bridge.py`, standard library only) and the `beamfind` CLI (`cli.py`, `client.py`, and `doctor.py`, which checks the install and writes the udev rule).
- `src/beamfind/instruments/` holds the `Driver` base, `@tool` and `check_driver` (`base.py`), the loader and the family drivers, including `tek_afg.py` and `tek_afg3000.py`, which is the AFG3021B's, from its manuals, and `keysight34461a.py`, `hp34401a.py`, `hp3456a.py` and `hp5335a.py`, each from its manual, as is `tek_tds.py`. `_tek_scope.py` is what it shares with `tek_mso2000.py`. `tek_tds2000.py` is for the small TDS1000B to TBS1000B, and `_tek_tds.py` is what it shares with `tek_tds.py`. `_no_current.py` is the base of the 34461A's and the 34401A's drivers, and holds the guard that keeps them out of current. `tek_2400.py` is the analog 2465B's and its kin's, on `AnalogScope` (`scope/analog.py`). `rigol_ds1000z.py` is Rigol's DS1000Z, from its programming guide, on `UncountedScope` (`scope/uncounted.py`), for scopes that can't show that a recording is new. `rigol_dho800.py` is the DHO800's and DHO900's, and `_rigol_scope.py` is what the two share. `siglent_sds.py` is Siglent's SDS800X HD on the same class, from its programming guide.
- `src/beamfind/generator/` holds `GeneratorDriver`, the family hooks, signed limits and live changes.
- `src/beamfind/output/`: what the classes with outputs share: what each output last read (`readings.py`) and the frame of an approved change (`approved.py`).
- `src/beamfind/supply/`: the base of every supply (`SupplyDriver` in `base.py`) and its two types. `MainSwitchSupply` (`main_switch.py`) is for one switch that lights every enabled output, as on the Keithley. `SeparateSwitchSupply` (`driver.py`, with its hooks in `hooks.py`) is for a switch for each output. `instruments/rigol_dp800.py` is its first family, and `sim/rigol_dp800.py` the simulator. `instruments/hp66xx.py` is its first behind a GPIB adapter. `instruments/korad_ka.py` is the first on a serial cable.
- `src/beamfind/meter/`: the base of every meter (`MeterDriver` in `driver.py`), `CurrentPathMeter` (`current_path.py`), whose settings can open or close a circuit, the current-path effect table (`effects.py`), the wiring-mismatch record (`mismatch.py`) and readings (`readings.py`).
- `src/beamfind/load/`: the electronic load class (`LoadDriver`), the family hooks, its limits (`limits.py`) and the text its approvals show (`approval.py`). `instruments/owon_oel.py` is its family, `transports/owon_oel.py` its serial link and `sim/owon_oel.py` its simulator.
- `src/beamfind/service_timer.py`, `cover.py` and `limit_changes.py`: what the generator and load classes share, which is the timer Beamfind runs, a session's approval to make live changes, and the steps of a limits change.
- `src/beamfind/transports/`: which links lead to an instrument (`open.py`), USBTMC through the kernel driver, a serial line through a USB cable (`line.py`, and `serial.py` for the Fluke 45 family), VXI-11 over a network (`vxi11.py`), and finding devices and cables in sysfs.
- `src/beamfind/sim/` holds the simulated kernel driver and instruments (the 2230, scope, AFG2021, AFG3021B, 34461A, TDS2000B, Fluke 45 family meter and HP 34401A over a simulated serial port, and HP 66xx, HP 34401A, HP 3456A, HP 5335A, TDS 784C and 2465B behind a pretend VXI-11 adapter). What each one assumes, its `SIM_ASSUMPTIONS`, is in `tests/sim/assumptions/`.
- `src/beamfind/demo.py` and `demo/`: `beamfind demo`, a simulated bench that Claude Code starts from the `demo` folder.
- `src/beamfind/catalog/`: the catalog model, the SCPI parser and the command index.
- `guide/`: the pages behind the README: safety, install, the bench file, the simulator, and one for each kind of instrument.
- `catalogs/`: each family's hand-written catalog and its generated or hand-built index.
- `deploy/`: `install.sh`, `lib.sh`, the git hook, systemd units, the Claude Code entries, the example bench file and `unmarked-tools.txt`.
- `bench-sheets/`: short tests that a person and their Claude run on a real instrument, and the form for the result.
- `tests/`: the suite. The safety oracle is `tests/safety_oracle.py`; the property test is `tests/test_safety_property.py`; `tests/e2e/` runs real processes.
- `tools/`: the mutation check, the coverage matrix, the index builder, the picture of the driver tree and the 2230 bench probe.

## Working on the code

- **Writing a driver.** Follow [DRIVERS.md](DRIVERS.md) when adding an instrument family.
- **uv only.** `uv sync`, `uv run …`, `uv add`. Never pip. `uv.lock` is committed, and `mcp` is pinned exactly. Python 3.14.
- **Test first.** Write or change the test, see it fail, then change the code. [How much to test](#how-much-to-test) says when a test is worth having.
- **Before calling work done,** run all four and read the results:
  - `uv run pytest -W error` (the whole suite, with warnings as errors)
  - `uv run python tools/safety_mutants.py` (every mutant must be caught)
  - `uv run ruff check`
  - `uv run ruff format --check`
- **Property depth.** While you work, and at a task's own gate, you may run `BEAMFIND_PROPERTY=light uv run pytest -W error`, which runs the property machines with a fifth of their examples. Before a merge or a release, run all the checks with `BEAMFIND_PROPERTY=full`, and check that pytest prints `property machines: full`. Never change `SETTINGS`: the mutation check builds its runs from it.
- **Test hygiene.** Tests never touch the real state directory: every bench config they build sets `state_dir` under `tmp_path`. Build `UnitConfig`s with the `unit_config` fixture. Fake time with one fake clock passed to the `App`. Unix sockets go under `/tmp` (`short_socket_path`), because macOS limits socket paths to 104 bytes.

## How much to test

We're controlling bench test equipment, not a nuclear reactor. Perfect is the enemy of done. These tenets are the maintainer's: suggest a change to them, but don't make one.

1. **Test what would hurt:** power let out without approval, a blocked turn-off, unknown reported as off, a valid request refused, or wrong data.
2. **Keep each test narrow and specific:** one test for each kind of mistake. Another example of the same mistake is another set of inputs to that test, not more steps in it. Before you add a test, plant its mistake and check that nothing already there catches it. Before you remove one, plant each mistake it checks for, and see a test that stays catch every one.
3. **A review finding doesn't need a new test by itself.** Add one only when the first tenet applies.
4. **Test shared behavior once,** in the shared tests or the class's conformance checks, not again for each instrument.
5. **Give every task a test budget,** counted in test functions and set before the task starts. Going over it means merging tests, or saying why in one line. A longer test doesn't save budget: one over about 45 lines needs a reason too. A branch adds no more lines of tests than lines of code, or says why in one line.
6. **Run the related tests while you work,** the light checks once for each batch of tasks, and all four checks at full before a merge.

They limit ordinary tests. They're never a reason to trim or weaken the safety oracle, the property test, the mutation check or the conformance checks.

## Safety rules for code

These hold everywhere. If a change seems to need an exception, stop and ask.

- **Effect classes.** Every tool and every catalog form has one: PASSIVE, CONFIGURE, ENERGIZE, DESTRUCTIVE or FORBIDDEN. It is declared once and never changes at run time. ENERGIZE and DESTRUCTIVE tools carry `_meta["anthropic/requiresUserInteraction"]: true`, and no other tool does.
  A live generator change is CONFIGURE for that session only within the envelope approved by a marked turn-on or `set_live`, or bounded by an armed call's grant. This cover ends when Beamfind reads the channel off or unknown or a read of it fails, accepts a turn-off of that instrument or runs `bench_safe`. It also ends at the timer deadline, when the originating grant ends, when the instrument reconnects, when a generator behind an adapter reports a power-on, when an identity check fails (a limits raise's included) or when the service restarts. A prompted cover belongs to the session's token and lasts across the session's reconnects: a goodbye or grace expiry doesn't end it if the same token reconnects. It is always bounded by the approved envelope. A turn-off is accepted once it names a channel the instrument has, or names none. One that isn't accepted and a panel off/on cycle Beamfind misses both leave cover in place.
  A meter's measuring current in resistance, continuity and diode tests is an ordinary setting (CONFIGURE). Entering or leaving current measurement changes the current path and goes through the marked tool except for the user's declared 10 A entry and probed leave on the DMM4020 profile. The meter has no output-off tool and `bench_safe` skips it. The drivers of the 34461A and the 34401A have no command that selects current. Each asks for the function right before each setting and each measurement, and sends neither if the answer is current or can't be read.
  A load's live setting change is CONFIGURE for that session only inside the envelope its approved input-on set, until the cover ends.
- **A tool name that has shipped unmarked never becomes marked** (`deploy/unmarked-tools.txt`). A tool that starts to energize gets a new name.
- **Approval never comes from the chat.** Only Claude Code's prompt for a marked tool, or an arming grant the user approved that way, authorizes energizing. Never treat the user's words as approval, and never answer an approval prompt yourself.
- **One gate for energizing writes.** They pass `ctx.commit`, which journals the intent, after re-reading everything they depend on in the same sequence. Nothing energizing is sent before it.
- **Turning off is never blocked** by a condition that isn't itself a safety problem. `bench_safe` goes past every lease, drain and quarantine, and a combined mode or an unreadable channel never stops a turn-off. A refused turn-off points to `bench_safe`. Its `all_off` result covers only switchable outputs. List fixed outputs such as Trigger Out in `cannot_switch`. Over a network, a stop sends its message again while the adapter or the instrument's own port says that it's in use and took nothing of it, until its time is over. If the output hasn't read off by then, the service timer goes on with the stop until it has. Until then that instrument takes no turn-on and no live change. A stop of such a supply on a serial cable that didn't read off goes on in the same way.
- **Unknown is never reported as off.** What wasn't read is unknown. Off means read as off.
- **Identity before writes.** Nothing is written on a new connection before `*IDN?` matches the bench file and the driver.
  The one exception is a Fluke 45-family meter's single audited Ctrl-C before `*IDN?`.
  An instrument on a network port of its own is identified like one on USB: by make, model and serial number, once on each connection. That holds for one that turns power on, too, since a connection leads to one instrument only.
  An instrument behind a network adapter is identified by the adapter's serial number and the instrument's address, both in the bench file. Beamfind takes the user's word for what sits at that address. The adapter's `*IDN?` must give that serial number, on the same connection. An instrument there that can say who it is gets asked once on each connection, with `*IDN?`, or with `ID?` if its manual has that question in its place. One that turns power on is asked again at the start of each call, since nobody would notice another one in its place. A stop sends its OFF first and asks right after, and what it then reads counts only if the answer fits. A stop also asks one that gave no answer before. Its make and model must fit the driver. Its serial number isn't checked. From one that can't answer, each reply must have the form its driver expects, and no setting goes to it before such a reply has come on that connection. That holds for instruments that turn power on, too: supplies, generators and loads. An HP 3456A that says nothing by itself is asked for the position of its Front/Rear switch first, and an HP 5335A that says nothing within eight seconds for its settings (`PQ`). Neither changes a setting.
  A supply on a serial cable that gives no serial number is known by that cable, as the bench file names it, and by its make and model. Beamfind takes the user's word for what's plugged into the cable, which is for that supply alone. The supply is asked who it is at the start of each call, since nobody would notice another one in its place. A stop sends its OFF first and asks right after, also on a port that was just opened, and what it then reads counts only if the answer fits. So far that holds for the Korad KA family, also for one that gives a serial number.
- **Setup's first contact.** Before an instrument is in the bench file, only four calls may send it anything, and only to the device the call names. `bench_identify` sends to a USBTMC device whose vendor and product IDs a loaded driver claims. `bench_identify_port` sends to the serial port and driver the user approved in Claude Code's prompt for that call, at the line settings and speeds that prompt showed. `bench_identify_network` sends to what answers at the IPv4 address the user approved in that prompt. If the prompt showed a link, that's an adapter, and it then asks or listens at that link, as the instrument's family declares. If it showed none, that's the instrument itself. An approved add may repeat the first for a USB instrument, and never opens a serial port or a network connection. Each sends its family's identity sequence and nothing else, with no connection setup and no recovery:
  - Keithley 2220 and 2230, and the Tektronix scopes: `*IDN?` once, with no clear and no status request.
  - AFG2021 over USB: the link's bounded resync, `*IDN?` once, then the error-list read every connection makes.
  - Fluke 45 family: on one opening of the port, one Ctrl-C at each approved speed in the order shown, with a wait for `=>` after each. `*IDN?` goes only at the first speed that gave `=>`, and nothing at any other speed after it. No `=>` at any speed means close.
  - OWON OEL: `*IDN?`, once more only if a fault message spoiled the reply.
  - HP 34401A on a serial cable: `*IDN?`, once more only if no whole reply came back. No Ctrl-C, and no `SYSTem:REMote` before it.
  - Korad KA3003P, KA3005P and KA6003P, RND 320-KA3005P, and Tenma 72-2535 and 72-2540: `*IDN?` twice, at 9600 baud, since some answer only the first after each power-up, and Beamfind couldn't turn those off after a lost connection. If the first got no answer, once more.
  - Rigol DP800, Rigol DS1000Z, Rigol DHO800, Siglent SDS800X HD, AFG3021B, Keysight 34461A, and any other model from its manual: `*IDN?` once, with no clear and no status request. A new family is added here by name when it's built.
  - HP 3456A, behind a network adapter: `*IDN?` once, to the adapter. Only if that gives a serial number, Beamfind then listens once at the meter's link. The meter is sent no message.
  - HP 5335A, behind a network adapter: the same, and the counter is sent no message either. It's heard only while it measures, so the user connects a signal first.
  - Tektronix 2445B, 2455B, 2465B and 2467B, behind a network adapter: `*IDN?` once, to the adapter. Only if that gives a serial number, `ID?` once to the instrument at the link the prompt showed. No clear and no status request.
  - HP and Agilent 6631B to 6634B, 66332A and 6611C to 6614C, and any other instrument behind a network adapter that answers `*IDN?`: `*IDN?` once, to the adapter. Only if that gives a serial number, `*IDN?` once to the instrument at the link the prompt showed. No clear and no status request.
  - Any instrument on a network port of its own: `*IDN?` once. No clear and no status request.

  A USB device or cable is checked to be the one named before the first byte. An adapter, or an instrument on a network port of its own, shows who it is only by its answer. A USB instrument that doesn't answer isn't asked again until it's replugged or power-cycled. A new driver takes part only once it declares its sequence, and a built-in one is added to this list.
- **Only verified commands.** What is sent is the catalog form's own wire text with its arguments rendered, and a query only once the bench has verified its exact text. After ambiguous I/O, nothing more is sent on that descriptor until it is cleared or reopened.
  Some old instruments send a reading when they're asked to talk, with no command. Beamfind may read one that way, and the audit log says that it only listened. An instrument from before SCPI takes several codes as one message. Then each code is a catalog form's own text with its manual page, and nothing stands between them.
  The one exception is a model whose commands come from its manual, until a bench report has confirmed that model on that firmware. For a model that can't report its firmware, one report confirms it on all of them. Until then:
  - Only commands whose manual page the catalog gives for that model go out, sets included.
  - Without `unconfirmed = true` in its bench-file entry, every call but a turn-off is refused. That line is the user's decision, and setup asks them for it.
  - When Beamfind connects by itself, it sends only `*IDN?` and the queries that read whether each output is on, unless a turn-off is due.
  - No arming grant covers it, only a turn-off may clear its connection after a lost reply, and it shows a standing notice.
  A model that's confirmed over one link shows a notice on another that nobody has tried. Its rules stay those of a confirmed model.
- **The simulator models only what the bench has shown.** Where it must guess, it guesses the stricter way, and the guess goes in `SIM_ASSUMPTIONS`, which says for each behaviour whether the bench has settled it. The simulator of a driver written from its manual models what the manual says instead: each entry cites its page and reads "Not yet settled on the bench" until a bench report settles it.
- **Never weaken the safety oracle, the property test or the mutation check to make a test pass.** If one of them fails, the code is wrong until shown otherwise.

## Hardware and content

- **No test or tool touches real hardware** unless it is an explicit bench tool, such as `tools/probe_2230.py`, run by a person at the bench. Tests use the simulator.
- **The instruments are the user's.** Don't run bench tools, ssh to a lab machine or call Beamfind's tools that write unless the user asks, and follow the bench safety rules in `guide/safety.md` when they do.
- **Paraphrase manuals accurately; never copy their text.** Anything taken from an instrument manual goes in our own words, wherever it lands: code, comments, docstrings, tests and fixtures, the catalog and the docs. Keep the meaning exact (values, units, ranges, conditions) and cite the page. Command syntax, command headers and an instrument's own error-message strings may appear as they are, since the code has to match them, and so may a manual's title in a citation. Where the manual and the bench disagree, say what the bench showed.
- **No personal details or real serial numbers.** Use `1234567` for a 2230's serial in examples and tests.

## Commits

One change per commit. The subject is a short, plain sentence in the imperative, such as "Refuse a cap above the bench limit", with no prefixes or codes. The body says what changed and why, in plain English, wrapped at about 80 columns. Work done with an AI assistant ends with a `Co-Authored-By:` trailer naming it.
