# Using the load

An electronic load makes no voltage, but with its input on it draws current from whatever it's connected to. So turning on a load's input needs your approval too. That approval also lets the session change the load's setting later without asking, as the prompt says.

These tools drive the four constant modes of an OWON OEL15, OEL30 or OEL60. [INSTRUMENTS.md](../INSTRUMENTS.md#owon-oel-owon_oel-driver) lists the models and what isn't supported.

**A BK Precision 8500 or an ITECH IT8500+ has [a page of its own](bk-8500.md). Read it before you plug in a cable:** an ordinary RS-232 cable can damage one. They have the same tools, but another way to stop them at the panel, and at some of their limits they hold and go on drawing. Where this page tells how a load behaves, it's the OWON.

- The **setting** (`setpoint`) is what the load aims for. A weak source may not reach it.
- A **shutoff setting** (`max_volts`, `max_amps` or `max_watts`) is what makes the load turn itself off.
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

**To add a load,** Claude first calls `bench_identify_port`, which needs your approval each time. It opens the port you approve, asks the load who it is and closes the port. It turns nothing on. Beamfind lowers DTR and RTS on that port. They may pulse as it opens, which resets some boards, so check that the port is the load's.

## Read this first

**Learn this before you turn anything on. On/Off is a toggle: pressed while the input is off, it turns it on.** SHIFT alone doesn't switch the input.

**To stop an OWON OEL15, OEL30 or OEL60 load. Not sure? Disconnect the source,** or switch the load off, which stopped the current on the OEL1520 we tested. If you only disconnect the source, the input stays on, and draws again as soon as the source comes back. Otherwise:<br>
**1.** Look for the lock icon on the screen. If it shows, press **SHIFT**, then **On/Off**, to unlock the panel. If it doesn't, skip this: SHIFT then On/Off would lock the panel.<br>
**2.** Press **On/Off** once, but only if the screen shows **ON**. That key toggles, and also turns the input on (OWON *OEL15/30/60 Series User Manual*, V1.0.5, pp. 5 and 17).

The OEL85 isn't supported, and [stops differently](../INSTRUMENTS.md#owon-oel-owon_oel-driver). <!-- untested: owon-oel85 -->

A stop at an unlocked panel [doesn't end a grant](safety.md#arming-one-approval-for-a-bounded-envelope). **The input can keep drawing if Beamfind crashes, the lab machine sleeps or the USB link drops.**

## Turn the load on

1. With the source off, wire the load to it and check the polarity. Take off any other load. Set a current limit on the source.
2. Switch the load on and call `load_status`. Check that `input`, `short` and `remote_sense` read off and `test_program` reads `normal`. Find out why if one reads unknown or a shutoff setting reads 0. If your bench file has a number as a limit, a new load usually warns that its own shutoff is above it. That's expected: the next `load_input_on` sets it.
3. Turn the source on. The preview reads its voltage, to see whether the load's own shutoffs would be in the way.
4. Ask for a preview. This one is for 0.1 A from a 5 V supply.

   ```text
   load_preview_input_on(mode="cc", setpoint=0.1)
   ```

   `setpoint` is in amps for constant current (`cc`), volts for constant voltage (`cv`), ohms for constant resistance (`cr`) and watts for constant power (`cp`). If `arguments` is null, follow `blocked` and preview again.
5. Have Claude pass the returned `arguments` unchanged to `load_input_on`. The prompt shows this for an OEL1520 with its own shutoffs, and `"none"` for every limit in the bench file:

   ```json
   {
     "mode": "cc",
     "setpoint": 0.1,
     "timer_s": "none",
     "notes": [
       "Turn on the load with a 0.1 A target.",
       "With the input on, this session may set 0.1 A or less without asking.",
       "Beamfind sets no shutoff. The load's own stay at 155 V, 22 A and 320 W.",
       "No timer. The input can stay on indefinitely."
     ]
   }
   ```

   Read every note, and check that the source and the wiring can take this.
6. About a second later, call `load_status`. The load can shut off just after `load_input_on` returns.
7. When you've finished, call `load_input_off` and check that it reads off. Then turn the source off and release the load.

**If a turn-on fails partway or the input reads unknown, treat it as on.** Beamfind doesn't undo it at once. Don't wait for a timer. Call `load_input_off` now. If you still can't confirm off, [stop it at the panel](#read-this-first) or disconnect the source.

**Turning the source off doesn't turn the load off.** The input stays on, and draws again as soon as the source comes back.

**Beamfind sets only what you ask for.** "100 ohms, 1 A max" is `mode="cr", setpoint=100, max_amps=1`. Then the prompt says that the load should shut off at 1 A, and that its own shutoff goes back to 22 A afterwards. `max_volts` and `max_watts` do the same for volts and watts, and `timer_s` sets a timer. There are two more reasons for which a turn-on sets a shutoff, and the prompt names each:

- **Your bench file has a number.** That limit is the load's shutoff too, and it stays in the load.
- **The load's own is too low for what you asked for.** Then it's raised to your bench limit or the model's rating for this run, and goes back.

**In `cc` a load can shut off right at its amps.** So "1 A, 1 A max" is refused, and Claude asks you what you want: a little less, a higher shutoff or none. Leave at least 10% above the current you expect: the current can pass a level that close while it rises, and the preview warns you. The OEL1520 we tested shut off at 0.101 A for a 0.1 A target, and ran at 0.11 A.

Beamfind won't turn the input on after [the load has shut itself off](#if-the-load-shuts-itself-off), until you switch it off and on. It won't either while SHORT or remote sense is on, while a test program is selected, or if it can't read one of them. Change those at the panel, after the session that holds the load, if any, releases it with `bench_release`. SHORT has its own key on the OEL1520 we tested, though the manual describes SHIFT with 1 (OWON *OEL15/30/60 Series User Manual*, V1.0.5, p. 17). While SHORT is on, that load ignores a mode change, and Beamfind tells you so. **Don't press SHORT with the input on.** We haven't tested whether the load still shuts itself off then. <!-- untested: owon-short-live -->

## What a load's approval allows

You approve a mode, a setting, and what you asked for beside that. Later the session may change the setting without asking, but only so that the load draws less. **For more, ask for a range:** with `change_to=2` a sweep in `cc` can go up to 2 A.

| Mode | What the load does | What the session may set without asking |
|---|---|---|
| `cc` | Draws the set current | That current or less |
| `cv` | Pulls a higher source voltage down toward the setting, and draws whatever current that takes | That voltage or more |
| `cr` | Acts as a resistor, so a lower resistance draws more | That resistance or more |
| `cp` | Draws the set power, so its current rises as the voltage falls | That power or less |

**In `cv` and `cr` the setting doesn't limit the current.** Without `max_amps` only the source does.

For example, `load_configure(setpoint=0.05)` halves the target above, which draws less. The result says whether the input read on just after the change, and names a shutoff that had happened by then. If the change made the load shut itself off, the approval ends. The load can take about half a second to do that, so call `load_status` about a second later to check that the input is still on and what it draws. A change doesn't extend the timer. To draw more than you approved, or to change the mode or a shutoff, turn the input off and approve a new turn-on.

`load_status` shows the approval as `cover`. It ends when:
- the input reads off or unknown, or a read of it fails;
- Beamfind accepts `load_input_off`, starts any other turn-off, or runs `bench_safe`;
- the timer's deadline passes, or the grant behind the approval ends;
- the panel is taken back, the load reconnects, an identity check fails or the service restarts;
- any reading shows that the load shut itself off, even if the input still reads on;
- a change can't be confirmed, or finds something you didn't approve, such as another mode, another shutoff setting or SHORT.

A request past the approved range is refused, and the approval stays. **The input can still be on after the approval ends.** Use `load_input_off`, then preview a new turn-on. If someone turns the input off and on again at the panel between two reads, Beamfind doesn't notice and the approval stays.

## Grant repeated turn-ons

1. Preview with the grant you want, such as `load_preview_input_on(grant={"INPUT": {"volts": 6, "amps": 0.2}})`.
2. Have Claude call `bench_arm` with those bounds under `load` in `envelope`, a `label`, `minutes` (`"until the session ends"`, or 1 to 60), and the returned `grant_notes` copied into `notes`. Check them in the prompt.
3. Preview each turn-on again under the grant. Each call under a grant sets its shutoffs and a timer. The preview fills in the grant's volts and amps and a timer that fits, unless you ask for less. With under 40 seconds left on that, request a new grant.
4. Pass the returned `arguments` to `bench_armed_call` with `load_input_on`.

**Turning the load off [doesn't end the grant](safety.md#arming-one-approval-for-a-bounded-envelope).** When you've finished, and before you touch the wiring, turn the load off and call `bench_release(instruments=["load"], end_approval=true)`, which ends this session's grant. If another session may have a grant too, or you aren't sure, run `bench_safe`: it ends every grant and stops everybody's outputs.

## The load's own shutoffs go back

A turn-on sets the load's shutoffs for that run only. Beamfind reads what they were first, and **sets them back by itself once the input reads off,** a second or so after the stop. So at the panel you find what you had there before, but never more than a limit with a number in the bench file.

- **It takes the panel for that second,** and then hands it back, unless a session holds the load.
- **What you changed at the panel since is yours.** Beamfind sets back only what still reads as its turn-on left it.
- **If you take the panel back during a run,** they stay as that turn-on set them until you approve `bench_reclaim`. A notice says what they'd go back to, and you can set them yourself.
- **After the load has shut itself off,** Beamfind writes nothing to it until you've switched it off and on. They go back behind the next call after that.
- **If the connection was lost during the run** and the stop had to make a new one, they go back behind the next call.
- **After a restart of the service or a crash** they go back too: what they were is on disk before the turn-on sends anything.
- **A turn-on by Beamfind 0.6 or older didn't note what they were.** If the load still has what one of those set, they go to your bench limits, or to the model's rating where there's none, once.

## If the load shuts itself off

The panel calls this a trip: OVP for voltage, OCP for current and OPP for power. On the OEL1520 we tested, voltage and current shut the input off at the setting itself. Power held at its setting for 5 s, in constant current and in constant power, so Beamfind expects a shutoff only above it. **Shutting off took up to about half a second, and more current can flow until then.** So limit the source too.

Beamfind doesn't watch the load between calls. Call `load_status` and check `trip_flags`. A null flag couldn't be read. The input can go on reading on for about a second after a shutoff has stopped the current. So when a turn-on or a change sets a flag, Beamfind reads the input again for up to 1.5 s, and its result names the shutoff. A turn-off sent within about a second of a shutoff can read on for the same reason. Call it again a second later.

- **Find the cause, then switch the load off and on at its power switch.** Until you do, Beamfind refuses to turn the input on, by prompt or under a grant, and the preview says why. `load_status`, `load_input_off` and `bench_safe` still work.
- **If Beamfind can't read whether the load shut itself off,** it refuses that call too. Try again.
- **If it shuts itself off again as soon as it's back on,** the source may be above a shutoff setting that the load kept. Turn the source off, then switch the load off and on. Turn its input on from a preview, and bring the source back last. That preview can't see the source's voltage, so give `max_volts` and `max_amps` yourself, with room for what the source will show.
- **Nothing else is sure to clear a shutoff.** On the OEL1520 we tested, the power switch cleared one for high current every time. Turning the input on again seldom did: in nine of ten tries the load came back shut off. Turning the input off didn't clear it, nor did the ENTER key that the manual gives (p. 21). We haven't tried the power switch after a shutoff for voltage or power. <!-- untested: owon-other-trips -->
- **Don't cause another shutoff before you've switched it off and on.** A test that did crashed the load's firmware once. Another time it crashed as Beamfind turned its input off after a shutoff. It restarts by itself then, and Beamfind shows its input as unknown until it has read it again.

## The load's timer

**Beamfind runs this timer in software.** Choose `timer_s` from 10 to 60,000 seconds. **Without one the load has no timer,** unless the bench file has a `timer_default_s`. The prompt then says where the time comes from. It starts before Beamfind sets the load up, which takes a second or two, sometimes longer. Time asleep counts toward it. Under a grant each call needs a timer.

**Without a timer, turning the input off is up to you.** With a battery on the load, ask for one: a session that ends or crashes leaves the load on, and it discharges the battery flat. When the Beamfind service is stopped or restarted in the ordinary way, it turns off a load that a Beamfind turn-on left on, with a timer or without. One that you turned on at the panel stays on, and so does one that was on before the service started.

**The load can draw past its deadline.** Beamfind can't turn it off after a crash, while the lab machine sleeps or while the USB link is down. It tries again every 10 seconds, when the load reconnects and after a restart. If the timer itself stops, or can't be restored after a restart, a notice says so, as for [the generator's](generator.md#the-generator-timer). Turn the input off yourself then.

**Only a turn-off by Beamfind that reads off ends the timer,** or a confirmed new turn-on, which replaces it. After an uncertain turn-on, or one that made the load shut itself off, the earliest pending deadline applies. If the timer runs out while a call is changing the load, that call sends no further setting and says so. The input is off by then, so look at `load_status` before you ask again. After a shutoff or a panel stop, call `load_input_off`, since a pending timer blocks a restart.

**When the service stops,** it tries at once to turn off a load whose timer is pending. A load with no timer is left as it is, and so is a generator unless its own timer comes due first. If the service log says off wasn't confirmed, check the panel at once, then run `bench_safe` when the service is back.

## The load's panel

The load answers readings only under remote control, which locks its keys. **Each time Beamfind takes control, the panel returns to its home screen and an edit in progress is lost.** No setting changes.

- **Before a session holds the load and has changed something on it,** Beamfind takes control for each read, then hands the panel back. That includes `load_status`, a preview, start-up and the check before a restart. `command_query` never takes control.
- **After a change, while the session holds the load,** the panel stays locked. `bench_release` hands it back. A turn-off hands it back too, unless Beamfind already had control.
- **To take the panel back,** press SHIFT, then On/Off. The input stays as it was. At its next call Beamfind ends the hold, any grant on the load and the approval to change its setting. Changes wait until you approve `bench_reclaim`, and `load_status` shows the input as unknown until then. Turning it off still works.
- **Your own lock looks the same as Beamfind's.** Beamfind unlocks it when it hands the panel back. If you take the panel, change something and lock it again between two calls, Beamfind doesn't see that you took it. It still reads the load again before it turns the input on or changes its setting.

## Its rear port

The load's USB port gives no serial number, so Beamfind knows the load by the computer's USB port that it's plugged in to. A USB-RS232 cable to the DB9 socket on the back can have a serial number of its own. Then you can plug it in anywhere.

**Never use a ready-made RS-232 cable there.** Only three pins of that socket are RS-232. The others are a trigger input, a trigger output and RS-485 (OWON *OEL15/30/60 Series User Manual*, V1.0.5, p. 23), and a full cable puts its voltage on two of them. Take a USB-RS232 cable with bare wires and a male DB9 plug with screw terminals, and connect three wires:

| Pin | What it is | FTDI USB-RS232-WE cable |
|---:|---|---|
| 2 | The load sends | Yellow (RXD) |
| 3 | The load receives | Orange (TXD) |
| 5 | Ground | Black |

Insulate each of the other wires, red, brown and green on that cable.

**Measure before you connect the cable.** With the load on, pin 2 against pin 5 has to be clearly negative, about −5 V or lower. That's RS-232, as on the OEL1520 we tested. The manual says RS-232 but also gives 3.3 V as typical (p. 23). If you measure about +3.3 V, don't connect an RS-232 cable: it can damage the load. <!-- untested: owon-rear-levels -->

- **The panel's settings are the same:** SCPI and 115200 baud.
- **Unplug the load's USB cable.** Nobody has tried both ports at once. <!-- untested: owon-both-ports -->
- **The cable is for this load alone.** Beamfind asks for the load's serial number when it opens the cable's port, and wouldn't notice another load on the same cable after that.
- **To move a load that's already in the bench file,** turn its input off, connect the rear port, and have Claude remove its entry and add the load like a new one. One restart at the end is enough. An entry's cable can't be changed.

## If the load doesn't answer or blocks a restart

Follow the first line that fits what Beamfind reports. If another problem shows up, come back to this list.

- **Not answering:** this blocks a restart only if a timer is pending or a stop is under way. Check whether the load is switched on. If it's off, switch it on and call `load_status`. If it's on, treat its input as on and [stop it at the panel](#read-this-first).
- **Set aside after a fault:** call `load_input_off` and verify off.
- **The panel has control or was taken back:** approve `bench_reclaim` when you're ready to give control back. A power cycle can look the same to Beamfind.
- **Turned on by Beamfind, or a timer pending:** once it may go off, call `load_input_off` and verify off. An input that you turned on yourself doesn't block a restart.

Then call `bench_release` and try `bench_restart` again. If the load is gone for good, have Claude remove it, and it blocks nothing any more. If it only has to stay off, do the whole-bench checks before [forcing the restart](install.md#forcing-a-restart).

The load's power switch stops its current. Switched off with its input on, the OEL1520 we tested came back with the input off, the panel unlocked and its settings kept.

To take the load off the bench, [remove its entry](bench-file.md#changing-the-bench-with-claude) and restart before you unplug it.
