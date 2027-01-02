# Using the supply

**This page is for the Keithley 2220 and 2230.** A Rigol DP832, DP822 or DP821 works differently, and so do its keys: see [Using a Rigol DP800 supply](rigol-dp800.md). There are pages for the [HP and Agilent 66xx](hp66xx.md), the [HP E3631A](hp-e3631a.md), the [Korad KA3005P](korad-ka3005p.md), the [OWON SPE](owon-spe.md), the [Siglent SPD3303X](siglent-spd3303x.md) and the [Siglent SPD1000X](siglent-spd1000x.md), too.

## Read this first

**Learn this before you turn anything on. Output is a toggle: pressed while the outputs are off, it turns them on.** Menu doesn't switch the outputs.

**To stop a Keithley 2220 or 2230 supply. Not sure what's on? Use the power switch,** which cuts every output at once. With Output Recall on, outputs come back on when you switch it on again. Otherwise:<br>
**1.** If the display shows **REM** (remote mode, where a computer has control and the panel ignores every key except **Menu**), press **Menu** first to return control to the panel.<br>
**2.** With the outputs off, every channel's display shows **OFF** (Keithley Series 2200 user manual, p. 16).<br>
**3.** Press **Output** once, but only if some channel's display shows readings rather than **OFF**. The key turns every enabled channel on or off together (p. 7), so it toggles: pressed with the outputs off, as after a timer runs out or Beamfind turns them off, it turns every enabled channel on.

**To stop it through Claude,** ask for `supply_output_off` or `bench_safe`. Neither needs an approval of Beamfind's, but Claude Code's ordinary permission may still ask, so [allow both beforehand](install.md#6-choose-which-unmarked-tools-to-allow). Both work while another session holds the supply.

**Keep Output Recall off, and check the outputs after every power-up.** With it on, switching the power back on restores the outputs that were on and any turned off a second or two before the power cut (Keithley Series 2200 user manual, p. 20).

Beamfind includes the following note in the first result on each supply connection.

> If Output Recall is on (Menu > User Settings), outputs that were on when the supply lost power, or were turned off a second or two before, come back on when it powers up; Beamfind can't read that setting.

## The tools

This table lists the 33 tools you have with the supply alone. The example bench adds [twelve for the generator](generator.md#using-the-generator), [nine for the scope](scope.md#using-the-scope), [three for the meter](meter.md#using-the-meter) and [seven for the load](load.md#using-the-load). The three `capture_` tools read saved captures even when no scope is configured.

| Tool | Effect | What it does |
|---|---|---|
| `bench_status` | PASSIVE | Instruments, USB instruments found but not set up, limits, notices, cached outputs, [leases](safety.md#sharing-the-bench-leases-and-the-front-panel), grants and unfinished operations, even while an instrument is busy. Once the panel could be used after a reading, as after an ordinary [hand-back](safety.md#sharing-the-bench-leases-and-the-front-panel), `panel_handed_back_since_read` is true and an output that read off shows `last_read_off`. A notice says when it was read. During a [takeover](safety.md#sharing-the-bench-leases-and-the-front-panel), after you took the panel back, every output shows unknown. Use the instrument's status tool for fresh readings. |
| `bench_scan` | PASSIVE | List the USB instruments connected to the lab machine without sending them anything. Lists USBTMC instruments and USB-serial cables separately. Says what `bench_identify` would do with each USB instrument, and gives the text of a request for support for one Beamfind can't use. |
| `bench_identify` | CONFIGURE | Ask USB instruments that aren't in the bench file who they are, and get the values to add each with. Changes nothing, except that it reads and empties an AFG2021's error list. One that has answered since it was plugged in isn't asked again: its earlier answer is given, with the time. |
| `bench_identify_port` | ENERGIZE, marked | Open one serial port and ask what's on it who it is, with the driver, line settings and speeds you approve, then close it. Turns nothing on. Each call needs approval, even under a grant. |
| `bench_identify_network` | ENERGIZE, marked | Connect to an instrument or an adapter on your network that you name, and ask it who it is. For an adapter, then ask the instrument behind it once, or only listen if it can't say. Turns nothing on. Each call needs approval, even under a grant. |
| `bench_file_read` | PASSIVE | Show the instruments and settings in the bench file as Beamfind last loaded or wrote it. |
| `bench_file_edit` | ENERGIZE, marked | Add, change or remove an instrument in the bench file for the next restart. A new USB instrument's entry is refused if it isn't what the instrument says it is, and so is a serial one's until `bench_identify_port` has had its answer, and one's on your network until `bench_identify_network` has heard it. With `restart: true`, Beamfind then restarts if the bench is idle. |
| `bench_wiring` | CONFIGURE | Correct the notes on what an instrument is connected to, with today's date. Needs no approval, counts at once and sends nothing to the instrument. A changed note ends the approvals that cover it. |
| `bench_restart` | CONFIGURE | Restart Beamfind to load the new instrument list and settings. It [waits for what Beamfind itself is doing](install.md#updating). Names each instrument it couldn't reach, and each output that you turned on, which it leaves as it is. |
| `bench_log` | PASSIVE | The newest audit records |
| `bench_report` | PASSIVE | Put together the report of a [bench sheet](../bench-sheets/README.md), with the serial numbers and names it knows blanked, and a link to the form on GitHub. Sends nothing |
| `bench_reserve` | CONFIGURE | Hold instruments for this session, 1 to 240 minutes |
| `bench_release` | CONFIGURE | Give them back, and hand the panel back. With `end_approval`, also end this session's grant |
| `bench_safe` | CONFIGURE | Request a stop on switchable outputs. Needs no approval of Beamfind's. Skips meters and relay switches |
| `bench_reclaim` | ENERGIZE, marked | End a takeover after you pressed an instrument's local key |
| `bench_arm` | ENERGIZE, marked | Grant an envelope of values until the session ends, or for 1 to 60 minutes |
| `bench_armed_call` | CONFIGURE | Run an energizing tool inside this session's grant |
| `capture_list` | PASSIVE | List up to 50 saved scope captures, newest first |
| `capture_info` | PASSIVE | Read a saved capture's metadata, voltage statistics for each analog channel (with `preview=true`, the signal's outline too), and its digital lines' statistics, first 16 changes and file paths |
| `capture_window` | PASSIVE | Read samples over a time range relative to the trigger, with minima and maxima for longer windows, or the changes on digital lines |
| `command_search` | PASSIVE | Find a command in the instrument's catalog and index |
| `command_query` | PASSIVE | Send a verified query |
| `command_set` | CONFIGURE | Send an ordinary setting. Meter tests can pass current |
| `command_live` | ENERGIZE, marked | Send an energizing setting (none on the 2230 yet) |
| `supply_status` | PASSIVE | Master output, combine mode, and each channel's setpoints, enable, live state, measured volts and amps, cap and timer. It says if a live output is at its current limit, where its voltage isn't held |
| `supply_limits_lower` | CONFIGURE | Tighten bench limits or request a voltage cap |
| `supply_limits_raise` | ENERGIZE, marked | Raise or remove bench limits or drop a managed cap, with approval on every call |
| `supply_configure` | CONFIGURE | Change setpoints and enables of channels that are off, or enter or leave series or parallel mode |
| `supply_output_off` | CONFIGURE | Turn off and verify named channels, or the whole supply if no list is given, a series or parallel pair is targeted, or the combine mode can't be read |
| `supply_preview_output_on` | PASSIVE | What `supply_output_on` needs: the channels that will go live, their setpoints, the bench file's timer if it has one, any required high-voltage text, and `approval_notes`, the lines that your prompt shows |
| `supply_output_on` | ENERGIZE, marked | Turn channels on, each with its own timer for the run, or with none |
| `supply_set_live` | ENERGIZE, marked | Change a live channel's voltage setpoint or current limit, and its timer |
| `supply_setup_save` | DESTRUCTIVE, marked | Save the settings in setup slot 1 to 30 |

## Turning an output on

**The master switch turns on every enabled channel,** not only the one you ask for. So first ask Claude to check `supply_status`: which channels are enabled, and at what voltage. A turn-on enables and disables nothing itself, so it lights what you set up, as the **Output** key does. For a first try, leave everything disconnected. This example has only CH1 enabled.

Then ask: "Set CH1 to 5 V, limited to 0.2 A, and turn it on for ten minutes." These settings fit the [example supply limits](bench-file.md), even once CH1 is [tightened](bench-file.md#changing-limits-through-beamfind) to 5 V and 0.2 A. Claude makes these calls:

```text
bench_reserve(instruments=["supply"], minutes=15, purpose="5 V on CH1", label="board bring-up")
supply_configure(channels={"CH1": {"volts": 5.0, "amps": 0.2, "enabled": true}})
supply_preview_output_on(channels=["CH1"])
supply_output_on(channels=["CH1"], expect={"CH1": {"volts": 5.0, "amps": 0.2}}, timer_s=600,
    notes=["The supply's own timer turns CH1 off 600 s after it comes on, also if Beamfind stops.",
           "CH1's timer was off, and is off again once every output reads off."])
```

With the [allow rules](install.md#6-choose-which-unmarked-tools-to-allow) installed, the first three calls run without a prompt. Check the preview before proceeding. Here `blocked` is empty, `will_go_live` lists only CH1 and `expect` shows 5 V and 0.2 A. The last call uses those readings and a 600 s timer for this job.

Claude Code asks you to approve `supply_output_on`. If you decline, Claude Code sends no turn-on call. If you approve, Beamfind checks the supply again. Before switching on the master it verifies the requested caps, then sets CH1's timer and reads it back. The result reports each channel as on, off or unknown, with its measured volts and amps, its timer, how it was approved (`prompt` or `arming`) and the operation's journal ID.

**When you've finished,** have Claude turn every output off with `supply_output_off()` and verify that each reads off, then call `bench_release(instruments=["supply"])`. The result also says if [voltage is left](safety.md#turning-off-is-never-blocked) on an output that's off.

- **Every enabled channel goes live together.** If CH2 were enabled too, the preview would list it in `will_go_live` with its setpoints, and `supply_output_on` would refuse a call that doesn't name it, so the prompt shows you everything that will light. Claude tells you about the others, and disables one or changes it only if you ask.
- **A disabled channel stays off.** The preview and the result name it. Stopping a channel by name while another is enabled, as in `supply_output_off(channels=["CH2"])`, disables it. If no other is enabled, or you name none, the main switch goes off, as with the supply's Output button, and the channels stay enabled. To enable one again, turn the whole supply off with `supply_output_off()`, then use `supply_configure`.
- **Output-on works only with the master off.** To bring a channel in later without turning anything off, have it on at 0 V from the start and raise it with `supply_set_live`, which asks you. Each channel keeps its own timer, and the result says if another ends sooner. A channel at 0 V is still on, so it can take current from a battery, a charged capacitor or another supply connected to it: use this only with nothing on it that holds a voltage.
- **To change a live channel,** `supply_set_live` takes the new values, the channel's current setpoints (`expect_before`) and, if you want another timer, a `timer_s`, and asks you. `timer_s` is the most the channel may stay on after the change. Without it, the channel's timer stays as it is.
  - **The timer counts from when the channel went live,** and a change doesn't restart it. So Beamfind adds the time that it knows the channel has been live to `timer_s`, and reads the timer back before it writes new values. If it can't be sure of that time, the channel may go off sooner than `due_by`, and the notes say so. <!-- untested: keithley-timer-was-off -->
  - **When it's refused.** If that sum could already be over, or would pass the supply's 60,000 s, nothing is written, and the refusal says what would fit.
  - **When it turns off.** The result's `due_by` is the latest the timer will turn the channel off, as long as the timer settings it verified stay in effect; it's empty if the timer didn't read back armed or the channel reads off.
  - **To keep the count between calls,** reserve the supply before turning the channel on. It then stays in remote, where nothing can restart the count unseen.
  - **No timer.** `timer_s` `"none"` turns the channel's timer off instead, with your approval in the prompt only.

## The supply's timer

A turn-on sets a timer only if you ask for a time, from 1 to 60,000 s, or the bench file has `timer_default_s`. Without one it switches the timer of each channel it turns on off. **The supply runs this timer itself,** so it counts even if Beamfind stops. **It's for that run only.** Once every output reads off, Beamfind sets it back: on with its old time if it was on before, else off. Your prompt says which. It can run past the end of a grant. With `"none"` you have to turn the output off. The [protections](safety.md#protections-the-instrument-enforces-itself) on the safety page have the whole rule.

- **It goes back a second or so after the stop,** and takes the panel for that moment.
- **If the timer itself ends the run,** Beamfind notices only at the next call to the supply, and sets it back behind that. Until then a channel that you turn on with the **Output** key is timed too.
- **A timer that you change at the panel meanwhile is yours.** Beamfind leaves it alone.
- **If you take the panel back during a run,** it goes back only after you approve `bench_reclaim`. A notice says so.
- **While the main switch is on,** they wait, even if every output reads off. That can happen after a stop of a single channel. `supply_output_off` without channels ends it.
- **While CH1 and CH2 are joined,** CH2's waits until they're separate again.
- **A timer left by an older Beamfind** goes off once, if it still has the time that one set.

## Series and parallel

Check the wiring yourself before changing modes. Beamfind cannot tell how the terminals are connected. With the master and every output verified off, use `supply_configure(combine="series")` for `V1+V2` (60 V, 1.5 A) or `supply_configure(combine="parallel")` for `I1+I2` (30 V, 3 A). Use `combine="off"` to return to independent channels before switching modes. CH1 and CH2 must also each measure under 0.1 V, entering a mode or leaving one. The change connects the two outputs to each other inside the supply, so a battery or a charged capacitor on one could drive the other even with every switch off. If one has voltage on it or can't be measured, Beamfind refuses and says which. CH3 only has to read off. On the bench-tested 2230, a remote mode change reset the pair on entry and both members on exit to 1 V and 0.1 A, before any settings requested in the same call. Beamfind refuses a mode change if that reset would be above the limits set for the destination; raise them with `supply_limits_raise`, then try again. You can still turn the outputs off. For supplies that may sum or copy settings, Beamfind also lowers and verifies any setpoints that could exceed the new limits. <!-- untested: keithley-combine-lowers --> Check the resulting setpoints, enables and caps in `supply_status`.

Name the combined output in calls. While paired, CH1 means that output and uses its limits and high-voltage line. In `supply_status`, CH1 shows the combined output's limits and CH2 keeps its own. A grant must name the combined output explicitly. CH2 accepts only a turn-off. Every turn-on must include the pair. Turning the pair off by either member or its combined name stops the whole supply, including CH3.

Before changing a combined setpoint, `supply_configure` must verify both members off. It checks the master and CH1's state, then confirms the mode again. CH2 has no state of its own while paired. If the mode has changed or can't be read again, both are unknown. The same checks apply to status and idle readings. While paired, either member reads off only when the master does.

CH1's timer controls the pair. If the pair reads unknown after a live change, `supply_set_live` keeps the verified timer's `due_by`. With the timer disabled, `bench_status` lists both CH1 and the live combined output under `no_timer`. After a turn-off, even one naming only CH3, `supply_output_off` reports any change in combine mode.

The combined rows start at zero in the example file. Beamfind enforces their limits in software. An active cap on CH1 can restrict the pair further. Check the preview for a missing cap. When you leave the mode, Beamfind tries to restore each managed member cap. If a cap remains unconfirmed, turning the pair on is blocked until Beamfind verifies the cap in independent mode.

## The high-voltage line

A turn-on needs extra confirmation when any voltage setpoint is **strictly above** its row's line. A live change needs it whenever the resulting voltage exceeds the line, even if only the current changes. Both `supply_status` and `bench_status` warn about high setpoints even while the output is off.

Copy `high_voltage` from `supply_preview_output_on` word for word into `supply_output_on` or `supply_set_live`. Omit it when the preview returns `null`. To preview new setpoints, pass them as `proposed`. For example, to check a live change from 5 V to 35 V in series, use this read-only call.

```text
supply_preview_output_on(channels=["V1+V2"], proposed={"V1+V2": {"volts": 35, "amps": 0.1}})
```

At the default line the text is `CH1 (V1+V2, series): 35 V, above your 30 V high-voltage line`. The preview leaves the supply settings alone. Its `expect` still shows held setpoints and `blocked` still describes a turn-on. Check the text in Claude Code's permission prompt. **Only that prompt can approve a crossing.** The text grants no authority, chat cannot approve it, and an armed call cannot cross even if its grant covers the voltage.

## Under an arming grant

A grant must cover every enabled channel, those at 0 V too, or the turn-on is refused. With the master off and only CH1 enabled, try 3.3 V and 0.2 A on CH1 for ten minutes. The grant allows up to 5 V and 0.2 A, which also fits CH1's limits once they're [tightened](bench-file.md#changing-limits-through-beamfind) to those values.

```text
bench_reserve(instruments=["supply"], minutes=15, purpose="3.3 V on CH1", label="load sweep")
bench_arm(envelope={"supply": {"CH1": {"volts": 5.0, "amps": 0.2}}}, minutes="until the session ends", label="load sweep")
supply_configure(channels={"CH1": {"volts": 3.3, "amps": 0.2, "enabled": true}})
supply_preview_output_on(channels=["CH1"])
bench_armed_call(tool="supply_output_on", arguments={"channels": ["CH1"], "expect": {"CH1": {"volts": 3.3, "amps": 0.2}}, "timer_s": 600, "notes": ["The supply's own timer turns CH1 off 600 s after it comes on, also if Beamfind stops.", "CH1's timer was off, and is off again once every output reads off."]})
```

`bench_arm` prompts once. Give `minutes` a number from 1 to 60 instead if you want the grant to end by itself. Check that the preview shows no blockers and only CH1 would go live. Copy its `will_go_live` into `channels` and its `expect` into the turn-on request. The `expect` values describe the setpoints already on the supply. Use `supply_configure` to set them while CH1 is off.

`bench_armed_call` needs no further safety prompt for this turn-on. The usual state and limit checks still apply, including active voltage caps. The setpoints must fit the grant. If it has a time limit, at least 600 seconds must remain on it at commit. A grant never allows `timer_s` set to `"none"`.

**Turning the outputs off, or releasing the supply, [doesn't end the grant](safety.md#arming-one-approval-for-a-bounded-envelope).** Claude can turn them on again without asking. When you've finished, and before you touch the wiring, turn the outputs off and call `bench_release(instruments=["supply"], end_approval=true)`: it ends this session's grant and releases the supply. If another session may have a grant too, or you aren't sure, run `bench_safe`: it ends every grant and asks every switchable output on the bench to stop, whoever uses it. Verify that every output reads off.

## Limitations

- **Beamfind owns the 2230's error queue.** Every sequence that enters remote clears its status registers and error queue (`*CLS`).
