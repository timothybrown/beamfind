# The simulator

**The [demo on the front page](../README.md#try-the-demo) is the quicker way to try Beamfind.** Claude Code starts it for you, with five simulated instruments wired to each other. The steps on this page run the simulator by hand: first with one supply, then with all five instruments.

## Run one supply by hand

It takes about five minutes. You need Linux or macOS, git, [uv](https://docs.astral.sh/uv/) and Claude Code, but no instruments or `sudo`. First check that `claude --version` says 2.1.246 or newer.

**1. Get the code.** `uv sync` downloads Python 3.14 if needed. It worked if it ends without an error.

```sh
git clone https://github.com/timothybrown/beamfind.git
cd beamfind
uv sync
```

**2. Make a bench file.** Paste this whole block, with these example values unchanged.

```sh
mkdir -p /tmp/beamfind-sim
cat > /tmp/beamfind-sim/bench.toml <<'END'
state_dir = "/tmp/beamfind-sim/state"
socket_path = "/tmp/beamfind-sim/mcp.sock"

[units.supply]
driver = "keithley2230"
usb_serial = "1234567"
instrument_serial = "1234567"
wiring_date = 2026-12-22

[units.supply.limits]
CH1 = { volts = 5.5, amps = 0.5 }
CH2 = { volts = 5.5, amps = 0.5 }
CH3 = { volts = 5.5, amps = 0.5 }
"V1+V2" = { volts = 0, amps = 0 }
"I1+I2" = { volts = 0, amps = 0 }

[units.supply.wiring]
CH1 = "simulated 10 ohm load"
CH2 = "nothing"
CH3 = "nothing"
END
```

**3. Start the service.** It keeps this terminal busy. It worked if the last line says `supply is ok`.

```sh
uv run beamfindd --simulate --config /tmp/beamfind-sim/bench.toml
```

**4. Check it,** in a second terminal in the same `beamfind` folder. This should print `supply (keithley2230): health ok` and show every output `off`.

```sh
uv run beamfind --socket /tmp/beamfind-sim/mcp.sock status
```

**5. Connect Claude Code,** from the same folder. In Claude Code, `/mcp` should show `beamfind-sim` as connected.

```sh
claude mcp add beamfind-sim -- uv run --project "$PWD" beamfind-bridge --socket /tmp/beamfind-sim/mcp.sock
claude
```

**6. Ask Claude:** "Use beamfind-sim to read the supply's status." Claude Code asks its ordinary permission, as for any new tool: allow `supply_status`. It worked if Claude says CH1, CH2 and CH3 are off, each set to 1 V and 0.1 A.

**A simulated Rigol DP832 works the same way.** In step 2, keep the two lines at the top and put the tables of [this example](../deploy/examples/supply-rigol.toml) below them. The simulator follows Rigol's manuals, and nobody has compared it with a real supply. Step 4 then names `rigol_dp800`, with its outputs `unknown` until the first reading. In step 6 they are off, each set to 0 V and 3 A.

**7. Remove it.** Leave Claude Code with `/exit`, and press Ctrl-C in the first terminal. In the second:

```sh
claude mcp remove beamfind-sim
rm -r /tmp/beamfind-sim
```

## Run all five instruments

These steps use the same folder and the same name in Claude Code as the supply above, so do its step 7 first.

`beamfindd --simulate` runs every instrument on its simulator. The example bench file selects a three-channel 2230, an MSO2024B on firmware v1.56, an AFG2021, a DMM4020 and an OEL1520 load. Here nothing connects one instrument to another, unlike in the demo. Remove CH3 from the limits and wiring to use the two-channel 2220. Both simulated supplies have a 10 Ω load on CH1 and nothing on the other channels. The simulator runs on macOS and Linux without hardware.

```sh
uv sync
mkdir -p /tmp/beamfind-sim
{ echo 'state_dir = "/tmp/beamfind-sim/state"'; cat deploy/bench.example.toml; } > /tmp/beamfind-sim/bench.toml
uv run beamfindd --simulate --config /tmp/beamfind-sim/bench.toml --socket /tmp/beamfind-sim/run/mcp.sock
```

In another terminal:

```sh
uv run beamfind --socket /tmp/beamfind-sim/run/mcp.sock status
```

The `state_dir` line keeps the simulator's journal and leases away from a real deployment's. Add `--sim-state DIR` to keep the simulated supply's state between runs; without it, each run starts afresh. The scope, generator and meter start afresh. See [the generator simulator](../DEVELOPMENT.md#checking-a-generator-change) for what it models. The simulated meter starts in DC volts with zero inputs and no current lead. The example's wiring text and declared jack do not connect it to the simulated supply. Ctrl-C stops the service. To try it from Claude Code, register the bridge with the same socket. This uses the name `beamfind-sim` again, so remove the first registration if you made one. Put your clone's absolute path in place of `/path/to/beamfind`.

```sh
claude mcp add-json beamfind-sim '{"type": "stdio", "command": "uv", "args": ["run", "--project", "/path/to/beamfind", "beamfind-bridge", "--socket", "/tmp/beamfind-sim/run/mcp.sock"]}'
```

The simulated OEL1520 load has firmware V1.5.0. It starts afresh on each run, with its input off and nothing connected, so it reads 0 V. See [the load simulator](../DEVELOPMENT.md#checking-a-load-change).

**What the simulator is, and isn't.** The supply simulator follows what the real 2230 showed on the bench wherever the bench has spoken, and the programmer manual elsewhere. Where it has to guess, it guesses the stricter way: it never accepts what the supply might refuse. Each behavior it models is listed in [its assumptions](../tests/sim/assumptions/keithley2230.txt), `SIM_ASSUMPTIONS` in the code, with what it assumes and whether the bench has settled it. Its front panel also works in remote mode, unlike the real one, so tests cover the worst case. Its readings are exact, with no noise or settling, though a test can leave voltage on an output that's off.

The supply simulator uses a 2 s save delay. With Output Recall on, it restores every output that was live at any point in the last 2 s before power loss.

## How thoroughly it's tested

Beamfind switches power into real circuits, so the testing is meant to be thorough, and its limits are stated as plainly.

- **Automated tests.** The suite covers the drivers, the catalogs and their parser, the simulators, the workers, leases, arming, the journal, the MCP server, the bridge, the command line and the deploy scripts (run in a fake home directory).
- **A safety property test.** Hypothesis drives a simulated service through the MCP SDK's client. On each layout, the 2220 and the 2230, one state machine gives no approval to energize, one checks that anything the service energizes stays within an arming grant, and one also approves limits raises and checks that they never expand a grant. Each of those six runs draws up to 300 sequences of up to 40 steps. The 2230 grant machine also runs up to 100 sequences with the same step limit, testing the alternate timer behavior where a channel that went live with its timer off starts counting when the timer is turned on. Steps include tool calls, direct commands, front-panel presses, replugs, power cycles with Output Recall drawn on or off, lost replies, canceled calls and clock jumps. After each step an oracle checks the simulator's record for a matching approval journaled in the same step whenever the service turns an output on, changes a live setpoint or loosens a protection. It checks that every setpoint the service writes stays within the bench file's limits. It also checks current `bench_status` readings against the simulator to make sure outputs reported off are off, live outputs the service didn't turn on during this connection are reported as found on or unknown, timer claims match, and channels still unread after a held supply reconnects are reported as unknown. Synthetic records test the oracle itself (`tests/safety_oracle.py`, `tests/test_safety_oracle.py`).
- **The scope property machine.** Hypothesis runs `ScopeBench` with and without USB hangs. It mixes captures, changes at the panel and connection faults. An independent check compares reported captures with the simulator's acquisition history, including when the trigger occurred and whether a trace was reused (`tests/test_scope_property.py`, `tests/scope_oracle.py`).
- **The meter rule** in that machine interleaves short sequences of meter calls with changes to the panel, lead, power and serial link. After each step, `tests/meter_check.py` compares the simulated meter's log with the commands and approvals the service recorded. It checks current path changes, including the [10 A exceptions](meter.md#using-the-meter).
- **End-to-end crash and restart tests.** The service runs as a real process on a simulated 2230 whose state outlives it, with the real bridge and an MCP client. The tests kill the service between an output-on and its readback, in both MCP protocol eras, and on either side of a limits change reaching the bench file. They also restart it with `bench_restart` and drop the client mid-call. After a kill or a dropped client, the journal, the instrument and `bench_status` must tell the same story. After `bench_restart`, the new process must run on the edited bench file and the bridge must reconnect by itself. One more test runs the whole example bench (`tests/e2e/`).
- **Simulators held to the bench.** Each query the supply catalog allows was sent to the bench-checked 2230 by the probe. The simulator answers as the supply did, including in local mode. The supply's `SIM_ASSUMPTIONS` lists 51 behaviors. The bench has settled 19 and 32 are still assumptions. The scope simulator lists 66 behaviors, 26 settled and 40 still assumptions. All three behaviors listed for the USB simulator are assumptions.
- **Mutation checks of the safety steps.** `tools/safety_mutants.py` applies 219 mutations, each in its own copy of the source, and checks that each one is caught. A test judges each guard. A few faults are planted a second time for a property machine to find, which shows that the machines still reach faults and that their checks still notice them. Examples include skipping approval for an output-on, omitting the channel's timer, leaving the master on during a turn-off, clearing the connection after a lost reply with no proof of independent mode or verified off, using an arming grant to turn a timer off, keeping the previous connection's record of which outputs Beamfind turned on, letting a USBTMC clear or status-byte read reach a scope, taking a scope family's own transport, which the guard can't bar, and sending a meter's current path change before its commit. A test fails if a code change leaves a mutant with nothing to break.
- **MSO2024B bench runs (firmware v1.56)** checked acquisition and trigger timing, waveform transfers, setup restore and screenshots. A hung scope stayed stuck after the USBTMC driver was rebound. Reauthorizing the USB device restored communication and kept the settings.
- **DMM4020 bench runs (firmware 2.5 D2.0)** checked serial replies, triggers, both displays and current ranges with the lead in each jack in turn. For example, in DC current the meter accepted range 6 on the 10 A jack and refused it on the mA jack. With a panel menu open, the meter dropped commands without replying.
- **OEL1520 bench runs (firmware V1.5.0)** came in two parts, on a 5 V supply limited to 0.2 A. Test scripts checked the replies, settings, panel lock, automatic shutoff, SHORT with the input off, and what a power cycle keeps. Then Beamfind drove the load, as [Tested setup](#tested-setup) lists, and every step passed. Those runs showed that turning the input on again seldom clears a shutoff, so Beamfind now refuses to. Most results come from one or a few tries.
- **Verified on a real 2230-30-1 running firmware 1.15-1.03:**
  - **The bench probe:** every query the catalog now allows answered; 60 command forms carry a `verified_on_bench` mark, and the server sends no 2230 query without one.
  - **The first approved output-on:** CH1 at 1 V and 0.2 A into a 10 Ω load with a 120 s timer read back 0.999 V and 97.5 mA, and a separate meter agreed. `supply_output_off` verified it off. A denied prompt sent nothing to the supply.
  - **Experiments with someone at the panel** showed which queries answer in local mode. An armed timer counts from when its channel went live. Turning on the master while its channel is disabled leaves the timer stopped. Changing a setpoint, rewriting the delay or toggling the timer off and back on leaves its count running. If its delay is shorter than the time already live, the channel turns off at once. Timer expiry turns its own channel off and keeps its enable. Setpoint writes leave it off. A USB clear left a live output untouched and the supply in remote. The power-up output state depended on Output Recall. Combining channels at the panel turned their caps off and the service put them back.
  - **Taking the panel back,** end to end: Menu during a hold, writes refused, `bench_safe` still turning off, `bench_reclaim`'s prompt, the caps re-checked, and the panel handed back.

**The limits of that evidence:**
- **The human approval prompt is the trust boundary.** The supply tests check for an approval when the server turns on an output. They can't show that a person read the prompt or checked the wiring.
- **The property machines, mutation checks and crash tests use simulators.** They can miss faults where the simulator differs from the instrument. Each set of bench observations above covers one model and firmware combination.
- **Behaviors only assumed so far** include whether turning the master or a channel's enable back on relights a timed-out channel (setpoint writes don't), how the panel's Output key behaves with every channel disabled, and the firmware's exact error codes, which come from the manual.

## Tested setup

- **Lab machine:** Arch Linux, kernel 7.2, Python 3.14 as a uv-managed interpreter that the deploy fetches.
- **Claude Code:** 2.1.358, on a Mac, reaching the lab machine over ssh.
- **Supply** — Keithley 2230-30-1, firmware 1.15-1.03, on a USB 2.0 hub. CH1 and CH2 in series ran at 60 V and up to 1.5 A. At 1.5 A, which is their limit, the voltage sagged after a few seconds. At 1.45 A it held.
- **Scope** — Tektronix MSO2024B, firmware v1.56.
- **Meter** — Tektronix DMM4020, firmware 2.5 D2.0.
- **Generator** — Tektronix AFG2021, firmware 1.1.9. Beamfind drove it remotely, with nobody at the bench: settings, approved and granted turn-ons, live changes, the timer, turn-offs, limits, a triggered burst and a short waveform upload. It has since played an uploaded waveform of 131,072 points. Its power switch stopped CH1 and Trigger Out (0 V), and Beamfind then reported the output as unknown. Switched back on, the generator came up with CH1 off, and Beamfind reconnected by itself, turned it off and read it off. The rest of the panel and a stuck USB link are still untested.
- **Load** — OWON OEL1520, firmware V1.5.0, first on a 5 V supply limited to 0.2 A. Beamfind set it up, turned it on by prompt in all four modes and twice under a grant, and changed its setting while it was on. The timer, `load_input_off`, `bench_safe` and a stop of the service each turned it off. Limits changes, a panel takeover, a pulled cable and the load's power switch were tried too. High current made it shut itself off. Later it drew constant current from 60 V, in steps up to 1.5 A, about 90 W. Nobody has tried a higher current or voltage, a shutoff for voltage or power under Beamfind, or SHORT with the input on.
- **Start-up**, from launching the ssh command to the tool list: about 1 s with the service stopped, 0.3 s with it running.

The test suite runs on macOS and Linux. The service itself is Linux-only. It's meant to run on any Linux with systemd user sessions; the parts that differ between distributions are the groups and lingering (see [Requirements](install.md#requirements)).
