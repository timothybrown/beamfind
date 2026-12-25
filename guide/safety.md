# Safety

> [!WARNING]
> **Beamfind is safe to use only with Claude Code, version 2.1.246 or newer.** Its approval prompts depend on Claude Code honoring the `_meta["anthropic/requiresUserInteraction"]` mark on tools that can energize something or loosen protection. Another MCP client may ignore that mark and run those tools with no prompt at all, because the server takes a marked call as one the user approved. Don't connect any other client. We don't know how older versions of Claude Code behave. We tested with 2.1.346.

## Read this first

- **This software can turn on power outputs.** An approved call can drive whatever you have connected to a supply or generator.
- **Use hardware protection.** Choose current limits and fuses for the circuit. Check that the load can take the instrument's full output if something goes wrong.
- **You are responsible for what's connected,** for the limits in your bench file, and for every approval you give.
- **Check meter leads before any call.** Never connect both current jacks. Resistance, continuity and diode tests pass current. A current function can open or close the circuit. `bench_safe` skips the meter, which has no output-off tool.
- **No warranty.** Beamfind is provided "as is", under the Apache-2.0 license (sections 7 and 8), with no warranty of any kind and no liability for damage to equipment or anything else.

## The safety model

Beamfind is built to prevent accidents: an output that turns on, or changes, without the person at the bench agreeing to it. This model is the core of the project.

### Effect classes

Every tool, and every form of every instrument command, has one effect class. It is declared in the code and never changes at run time.

| Class | Meaning | What happens |
|---|---|---|
| PASSIVE | Reads data. [Connection setup](#protections-the-instrument-enforces-itself) may run first and, on a Keithley supply, install requested caps. | Always allowed |
| CONFIGURE | Changes settings or turns outputs off. Includes [generator changes inside an approved envelope](generator.md#using-the-generator), meter tests that pass current and the [10 A exceptions](meter.md#using-the-meter) | Unmarked |
| ENERGIZE | Changes a meter's current path outside the exceptions, turns an output on, changes a live supply output, sets a new generator envelope, opens a serial port during setup, or allows a later change by loosening protection or reclaiming an instrument | You approve the call or an [arming grant](#arming-one-approval-for-a-bounded-envelope) in a prompt. Armed calls within the grant run without another prompt. `meter_current_path` and `bench_identify_port` always prompt. |
| DESTRUCTIVE | Overwrites or resets something, such as a saved setup slot | Only through a marked tool: you approve every call |
| FORBIDDEN | Calibration, firmware, remote key presses, front-panel lockout and similar | Never sent |

**For an electronic load**, turning its input on and raising its limits are ENERGIZE. Turning it off is CONFIGURE. So is changing its setting while it's on, but only [inside what you approved](load.md#what-a-loads-approval-allows) when you turned it on.

### The trust boundary: Claude Code's approval prompt

Tools whose effect is ENERGIZE or DESTRUCTIVE carry `_meta["anthropic/requiresUserInteraction"]: true`. No other tool does. Nine of the 31 tools are marked with a Keithley supply alone. They are `bench_arm`, `bench_file_edit`, `bench_identify_port`, `bench_reclaim`, `command_live`, `supply_limits_raise`, `supply_output_on`, `supply_set_live` and `supply_setup_save`. With a Rigol supply alone it's eight of 30, since it has no `supply_setup_save`. The example bench has 63 tools and 16 marks. The additional marked tools are `meter_current_path`, `afg_output_on`, `afg_set_live`, `afg_limits_raise`, `afg_arb_save`, `load_input_on` and `load_limits_raise`.

For a marked tool, Claude Code's documentation says it:
- shows the permission prompt on every call, even in the `acceptEdits`, `auto` and `bypassPermissions` modes;
- offers no "don't ask again", and allow rules that match the tool don't skip the prompt;
- denies the call in `dontAsk` mode, or in a `-p` run with nobody to answer.

So **the human approval prompt is the trust boundary.** Check the wiring yourself. The prompt shows what Beamfind intends to send. It cannot verify where a lead is connected.

- **Approval never comes from the chat.** Typing "yes" in the conversation approves nothing, and Claude is told not to ask you to.
- **Until Claude Code shows the call's result, treat the output as about to come on.** A Yes can wait before it runs, though not for long:
  - If Beamfind's service is away, a call that has waited 15 seconds is answered as not sent and never runs. One you approved is also refused if its instrument then keeps it waiting for another 15.
  - `bench_safe` and the off tools have neither limit. They wait for the service, so if no result comes, stop at the panel. While the service is away, a stop also drops the calls waiting before it.
  - If the network to the lab machine is away, a Yes can still arrive up to about 45 seconds late. It waits in ssh, where Beamfind can't see it.
- **Read the tool name and arguments in the prompt.** For a supply, check the channels, volts, amps and timer. For a generator, check the waveform, voltage range, load, timer and Trigger Out wiring. For a raise, compare the old and new limits, including the generator load or any supply cap. Inputs refuse unknown keys, so what you see is what the server acts on.
- **For a load,** check the mode, `setpoint`, `max_volts`, `max_amps` and timer, and read every line of `notes`. They say what the session may change later without asking you.
- **Before turning on a supply, the server checks again** under the instrument's lock. In the same sequence it checks the instrument's identity, the real setpoints and the limits. On a Keithley it checks every channel, its enable and the combine mode. On a Rigol it checks the outputs that the call names, their shutoffs, and what else could change an output by itself. If anything differs from what you approved, the call is refused with the values that hold now. You are never shown 5 V and given 25 V, but for the last seconds on a Rigol, as the next point says.
- **On a Rigol supply, leave the panel alone from your Yes until power is on.** Beamfind looks at the volts, the amps and the shutoffs a last time about 2 seconds before power comes on, or 6 seconds with three outputs. It looks at tracking, on/off sync, timers, delayers and trigger inputs up to 15 seconds before. (These times are for a supply that takes 0.2 s to answer. Nobody has timed a real one.) If somebody changes the volts, the amps or a shutoff at the panel after that, the output still comes on that way, and only the result says so. If somebody switches on tracking, sync, a timer, a delayer or a trigger input after that, Beamfind doesn't notice.
- **Before turning on a load,** the server reads the input, test program, SHORT, remote sense, earlier shutoffs and source voltage in the same sequence, and refuses the call if any of them rules it out. Once your approval is journaled, it sets the load up and reads each setting back. If one differs, Beamfind doesn't send the turn-on.
- **An intent is journaled before the write.** Every energizing or destructive call writes and syncs an intent record before the command goes out, and its outcome after.
- **Before opening a serial port during setup,** check the port, the driver and the cable in the `bench_identify_port` prompt. Beamfind can't tell what's on a cable, and opening a port or sending to it can reset some boards. `sends` and `note` are Beamfind's own words for what it sends and what opening the port does: a call that changes them is refused. So is one whose cable has changed since the scan. Beamfind looks at the cable again just before it opens the port, and once more before it sends anything. A cable swapped in the instant between is opened and closed again, and sent nothing. Otherwise Beamfind opens that port, sends that and closes it. If the prompt lists `other_speeds`, Beamfind sends one Ctrl-C at `baud` and then at each of those, on one opening of the port. It stops at the first speed that answers, or if readable text shows that something else is there. It turns nothing on, so it's recorded in the setup log instead of the intent journal.

**Other clients.** An MCP client that ignores the mark would run every marked tool without asking. Applications built on the Claude Agent SDK receive these calls in their `canUseTool` callback and can approve them in code; Beamfind relies on such an application showing each one to a person. Use Claude Code.

### Arming: one approval for a bounded envelope

For work that needs many energizing calls, `bench_arm` asks you once for a grant. Choose the instruments, channels and bounds for 1 to 60 minutes. Give maximum volts and amps for a Keithley supply or a signed [voltage range at the declared load](generator.md#using-the-generator) for a generator. Stay within the bench limits. `bench_arm` is itself a marked tool. Inside the grant, `bench_armed_call` runs an armable energizing tool with no prompt of its own, after the same checks, and refuses anything outside the envelope. At commit, `timer_s` must be at most the number of seconds left on the grant. A grant never covers turning a timer off (`timer_s` `"none"`).

A grant belongs to the session that asked for it and lives only in memory. It ends when it expires, on `bench_safe`, when an instrument it covers reconnects, when a call or a timer finds that one can't be reached or was set aside after a fault, when the session ends, when the service restarts, and when the same session calls `bench_arm` again (unless that call names a load or a Rigol supply that Beamfind hasn't identified yet). Nothing checks an instrument between calls, so if one drops out while something is armed, run `bench_safe`. Lowering a Keithley supply's limits ends any grant that exceeds the new bounds. Tightening generator limits or changing the declared load ends every grant covering that generator. Time asleep counts against every grant. A grant can never authorize `meter_current_path`, `bench_file_edit`, `bench_identify_port`, `supply_limits_raise`, `afg_limits_raise`, `afg_arb_save`, any turn-on or live change of a Rigol supply, or one of a Keithley supply above an output's [high-voltage line](supply.md#the-high-voltage-line).

**Turning an output or a load's input off doesn't end a grant.** That's true of the turn-off tools, a timer and a panel key that Beamfind hasn't locked. The session can turn it on again without asking. **Before you touch the wiring, run `bench_safe`,** which ends every grant, check that everything reads off and isolate the circuit from its sources. Taking back a panel that Beamfind had locked also ends any grant on that instrument, once Beamfind notices at its next call.

**A grant on a load** lets the session turn its input on again and again, in any of the four modes. It bounds the shutoff settings, not the current that can flow before the load reacts. In `cv` and `cr`, only the load's own shutoff holds the current down. [Grant repeated turn-ons](load.md#grant-repeated-turn-ons) has the steps. A grant never covers `load_limits_raise`. After [the load shuts itself off](load.md#if-the-load-shuts-itself-off), no grant or prompt turns it on until you switch it off and on. Lowering the load's bench limits ends the grant. Raising its `watts` limit doesn't, and can increase the power that the grant allows.

### Protections the instrument enforces itself

- **On a Keithley supply, voltage caps are opt-in.** Only `supply_volts_cap = true` asks Beamfind to manage the supply's own maximum programmable voltage (`VOLTage:LIMit`, Keithley *Series 2200 Programming Technical Reference*, p. 2-35). Beamfind writes a cap only on a channel it reads as off. Only an [approved raise](bench-file.md#changing-limits-through-beamfind) can loosen a managed cap.
  - **The Keithley's connection setup tries to install requested caps.** Turn-offs skip cap setup. A later call, even a read such as `supply_status`, can run it and install a cap that lowers an off channel's voltage setpoint. A panel takeover, combined mode, a live or unreadable channel or a failed cap write can leave a requested cap uninstalled.
  - **Before relying on a cap**, check that channel in `supply_status`. Confirm that `vlimit_on` is `true` and `vlimit` is at or below your chosen maximum voltage. An unknown reading confirms nothing.
  - **Before switching the master on**, `supply_output_on` checks every requested cap, installs any it needs and keeps tighter active caps. If it can't verify the requested protection, it refuses to turn on.
- **A Keithley supply has a built-in timer.** Each turn-on arms the 2230's own output timer for each channel it turns on, 1 to 60,000 s, and reads it back before the master switch goes on. The direct turn-on prompt shows it. At commit, Beamfind refuses an armed turn-on if `timer_s` exceeds the time left on the grant. The countdown starts when the master turns on, so the timer can run past the grant's expiry. If the service crashes, the connection drops or a session forgets an output, the 2230 turns the output off itself when the timer runs out. `timer_s` `"none"` turns the channels' timers off instead, so they stay on until something turns them off. It's spelled out in the prompt, only a prompt can approve it (never an arming grant), and `bench_status` lists under `no_timer` each output its last reading found on with its timer off.
- **A generator relies on the [service timer](generator.md#the-generator-timer), and so does a [Rigol supply](rigol-dp800.md#the-timer).** A crash or dropped connection can leave a generator's CH1 or a Rigol's outputs on past their deadline. No supply or generator turns off just because Beamfind lost contact.
- **A Rigol output that's switched off and on again at the panel keeps its timer.** Beamfind still tries to turn it off at the same deadline. One that you turn on there has none, unless Beamfind's is still running for it.
- **A load enforces its own [shutoff settings](load.md#if-the-load-shuts-itself-off),** which Beamfind sets before each turn-on. The timer is [Beamfind's](load.md#the-loads-timer), and it can miss its deadline.

### Turning off is never blocked

**Turning an instrument off goes past every session's hold.** That's true of `bench_safe` and of each instrument's own off tool. Both also work while the service restarts, and on an instrument that Beamfind has set aside after a fault. Only an instrument that doesn't answer or fails its identity check can keep them from a turn-off. Read the result, and [stop at the panel](#bench-safety-rules) what it can't confirm off.

**No turn-off needs an approval of Beamfind's.** Claude Code's ordinary permission may still ask, as for any tool. So [allow `bench_safe` and your instruments' off tools](install.md#6-choose-which-unmarked-tools-to-allow) beforehand.

- **`bench_safe` sends turn-off requests to all instruments with controllable outputs at once.** It skips the meter. There is no meter output-off tool, so it cannot break a current path or stop a resistance test. It jumps those instruments' queues, goes past leases, tries to clear stuck instruments and ends arming grants. A change to an instrument with outputs that was asked for before the stop goes no further. Ask for it again if you still want it. On the lab machine, `beamfind safe` does the same. Check the result for any output still on or unknown. `all_off` is true only when Beamfind has at least one switchable output to check and confirms every switchable output off.
- **An instrument's own off tool,** `supply_output_off`, `afg_output_off` or `load_input_off`, does the same for one instrument:
  - **It jumps the queue.** A turn-on, a live change, a configure, a direct setting or a limits raise asked for before it goes no further, and the approval to change that instrument's live settings ends. A call that's already running sends no further setting, and its answer says what it had sent. The stop can wait about two seconds for that, or longer if the instrument isn't answering. Reads, a limits lower, other stops and other instruments carry on.
  - **It ends no hold and no grant.** The other session, or a session with a grant, can turn the instrument on again. The result says so when that's the case. `bench_safe` ends every grant.
  - **On an instrument set aside after a fault,** it clears the connection, checks which instrument it is and turns off every output, whichever one you named. ([One that nobody has confirmed](#an-instrument-that-nobody-has-confirmed) gets a new connection first.) Once each reads off, the instrument is back in use. A stop that loses a reply or its link on the way does the same. If the link goes only after the outputs were read, the result says which one is still on, and to use `bench_safe`.
  - **It takes any way of naming the outputs.** An output the instrument doesn't have is noted, and the rest are turned off. If it has none of those you named, nothing is sent.
  - **If it fails,** it says to try `bench_safe`, then what to do at the panel.
- **On a Keithley supply, `supply_output_off`** reaches both members when you name `V1+V2` or `I1+I2`, in any mode.
- **In a Keithley's series or parallel mode, naming CH1 or CH2 turns off the whole supply**, including CH3 on a 2230. On the bench-tested 2230, sending `CHANNEL:OUTPUT OFF` then `OUTPUT:ENABLE 0` on CH1 stopped a live series pair and took the supply out of series mode. With the outputs already off, only the second command dropped series mode. The supply ignored CH2 selection. Beamfind uses the master switch. On the bench its remote `OUTPUT OFF` stopped a live pair, once in series and once in parallel, and kept the mode. It does the same when the supply's combine mode can't be read, since the pair may be joined. Naming only CH3 still stops just CH3.
- **`afg_output_off`** requests a stop and checks the output switch. Neither it nor `bench_safe` stops Trigger Out. Check `cannot_switch` even when `all_off` is true.
- **`load_input_off`** works while you have the panel. It reads the input back and reports off, on or unknown.
- **On a supply, off is verified by its switches,** read after the turn-off. On a Rigol that's each output's own switch. On a Keithley the master reads off, or the channel's own output does with its enable read too. If a channel can't be selected, only the master counts. The same goes for CH1 and CH2 in series or parallel, or when the combine mode can't be read. Neither voltage nor current is used to decide: an output that's off can still have voltage on it, and one that's on with nothing connected draws no current.
- **Off doesn't mean there's no voltage.** Beamfind measures the terminals after each turn-off and at each `supply_status`. At 0.1 V or more either way, the result says so beside the outputs: a capacitor may still be discharging, or something else in the circuit, such as a battery, may be driving the output. It also says when the voltage couldn't be read. `all_off` can be true with voltage left, so read the notes before you touch the circuit. If the voltage is within 5% of what the output was set to, check at the terminals that it's really off: every other sign comes from the supply's own report of its switches. `bench_status` shows that reading with its time, until a later call reads the outputs without measuring them.
- **Unknown is never reported as off.** Every switchable output is reported as off, on or unknown, with the readings behind it. A state that wasn't confirmed is unknown. If an instrument reads off and then stops answering before `bench_safe` finishes, `bench_safe` reports its outputs as unknown and `all_off` is false, unless recovery read them off again.

### Sharing the bench: leases and the front panel

- **One sequence at a time per instrument.** Each instrument has its own worker thread and queue, so commands from different calls never interleave.
- **Leases.** A session that writes to an instrument holds it for 3 minutes after its last write. A turn-off leaves no hold. `bench_reserve` holds instruments for 1 to 240 minutes, all or none. While another session holds an instrument, reads, `bench_safe` and the instrument's own off tool stay open to everyone. Other writes are refused with who holds the instrument and why. Leases survive a service restart, and end 5 minutes after a session's last connection closes.
- **Remote while held.** If the 2230 starts in local mode, `bench_reserve` and `supply_status` leave it there until the session's first write. Once in remote under a hold, it stays there across reads. The display shows REM and only Menu, the 2230's local key, works. When the last hold ends, the service hands the panel back.
- **Taking the panel back.** On the 2230, pressing Menu while REM is displayed takes the panel back. On the bench-tested 2230, you can reach the combine modes only through Menu, so changing mode at the panel always ends the remote hold. Beamfind notices at the next call. The lease ends, writes are refused, and nothing takes remote mode back until you approve `bench_reclaim`, a marked tool. Turning outputs off still works. The panel may have changed the caps. Neither `bench_reclaim` itself nor a turn-off afterwards verifies them. [Check the cap readings](#protections-the-instrument-enforces-itself) before relying on them.
- **On a load,** even a read [interrupts the panel](load.md#the-loads-panel) and cancels an edit there.

### Identity, journal and crashes

- **Identity before settings.** On a Fluke 45-family meter the only write before the identity query is a single audited Ctrl-C to request a fresh prompt (Fluke 45 *Users Manual*, p. 5-20). On each new connection, `*IDN?` must give a listed maker and model, the bench file's instrument serial, and a firmware version. An instrument [behind a network adapter](bench-file.md#an-instrument-behind-a-network-adapter) can't say who it is, so there the adapter's `*IDN?` must give the serial number in the bench file, and Beamfind takes your word for the instrument. It does that only for one without outputs. The model's layout must match the configured channels. A supply replug or detected power cycle invalidates the supply's cached state and arming grants. See [meter power cycles](meter.md#using-the-meter) for the meter's behavior. A call that needs no approval can reopen a dead connection once and try again if none of its sends completed. `bench_safe` and an instrument's own off tool can also reopen after a send. A call approved by a prompt or an arming grant never reopens.
- **After a lost reply from a Keithley supply,** Beamfind can clear the USB connection if it verified all outputs off in the failed sequence and still had control of the panel. With outputs possibly on, it needs an accepted identity on that connection and an independent-mode reading confirmed in remote mode in that sequence, with no sign of a panel takeover. If it found CH1 and CH2 combined in series or parallel and outputs may be on, it sets the instrument aside. In series or parallel it sets the instrument aside even when every output was verified off, since the supply ignores the off check's CH2 selection there, which Beamfind counts as a possible panel takeover. `bench_safe` can still clear it and turn the outputs off. A clear left live outputs on during the bench checks. Another model or firmware might turn them off, so Beamfind reads the outputs again after an automatic clear.
- **The intent journal and audit log** live in the state directory (`~/.local/state/beamfind/`). `intents.jsonl` records intents and outcomes for limit changes through Beamfind as well as energizing and destructive calls. `audit.jsonl` records commands sent to instruments with their sessions, replies and errors. `setup-audit.jsonl` does the same for what `bench_identify`, `bench_identify_port` and an approved add send, and `bench_log` shows both. Session tokens are never written.
- **After a restart** the service reads the journal and the instruments, reports outputs it finds on that it didn't turn on, and reports any intent left without an outcome. Beamfind never repeats a turn-on. It restores pending timers for a [generator](generator.md#the-generator-timer), a [load](load.md#the-loads-timer) or a [Rigol supply](rigol-dp800.md#the-timer).

### An instrument that nobody has confirmed

Beamfind can carry a driver that was written from the manufacturer's manual alone, for an instrument that nobody on the project owns. **Its commands may do something else than the manual says. That includes the turn-off, so keep the panel in reach.** Until somebody has confirmed that model and firmware at their bench, stricter rules hold for it:

- **It takes no call but a turn-off until you accept that,** with [`unconfirmed = true`](bench-file.md) in its entry. Setup asks you. The line stays there, and covers a later firmware too, as long as nobody has confirmed that one. The checks before a restart and before it's removed still read its outputs.
- **Only commands that the driver's catalog has on a page of the manual, for that very model, are sent.** `command_search` shows the page.
- **You approve every turn-on.** No arming grant covers it.
- **When Beamfind connects by itself, it only asks who the instrument is and whether each output is on,** unless a turn-off is due.
- **After a lost reply it's set aside, and only a turn-off reaches it.** That opens the connection again and asks who it is. Only if that fails, it clears the USB connection, once. Nobody has seen what a clear does on such an instrument. The worst we know of is a scope whose USB link hung until it was switched off and on. If it still doesn't answer, stop it at the panel or the power switch. A pending timer stays pending after such a turn-off, and turns its output off once more. All this stays the same once the model and firmware are confirmed.
- **If an answer makes no sense in such a turn-off, every output is reported as unknown,** since the others may be answers to other questions.
- **A notice says so** with the first result on each connection and in `bench_status`.

**A firmware update can bring these rules back,** even for a model that was confirmed on the firmware before. They hold until somebody confirms the new one, and every arming grant for the instrument ends as Beamfind finds it. An entry without the line then needs it.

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

- **An agent with a shell on the lab machine,** or control of your computer. It could open the device nodes itself, edit the bench file or answer the prompt. Beamfind prevents accidents through its own tools; it isn't a security boundary against a determined agent. Keep Claude Code's shell permissions for the lab machine tight, and answer approval prompts yourself.
- **Drivers and the bench file are trusted code and configuration.** A drop-in driver runs with full access to the instruments.
- **Faults in the instrument, the wiring or the load.** That's what fuses, current limits and the stop action are for.
- **Known narrow gaps.** Review found a few timing races and double faults that need a coincidence to matter, such as a lost reply, or a Menu press inside a window of milliseconds to seconds. They're deferred. Use hardware protection, request caps where appropriate and set a timer.

## Bench safety rules

These are the rules the project is developed under. Adapt them to your bench.

- **Know the stop action before you turn anything on.** On a Keithley supply, if the display shows REM, press Menu first to return the panel to local. Then press Output once, but only if some channel's display shows readings rather than OFF; with the outputs off, every channel's display shows OFF. The key toggles, so pressed with the outputs off it turns every enabled channel on. If you aren't sure what's on, use the power switch, which cuts every output at once. With Output Recall on, switching the power back on restores the outputs that were on and any turned off a second or two before the power cut. Keep Output Recall off and check the outputs after power-up (Keithley Series 2200 user manual, pp. 7, 16 and 20).
- **On a Rigol supply**, use the power switch if you're unsure. Otherwise follow the [panel stop instructions](rigol-dp800.md#read-this-first). Its On/Off keys toggle.
- **On the AFG2021**, follow the [panel stop instructions](generator.md#read-this-first). Treat Trigger Out as live even with CH1 off.
- **On an OWON load**, follow the [panel stop instructions](load.md#read-this-first). SHIFT, then On/Off, locks a panel that's unlocked. If you're unsure, disconnect the source.
- **Limit the source as well as the load.** More current can flow before [the load shuts itself off](load.md#if-the-load-shuts-itself-off).
- **Keep the load's cable in its USB port.** That port reports no serial number, so Beamfind finds the load by where it's plugged in. It opens whatever has the same USB IDs there and asks who it is. If you move the cable, [change `usb_port`](bench-file.md#load-limits-and-usb-port).
- **Don't leave a battery on the load unattended.** Beamfind doesn't stop a discharge at a low voltage, and [the load's timer](load.md#the-loads-timer) can miss its deadline.
- **Let only Beamfind talk to an instrument while the service holds it.** On the AFG2021, another client's pipelined queries or small read requests can leave the USB link in a state Beamfind's resync can't clear.
- **Leave the panel alone during configuration.** On the AFG2021, as on either kind of supply, switching a channel on between Beamfind's last off reading and a configure write can let that write change a live output's level.
- **Approve turn-ons yourself, at the bench or within reach of it.** Check the channels, levels and timer in the turn-on prompt. For a generator, check the entire envelope at the declared load. If you approve an arming grant instead, check its channels, limits and duration. Armed calls within those bounds run without another prompt. A grant never covers `meter_current_path`, which always prompts.
- **Never let an agent answer its own approval prompts.** Don't give an agent control of the terminal or desktop where Claude Code runs while it can reach the bench.
- **Choose limits for the wiring and load.** A disconnected supply channel can have a 0 V limit. Use `"none"` only if the channel's full rating is safe for that quantity.
- **Use the [limits tools](bench-file.md#changing-limits-through-beamfind) for changes through Claude.** For a generator, use `afg_limits_lower` or `afg_limits_raise`. For a supply, tighten limits with `supply_limits_lower`. Check the load and the proposed changes before approving `supply_limits_raise`, including any cap it would loosen or remove. Never ask Claude to edit the file or restart the service to change limits.
- **When you rewire,** run `bench_safe` and verify that every output is off. A turn-off alone [doesn't end a grant](#arming-one-approval-for-a-bounded-envelope). Update the wiring, limits, `fixture_revision` and `wiring_date` before using the new setup. [Review the changes with Claude](bench-file.md#changing-the-bench-with-claude) or [edit the file yourself](bench-file.md#editing-the-file-by-hand).
- **Check what's connected before you approve.** Something left on a channel from an earlier job gets powered too. A Keithley's master switch turns on every enabled channel, and the prompt lists them all. A Rigol turns on only the outputs that the prompt lists.
- **Choose a timer for the job.** A Keithley supply runs its own timer. A generator's CH1, a Rigol supply or a load stops on time only if the service is running, the computer awake and USB connected. Approve `"none"` only when you'll be there to turn the output off.
- **Start a stimulus, confirm it's running, then capture or measure.** Never launch them in parallel: a capture can land before the stimulus starts and suggest a fault that isn't there.
- **When something looks wrong, stop first.** Use `bench_safe` from Claude, `beamfind safe` on the lab machine or the stop action at the panel ([Keithley supply](supply.md#read-this-first), [Rigol supply](rigol-dp800.md#read-this-first), [generator](generator.md#read-this-first), [load](load.md#read-this-first)). Both software stops skip the meter and leave Trigger Out live. Check the summary and isolate the circuit from its sources yourself.
- **On the 2230, REM means software has control.** Press Menu to take the panel back; Beamfind then refuses writes until you approve `bench_reclaim`.

## Limitations

- **Built for one bench and one user,** with Claude Code on the lab machine itself or reaching it over trusted ssh. Anyone who can log in as the service's user can reach the instruments directly. An instrument on a network can be reached by every computer on that network, without a password and without Beamfind's prompts. Where the other end offers a lock, Beamfind asks for it, but a lock binds only other VXI-11 programs.
- **A Keithley supply's dead-man timer runs 1 to 60,000 s** (about 16.7 hours). An output that must stay on longer needs `timer_s` `"none"`, approved in the prompt, and then no timer turns it off: you have to. A channel turned on at the panel runs with whatever timer settings the 2230 already holds, which may be left from an earlier Beamfind call; Beamfind sets none for it until an approved `supply_set_live` does.
