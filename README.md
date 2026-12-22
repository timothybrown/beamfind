<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/beamfind-wordmark-dark.svg">
    <img alt="Beamfind" src="assets/beamfind-wordmark-light.svg" width="360">
  </picture>
</p>

Beamfind lets Claude Code read and drive the bench instruments on your Linux lab machine. You approve a turn-on before Beamfind switches on a supply or generator output. Some [meter settings](#using-the-meter) can pass current or change the circuit without a prompt.

It's an MCP (Model Context Protocol) server. A service on the lab machine owns the instruments, and Claude Code on the same machine reaches it through a small bridge. Claude Code on another computer can reach it over ssh too. Reading an output or setting its voltage while it's off takes an ordinary tool call.

To turn on an output or change a live supply setting, approve the call in Claude Code's permission prompt or grant approval once for a bounded range of values and time. For a [generator](#using-the-generator), the range you approve also lets that session change the live signal within it. Editing the bench with `bench_file_edit`, raising a bench limit or dropping a managed voltage cap always needs a separate approval.

An electronic load makes no voltage, but with its input on it draws current from whatever it's connected to. So [turning on a load's input](#using-the-load) needs your approval too. That approval also lets the session change the load's setting later without asking, as the prompt says.

Version 0.1.0 is a preview. It supports Keithley 2220/2230 power supplies, Tektronix MSO/DPO2000 and 2000B oscilloscopes, the Tektronix AFG2021 generator, and Tektronix DMM4020, Fluke 8808A and Fluke 45 meters.

It also supports OWON OEL15, OEL30 and OEL60 electronic loads.

> [!WARNING]
> **Beamfind is safe to use only with Claude Code.** Its approval prompts depend on Claude Code honoring the `_meta["anthropic/requiresUserInteraction"]` mark on tools that can energize something or loosen protection. Another MCP client may ignore that mark and run those tools with no prompt at all, because the server takes a marked call as one the user approved. Don't connect any other client.

## Read this first

- **This software can turn on power outputs.** An approved call can drive whatever you have connected to a supply or generator.
- **Use hardware protection.** Choose current limits and fuses for the circuit. Check that the load can take the instrument's full output if something goes wrong.
- **You are responsible for what's connected,** for the limits in your bench file, and for every approval you give.
- **Check meter leads before any call.** Never connect both current jacks. Resistance, continuity and diode tests pass current. A current function can open or close the circuit. `bench_safe` skips the meter, which has no output-off tool.
- **Know your instrument's stop action before you turn anything on.** On a Keithley supply, if the display shows **REM** (remote mode, where a computer has control and the panel ignores every key except **Menu**), press **Menu** first to return control to the panel. Then press **Output** once, but only if some channel's display shows readings rather than **OFF**: with the outputs off, every channel's display shows **OFF** (Keithley Series 2200 user manual, p. 16). The key turns every enabled channel on or off together (p. 7), so it toggles: pressed with the outputs off, as after a timer runs out or Beamfind turns them off, it turns every enabled channel on. If you aren't sure what's on, use the power switch, which cuts every output at once.
- **To stop the AFG2021**, press **Cancel** twice if the panel is locked. Press **Channel On/Off** only if CH1 shows on. The key toggles. If you're unsure, switch off the generator (Tektronix *AFG2021 Quick Start User Manual*, 071-2926-00, pp. 23 and 33). **Trigger Out can still drive 3.5 V with CH1 off.**
- **To stop an OWON OEL15, OEL30 or OEL60 load**, look for the lock icon on its screen. If it shows, press **SHIFT**, then **On/Off**, to unlock the panel. Then press **On/Off** once, but only if the screen shows **ON**. That key toggles, and also turns the input on. If no lock icon shows, skip SHIFT: SHIFT then On/Off would lock the panel (OWON *OEL15/30/60 Series User Manual*, V1.0.5, pp. 5 and 17). If you're unsure, disconnect the source. A stop at an unlocked panel [doesn't end a grant](#arming-one-approval-for-a-bounded-envelope). **The input can keep drawing if Beamfind crashes, the lab machine sleeps or the USB link drops.** An [OEL85 stops differently](INSTRUMENTS.md#owon-oel-owon_oel-driver).
- **No warranty.** Beamfind is provided "as is", under the Apache-2.0 license (sections 7 and 8), with no warranty of any kind and no liability for damage to equipment or anything else.

Keep Output Recall off and verify the output state after every power cycle. See the Keithley Series 2200 user manual, p. 20, for the setting.

Beamfind includes the following note in the first result on each supply connection.

> If Output Recall is on (Menu > User Settings), outputs that were on when the supply lost power, or were turned off a second or two before, come back on when it powers up; Beamfind can't read that setting.

## Contents

- [Status](#status)
- [The safety model](#the-safety-model)
- [Bench safety rules](#bench-safety-rules)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Install](#install)
- [The bench file](#the-bench-file)
- [Using it](#using-it)
  - [Using the generator](#using-the-generator)
  - [Using the meter](#using-the-meter)
  - [Using the load](#using-the-load)
- [The simulator](#the-simulator)
- [How thoroughly it's tested](#how-thoroughly-its-tested)
- [Limitations](#limitations)
- [Contributing](#contributing)
- [License, trademarks and acknowledgments](#license-trademarks-and-acknowledgments)
- [Reporting safety issues](#reporting-safety-issues)

For checks and deployment, see [DEVELOPMENT.md](DEVELOPMENT.md). For a new instrument family, see [Writing a driver](DRIVERS.md).

## Status

Beamfind drives power supplies, generators, oscilloscopes and meters. [INSTRUMENTS.md](INSTRUMENTS.md) lists every supported model by class, what has been checked on a bench, and how to report a model that hasn't.

### Tested setup and roadmap

**Tested setup:**
- **Lab machine:** Arch Linux, kernel 7.2, Python 3.14 as a uv-managed interpreter that the deploy fetches.
- **Claude Code:** 2.1.346, on a Mac, reaching the lab machine over ssh.
- **Supply** — Keithley 2230-30-1, firmware 1.15-1.03, on a USB 2.0 hub.
- **Scope** — Tektronix MSO2024B, firmware v1.56.
- **Meter** — Tektronix DMM4020, firmware 2.5 D2.0.
- **Generator** — Tektronix AFG2021, firmware 1.1.9. Beamfind drove it remotely, with nobody at the bench: settings, approved and granted turn-ons, live changes, the timer, turn-offs, limits, a triggered burst and a short waveform upload. It has since played an uploaded waveform of 131,072 points. Its power switch stopped CH1 and Trigger Out (0 V), and Beamfind then reported the output as unknown. Switched back on, the generator came up with CH1 off, and Beamfind reconnected by itself, turned it off and read it off. The rest of the panel and a stuck USB link are still untested.
- **Load** — OWON OEL1520, firmware V1.5.0, on a 5 V supply limited to 0.2 A. Beamfind set it up, turned it on by prompt in all four modes and twice under a grant, and changed its setting while it was on. The timer, `load_input_off`, `bench_safe` and a stop of the service each turned it off. Limits changes, a panel takeover, a pulled cable and the load's power switch were tried too. High current made it shut itself off. That didn't test higher currents or voltages, a shutoff for voltage or power under Beamfind, or SHORT with the input on.
- **Start-up**, from launching the ssh command to the tool list: about 1 s with the service stopped, 0.3 s with it running.

The test suite runs on macOS and Linux. The service itself is Linux-only. It's meant to run on any Linux with systemd user sessions; the parts that differ between distributions are the groups and lingering (see [Requirements](#requirements)).

**Roadmap** (no dates):
- **For 1.0:** drivers for widely used USB and serial supplies, meters, generators and scopes, a shared set of conformance tests and strict type checking.
- **After 1.0:** network instruments, over VXI-11 and plain TCP sockets. VXI-11 also reaches GPIB instruments through a gateway; Beamfind has no GPIB support of its own.

## The safety model

Beamfind is built to prevent accidents: an output that turns on, or changes, without the person at the bench agreeing to it. This section is the core of the project.

### Effect classes

Every tool, and every form of every instrument command, has one effect class. It is declared in the code and never changes at run time.

| Class | Meaning | What happens |
|---|---|---|
| PASSIVE | Reads data. [Connection setup](#protections-the-instrument-enforces-itself) may run first and install requested caps. | Always allowed |
| CONFIGURE | Changes settings or turns outputs off. Includes [generator changes inside an approved envelope](#using-the-generator), meter tests that pass current and the [10 A exceptions](#using-the-meter) | Unmarked |
| ENERGIZE | Changes a meter's current path outside the exceptions, turns an output on, changes a live supply output, sets a new generator envelope or allows a later change by loosening protection or reclaiming an instrument | You approve the call or an [arming grant](#arming-one-approval-for-a-bounded-envelope) in a prompt. Armed calls within the grant run without another prompt. `meter_current_path` always prompts. |
| DESTRUCTIVE | Overwrites or resets something, such as a saved setup slot | Only through a marked tool: you approve every call |
| FORBIDDEN | Calibration, firmware, remote key presses, front-panel lockout and similar | Never sent |

**For an electronic load**, turning its input on and raising its limits are ENERGIZE. Turning it off is CONFIGURE. So is changing its setting while it's on, but only [inside what you approved](#what-a-loads-approval-allows) when you turned it on.

### The trust boundary: Claude Code's approval prompt

Tools whose effect is ENERGIZE or DESTRUCTIVE carry `_meta["anthropic/requiresUserInteraction"]: true`. No other tool does. Eight of the 28 tools are marked with the supply alone. They are `bench_arm`, `bench_file_edit`, `bench_reclaim`, `command_live`, `supply_limits_raise`, `supply_output_on`, `supply_set_live` and `supply_setup_save`. The example bench has 60 tools and 15 marks. The additional marked tools are `meter_current_path`, `afg_output_on`, `afg_set_live`, `afg_limits_raise`, `afg_arb_save`, `load_input_on` and `load_limits_raise`.

For a marked tool, Claude Code's documentation says it:
- shows the permission prompt on every call, even in the `acceptEdits`, `auto` and `bypassPermissions` modes;
- offers no "don't ask again", and allow rules that match the tool don't skip the prompt;
- denies the call in `dontAsk` mode, or in a `-p` run with nobody to answer.

So **the human approval prompt is the trust boundary.** Check the wiring yourself. The prompt shows what Beamfind intends to send. It cannot verify where a lead is connected.

- **Approval never comes from the chat.** Typing "yes" in the conversation approves nothing, and Claude is told not to ask you to.
- **Read the tool name and arguments in the prompt.** For a supply, check the channels, volts, amps and timer. For a generator, check the waveform, voltage range, load, timer and Trigger Out wiring. For a raise, compare the old and new limits, including the generator load or any supply cap. Inputs refuse unknown keys, so what you see is what the server acts on.
- **For a load,** check the mode, `setpoint`, `max_volts`, `max_amps` and timer, and read every line of `notes`. They say what the session may change later without asking you.
- **Before turning on a supply, the server checks again** under the instrument's lock. In the same sequence it checks the instrument's identity, every channel's real setpoints and enables, the combine mode and the limits. If anything differs from what you approved, the call is refused with the values that hold now. You are never shown 5 V and given 25 V.
- **Before turning on a load,** the server reads the input, test program, SHORT, remote sense, earlier shutoffs and source voltage in the same sequence, and refuses the call if any of them rules it out. Once your approval is journaled, it sets the load up and reads each setting back. If one differs, Beamfind doesn't send the turn-on.
- **An intent is journaled before the write.** Every energizing or destructive call writes and syncs an intent record before the command goes out, and its outcome after.

**Other clients.** An MCP client that ignores the mark would run every marked tool without asking. Applications built on the Claude Agent SDK receive these calls in their `canUseTool` callback and can approve them in code; Beamfind relies on such an application showing each one to a person. Use Claude Code.

### Arming: one approval for a bounded envelope

For work that needs many energizing calls, `bench_arm` asks you once for a grant. Choose the instruments, channels and bounds for 1 to 60 minutes. Give maximum volts and amps for a supply or a signed [voltage range at the declared load](#using-the-generator) for a generator. Stay within the bench limits. `bench_arm` is itself a marked tool. Inside the grant, `bench_armed_call` runs an armable energizing tool with no prompt of its own, after the same checks, and refuses anything outside the envelope. At commit, `timer_s` must be at most the number of seconds left on the grant. A grant never covers turning a timer off (`timer_s` `"none"`).

A grant belongs to the session that asked for it and lives only in memory. It ends when it expires, on `bench_safe`, when an instrument it covers reconnects, when a call or a timer finds that one can't be reached or was set aside after a fault, when the session ends, when the service restarts, and when the same session calls `bench_arm` again (unless that call names a load Beamfind hasn't identified yet). Nothing checks an instrument between calls, so if one drops out while something is armed, run `bench_safe`. Lowering supply limits ends any grant that exceeds the new bounds. Tightening generator limits or changing the declared load ends every grant covering that generator. Time asleep counts against every grant. A grant can never authorize `meter_current_path`, `bench_file_edit`, `supply_limits_raise`, `afg_limits_raise`, `afg_arb_save` or a supply turn-on or live change above an output's [high-voltage line](#the-high-voltage-line).

**Turning an output or a load's input off doesn't end a grant.** That's true of the turn-off tools, a timer and a panel key that Beamfind hasn't locked. The session can turn it on again without asking. **Before you touch the wiring, run `bench_safe`,** which ends every grant, check that everything reads off and isolate the circuit from its sources. Taking back a panel that Beamfind had locked also ends any grant on that instrument, once Beamfind notices at its next call.

**A grant on a load** lets the session turn its input on again and again, in any of the four modes. It bounds the shutoff settings, not the current that can flow before the load reacts. In `cv` and `cr`, only the load's own shutoff holds the current down. [Grant repeated turn-ons](#grant-repeated-turn-ons) has the steps. A grant never covers `load_limits_raise`. After [the load shuts itself off](#if-the-load-shuts-itself-off), no grant or prompt turns it on until you switch it off and on. Lowering the load's bench limits ends the grant. Raising its `watts` limit doesn't, and can increase the power that the grant allows.

### Protections the instrument enforces itself

- **Voltage caps are opt-in.** Only `supply_volts_cap = true` asks Beamfind to manage the supply's own maximum programmable voltage (`VOLTage:LIMit`, Keithley *Series 2200 Programming Technical Reference*, p. 2-35). Beamfind writes a cap only on a channel it reads as off. Only an [approved raise](#changing-limits-through-beamfind) can loosen a managed cap.
  - **Supply connection setup tries to install requested caps.** Turn-offs skip cap setup. A later call, even a read such as `supply_status`, can run it and install a cap that lowers an off channel's voltage setpoint. A panel takeover, combined mode, a live or unreadable channel or a failed cap write can leave a requested cap uninstalled.
  - **Before relying on a cap**, check that channel in `supply_status`. Confirm that `vlimit_on` is `true` and `vlimit` is at or below your chosen maximum voltage. An unknown reading confirms nothing.
  - **Before switching the master on**, `supply_output_on` checks every requested cap, installs any it needs and keeps tighter active caps. If it can't verify the requested protection, it refuses to turn on.
- **The supply has a built-in timer.** Each turn-on arms the 2230's own output timer for each channel it turns on, 1 to 60,000 s, and reads it back before the master switch goes on. The direct turn-on prompt shows it. At commit, Beamfind refuses an armed turn-on if `timer_s` exceeds the time left on the grant. The countdown starts when the master turns on, so the timer can run past the grant's expiry. If the service crashes, the connection drops or a session forgets an output, the 2230 turns the output off itself when the timer runs out. `timer_s` `"none"` turns the channels' timers off instead, so they stay on until something turns them off. It's spelled out in the prompt, only a prompt can approve it (never an arming grant), and `bench_status` lists under `no_timer` each output its last reading found on with its timer off.
- **A generator relies on the [service timer](#the-generator-timer).** A crash or dropped connection can leave CH1 on past its deadline. Neither instrument turns off just because Beamfind lost contact.
- **A load enforces its own [shutoff settings](#if-the-load-shuts-itself-off),** which Beamfind sets before each turn-on. The timer is [Beamfind's](#the-loads-timer), and it can miss its deadline.

### Turning off is never blocked

- **`bench_safe` sends turn-off requests to all instruments with controllable outputs at once, without a prompt.** It skips the meter. There is no meter output-off tool, so it cannot break a current path or stop a resistance test. It jumps those instruments' queues, goes past leases, tries to clear stuck instruments and ends arming grants. At its commit check, each worker refuses instrument writes from calls received before the stop. On the lab machine, `beamfind safe` does the same. Check the result for any output still on or unknown. `all_off` is true only when Beamfind has at least one switchable output to check and confirms every switchable output off.
- **`supply_output_off` never asks** and jumps the queue. Naming `V1+V2` or `I1+I2` reaches both members even during a drain or while another session holds the supply. The stop leaves that session's lease in place. On a quarantined supply, Beamfind clears the connection and turns off the whole supply only after verifying its identity. Without a combined name, another session's lease still blocks the call. Both lease and identity refusals point to `bench_safe`. It also checks identity before writing, so check its result.
- **In series or parallel, naming CH1 or CH2 turns off the whole supply**, including CH3 on a 2230. On the bench-tested 2230, sending `CHANNEL:OUTPUT OFF` then `OUTPUT:ENABLE 0` on CH1 stopped a live series pair and took the supply out of series mode. With the outputs already off, only the second command dropped series mode. The supply ignored CH2 selection. Beamfind uses the master switch, whose remote `OUTPUT OFF` kept series mode in the outputs-off test. It does the same when the supply's combine mode can't be read, since the pair may be joined. Naming only CH3 still stops just CH3.
- **`afg_output_off` requests a stop without a prompt** and checks the output switch. If another session holds the generator, use `bench_safe`. Neither call stops Trigger Out. Check `cannot_switch` even when `all_off` is true.
- **`load_input_off` never asks.** It works while you have the panel, and while the service is shutting down. It reads the input back and reports off, on or unknown. If another session holds the load, or Beamfind has set the load aside after a fault, use `bench_safe`.
- **On a supply, off is verified** by state and settled voltage (below 0.1 V). If a channel can't be selected, Beamfind needs the master to read off and the voltage to be below that threshold. In series or parallel, or when the combine mode can't be read, it reads voltages together because CH2 doesn't answer separately on the bench-tested 2230, and then CH1 and CH2 read off only when the master does. Current isn't used to decide: a channel with nothing connected draws none even while it's on.
- **Unknown is never reported as off.** Every switchable output is reported as off, on or unknown, with the readings behind it. A state that wasn't confirmed is unknown. If an instrument reads off and then stops answering before `bench_safe` finishes, `bench_safe` reports its outputs as unknown and `all_off` is false, unless recovery read them off again.

### Sharing the bench: leases and the front panel

- **One sequence at a time per instrument.** Each instrument has its own worker thread and queue, so commands from different calls never interleave.
- **Leases.** A session that writes to an instrument holds it for 3 minutes after its last write. `bench_reserve` holds instruments for 1 to 240 minutes, all or none. While another session holds an instrument, reads, `bench_safe` and stops naming a combined output stay open to everyone. Other writes are refused with who holds the instrument and why. Leases survive a service restart, and end 5 minutes after a session's last connection closes.
- **Remote while held.** If the 2230 starts in local mode, `bench_reserve` and `supply_status` leave it there until the session's first write. Once in remote under a hold, it stays there across reads. The display shows REM and only Menu, the 2230's local key, works. When the last hold ends, the service hands the panel back.
- **Taking the panel back.** On the 2230, pressing Menu while REM is displayed takes the panel back. On the bench-tested 2230, you can reach the combine modes only through Menu, so changing mode at the panel always ends the remote hold. Beamfind notices at the next call. The lease ends, writes are refused, and nothing takes remote mode back until you approve `bench_reclaim`, a marked tool. Turning outputs off still works. The panel may have changed the caps. Neither `bench_reclaim` itself nor a turn-off afterwards verifies them. [Check the cap readings](#protections-the-instrument-enforces-itself) before relying on them.
- **On a load,** even a read [interrupts the panel](#the-loads-panel) and cancels an edit there.

### Identity, journal and crashes

- **Identity before settings.** On a Fluke 45-family meter the only write before the identity query is a single audited Ctrl-C to request a fresh prompt (Fluke 45 *Users Manual*, p. 5-20). On each new connection, `*IDN?` must give a listed maker and model, the bench file's instrument serial, and a firmware version. The model's layout must match the configured channels. A supply replug or detected power cycle invalidates the supply's cached state and arming grants. See [meter power cycles](#using-the-meter) for the meter's behavior. A call that needs no approval can reopen a dead connection once and try again if none of its sends completed. `bench_safe` can also reopen after a send. A call approved by a prompt or an arming grant never reopens.
- **After a lost supply reply,** Beamfind can clear the USB connection if it verified all outputs off in the failed sequence and still had control of the panel. With outputs possibly on, it needs an accepted identity on that connection and an independent-mode reading confirmed in remote mode in that sequence, with no sign of a panel takeover. If it found CH1 and CH2 combined in series or parallel and outputs may be on, it sets the instrument aside. In series or parallel it sets the instrument aside even when every output was verified off, since the supply ignores the off check's CH2 selection there, which Beamfind counts as a possible panel takeover. `bench_safe` can still clear it and turn the outputs off. A clear left live outputs on during the bench checks. Another model or firmware might turn them off, so Beamfind reads the outputs again after an automatic clear.
- **The intent journal and audit log** live in the state directory (`~/.local/state/beamfind/`). `intents.jsonl` records intents and outcomes for limit changes through Beamfind as well as energizing and destructive calls. `audit.jsonl` records commands sent to instruments with their sessions, replies and errors. Session tokens are never written.
- **After a restart** the service reads the journal and the instruments, reports outputs it finds on that it didn't turn on, and reports any intent left without an outcome. Beamfind never repeats a turn-on. It restores pending timers for a [generator](#the-generator-timer) or a [load](#the-loads-timer).

### Direct commands

`command_search` finds a command in the instrument's catalog. `command_query`, `command_set` and `command_live` send one. The catalog decides what can be sent:
- each command form has its effect class, and each tool sends only its own class;
- forms the server manages itself (outputs, caps, the timer) are internal: refused, with the typed tool to use instead;
- one command per call, no `;`, printable ASCII only;
- arguments that bear on safety take only plain decimal numbers in base units, so `MAX`, `UP` or `5kV` can't slip past a limit check;
- a query needs bench verification of its exact text. Meter verification also depends on the identified profile, except for the identity query itself.
- what goes to the instrument is the catalog's own text with the arguments rendered, never the text as typed.

On the AFG2021, direct settings require CH1 to read off. Use `afg_configure` for live changes within the approved range. On the 2230 today, every form that could energize is either refused or sent only by a typed tool, so `command_live` has nothing to send.

### What it doesn't protect against

- **Another MCP client,** as above.
- **An agent with a shell on the lab machine,** or control of your computer. It could open the device nodes itself, edit the bench file or answer the prompt. Beamfind prevents accidents through its own tools; it isn't a security boundary against a determined agent. Keep Claude Code's shell permissions for the lab machine tight, and answer approval prompts yourself.
- **Drivers and the bench file are trusted code and configuration.** A drop-in driver runs with full access to the instruments.
- **Faults in the instrument, the wiring or the load.** That's what fuses, current limits and the stop action are for.
- **Known narrow gaps.** Review found a few timing races and double faults that need a coincidence to matter, such as a lost reply, or a Menu press inside a window of milliseconds to seconds. They're deferred. Use hardware protection, request caps where appropriate and set a timer.

## Bench safety rules

These are the rules the project is developed under. Adapt them to your bench.

- **Know the stop action before you turn anything on.** On a Keithley supply, if the display shows REM, press Menu first to return the panel to local. Then press Output once, but only if some channel's display shows readings rather than OFF; with the outputs off, every channel's display shows OFF. The key toggles, so pressed with the outputs off it turns every enabled channel on. If you aren't sure what's on, use the power switch, which cuts every output at once. With Output Recall on, switching the power back on restores the outputs that were on and any turned off a second or two before the power cut. Keep Output Recall off and check the outputs after power-up (Keithley Series 2200 user manual, pp. 7, 16 and 20).
- **On the AFG2021**, follow the [panel stop instructions](#read-this-first). Treat Trigger Out as live even with CH1 off.
- **Limit the source as well as the load.** More current can flow before [the load shuts itself off](#if-the-load-shuts-itself-off).
- **Keep the load's cable in its USB port.** That port reports no serial number, so Beamfind finds the load by where it's plugged in. It opens whatever has the same USB IDs there and asks who it is. If you move the cable, [change `usb_port`](#load-limits-and-usb-port).
- **Don't leave a battery on the load unattended.** Beamfind doesn't stop a discharge at a low voltage, and [the load's timer](#the-loads-timer) can miss its deadline.
- **Let only Beamfind talk to an instrument while the service holds it.** On the AFG2021, another client's pipelined queries or small read requests can leave the USB link in a state Beamfind's resync can't clear.
- **Leave the panel alone during configuration.** On the AFG2021, as on the 2230, switching a channel on between Beamfind's last off reading and a configure write can let that write change a live output's level.
- **Approve turn-ons yourself, at the bench or within reach of it.** Check the channels, levels and timer in the turn-on prompt. For a generator, check the entire envelope at the declared load. If you approve an arming grant instead, check its channels, limits and duration. Armed calls within those bounds run without another prompt. A grant never covers `meter_current_path`, which always prompts.
- **Never let an agent answer its own approval prompts.** Don't give an agent control of the terminal or desktop where Claude Code runs while it can reach the bench.
- **Choose limits for the wiring and load.** A disconnected supply channel can have a 0 V limit. Use `"none"` only if the channel's full rating is safe for that quantity.
- **Use the [limits tools](#changing-limits-through-beamfind) for changes through Claude.** For a generator, use `afg_limits_lower` or `afg_limits_raise`. For a supply, tighten limits with `supply_limits_lower`. Check the load and the proposed changes before approving `supply_limits_raise`, including any cap it would loosen or remove. Never ask Claude to edit the file or restart the service to change limits.
- **When you rewire,** run `bench_safe` and verify that every output is off. A turn-off alone [doesn't end a grant](#arming-one-approval-for-a-bounded-envelope). Update the wiring, limits, `fixture_revision` and `wiring_date` before using the new setup. [Review the changes with Claude](#changing-the-bench-with-claude) or [edit the file yourself](#editing-the-file-by-hand).
- **Check what's connected before you approve.** Something left on a channel from an earlier job gets powered too. The supply's master switch turns on every enabled channel, and the prompt lists them all.
- **Choose a timer for the job.** To stop CH1 or a load on time, Beamfind's timer needs the service running, the computer awake and USB connected. Approve `"none"` only when you'll be there to turn the output off.
- **Start a stimulus, confirm it's running, then capture or measure.** Never launch them in parallel: a capture can land before the stimulus starts and suggest a fault that isn't there.
- **When something looks wrong, stop first.** Use `bench_safe` from Claude, `beamfind safe` on the lab machine or the stop action at the panel. Both software stops skip the meter and leave Trigger Out live. Check the summary and isolate the circuit from its sources yourself.
- **On the 2230, REM means software has control.** Press Menu to take the panel back; Beamfind then refuses writes until you approve `bench_reclaim`.

## How it works

```mermaid
flowchart LR
    subgraph ws["Another computer (optional)"]
        cc["Claude Code"]
    end
    subgraph lab["Lab machine (Linux)"]
        ccl["Claude Code"]
        bridge["beamfind-bridge"]
        sock["beamfind.socket<br/>(systemd user socket)"]
        daemon["beamfindd"]
        cli["beamfind CLI"]
        cable["USB-serial cable<br/>/dev/ttyUSBn or /dev/ttyACMn"]
        kern["usbtmc kernel driver<br/>/dev/usbtmcN"]
    end
    psu["Keithley 2220/2230"]
    scope["Tektronix MSO/DPO2000(B)"]
    cc -->|"stdio over ssh"| bridge
    ccl -->|"stdio"| bridge
    bridge -->|"Unix socket"| sock
    cli -->|"Unix socket"| sock
    sock --> daemon
    daemon -->|"one worker per instrument"| kern
    kern -->|"USB"| psu
    kern -->|"USB"| scope
    kern -->|"USB"| afg["Tektronix AFG2021"]
    daemon --> cable
    cable -->|"RS-232"| meter["DMM4020 / 8808A / Fluke 45"]
    daemon -->|"its own USB port, /dev/ttyUSBn"| load["OWON OEL load"]
```

- **Claude Code** starts `beamfind-bridge` as a stdio MCP server. On the lab machine itself it runs `~/.local/bin/beamfind-bridge` directly. From another computer it runs it over ssh, as `ssh -T -o BatchMode=yes -o ServerAliveInterval=15 lab-host '~/.local/bin/beamfind-bridge'`. The full path works even where `~/.local/bin` isn't on the `PATH` of a non-interactive ssh command. (Typed into a shell, the quotes stop your own shell expanding `~`; Claude Code runs ssh without a shell, so the server entry needs none.)
- **`beamfind-bridge`** relays newline-delimited JSON-RPC between its standard input and output (ssh's, when Claude Code is remote) and the service's Unix socket, `$XDG_RUNTIME_DIR/beamfind/mcp.sock`. It uses only Python's standard library. If the service restarts, the bridge reconnects with the same session token, so the session keeps its leases (an arming grant ends with the restart) and Claude Code never sees the restart. A call in flight at that moment is answered "may or may not have run: check `bench_status`".
- **`beamfind.socket`** is a systemd user socket (mode 0600, in a 0700 directory). The first connection starts **`beamfindd`**, the service, which then keeps running. With lingering on, it runs with nobody logged in.
- **Inside `beamfindd`:** the MCP server, the tool registry, leases, arming grants, the intent journal and audit log, and one worker thread and queue per instrument. Each worker runs whole sequences through its instrument's driver.
- **The scope, supply and generator drivers** speak SCPI (Standard Commands for Programmable Instruments, the text command language most bench instruments use, such as `VOLT 5` or `MEAS:CURR? CH1`) through the kernel's `usbtmc` driver. The instrument is found by USB vendor and product ID and serial number through sysfs on every open, since device numbers change when devices re-enumerate.
- **The meter driver** finds the cable by its USB IDs and serial on each open, then checks the meter over RS-232. It sends one command per line and reads through the meter's prompt.
- **The load driver** finds the load by its USB IDs and the USB port it's plugged in to. It sends nothing but `*IDN?` until the model and the load's own serial number match.
- **The catalog** for each instrument family (`catalogs/keithley2230.json`, `catalogs/tek_mso2000.json`, `catalogs/tek_afg.json` or `catalogs/fluke45.json`) is written by hand: every command form with its effect class, arguments, ranges and whether the bench verified it. An index of the manual's command headers (header, group and page) beside it lets `command_search` say a command exists even when it isn't in the catalog.
- **Drivers** are Python modules: the built-in ones, drop-in files in `~/.config/beamfind/instruments/` (the `instruments` folder beside the bench file), or packages that declare a `beamfind.instruments` entry point.
- **The `beamfind` command line** on the lab machine talks to the same socket:
  - `beamfind status [--json]`: the bench's status; `beamfind status --idle` says whether it's idle (exit 0 idle, 3 busy, 4 no answer) and names any instrument it couldn't reach.
  - `beamfind safe [--json]` runs `bench_safe`, skipping the meter. It exits 0 only when Beamfind confirms that every switchable output is off. **Success does not mean electrical isolation.** The summary lists the generator's Trigger Out, which keeps pulsing unless the generator is in DC mode.
  - `beamfind log [-n N] [--json]`: the newest audit records.
  - `beamfind restart [--force]`: promote a pending release, or restart the current one, only when the bench is idle.

## Requirements

**Lab machine:**
- Linux with systemd user services. Use the kernel's `usbtmc` module for the supply, scope and generator and a supported USB-serial adapter for the meter.
- For an OWON load, the kernel's `ch341` module, which gives the load's own USB port a `/dev/ttyUSBn` node.
- [uv](https://docs.astral.sh/uv/) on `PATH`. The deploy builds each release on a uv-managed Python 3.14 and downloads it the first time; it never uses the distribution's Python, so a system upgrade can't break an installed release.
- git, a POSIX shell, GNU coreutils (`mv -T`, `realpath -m`), and `flock` from util-linux.
- `sudo`, once, for the udev rule, the group and lingering. The install script itself uses no `sudo`.
- Optional: read access to the kernel log (`journalctl -k`), so USB faults are reported with the kernel's lines about the device. Depending on the distribution that comes with `wheel`, `adm` or `systemd-journal`.

**What differs between distributions:**
- **Groups.** The USBTMC group, `testgear`, is Beamfind's own. The serial port group is usually `uucp` on Arch and `dialout` on Debian, Ubuntu and Fedora.
- **Lingering** (`loginctl enable-linger`), so the service runs while nobody is logged in. Some distributions need `sudo` for it.

**Where Claude Code runs:** Claude Code (tested with 2.1.346), on the lab machine itself or on another computer. From another computer it also needs OpenSSH with key-based login to the lab machine; `BatchMode=yes` means ssh never stops to ask for a password.

**Development:** see [DEVELOPMENT.md](DEVELOPMENT.md).

## Install

Steps 1 to 3 run on the lab machine, as the user the service will run as. Steps 4 to 6 set up the bench with Claude Code, on the lab machine itself or on another computer.

### 1. Clone

```sh
git clone https://github.com/timothybrown/beamfind.git
cd beamfind
```

### 2. Prepare the machine (once, with sudo)

```sh
sudo groupadd --system testgear
sudo usermod -aG testgear "$USER"
sudo install -m 0644 deploy/udev/70-beamfind.rules /etc/udev/rules.d/
sudo loginctl enable-linger "$USER"
```

The rule gives the `/dev/usbtmcN` nodes for the 2220, 2230, Tektronix scopes and AFG2021 generator to group `testgear`, mode 0660. For the Tektronix MSO/DPO2000 scope family it also lets `testgear` write each scope's USB `authorized` file in sysfs. That permission takes effect when a scope is plugged in or the machine boots.

A USBTMC clear hung a busy MSO2024B on the bench, so Beamfind never sends a clear to this family. If a query goes unanswered, Beamfind quarantines the scope and tries once to re-authorize it by writing 0, then 1 after a pause, to `authorized`. The kernel resets the USB link without a power cycle. If recovery fails, power-cycle the scope when prompted. That loses the acquisition.

For a meter, check the group on the cable's node with `ls -l /dev/ttyUSB0` (substitute the actual `ttyUSB` or `ttyACM` node). The service account needs read and write access. If it's your login, use `sudo usermod -aG uucp "$USER"` on Arch or `sudo usermod -aG dialout "$USER"` on Debian, Ubuntu or Fedora, following the actual group. The `testgear` rule doesn't grant serial access.

A load's own USB port gets a `/dev/ttyUSBn` node too, and the service needs the same read and write access to it. Another program, such as `brltty`, must not be using that node.

Then **reboot.** The service runs under your systemd user manager, which picks up a new group only when it restarts: a reboot, or with lingering off, a full logout. The reboot also applies the udev rule. Until then the service can't open the instrument, and says so.

### 3. Install

```sh
sh deploy/install.sh
```

`install.sh`:
- builds a release from the clone's committed `HEAD` in `~/.local/share/beamfind/releases/<commit>/`, with its own `.venv` (`uv sync --frozen --no-dev`), and smoke-tests it;
- points `current` at it on a first install, or `pending` after that;
- installs the systemd user units, the shims `beamfind`, `beamfindd` and `beamfind-bridge` in `~/.local/bin`, and a git hook in the clone for deploying by push (see [DEVELOPMENT.md](DEVELOPMENT.md));
- creates `~/.config/beamfind/bench.toml` with an empty `[units]` table if the file is missing. It leaves an existing file untouched.
- checks the file with `beamfindd --check` and enables `beamfind.socket` only if the check passes.

It writes only under your home directory and in the clone, and needs no `sudo`. The commands it installs are in `~/.local/bin`; if that folder isn't on your `PATH` yet, add it, or open a new login shell.

### 4. Connect Claude Code

**On the lab machine itself,** register the bridge in Claude Code under the name `beamfind`:

```sh
claude mcp add-json --scope user beamfind "{\"type\": \"stdio\", \"command\": \"$HOME/.local/bin/beamfind-bridge\"}"
```

Claude Code starts the bridge without a shell, so the entry needs the full path; the double quotes let your shell fill in `$HOME`. The bridge finds the service's socket through `$XDG_RUNTIME_DIR`, which a normal login session sets. Claude Code's own shell commands then run as a user who can open the instruments directly, so keep its shell permissions tight (see [What it doesn't protect against](#what-it-doesnt-protect-against)).

**From another computer,** over ssh. Define `lab-host` in `~/.ssh/config`:

```
Host lab-host
    HostName lab.example.net
    User you
    IdentityFile ~/.ssh/id_ed25519
```

Check that the service answers over a non-interactive ssh command:

```sh
ssh lab-host '~/.local/bin/beamfind status'
```

Connection sharing (`ControlMaster`) is optional; the start-up times above were measured without it.

Register the server in Claude Code under the name `beamfind`, from a clone of the repository on that computer:

```sh
claude mcp add-json --scope user beamfind - < deploy/claude/mcp-server.json
```

Without a clone, pass the same JSON inline:

```sh
claude mcp add-json --scope user beamfind '{"type": "stdio", "command": "ssh", "args": ["-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=15", "lab-host", "~/.local/bin/beamfind-bridge"]}'
```

### 5. Set up the bench with Claude

Run `/mcp__beamfind__setup` in Claude Code or ask Claude to set up the bench. Have the instruments in front of you. Claude checks the bench file and lists connected USB instruments without sending them commands. Confirm each model and its channels. Give Claude each instrument's own serial from its label or menus, even if it looks like the USB serial. See [supported instruments](INSTRUMENTS.md) if a model is missing.

For a **Tektronix AFG2021**, give Claude the generator's serial and trace both CH1 and Trigger Out. Check the [load and peak limits](#generator-wiring-and-limits) before approving them. Make sure [user lingering](#2-prepare-the-machine-once-with-sudo) is enabled for the service account so the generator timer keeps running after logout.

For a meter, trace the cable yourself. `bench_scan` lists cables under `serial_ports` without opening them. `can_open` reports read and write access. A null value means the node couldn't be inspected. Check [serial permissions](#2-prepare-the-machine-once-with-sudo), then scan again. Have the meter's RS-232 menu and [wiring details](#using-the-meter) handy.

For an **OWON OEL load**, read the model on its front panel first. Beamfind supports only the [nine OEL15, OEL30 and OEL60 models listed](INSTRUMENTS.md#owon-oel-owon_oel-driver). An OEL85 isn't supported yet, so don't add one. Connect a USB-C data cable from the load's front port to the USB port it will stay in. The rear port isn't supported. Give Claude the load's own serial number, and check the [three bench limits](#load-limits-and-usb-port) against the source. Make sure [user lingering](#2-prepare-the-machine-once-with-sudo) is enabled, so the load's timer keeps running after you log out.

Describe what's connected to each channel. For a supply, check the proposed limits against the wiring and load. A requested voltage cap also restricts the front panel. **Read every value in Claude Code's `bench_file_edit` prompt before approving.** An approval in chat doesn't count.

When the bench is idle, Claude calls `bench_restart` to load the changes and checks `bench_status` after reconnecting. Run `/mcp` in each Claude Code session to refresh its tool list. Ask Claude to show the instrument's status and offer the permission settings for its unmarked tools.

To set up by hand instead, adapt [the example](deploy/bench.example.toml) using the [hand-edit steps](#editing-the-file-by-hand). Remove instruments you don't have, replace the serials and wiring and choose safe limits for every supply and generator channel. **The example leaves supply CH2 without a voltage or current limit below its rating** and requests a hardware cap only on CH3. For a 2220 remove CH3 from both tables.

### 6. Choose which unmarked tools to allow

Claude Code would otherwise ask before every Beamfind call. On the lab machine, print the allow rules for your bench file:

```sh
beamfindd --print-permissions
```

Merge its `permissions.allow` list into `~/.claude/settings.json` on the machine where Claude Code runs. It names every unmarked tool, one by one, never a wildcard. The marked tools aren't in it, and would prompt anyway. Tool names follow your instrument names, so regenerate it when you add or rename an instrument or upgrade to get new unmarked tools such as `supply_limits_lower`. `deploy/claude/permissions.json` shows the output for the supply alone. Run the command above for your own bench. Review [live generator changes](#using-the-generator) before allowing `afg_configure` or `afg_trigger`. Review the [meter's effects](#using-the-meter) before allowing `meter_configure` or `command_set` without asking.

Review [what a load's approval allows](#what-a-loads-approval-allows) before allowing `load_configure` without asking.

### Updating

```sh
git pull                 # in your clone on the lab machine
sh deploy/install.sh
beamfind restart
```

`install.sh` builds the new commit beside the running release and leaves it pending. `beamfind restart` switches to it only when the bench is idle. That requires no lease, arming grant or pending timer, no call running and every switchable output it can read confirmed off. After an ordinary panel hand-back, the idle check reads the outputs again. If you took the panel back, the check leaves it alone and treats unconfirmed outputs as unknown. An unknown output on an instrument Beamfind can reach keeps the bench busy.

**An instrument that's switched off or unplugged** doesn't block a restart by itself. `restart`, `beamfind status --idle` and `bench_restart` name it, with why Beamfind couldn't reach it. Any outputs it has are unknown and may be on, so look at the instrument. It blocks the restart if an output there last read on, if Beamfind began to turn one on or change it live and has no reading since, or if a timer is pending. To restart without it, make sure at the instrument that its outputs are off, then use `--force`.

Beamfind notices that an instrument has gone, or is back, only when it next talks to it. This check reads a supply and a load again, but goes by a generator's last reading.

**With a load on the bench,** the idle check reads its input if nobody holds it. `beamfind status --idle` and `bench_restart` do the same. That [interrupts its panel](#the-loads-panel) for under a second. If the load blocks the restart, [follow the line for its state](#if-the-load-doesnt-answer-or-blocks-a-restart).

**`beamfind restart --force` can restart a busy bench.** First finish other calls and run `bench_safe`, which ends every grant. Verify that every output reads off, and check at the panel any instrument Beamfind can't reach. Release every hold and account for each reason the restart was refused. Check the bench again afterwards.

If your installed udev rule lacks the `05e6:2220` line, the AFG2021 line (`0699:0349`), the Tek scope product IDs (vendor `0699`, including `03a4` for the MSO2024B) or their `authorized` rules, reinstall it with the `sudo install` command in [step 2](#2-prepare-the-machine-once-with-sudo). The user installer `sh deploy/install.sh` leaves the system rule alone.

Reboot, or run `sudo udevadm control --reload` and `sudo udevadm trigger` to update the device nodes, then replug the scope. A plain trigger sends a `change` event. The scope's `authorized` permissions need an `add` event.

### What lives where on the lab machine

| Path | What |
|---|---|
| `~/.local/share/beamfind/releases/<commit>/` | Each release, with its own `.venv`; complete once it holds a `COMPLETE` file |
| `~/.local/share/beamfind/current`, `pending` | Links to releases; `deploy.lock` and the hook's copy of `lib.sh` sit beside them |
| `~/.local/share/uv/python/` | The uv-managed Python the releases run on; don't uninstall it |
| `~/.local/bin/beamfind`, `beamfindd`, `beamfind-bridge` | Shims that run `current` |
| `~/.config/systemd/user/beamfind.socket`, `beamfind.service` | The user units |
| `~/.config/beamfind/bench.toml` | The bench file |
| `~/.config/beamfind/instruments/` | Drop-in drivers, if any |
| `~/.local/state/beamfind/` | The journal, audit log, leases, limits record, meter mismatch records and bench-file history |
| `$XDG_RUNTIME_DIR/beamfind/mcp.sock` | The socket |

## The bench file

The service reads `~/.config/beamfind/bench.toml` at start-up. The limits tools update the file and the running service without a restart. You can also [edit it yourself](#editing-the-file-by-hand). Unknown keys are errors.

```toml
# Optional. The default holds the journal, audit log, leases and bench history.
# state_dir = "~/.local/state/beamfind"

[units.supply]
driver = "keithley2230"
usb_serial = "1234567"          # the USB device's serial number
instrument_serial = "1234567"   # the third field of *IDN?
fixture_revision = 1            # your own record of which setup this describes
timer_default_s = 3600          # the output timer the preview proposes, 1 to 60000 s
wiring_date = 2026-12-09        # when you declared the wiring below (required)

[units.supply.limits]
CH1 = { volts = 5.5, amps = 0.5 }
CH2 = { volts = "none", amps = "none" }
CH3 = { volts = 3.6, amps = 0.3, supply_volts_cap = true }
"V1+V2" = { volts = 0, amps = 0 }
"I1+I2" = { volts = 0, amps = 0 }

[units.supply.wiring]
CH1 = "10 Ω load through the DMM's A input; DMM V across the load"
CH2 = "nothing"
CH3 = "nothing"
```

- **Names.** Each instrument takes its name from its table key. Use 2 to 16 lowercase letters and digits, starting with a letter, and not `bench`, `capture`, `command` or `job`. Its tools are named `<instrument>_<tool>`, so the supply's are `supply_status`, `supply_output_on` and so on.
- **Serials.** `usb_serial` is what the USB device reports. `instrument_serial` is the third field of the instrument's `*IDN?` reply. Use `bench_scan` to find the USB serial. The two serials can differ. To find the USB serial for either layout, run `for d in /sys/bus/usb/devices/*; do case "$(cat "$d/idVendor" 2>/dev/null):$(cat "$d/idProduct" 2>/dev/null)" in 05e6:2220|05e6:2230) cat "$d/serial" ;; esac; done`.
- **Meter.** The example's `[units.meter]` uses `driver = "fluke45"`. Take `usb_vid`, `usb_pid` and `usb_serial` from the cable and `instrument_serial` from the meter. Match `baud`, `data_bits`, `parity`, `stop_bits` and `flow_control` to the meter. Set `flow_control = "none"`. A meter takes no output limits or timer.
- **Scope.** The [example bench](deploy/bench.example.toml) adds `[units.scope]` with `driver = "tek_mso2000"`, placeholder serials and a dated wiring table. The scope takes no limits. Before connecting the supply to scope CH2, set safe supply limits and update both wiring tables.
- **Generator.** The example's `[units.afg]` uses `driver = "tek_afg"`. Check [both connections and the declared load](#generator-wiring-and-limits).
- **Load.** The example's `[units.load]` uses `driver = "owon_oel"` and `usb_port` in place of `usb_serial`. See [load limits and USB port](#load-limits-and-usb-port).
- **Supply channels.** List all three channels for a 2230. For a 2220, keep CH1 and CH2 and remove CH3 from both limits and wiring.
- **Combined outputs.** Both layouts require the quoted `V1+V2` and `I1+I2` limits rows. They accept no hardware cap. Use `supply_limits_raise` to raise their limits.
- **Supply high-voltage line.** Each supply row's optional `high_voltage_v` defaults to 30 V. Set it to a number at least zero or to `"none"` for the row's rated voltage. Lower it with `supply_limits_lower` to require [confirmation](#the-high-voltage-line) more often. Raising it or setting it to `"none"` needs approval through `supply_limits_raise`.
- **Supply limits.** Give both `volts` and `amps` for each channel. Each can be a number from zero through the channel's rating or the exact string `"none"`. Beamfind checks setpoints against these limits. The supply's current setpoint is separate from the bench limit on what you can set.
- **Wiring** is your description of each channel's connections, in your own words. `fixture_revision` and `wiring_date` are your record of which setup the limits and wiring describe. For a meter, `current_jack` and `wiring_date` determine whether a saved wiring mismatch still applies. Update all of them, and the limits, whenever you rewire.
- **`socket_path`** (optional, top level) is used only when the service runs without socket activation, as with the simulator.

### Generator wiring and limits

Replace both serials below. Take `usb_serial` from `bench_scan` and `instrument_serial` from the generator's label or menus. Record the actual destination of each output, even if it's disconnected.

```toml
[units.afg]
driver = "tek_afg"
usb_serial = "1234567"
instrument_serial = "7654321"
wiring_date = 2026-12-20

[units.afg.limits]
CH1 = { high = 1, low = -1, load = "high_z" }

[units.afg.wiring]
CH1 = "scope CH1"
TRIGGER_OUT = "scope CH3"
```

**Use `load = "high_z"` unless you've confirmed a 50 Ω termination at the receiving end.** For that termination use `load = 50`. The AFG2021 has a 50 Ω source. The load setting scales the displayed voltage without changing the circuit. Declaring 50 Ω for a high-impedance input can put twice the displayed voltage on it. Connect Trigger Out only to an input that can take 3.5 V.

Set `low` and `high` to the lowest and highest safe peak voltages at the declared load. The table above gives **CH1 −1 V to +1 V at High Z**. The [example bench](deploy/bench.example.toml) uses a narrower range, **CH1 −0.5 V to +1 V at High Z**. Each `"none"` allows that end of the full rated window. With both ends set to `"none"`, that's ±10 V at High Z or ±5 V at 50 Ω (Tektronix *AFG2021 Quick Start User Manual*, 071-2926-00, pp. 21 and 59).

When adding the generator, have Claude pass the driver and limits to `bench_file_read` in `proposed`, then copy its `shown` list into `bench_file_edit` alongside `after`. Check both signs and the load in the prompt. For later changes use the [limits tools](#changing-limits-through-beamfind).

### Load limits and USB port

```toml
[units.load]
driver = "owon_oel"
usb_port = "1-2"                # the USB port the load is plugged in to
usb_vid = "1a86"
usb_pid = "7523"
instrument_serial = "1234567"   # the load's own serial number
baud = 115200
data_bits = 8
parity = "none"
stop_bits = 1
flow_control = "none"
wiring_date = 2026-12-21        # the date you checked the wiring below

[units.load.limits]
INPUT = { volts = 30, amps = 2, watts = 30 }

[units.load.wiring]
INPUT = "supply CH1"
```

**The port.** Copy `usb_path`, `vid` and `pid` from `bench_scan` into `usb_port`, `usb_vid` and `usb_pid`. Use the line settings above. If you move the cable to another USB port, the load reads as not plugged in. The simplest fix is to put it back. To keep the new port, run `bench_scan` to see which one it is and change `usb_port` with `bench_file_edit`. Then call `bench_restart`, which says that it couldn't reach the load at the old port. If the input last read on or a timer is pending, it refuses: check at the load's panel that its input is off, then [force the restart](#updating).

**The limits.** All three are required. Each is a number above 0, or `"none"` for the model's own rating.

- `volts` is the most the source may show at the load's input.
- `amps` is the most the load may draw.
- `watts` is the most power it may take in.

Beamfind refuses to turn the input on beyond these, and never sets the load's shutoff settings above them. The bench limits alone don't change anything on the load. Shutoff settings are rounded down to whole millivolts, milliamps and milliwatts, and each must be at least one step. A `"none"` becomes a number once Beamfind has identified the load. If a number is above the model's rating, Beamfind warns you and won't turn the input on until you lower it with `load_limits_lower`.

### Optional limits and voltage caps

**With `"none"`, only the channel rating bounds that quantity in the bench file.** Here CH2 has no volts or amps limit below 30 V and 1.5 A. `bench_status` and `supply_status` warn which limits are missing and give the ratings. The output-on preview warns too if that channel would go live. A warning alone doesn't block a turn-on.

On CH1, Beamfind enforces 5.5 V and 0.5 A in software. On CH3 it also manages the supply's own voltage cap because `supply_volts_cap = true`. The flag takes a boolean and defaults to `false`. Requesting a cap requires a numeric voltage. This family has no corresponding current cap and rejects `supply_amps_cap`.

Check `supply_status` for the actual cap value (`vlimit`) and whether it's active (`vlimit_on`). An active cap the file doesn't request appears as `found, not managed by Beamfind`. Beamfind leaves it alone and respects it when checking voltage, even with `volts = "none"`.

### Changing the bench with Claude

Ask Claude to compare `bench_status` with `bench_file_read`. The first shows the running bench. The second shows the file as Beamfind last loaded or wrote it, any edits waiting for a restart and whether the file changed on disk.

- **Limits** change live through the [limits tools](#changing-limits-through-beamfind). Finish any pending restart first.
- **Wiring, wiring date, current jack, serial line settings, setup version and default output timer** change through `bench_file_edit`. Check the old and new values in the prompt. Beamfind saves the previous file in `bench-history/`.
- **To remove an instrument**, check that `before` matches its entire entry in `bench_file_read`. Turn off and verify its switchable outputs first. Until the restart, you can still read the instrument and switch those outputs off. Removal reads the outputs once more, so keep the instrument connected and switched on. If you took its panel back, approve `bench_reclaim` first. An instrument that can't be read has to be [removed by hand](#editing-the-file-by-hand), unless Beamfind never controlled it (below). A meter has no outputs. Removing it neither turns it off nor checks it. Its function and the circuit stay as they were. To change the USB serial, cable IDs or driver, or the serial of an instrument that Beamfind has identified, remove the instrument and add it again.
- **To correct an instrument serial that was wrong from the start**, approve a `bench_file_edit` with the old and new `instrument_serial`. To drop the entry instead, approve a removal with `without_reading_outputs: true`. The prompt shows both serials, or that setting. Beamfind goes ahead only if its records show that it never controlled the instrument:
  - The instrument hasn't passed its identity check since the service started.
  - No timer stands for it.
  - The journal can be read whole, with no damaged line.
  - The journal has no energizing operation, even a failed one, under the instrument's name, or its old or new serial. One that recorded no serial counts too, unless the bench file now uses that name for a different instrument.

  The edit doesn't read the outputs, so they could be on. Look at the instrument. If Beamfind refuses and can't read the instrument either, check that its outputs are off and [edit the file by hand](#editing-the-file-by-hand).

Each `bench_file_edit` call needs its own approval. Apply edits with `bench_restart` once every switchable output is confirmed off, all reservations and arming grants have ended, and no other tool is running. An instrument that Beamfind can't reach [has a rule of its own](#updating). Claude can release its own reservations with `bench_release`. Check the result and refresh the tools as in [setup](#5-set-up-the-bench-with-claude). If the file changed by hand, Claude should report that to you and leave the restart to you.

### Changing limits through Beamfind

**Generator.** Use `afg_limits_lower` to reduce `high` or increase `low`. Give just the changed bounds. Unless CH1 reads off, its peaks must fit the new range. Widening the range or changing the load counts as a raise. CH1 must read off for a load change. Tightening the limits or changing the load ends grants covering this generator.

If you change the load and tighten either endpoint, split this mixed change into two calls. Use `afg_limits_lower` for the tighter bounds and `afg_limits_raise` for the load, in either order. Choose an order that keeps the intermediate limits valid. For the raise alone, give `afg_status` the proposed `after` table. Copy its `change` line into `afg_limits_raise` with complete, current `before` and proposed `after` tables. Every raise prompts.

**Supply.** Start with the channel's `limits` in `bench_status` or `supply_status`. The tools keep file comments and save the previous file in `bench-history/` in the state directory. Split changes that tighten one field and loosen another into two calls.

**Load.** Use `load_limits_lower` for the fields to tighten, for example `load_limits_lower(limits={"INPUT": {"amps": 1}})`. It needs no approval. The input must read off, or read on with all three shutoff settings already inside the new limits. Use `load_limits_raise` to increase a number or change it to `"none"`. Give `load_status` the proposed `after` table and copy its `change` line, with complete `before` and `after` tables. Every raise prompts. Neither tool changes the load: its shutoff settings change at the next `load_input_on`.

**Lower without a safety prompt.** Give `supply_limits_lower` just the fields to change. Reduce a number, replace `"none"` with a number or request a voltage cap. For example, with CH1 set to 5 V and 0.2 A or less, you can tighten the example's limits and request a cap in one call.

```text
supply_limits_lower(limits={"CH1": {"volts": 5.0, "amps": 0.2, "supply_volts_cap": true}})
```

Beamfind checks the output state and both setpoints when you change volts, amps or the cap on a physical channel. Changes to combined rows or `high_voltage_v` alone write nothing to the supply. If a setpoint is too high, turn the channel off and lower the setpoint with `supply_configure` first. On an off channel, Beamfind tries to install the requested cap as part of the lower. On a live channel whose setpoints fit, the software limits can take effect immediately. Once the channel reads off, connection setup or a later output-on can install the cap. Check the result's notices and verify the cap in `supply_status`. A call can fail after the file has changed, so check the limits too if you get an error.

**Raise only with your approval.** Use `supply_limits_raise` to increase a number, change it to `"none"` or drop a managed cap. Claude Code asks every time, even with an arming grant. Compare the complete `before` and `after` values for all rows, including `volts`, `amps`, `high_voltage_v` and, for physical channels, `supply_volts_cap`. The old values must match the limits in force. To change `volts` to `"none"` on a managed channel, include `supply_volts_cap` set to `false` in `after`.

A raise writes nothing to a live channel's cap. On an off channel it may raise or remove a managed cap only if the active cap is at or above the old voltage limit, whoever set it. Beamfind keeps and reports a tighter one. For example, if the old limit is 5 V, a 5 V cap can move up with an approved raise, but a 4 V cap stays.

**While CH1 and CH2 are paired**, a lower or raise that changes a physical channel's volts, amps or cap leaves the member caps alone. Check `bench_status` for each managed member's pending target and the reason it has to wait. Beamfind can verify the member caps only once the mode reads `NONE` (independent).

**Clearing a cap left by 0.1.0.** Check the load, turn the channel off and verify it. If the file no longer requests the cap, you can clear it at the panel under **Max Volt Set**. Or use `supply_limits_lower` to set the voltage limit to the existing cap's value and `supply_volts_cap` to `true`, then approve `supply_limits_raise` with `supply_volts_cap` set to `false`. Use this route only when the first step doesn't raise the voltage limit and the setpoints fit.

### Editing the file by hand

You can still edit the file yourself. Avoid saving while a limits tool or `bench_file_edit` is writing. A save in the instant between the final file check and replacement can be lost. If the file's contents (even a comment) or resolved path differ from what Beamfind loaded or last wrote, it refuses tool edits. The running service keeps its current limits. Claude should report the conflict to you. Handle any edits and the restart yourself, even when a tool error gives the commands. Run `beamfindd --check` to check the file, drivers and catalogs without opening a device or writing anything. Review the tool count and warnings about limits set to `"none"` even if the check succeeds. Then run `beamfind restart` when the bench is idle.

At start-up Beamfind compares the loaded limits with its record in `limits-written.json` in the state directory. The first run establishes a baseline. For a looser field, including a dropped cap request, look for a **raised by hand** notice with the old and new values in `bench_status`. It stays until Beamfind next changes that instrument's limits. Raising a number or deleting a cap request by hand doesn't loosen an active cap on the supply.

## Using it

The example bench includes [twelve tools for the generator](#using-the-generator), [nine for the scope](#using-the-scope), [four for the meter](#using-the-meter) and [seven for the load](#using-the-load). The table below lists the 28 tools available with the supply alone. The three `capture_` tools read saved captures even when no scope is configured.

| Tool | Effect | What it does |
|---|---|---|
| `bench_status` | PASSIVE | Instruments, limits, notices, cached outputs, leases, grants and unfinished operations, even while an instrument is busy. After an ordinary hand-back, `panel_handed_back_since_read` is true and outputs show only the last readings at `observed_at`. During a takeover every output shows unknown. Use the instrument's status tool for fresh readings. |
| `bench_scan` | PASSIVE | List the USB instruments connected to the lab machine without sending them anything. Lists USBTMC instruments and USB-serial cables separately. |
| `bench_file_read` | PASSIVE | Show the instruments and settings in the bench file as Beamfind last loaded or wrote it. |
| `bench_file_edit` | ENERGIZE, marked | Add, change or remove an instrument in the bench file for the next restart. |
| `bench_restart` | CONFIGURE | Restart Beamfind to load the new instrument list and settings. The bench must be idle. Names each instrument it couldn't reach. |
| `bench_log` | PASSIVE | The newest audit records |
| `bench_reserve` | CONFIGURE | Hold instruments for this session, 1 to 240 minutes |
| `bench_release` | CONFIGURE | Give them back, and hand the panel back |
| `bench_safe` | CONFIGURE | Request a stop on switchable outputs without asking. Skips the meter |
| `bench_reclaim` | ENERGIZE, marked | End a takeover after you pressed an instrument's local key |
| `bench_arm` | ENERGIZE, marked | Grant an envelope of values for 1 to 60 minutes |
| `bench_armed_call` | CONFIGURE | Run an energizing tool inside this session's grant |
| `capture_list` | PASSIVE | List up to 50 saved scope captures, newest first |
| `capture_info` | PASSIVE | Read a saved capture's metadata, voltage statistics and preview for each analog channel, and its digital lines' statistics, first 16 changes and file paths |
| `capture_window` | PASSIVE | Read samples over a time range relative to the trigger, with minima and maxima for longer windows, or the changes on digital lines |
| `command_search` | PASSIVE | Find a command in the instrument's catalog and index |
| `command_query` | PASSIVE | Send a verified query |
| `command_set` | CONFIGURE | Send an ordinary setting. Meter tests can pass current |
| `command_live` | ENERGIZE, marked | Send an energizing setting (none on the 2230 yet) |
| `supply_status` | PASSIVE | Master output, combine mode, and each channel's setpoints, enable, live state, measured volts and amps, cap and timer |
| `supply_limits_lower` | CONFIGURE | Tighten bench limits or request a voltage cap |
| `supply_limits_raise` | ENERGIZE, marked | Raise or remove bench limits or drop a managed cap, with approval on every call |
| `supply_configure` | CONFIGURE | Change setpoints and enables of channels that are off, or enter or leave series or parallel mode |
| `supply_output_off` | CONFIGURE | Turn off and verify named channels, or the whole supply if no list is given, a series or parallel pair is targeted, or the combine mode can't be read |
| `supply_preview_output_on` | PASSIVE | What `supply_output_on` needs: the channels that will go live, their setpoints, a proposed timer and any required high-voltage text |
| `supply_output_on` | ENERGIZE, marked | Turn channels on, each with its dead-man timer armed (or, approved in the prompt, none) |
| `supply_set_live` | ENERGIZE, marked | Change a live channel's voltage setpoint or current limit, and its timer |
| `supply_setup_save` | DESTRUCTIVE, marked | Save the settings in setup slot 1 to 30 |

### Using the generator

The AFG2021 has one switchable output, CH1 (Tektronix *AFG2021 Quick Start User Manual*, 071-2926-00, p. 1). **Treat Trigger Out as live** even when CH1 reads off or `bench_safe` reports `all_off`. It can drive 0 to 3.5 V. Pulses stop in DC mode. Beamfind lists it under `fixed_outputs` in `afg_status` and `cannot_switch` after a stop.

#### Set up a signal and turn it on

For a generator named `afg`, try a 1 kHz sine wave only after checking the [wiring and load](#generator-wiring-and-limits). Reserve the generator for the job, read `afg_status` and verify CH1 is off. Beamfind releases a panel lock it finds on connection. The panel stays usable during USB control, so leave it alone while Beamfind works.

```text
afg_configure(channel="CH1", shape="sine", frequency=1000, amplitude=0.5, offset=0)
afg_preview_output_on(channels=["CH1"], timer_s=120)
```

1. Check the settings read back, including any changes to other settings. Use internal modulation sources and leave the external add input off. While CH1 is off, the generator can accept levels outside the bench limits. Check the levels before using the panel to switch on. Beamfind checks them before turning on. It reports the generator's own limits but leaves them alone.
2. Read the preview's `expect` and `notes` inside `arguments`. If `arguments` is null, follow `blocked` and preview again. For example, `afg_configure()` restores the declared load and Vpp display without changing the signal.
3. Check the **envelope** and timer. The envelope is the voltage range you allow at the declared load, including both endpoints. It must contain the signal's peaks and fit within the bench limits. The preview adds 10% of the larger absolute peak on each side, at least 50 mV, subject to the limits and any applicable grant. With the example bench and no grant, the peaks are ±0.25 V and the proposed range is **CH1 −0.3 V to +0.3 V at High Z**. You can request a different `envelope` in the preview.
4. Have Claude pass the returned `arguments` unchanged to `afg_output_on`. Check the entire range in the permission prompt. Beamfind rechecks the signal and approval text before switching on. Confirm CH1 reads on before measuring.
5. When finished, use `afg_output_off()`, verify CH1 reads off and release the reservation. If a stop fails, use `bench_safe` or [stop at the panel](#read-this-first).

Beamfind calculates settled peaks from the offset plus and minus half the peak-to-peak amplitude. For DC both peaks equal the offset. Check the actual voltage where it matters. **The envelope does not bound switching transients.** A peak can land a few millivolts past a limit (about 1 mV, or 8 mV at 10 Vpp and above), because the display rounds.

#### Change a live signal

After a confirmed turn-on, `afg_status` shows your session's approved range as `cover`. **Within that range, levels, frequency, shape and modulation can change without another safety prompt.** For example, use `afg_configure(frequency=2000)` or fire a burst or sweep with `afg_trigger`. For these unmarked live changes, Beamfind checks the starting signal, each intermediate setting and the final signal against both the approved envelope and the current limits using the rounding rule above. Beamfind checks the readback after each setting. Neither tool extends the timer.

Cover ends when Beamfind reads CH1 as off or unknown or a read of it fails, starts its turn-off sequence for CH1 or runs `bench_safe`. It also ends at the timer deadline, when the grant that authorized it ends, when the instrument reconnects, when an identity check fails (a limits raise's included) or when the service restarts. Cover from a prompt belongs to your session's token and lasts across the session's reconnects: if the same token reconnects after a goodbye or a grace expiry, the cover still holds. It never reaches past the approved range. A pending timer can still turn CH1 off after cover ends.

If you switch CH1 off and back on at the panel between readings, Beamfind misses the interruption and cover stays in place. A turn-off request refused before the sequence starts also leaves cover in place. Panel changes can take the signal outside the approved range even while cover exists.

If CH1 is already on without cover, or you need a different range, use `afg_preview_set_live(change={"amplitude": 0.8}, timer_s=120)` with the settings you want. Check `before`, the change, envelope and notes. Copy the returned `arguments` into `afg_set_live`. This marked call never switches CH1 on. Success replaces the cover and timer. After each step, the signal must fit both the bench limits and the range spanning the starting peaks and the new approved range. An armed call must also keep each step within its grant. The same [rounding rule](#set-up-a-signal-and-turn-it-on) applies. If no safe order of writes fits, turn CH1 off, configure it and preview a new turn-on.

#### Grant a range for repeated calls

Pass a range such as `grant={"CH1": {"low": -0.5, "high": 1}}` to either preview. For `bench_arm`, put that range under `afg` in `envelope` and copy `grant_notes` into `notes`. Check the signed range, load, Trigger Out and timer warning before approving. Preview again under the grant. Use `bench_armed_call` with `afg_output_on` or `afg_set_live` and the preview's arguments. The entire envelope must fit the grant. The timer must fit the time left. Under an active grant the preview sets aside 30 seconds for the intervening calls.

#### The generator timer

**Beamfind runs this timer in software.** For `afg_output_on` or `afg_set_live`, choose `timer_s` from 1 to 60,000 seconds. The countdown starts just before Beamfind commits the call, so the time left after the write can be shorter. The preview normally suggests 600 seconds. Only a direct prompt can approve `"none"`, which leaves you responsible for turning CH1 off. Check the deadline and time left in `afg_status`.

Sleep counts toward the deadline, but Beamfind cannot switch off CH1 while the lab machine sleeps, the service is stopped or the USB link is lost. **CH1 can stay on past the deadline.** Beamfind tries an overdue stop when it can run again. If it cannot confirm off, it retries after 10 seconds or on reconnection. After a restart it reconstructs pending timers from the journal and saved turn-off records using the recorded wall-clock deadlines. A clock change can affect the restored time. Check for notices if those records could not be read. If the timer itself stops unexpectedly, a notice says so, and Beamfind refuses every turn-on and `afg_set_live`, even with `"none"`, until `bench_restart`. `afg_output_off` and `bench_safe` still work.

Changing settings at the panel, even switching CH1 off and back on, leaves the timer pending. Reading off alone doesn't cancel it. Beamfind must send a turn-off and read back off. A successful new turn-on or `afg_set_live` replaces the previous timer. If the outcome is uncertain, the earliest pending deadline applies.

#### Use an arbitrary waveform

First turn off any channel that might play edit memory, including through modulation. Use `afg_arb_load` to replace edit memory with one cycle of 2 to 131,072 integer samples from 0 to 16,382. Select it with `afg_configure(shape="edit")`. To save a copy, approve `afg_arb_save` for an unlocked slot from `user1` through `user4` that no channel or active modulator has selected. This overwrites the slot (Tektronix *AFG2021 Programmer Manual*, 077-0587-01, pp. 2-89 to 2-92 and 4-2 to 4-4).

### Using the meter

**Check the wiring first.** Isolate the circuit before moving leads. Connect voltage leads across the load and the current input in series. Never place a current input across a source. Never wire both current jacks. Use only the USB-serial cable on the DB-9. Check the meter's ratings, fuses and the effect of opening or closing the circuit. Isolate and discharge the circuit before resistance, continuity or diode tests. These settings pass measuring current without needing marked approval.

In `[units.meter]` record the jack actually wired as `current_jack = "10A"`, `"mA"` or `"none"`. Set `wiring_date` to the date you checked it. Describe the voltage leads, current path and DB-9 connection in `[units.meter.wiring]` under `volts`, `current` and `connector`, including unused inputs. Check the [example](deploy/bench.example.toml) against your own setup.

**`bench_safe` and `beamfind safe` skip the meter.** They request a stop on switchable outputs on other instruments. The meter has no output-off tool. A stop doesn't disconnect its leads, change its function or stop the test current.

| Tool | Effect | What to check |
|---|---|---|
| `meter_status` | PASSIVE | Identity, profile, panel state, both displays, declared jack, last probe and any mismatch. The last reading is saved. This call takes no new sample. |
| `meter_read` | PASSIVE | Readings, validity, time, possible age and any reason the series ended early |
| `meter_configure` | CONFIGURE | At most one function change, then wire mode, any `DBCLR`, range or autorange, rate, the remaining modifiers and trigger. Compare `sent`, `stopped` and the settings read back. |
| `meter_current_path` | ENERGIZE, marked | A change that can open or close the circuit. Each call needs approval, even under a grant. |

`meter_configure` sends `DBCLR` for `db="off"` or to switch between dB and dB power. `meter_current_path` sends it for `clear="db"`. It also clears REL and MIN MAX (DMM4020 manual, p. 4-19, Fluke 45 *Users Manual*, p. 5-23). If either held the range fixed, the simulator restores autorange. Check the range on the meter even if the call stopped early.

#### Take a reading

For a meter named `meter`, ask Claude to call `meter_status`. If both displays are out of current and the leads are set up for voltage, try `meter_configure` with `{"function":"VDC","autorange":true}`. Check the settings, then use `meter_read` with `{}` for one fresh reading, or `{"mode":"burst","count":10,"timeout_s":20}` for ten samples and per-display statistics.

- `fresh` requests a measurement. `latest` reads the display, which may be arbitrarily old in trigger types 2 to 5. Types 4 and 5 allow only `latest`. Set type 1, 2 or 3 to request new readings. Hold or MIN MAX can keep an old value even on a fresh request. Check `may_be_arbitrarily_old` and `validity`. `read_at` records when Beamfind received the reply. For `no_data`, it marks when the read attempt ended or Beamfind skipped the sample.
- `settled` looks for three successive primary readings within three counts on one range. A range change restarts that window. Both `settled` and `burst` have a 60 s call budget. A timeout, change of settings or error can cut a series short. Check `partial`, `reason` and the sample count.
- Unknown settings can appear as null. For resistance, the wire mode is only the last mode Beamfind sent. A previous probe tells you where the lead appeared to be at that time.

#### Review a current path change

Entering current on either display can close a circuit. Leaving can open it. A primary function change can also clear the secondary. For `meter_current_path`, compare `expect` with both display functions (`off` for an unused secondary). Verify `profile`, the declared `jack` and `wiring_mismatch` against status and the physical leads. Check `current_path` for `enters`, `leaves`, `changes function`, `changes range` or `changes rate`. Adding or clearing one current function counts even if another stays on.

**The DMM4020 profile has two 10 A exceptions** for DC and AC current. They also apply to the 8808A on that profile. Entering or leaving combined AC+DC current always needs approval.

1. **Unmarked entry** through `meter_configure` needs `10A` declared and no recorded or unreadable mismatch. The primary can start measuring current **before the probe**. A wrong declaration can switch the mA circuit. Secondary entry also needs a primary measuring DC or AC current and a probe confirming 10 A **before the change**.
2. Leaving current without approval needs a successful probe **before** the change, even when clearing the secondary. A successful probe suffices for leaving alone, regardless of the declaration or a past mismatch. If a step both leaves and enters current, both rules apply.

**Marked entry** through `meter_current_path` needs your approval in the prompt and can proceed without a probe. On this profile, it probes only after the meter accepts a change to DC or AC current on the primary with `10A` declared. It never probes for secondary entry.

The probe needs a primary DC or AC current function in the same call, with REL and MIN MAX off. It tries a range available only on the 10 A jack, reads the range and function, and attempts to restore the previous range or autorange. `command_set` never probes. Range and rate changes on this profile are ordinary settings even in current. Switching mA ranges briefly broke the circuit on the bench (about 4 ms).

Stop and check the leads on a mismatch or inconclusive probe. A confirmed mismatch against `10A` blocks further unmarked entry. An approved entry with `wiring_mismatch: true` can continue after a confirmed mismatch. Beamfind tries to save mismatches for the meter's name, serial, jack and wiring date. An unreadable record counts as a mismatch. Beamfind tries to copy it aside and replace it. If saving a new mismatch fails, the record may last only until restart. After checking the wiring, approve a `bench_file_edit` that changes `current_jack` or `wiring_date`, then run `bench_restart` when idle. A saved record for a different jack or date no longer applies. If Beamfind couldn't replace an unreadable file, it still counts as a mismatch on restart.

**The Fluke 45 profile has no 10 A exceptions.** Autorange can switch current inputs and some range codes depend on rate (Fluke 45 *Users Manual*, pp. 2-5 and 5-25). With current on either display, changing the range or rate needs approval. The marked tool accepts a function, a clear, a range code, autorange on or a rate. A function can include a rate and a primary function can also include a range or autorange.

With current on, no tool sends `FIXED`, `REL`, `RELSET`, `MIN`, `MAX`, `MINSET`, `MAXSET`, `DB` or `DBPOWER` on this profile. Use the meter's panel or leave current measurement with `meter_current_path` before applying the setting. The marked tool can clear the secondary, REL, MIN MAX or dB. `SET` appears as a suffix. There is no standalone `SET` command. `MNMX` and `MNMXSET` are unavailable on this profile even after clearing current. Use the panel, or leave current and use the supported MIN and MAX commands (Fluke 45 *Users Manual*, pp. 5-23 to 5-25).

#### Panel access and power cycles

**Never recall a stored setup at the panel during a Beamfind call.** A recall just before a setting can change the current path after Beamfind checked it. Prefer `bench_release` to hand the panel back. On the DMM4020 we tested, only SHIFT and the S keys worked in remote. S1 showed the key icon with the panel still locked, then SHIFT restored local control. S1 may recall setup 1, which can open or close the circuit. For example, recalling a voltage setup while measuring current can open the circuit. Before pressing S1, check the setup stored in slot 1 against the present wiring or make the circuit safe first. On a physical Fluke 45 use SHIFT (LOCAL) in remote (p. 5-29).

After a power cycle or a change of emulation mode, recheck the leads and `meter_status`. A physical Fluke 45 can load a stored power-up configuration (pp. 3-19 to 3-20). When Beamfind sees the power-on flag it invalidates the identity and remembered settings. It checks identity again before proceeding. An approved change encountering that flag at the start needs a new call. If the meter was held in remote, Beamfind treats this as a panel takeover. Reads remain available and further settings need approval of `bench_reclaim` first.

Turn off print-only mode and close the meter's menus. Beamfind sends `PRINT 0` during link setup on the DMM4020 profile. The Fluke 45 profile lacks that command. Beamfind listens for one second and can miss intermittent output. Disable printing at the panel (Fluke 45 *Users Manual*, p. 5-3). If the line settings are wrong, compare `bench_file_read` with the RS-232 menu and correct just the changed fields through `bench_file_edit`, then `bench_restart` when idle.

### Using the load

These tools drive the four constant modes of an OWON OEL15, OEL30 or OEL60. [INSTRUMENTS.md](INSTRUMENTS.md#owon-oel-owon_oel-driver) lists the models and what isn't supported.

- The **setting** (`setpoint`) is what the load aims for. A weak source may not reach it.
- A **shutoff setting** (`max_volts`, `max_amps` and a power limit) is what makes the load turn itself off.
- The **bench limit** is the most Beamfind lets you approve.

| Tool | Effect | What it does |
|---|---|---|
| `load_status` | PASSIVE | Read the input, mode, settings, measurements, shutoff settings (`levels`) and earlier shutoffs (`trip_flags`), timer and this session's approval (`cover`). |
| `load_configure` | CONFIGURE | With the input off, change the mode, the setting or both. With it on, change only the setting, inside what you approved. |
| `load_preview_input_on` | PASSIVE | Prepare the exact arguments for `load_input_on`, or say what blocks it |
| `load_input_on` | ENERGIZE, marked | Set the load up and turn its input on, within the limits you approve |
| `load_input_off` | CONFIGURE | Turn the input off and read it back |
| `load_limits_lower` | CONFIGURE | Tighten the volts, amps or watts bench limit |
| `load_limits_raise` | ENERGIZE, marked | Loosen a bench limit. Each call needs your approval, even under a grant. |

In `load_status`, a null reading wasn't read. A null `cover` means this session has no approval in force, and a null `timer` means Beamfind knows of no pending timer. **Off means the load reports its input off.** The source can still put voltage on the terminals.

#### Turn the load on

1. With the source off, wire the load to it and check the polarity. Take off any other load. Set a current limit on the source.
2. Switch the load on and call `load_status`. Check that `input`, `short` and `remote_sense` read off and `test_program` reads `normal`. Find out why if one reads unknown or a shutoff setting reads 0. A new load usually warns that its shutoff settings are above your bench limits. That's expected: the next `load_input_on` sets them.
3. Turn the source on. The preview reads its voltage to propose shutoff settings.
4. Ask for a preview. This one is for 0.1 A from a 5 V supply.

   ```text
   load_preview_input_on(mode="cc", setpoint=0.1, timer_s=600)
   ```

   `setpoint` is in amps for constant current (`cc`), volts for constant voltage (`cv`), ohms for constant resistance (`cr`) and watts for constant power (`cp`). If `arguments` is null, follow `blocked` and preview again.
5. Have Claude pass the returned `arguments` unchanged to `load_input_on`. With the example bench's limits, the prompt shows this:

   ```json
   {
     "mode": "cc",
     "setpoint": 0.1,
     "max_volts": 5.5,
     "max_amps": 0.11,
     "timer_s": 600.0,
     "notes": [
       "Turn on the load with a 0.1 A target.",
       "With the input on, this session may set up to 0.109 A without asking.",
       "The load itself should shut off at 0.11 A or 5.5 V, or above 0.605 W.",
       "Shutoff can take about half a second.",
       "Current can go higher before then, so limit it at the source.",
       "Beamfind tries to turn the input off after 600 s, including setup.",
       "The input can stay on if Beamfind fails, the computer sleeps or USB disconnects."
     ]
   }
   ```

   Check that `max_volts` and `max_amps` are safe for the source and the wiring, and read every note.
6. About a second later, call `load_status`. The load can shut off just after `load_input_on` returns.
7. When you've finished, call `load_input_off` and check that it reads off. Then turn the source off and release the load.

**If a turn-on fails partway or the input reads unknown, treat it as on.** Beamfind doesn't undo it at once. Don't wait for a timer. Call `load_input_off` now, or `bench_safe` if that's refused. If you still can't confirm off, [stop it at the panel](#read-this-first) or disconnect the source.

**Turning the source off doesn't turn the load off.** The input stays on, and draws again as soon as the source comes back.

**Preview with the source on.** Below 0.5 V, a `max_volts` you leave out becomes the highest allowed. So does `max_amps` in `cv`, `cr` and `cp` above 0 W. A grant can lower either. The preview's own notes say so. The prompt doesn't. If you give `max_volts` yourself, make it at least 1 mV above what the source reads.

**If you give `max_amps` yourself, leave at least 10% above the current you expect.** The preview warns you when it's closer, or when a bench limit or a grant holds it closer, since the load may shut itself off while its current rises. The OEL1520 we tested did that at 0.101 A for a 0.1 A target, and ran at 0.11 A.

Beamfind won't turn the input on after [the load has shut itself off](#if-the-load-shuts-itself-off), until you switch it off and on. It won't either while SHORT or remote sense is on, while a test program is selected, or if it can't read one of them. Change those at the panel, after the session that holds the load, if any, releases it with `bench_release`. SHORT has its own key on the OEL1520 we tested, though the manual describes SHIFT with 1 (OWON *OEL15/30/60 Series User Manual*, V1.0.5, p. 17). While SHORT is on, that load ignores a mode change, and Beamfind tells you so. **Don't press SHORT with the input on.** We haven't tested whether the load still shuts itself off then.

#### What a load's approval allows

You approve a mode, a setting, the shutoff settings and a timer. The power limit is `max_volts` × `max_amps`, or the bench file's `watts` if that's lower.

| Mode | What the load does | What the session may change without asking |
|---|---|---|
| `cc` | Draws the set current | The current, up to 1 mA under `max_amps` |
| `cv` | Pulls a higher source voltage down toward the setting, and draws whatever current that takes | The voltage, from 0 to `max_volts` |
| `cr` | Acts as a resistor, so a lower resistance draws more | The resistance, anywhere from 0.05 to 7,500 Ω |
| `cp` | Draws the set power, so its current rises as the voltage falls | The power, up to the power limit |

**In `cv` and `cr` the setting doesn't limit the current.** For `cv` the preview always proposes the highest allowed `max_amps`, so give a lower one yourself.

For example, `load_configure(setpoint=0.05)` halves the target above. The result says whether the input read on just after the change, and names a shutoff that had happened by then. If the change made the load shut itself off, the approval ends. The load can take about half a second to do that, so call `load_status` about a second later to check that the input is still on and what it draws. A change doesn't extend the timer. To change the mode or a shutoff setting, turn the input off and approve a new turn-on.

`load_status` shows the approval as `cover`. It ends when:
- the input reads off or unknown, or a read of it fails;
- Beamfind starts to turn the input off, or runs `bench_safe`;
- the timer's deadline passes, or the grant behind the approval ends;
- the panel is taken back, the load reconnects, an identity check fails or the service restarts;
- any reading shows that the load shut itself off, even if the input still reads on;
- a change can't be confirmed, or finds something you didn't approve, such as another mode, another shutoff setting or SHORT.

A request past the approved range is refused, and the approval stays. **The input can still be on after the approval ends.** Use `load_input_off`, then preview a new turn-on. If someone turns the input off and on again at the panel between two reads, Beamfind doesn't notice and the approval stays.

#### Grant repeated turn-ons

1. Preview with the grant you want, such as `load_preview_input_on(grant={"INPUT": {"volts": 6, "amps": 0.2}})`.
2. Have Claude call `bench_arm` with those bounds under `load` in `envelope`, a `label`, `minutes` from 1 to 60, and the returned `grant_notes` copied into `notes`. Check them in the prompt.
3. Preview each turn-on again under the grant. The preview lowers the shutoff settings and the timer to fit it. With under 40 seconds left, request a new grant.
4. Pass the returned `arguments` to `bench_armed_call` with `load_input_on`.

**Turning the load off [doesn't end the grant](#arming-one-approval-for-a-bounded-envelope).** Run `bench_safe` before you touch the wiring.

#### If the load shuts itself off

The panel calls this a trip: OVP for voltage, OCP for current and OPP for power. On the OEL1520 we tested, voltage and current shut the input off at the setting itself. Power held at its setting for 5 s, in constant current and in constant power, so Beamfind expects a shutoff only above it. **Shutting off took up to about half a second, and more current can flow until then.** So limit the source too.

Beamfind doesn't watch the load between calls. Call `load_status` and check `trip_flags`. A null flag couldn't be read. The input can go on reading on for about a second after a shutoff has stopped the current. So when a turn-on or a change sets a flag, Beamfind reads the input again for up to 1.5 s, and its result names the shutoff. A turn-off sent within about a second of a shutoff can read on for the same reason. Call it again a second later.

- **Find the cause, then switch the load off and on at its power switch.** Until you do, Beamfind refuses to turn the input on, by prompt or under a grant, and the preview says why. `load_status`, `load_input_off` and `bench_safe` still work.
- **If Beamfind can't read whether the load shut itself off,** it refuses that call too. Try again.
- **If it shuts itself off again as soon as it's back on,** the source may be above a shutoff setting that the load kept. Turn the source off, then switch the load off and on. Turn its input on from a preview, and bring the source back last. That preview can't see the source's voltage, so give `max_volts` and `max_amps` yourself, with room for what the source will show.
- **Nothing else is sure to clear a shutoff.** On the OEL1520 we tested, the power switch cleared one for high current every time. Turning the input on again seldom did: in nine of ten tries the load came back shut off. Turning the input off didn't clear it, nor did the ENTER key that the manual gives (p. 21). We haven't tried the power switch after a shutoff for voltage or power.
- **Don't cause another shutoff before you've switched it off and on.** A test that did crashed the load's firmware once.

#### The load's timer

**Beamfind runs this timer in software.** Choose `timer_s` from 10 to 60,000 seconds. The preview suggests 600. It starts before Beamfind sets the load up, which takes a second or two, sometimes longer. Time asleep counts toward it. Only a direct prompt can approve `"none"`, which leaves you to turn the input off.

**The load can draw past its deadline.** Beamfind can't turn it off after a crash, while the lab machine sleeps or while the USB link is down. It tries again every 10 seconds, when the load reconnects and after a restart. If the timer itself stops, or can't be restored after a restart, a notice says so, as for [the generator's](#the-generator-timer). Turn the input off yourself then.

**Only a turn-off by Beamfind that reads off ends the timer,** or a confirmed new turn-on, which replaces it. After an uncertain turn-on, or one that made the load shut itself off, the earliest pending deadline applies. After a shutoff or a panel stop, call `load_input_off`, since a pending timer blocks a restart.

**When the service stops,** it tries at once to turn off a load whose timer is pending. A load with no timer is left as it is, and so is a generator unless its own timer comes due first. If the service log says off wasn't confirmed, check the panel at once, then run `bench_safe` when the service is back.

#### The load's panel

The load answers readings only under remote control, which locks its keys. **Each time Beamfind takes control, the panel returns to its home screen and an edit in progress is lost.** No setting changes.

- **Before a session holds the load and has changed something on it,** Beamfind takes control for each read, then hands the panel back. That includes `load_status`, a preview, start-up and the check before a restart. `command_query` never takes control.
- **After a change, while the session holds the load,** the panel stays locked. `bench_release` hands it back. A turn-off hands it back too, unless Beamfind already had control.
- **To take the panel back,** press SHIFT, then On/Off. The input stays as it was. At its next call Beamfind ends the hold, any grant on the load and the approval to change its setting. Changes wait until you approve `bench_reclaim`, and `load_status` shows the input as unknown until then. Turning it off still works.
- **Your own lock looks the same as Beamfind's.** Beamfind unlocks it when it hands the panel back. If you take the panel, change something and lock it again between two calls, Beamfind doesn't see that you took it. It still reads the load again before it turns the input on or changes its setting.

#### If the load doesn't answer or blocks a restart

Follow the first line that fits what Beamfind reports. If another problem shows up, come back to this list.

- **Not answering:** this blocks a restart only if the input last read on, was being turned on or changed, or has a timer pending. Check whether the load is switched on. If it's off, switch it on and call `load_status`. If it's on, treat its input as on and [stop it at the panel](#read-this-first).
- **Set aside after a fault:** run `bench_safe` and verify off.
- **The panel has control or was taken back:** approve `bench_reclaim` when you're ready to give control back. A power cycle can look the same to Beamfind.
- **On, or a timer pending:** call `load_input_off` and verify off.

Then call `bench_release` and try `bench_restart` again. If the load has to stay off, [force the restart](#updating).

The load's power switch stops its current. Switched off with its input on, the OEL1520 we tested came back with the input off, the panel unlocked and its settings kept.

To take the load off the bench, [remove its entry](#changing-the-bench-with-claude) and restart before you unplug it.

### Using the scope

For a steady signal, start it and confirm it's running before calling `scope_capture(channels=["CH1"])`. The result includes a capture ID, voltage statistics and a preview. Use `capture_window` for a closer look at the saved samples.

| Tool | Effect | What it does |
|---|---|---|
| `scope_status` | PASSIVE | Read the channels, digital lines, timebase, trigger, acquisition and any pending arm |
| `scope_configure` | CONFIGURE | Set channels, digital lines, timebase, trigger or acquisition, and run or stop the scope |
| `scope_capture` | CONFIGURE | Take a Single in Sample or Average, enabling requested channels and digital lines as needed, and leave the scope stopped |
| `scope_arm` | CONFIGURE | Start a Sample Single and wait until the scope is ready for a transient |
| `scope_fetch` | CONFIGURE | Retrieve this session's armed record and report the trigger timing |
| `scope_setup_snapshot` | PASSIVE | Save the current setup on the lab machine |
| `scope_setup_list` | PASSIVE | List the saved setups for this scope |
| `scope_setup_restore` | CONFIGURE | Save the current setup, restore one from the same model and firmware, and leave the scope stopped |
| `scope_screenshot` | CONFIGURE | Return the screen as a PNG, restoring any image settings it changed |

For a transient, call `scope_arm` first, then cause the event, then call `scope_fetch`. [Leave the scope's panel alone](INSTRUMENTS.md#while-the-scope-is-armed) until the fetch finishes, because Beamfind doesn't notice every change made there. Beamfind refuses a record if it saw the trigger before the stimulus. With no trigger, a new capture or fetch fails by default. Request `if_no_trigger="force"` to allow a forced trigger, labelled `forced`. To inspect an existing trace, use `scope_capture(channels=["CH1"], record="on_screen")` with the scope stopped and CH1 already enabled. That record is labelled `reused`.

Beamfind assumes `volts_per_div` and `offset_v` refer to the probe tip and divides both by `probe_ratio` (10 for a 10× probe) to check the scope input (Tektronix programmer manual, p. 2-105). Even after applying a new ratio or scale, `scope_configure` refuses a vertical offset if it can't read either setting or if the requested or rounded offset exceeds the input limit of ±1 V at 2–200 mV/div or ±25 V above 200 mV/div through 5 V/div (pp. 2-102, 2-109). Beamfind doesn't read or set a channel's vertical position, so `offset_v` isn't the voltage at the screen's center if someone has moved the position at the panel.

The panel stays live. The fixed PROBE COMP signal stays on even after `bench_safe` (Tektronix user manual 077-0724-00, p. 38). Beamfind saves the setup before the first change in a lease and restores it only on request.

### Turning an output on

You ask for 5 V with a 200 mA limit on CH1 for ten minutes. Start with the master off and the other channels disabled. These settings fit the example bench even after the [lower](#changing-limits-through-beamfind).

```text
bench_reserve(instruments=["supply"], minutes=15, purpose="5 V on CH1", label="board bring-up")
supply_configure(channels={"CH1": {"volts": 5.0, "amps": 0.2, "enabled": true}})
supply_preview_output_on(channels=["CH1"])
supply_output_on(channels=["CH1"], expect={"CH1": {"volts": 5.0, "amps": 0.2}}, timer_s=600)
```

With the [allow rules](#6-choose-which-unmarked-tools-to-allow) installed, the first three calls run without a prompt. Check the preview before proceeding. Here `blocked` is empty, `will_go_live` lists only CH1 and `expect` shows 5 V and 0.2 A. The last call uses those readings and a 600 s timer for this job.

Claude Code asks you to approve `supply_output_on`. If you decline, Claude Code sends no turn-on call. If you approve, Beamfind checks the supply again. Before switching on the master it verifies the requested caps, CH1's enable and its armed timer. The result reports each channel as on, off or unknown, with its measured volts and amps, its timer, how it was approved (`prompt` or `arming`) and the operation's journal ID.

- **The master switch turns on every enabled channel.** If CH2 were enabled too, the preview would list it in `will_go_live`, and `supply_output_on` would refuse any call that doesn't name it. Claude can disable it first with `supply_configure`.
- **Output-on works only with the master off.** To add a channel while another is on, call `supply_output_off()` first to turn every output off. With the master on, a newly enabled channel would go live before its timer was set.
- **To change a live channel,** `supply_set_live` takes the new values, the channel's current setpoints (`expect_before`) and a `timer_s`, and asks you. `timer_s` is the most the channel may stay on after the change. On the bench, a channel whose timer was on when it went live counted from that moment, and rewriting the timer never restarted the count. Beamfind adds `timer_s` to the time it can verify the channel has been live, rounds down to a whole second and reads the timer back armed before writing new values. For a channel Beamfind turned on and has held in remote since, it counts from the first confirmation. If only the settled reading confirmed the output on, the timer may fire sooner than `due_by` by up to the time between the master command and that reading. The notes give that gap. For a channel first seen live, the timer may fire sooner by however long it had already been counting. Where it saw the timer off, or couldn't read it, it credits no time live and sets the delay a second under `timer_s`. If the delay could already have elapsed given the master command time or an earlier sighting, or the delay would pass the 2230's 60,000 s, the call is refused before the timer or the setpoints are written, and the refusal says what would fit. The result's `due_by` is the latest the timer will turn the channel off, as long as the timer settings it verified stay in effect; it's empty if the timer didn't read back armed or the channel reads off. To keep the count between calls, reserve the supply before turning the channel on. It then stays in remote, where nothing can restart the count unseen. `timer_s` `"none"` turns the channel's timer off instead, with your approval in the prompt only.
- **Before the next example**, call `supply_output_off()`, verify every output reads off, then call `bench_release(instruments=["supply"])`.

### Series and parallel

Check the wiring yourself before changing modes. Beamfind cannot tell how the terminals are connected. With the master and every output verified off, use `supply_configure(combine="series")` for `V1+V2` (60 V, 1.5 A) or `supply_configure(combine="parallel")` for `I1+I2` (30 V, 3 A). Use `combine="off"` to return to independent channels before switching modes. On the bench-tested 2230, a remote mode change reset the pair on entry and both members on exit to 1 V and 0.1 A, before any settings requested in the same call. Beamfind refuses a mode change if that reset would be above the limits set for the destination; raise them with `supply_limits_raise`, then try again. You can still turn the outputs off. For supplies that may sum or copy settings, Beamfind also lowers and verifies any setpoints that could exceed the new limits. Check the resulting setpoints, enables and caps in `supply_status`.

Name the combined output in calls. While paired, CH1 means that output and uses its limits and high-voltage line. In `supply_status`, CH1 shows the combined output's limits and CH2 keeps its own. A grant must name the combined output explicitly. CH2 accepts only a turn-off. Every turn-on must include the pair. Turning the pair off by either member or its combined name stops the whole supply, including CH3.

Before changing a combined setpoint, `supply_configure` must verify both members off. It checks the master, CH1's state and both voltage readings, then confirms the mode again. An unreadable or changed mode leaves CH2 unknown. The same checks apply to status and idle readings.

CH1's timer controls the pair. If the carrier reads off but the pair remains unknown, `supply_set_live` keeps the verified timer's `due_by`. With the timer disabled, `bench_status` lists both CH1 and the live combined output under `no_timer`. After a turn-off, even one naming only CH3, `supply_output_off` reports any change in combine mode.

The combined rows start at zero in the example file. Beamfind enforces their limits in software. An active cap on CH1 can restrict the pair further. Check the preview for a missing cap. When you leave the mode, Beamfind tries to restore each managed member cap. If a cap remains unconfirmed, turning the pair on is blocked until Beamfind verifies the cap in independent mode.

### The high-voltage line

A turn-on needs extra confirmation when any voltage setpoint is **strictly above** its row's line. A live change needs it whenever the resulting voltage exceeds the line, even if only the current changes. Both `supply_status` and `bench_status` warn about high setpoints even while the output is off.

Copy `high_voltage` from `supply_preview_output_on` word for word into `supply_output_on` or `supply_set_live`. Omit it when the preview returns `null`. To preview new setpoints, pass them as `proposed`. For example, to check a live change from 5 V to 35 V in series, use this read-only call.

```text
supply_preview_output_on(channels=["V1+V2"], proposed={"V1+V2": {"volts": 35, "amps": 0.1}})
```

At the default line the text is `CH1 (V1+V2, series): 35 V, above your 30 V high-voltage line`. The preview leaves the supply settings alone. Its `expect` still shows held setpoints and `blocked` still describes a turn-on. Check the text in Claude Code's permission prompt. **Only that prompt can approve a crossing.** The text grants no authority, chat cannot approve it, and an armed call cannot cross even if its grant covers the voltage.

### Under an arming grant

With the master off and the other channels disabled, try 3.3 V and 0.2 A on CH1 for ten minutes. The grant allows up to 5 V and 0.2 A, within the limits set by the earlier lower.

```text
bench_reserve(instruments=["supply"], minutes=15, purpose="3.3 V on CH1", label="load sweep")
bench_arm(envelope={"supply": {"CH1": {"volts": 5.0, "amps": 0.2}}}, minutes=30, label="load sweep")
supply_configure(channels={"CH1": {"volts": 3.3, "amps": 0.2, "enabled": true}})
supply_preview_output_on(channels=["CH1"])
bench_armed_call(tool="supply_output_on", arguments={"channels": ["CH1"], "expect": {"CH1": {"volts": 3.3, "amps": 0.2}}, "timer_s": 600})
```

`bench_arm` prompts once. Check that the preview shows no blockers and only CH1 would go live. Copy its `will_go_live` into `channels` and its `expect` into the turn-on request. The `expect` values describe the setpoints already on the supply. Use `supply_configure` to set them while CH1 is off.

`bench_armed_call` needs no further safety prompt for this turn-on. The usual state and limit checks still apply, including active voltage caps. The setpoints must fit the grant and at least 600 seconds must remain on it at commit. A grant never allows `timer_s` set to `"none"`. When done, turn the outputs off, verify them and release the supply as above.

## The simulator

`beamfindd --simulate` runs every instrument on its simulator. The example bench file selects a three-channel 2230, an MSO2024B on firmware v1.56, an AFG2021 and a DMM4020. Remove CH3 from the limits and wiring to use the two-channel 2220. Both simulated supplies have a 10 Ω load on CH1 and nothing on the other channels. The simulator runs on macOS and Linux without hardware.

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

The `state_dir` line keeps the simulator's journal and leases away from a real deployment's. Add `--sim-state DIR` to keep the simulated supply's state between runs; without it, each run starts afresh. The scope, generator and meter start afresh. See [the generator simulator](DEVELOPMENT.md#checking-a-generator-change) for what it models. The simulated meter starts in DC volts with zero inputs and no current lead. The example's wiring text and declared jack do not connect it to the simulated supply. Ctrl-C stops the service. To try it from Claude Code, register the bridge with the same socket under another name, for example:

```sh
claude mcp add-json beamfind-sim '{"type": "stdio", "command": "uv", "args": ["run", "--project", "/path/to/beamfind", "beamfind-bridge", "--socket", "/tmp/beamfind-sim/run/mcp.sock"]}'
```

The example bench also has a simulated OEL1520 load on firmware V1.5.0. It starts afresh on each run, with its input off and nothing connected, so it reads 0 V. See [the load simulator](DEVELOPMENT.md#checking-a-load-change).

**What the simulator is, and isn't.** The supply simulator follows what the real 2230 showed on the bench wherever the bench has spoken, and the programmer manual elsewhere. Where it has to guess, it guesses the stricter way: it never accepts what the supply might refuse. Each behavior it models is listed in `SIM_ASSUMPTIONS` (`src/beamfind/sim/keithley2230.py`), with what it assumes and whether the bench has settled it. Its front panel also works in remote mode, unlike the real one, so tests cover the worst case. Its readings are exact, with no noise or settling.

The supply simulator uses a 2 s save delay. With Output Recall on, it restores every output that was live at any point in the last 2 s before power loss.

## How thoroughly it's tested

Beamfind switches power into real circuits, so the testing is meant to be thorough, and its limits are stated as plainly.

- **Automated tests.** The suite covers the drivers, the catalogs and their parser, the simulators, the workers, leases, arming, the journal, the MCP server, the bridge, the command line and the deploy scripts (run in a fake home directory).
- **A safety property test.** Hypothesis drives a simulated service through the MCP SDK's client. On each layout, the 2220 and the 2230, one state machine gives no approval to energize, one checks that anything the service energizes stays within an arming grant, and one also approves limits raises and checks that they never expand a grant. Each of those six runs draws up to 300 sequences of up to 40 steps. The 2230 grant machine also runs up to 100 sequences with the same step limit, testing the alternate timer behavior where a channel that went live with its timer off starts counting when the timer is turned on. Steps include tool calls, direct commands, front-panel presses, replugs, power cycles with Output Recall drawn on or off, lost replies, canceled calls and clock jumps. After each step an oracle checks the simulator's record for a matching approval journaled in the same step whenever the service turns an output on, changes a live setpoint or loosens a protection. It checks that every setpoint the service writes stays within the bench file's limits. It also checks current `bench_status` readings against the simulator to make sure outputs reported off are off, live outputs the service didn't turn on during this connection are reported as found on or unknown, timer claims match, and channels still unread after a held supply reconnects are reported as unknown. Synthetic records test the oracle itself (`tests/safety_oracle.py`, `tests/test_safety_oracle.py`).
- **The scope property machine.** Hypothesis runs `ScopeBench` with and without USB hangs. It mixes captures, changes at the panel and connection faults. An independent check compares reported captures with the simulator's acquisition history, including when the trigger occurred and whether a trace was reused (`tests/test_scope_property.py`, `tests/scope_oracle.py`).
- **The meter rule** in that machine interleaves short sequences of meter calls with changes to the panel, lead, power and serial link. After each step, `tests/meter_check.py` compares the simulated meter's log with the commands and approvals the service recorded. It checks current path changes, including the [10 A exceptions](#using-the-meter).
- **End-to-end crash and restart tests.** The service runs as a real process on a simulated 2230 whose state outlives it, with the real bridge and an MCP client, in both MCP protocol eras. The tests kill the service between an output-on and its readback, power-cycle the supply while the service is down, restart it under the bridge, and drop the client mid-call, then check that the journal, the instrument and `bench_status` tell the same story (`tests/e2e/`).
- **Simulators held to the bench.** Each query the supply catalog allows was sent to the bench-checked 2230 by the probe. The simulator answers as the supply did, including in local mode. The supply's `SIM_ASSUMPTIONS` lists 49 behaviors. The bench has settled 18 and 31 are still assumptions. The scope simulator lists 64 behaviors, 25 settled and 39 still assumptions. All three behaviors listed for the USB simulator are assumptions.
- **Mutation checks of the safety steps.** `tools/safety_mutants.py` applies 180 mutations, each in its own copy of the source, and checks that the tests catch each one. Examples include skipping approval for an output-on, omitting the channel's timer, leaving the master on during a turn-off, clearing the connection after a lost reply with no proof of independent mode or verified off, using an arming grant to turn a timer off, keeping the previous connection's record of which outputs Beamfind turned on, letting a USBTMC clear or status-byte read reach a scope, taking a scope family's own transport, which the guard can't bar, and sending a meter's current path change before its commit. A test fails if a code change leaves a mutant with nothing to break.
- **Independent review.** Each implementation task was reviewed separately before it merged, and the finished code had three independent final reviews, each by a different AI model, merged into one round of fixes.
- **MSO2024B bench runs (firmware v1.56)** checked acquisition and trigger timing, waveform transfers, setup restore and screenshots. A hung scope stayed stuck after the USBTMC driver was rebound. Reauthorizing the USB device restored communication and kept the settings.
- **DMM4020 bench runs (firmware 2.5 D2.0)** checked serial replies, triggers, both displays and current ranges with the lead in each jack in turn. For example, in DC current the meter accepted range 6 on the 10 A jack and refused it on the mA jack. With a panel menu open, the meter dropped commands without replying.
- **OEL1520 bench runs (firmware V1.5.0)** came in two parts, on a 5 V supply limited to 0.2 A. Test scripts checked the replies, settings, panel lock, automatic shutoff, SHORT with the input off, and what a power cycle keeps. Then Beamfind drove the load, as [Tested setup](#tested-setup-and-roadmap) lists, and every step passed. Those runs showed that turning the input on again seldom clears a shutoff, so Beamfind now refuses to. Most results come from one or a few tries.
- **Verified on a real 2230-30-1 running firmware 1.15-1.03:**
  - **The bench probe:** every query the catalog now allows answered; 60 command forms carry a `verified_on_bench` mark, and the server sends no 2230 query without one.
  - **The first approved output-on:** CH1 at 1 V and 0.2 A into a 10 Ω load with a 120 s timer read back 0.999 V and 97.5 mA, and a separate meter agreed. `supply_output_off` verified it off. A denied prompt sent nothing to the supply.
  - **Experiments with someone at the panel** showed which queries answer in local mode. An armed timer counts from when its channel went live. Turning on the master while its channel is disabled leaves the timer stopped. Changing a setpoint, rewriting the delay or toggling the timer off and back on leaves its count running. If its delay is shorter than the time already live, the channel turns off at once. Timer expiry turns its own channel off and keeps its enable. Setpoint writes leave it off. A USB clear left a live output untouched and the supply in remote. The power-up output state depended on Output Recall. Combining channels at the panel turned their caps off and the service put them back.
  - **Taking the panel back,** end to end: Menu during a hold, writes refused, `bench_safe` still turning off, `bench_reclaim`'s prompt, the caps re-checked, and the panel handed back.

**The limits of that evidence:**
- **The human approval prompt is the trust boundary.** The supply tests check for an approval when the server turns on an output. They can't show that a person read the prompt or checked the wiring.
- **The property machines, mutation checks and crash tests use simulators.** They can miss faults where the simulator differs from the instrument. Each set of bench observations above covers one model and firmware combination.
- **Behaviors only assumed so far** include whether turning the master or a channel's enable back on relights a timed-out channel (setpoint writes don't), how the panel's Output key behaves with every channel disabled, and the firmware's exact error codes, which come from the manual.

## Limitations

- **Linux only** for the service. Development and tests run on macOS and Linux.
- **Bench checks cover one model and firmware combination per family.** The other combinations show the untested notice described in [INSTRUMENTS.md](INSTRUMENTS.md).
- **Built for one bench and one user,** with Claude Code on the lab machine itself or reaching it over trusted ssh. Anyone who can log in as the service's user can reach the instruments directly.
- **Claude Code only,** for the approval prompts.
- **Strict identity checks.** The instrument's maker and model must be listed, its layout and serial must match the bench file, and it must report a firmware version.
- **A supply's dead-man timer runs 1 to 60,000 s** (about 16.7 hours). An output that must stay on longer needs `timer_s` `"none"`, approved in the prompt, and then no timer turns it off: you have to. A channel turned on at the panel runs with whatever timer settings the 2230 already holds, which may be left from an earlier Beamfind call; Beamfind sets none for it until an approved `supply_set_live` does.
- **The 2230's panel is locked while REM is displayed.** Menu takes it back.
- **Beamfind owns the 2230's error queue.** Every sequence that enters remote clears its status registers and error queue (`*CLS`).
- **No CI yet.** Run the checks yourself before sending a change.
- **Not on PyPI.** It deploys from a git clone.

## Contributing

Issues are welcome: bugs, questions, and reports of how it behaves on your instruments. Please open an issue before a pull request. Beamfind is built around one bench and its safety model is strict, so a change is easier to agree on before it's written. Pull requests should pass the four checks in [DEVELOPMENT.md](DEVELOPMENT.md#checks), with tests written first.

### Writing a driver

Open an issue before starting a new family. [DRIVERS.md](DRIVERS.md) walks through the bench checks, code and tests using the Keithley 2220/2230 supplies, Tek MSO2000 scopes, AFG2021 generators and Fluke 45 family of meters.

## License, trademarks and acknowledgments

Beamfind is licensed under the Apache License, Version 2.0; see [LICENSE](LICENSE). It is provided "as is", without warranties or conditions of any kind.

**Instrument documentation.** The catalogs' facts (command headers, syntax, ranges, page numbers and error codes) come from Keithley's *Series 2200 Programming Technical Reference* (2220S-907-01 Rev B), Tektronix's *MSO2000B and DPO2000B Series Programmer Manual* (077-0738-00), the *AFG2021 Programmer Manual* (077-0587-01), the *DMM4020 Users Manual* (077-0364-02), the *Fluke 45 Users Manual* (PN 855981 Rev 4) and tests on a 2230, MSO2024B, AFG2021 and DMM4020. The repository doesn't copy the manual's prose: the catalog's descriptions, the comments and the test fixtures paraphrase it in the project's own words, citing the page, and `tools/build_index.py` builds the supply, scope and generator indexes from your own manuals. The [meter index](DRIVERS.md#5-write-the-catalog-and-verify-the-queries) was checked by hand. Command syntax and headers, the instrument's error messages and the manual's title appear as they are.

The load catalog's facts come from OWON's *OEL15/30/60 Series Programming Manual* (V1.0.2), *OEL15/30/60 Series User Manual* (V1.0.5) and *OEL85 Series User Manual* (V1.1.0), and from tests on an OEL1520. Its index was checked by hand.

**Trademarks.** Keithley, Tektronix, Fluke and OWON are trademarks of their owners. Beamfind is not affiliated with or endorsed by them.

**Acknowledgments.** Beamfind is built on the official [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) and [Pydantic](https://docs.pydantic.dev/), managed with [uv](https://docs.astral.sh/uv/), and tested with [pytest](https://pytest.org/) and [Hypothesis](https://hypothesis.readthedocs.io/).

**AI assistance.** Beamfind was built with Claude Code, and partly with OpenAI's Codex, under the author's direction and review. The commit trailers say the same.

## Reporting safety issues

Report anything that could energize an output without an approval, exceed the bench file's limits, leave an output on that should be off, report unknown as off, or let one session change an instrument another holds, through GitHub's private vulnerability reporting: the repository's **Security** tab, then **Report a vulnerability**. Please don't open a public issue for these. See [SECURITY.md](SECURITY.md).
