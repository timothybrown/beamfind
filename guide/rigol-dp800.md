# Using a Rigol DP800 supply

This page is for the Rigol DP832, DP822 and DP821, each with or without an A at the end. For a Keithley 2220 or 2230, see [Using the supply](supply.md). If you have both, start with [what's different](#if-you-also-have-a-keithley).

> [!WARNING]
> **We haven't tested this on a real supply yet.** Beamfind's commands for the DP800 come from Rigol's manuals, and we've tested them only on a simulated one. **That includes the turn-off.** So stay within reach of the supply, and use its power switch if in doubt. We still have some questions, above all what the supply says of an output after a shutoff has tripped. <!-- untested: dp800-trip-state --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/rigol-dp800.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then.

On this page, UG is Rigol's *DP800 User's Guide* (UGH04109-1110) and PG its *DP800 Programming Guide* (PGH03109-1110).

## Read this first

**Learn this before you turn anything on. Each output has two keys: one selects it, and the other, On/Off, switches it.** On/Off is a toggle: pressed while the output is off, it turns it on.

**To stop a DP800 at the panel. Not sure what's on? Use the power switch.** The same if it's on [its network port](#over-your-network) and seems to hang, or its screen and Beamfind disagree: don't go by the screen or the keys then. Otherwise press the **On/Off** key of each output that's on, and only of those.

- If a key does nothing, use the power switch. These keys work while a computer has control (PG p. 2-121), but somebody can have locked them (UG p. 2-70).
- Don't use the key for all outputs. It can turn them all on (UG p. 1-5).
- A dark screen doesn't mean that the outputs are off. The supply can blank its screen by itself (UG p. 2-58).

**To stop it through Claude,** ask for `supply_output_off` or `bench_safe`. Neither needs an approval of Beamfind's, but Claude Code's ordinary permission may still ask, so [allow both beforehand](install.md#6-choose-which-unmarked-tools-to-allow). Both work while another session holds the supply.

**An output can stay on if Beamfind stops, the lab machine sleeps or the USB cable comes out.** [Over your network](#over-your-network) the supply's port can hang as well. The timer is Beamfind's, not the supply's.

**Never connect a battery, a charged capacitor bank or another supply to an output.** The supply can only give power, not take it in (UG p. III).

## Before the first turn-on

Beamfind can't switch these off for you. See at the panel that each is off:

- **Timer and Delayer** of each output. Select the output and press the **Timer** key: that opens their page, and the menu there switches each (UG p. 2-15). They change or switch an output by themselves.
- **Trigger inputs** D0 to D3, if your supply has that option: **Enable** has to be off for each line (UG pp. 2-38 and 2-39). A signal there can switch an output.
- **On a DP832, Track** has to say Off for CH1 and for CH2, and Utility > System > Track Set > On/Off has to say Disable (UG pp. 2-11 and 2-12). They copy a voltage or a switch from one to the other.

While Beamfind finds a timer, a delayer or a trigger input on, it sets nothing and turns nothing on. Tracking and sync block only CH1 and CH2. `supply_status` with `full` shows what is on.

## The tools

They start with the name your supply has in the bench file, here `supply`.

| Tool | Effect | What it does |
|---|---|---|
| `supply_status` | PASSIVE | Read each output: on or off, its settings, what it gives and its timer. It says if one is at its current limit, where its voltage isn't held. With `full`, also the supply's options and what could change an output by itself |
| `supply_configure` | CONFIGURE | Set the volts, the amps or both of one output that's off |
| `supply_preview_output_on` | PASSIVE | Prepare the exact arguments for `supply_output_on`, or say what blocks it |
| `supply_output_on` | ENERGIZE, marked | Turn on the outputs you name, and no other |
| `supply_set_live` | ENERGIZE, marked | Change an output that's on, and its timer |
| `supply_output_off` | CONFIGURE | Turn off the outputs you name, or all of them, and read them back |
| `supply_limits_lower` | CONFIGURE | Tighten the bench limits, or ask for the supply's own shutoffs |
| `supply_limits_raise` | ENERGIZE, marked | Loosen the bench limits |

**You approve every call of a marked tool in Claude Code's prompt.** No [arming grant](safety.md#arming-one-approval-for-a-bounded-envelope) covers this supply. The `bench_` and `command_` tools are the same as [for the Keithley](supply.md#the-tools). Direct commands only read.

In `supply_status`, a null reading wasn't read, and `unknown` isn't off.

## Turn an output on

Leave everything disconnected for a first try. These settings fit the [example limits](../deploy/examples/supply-rigol.toml): 6 V and 1 A on CH1, with both of the supply's own shutoffs.

1. Ask: "Set CH1 to 5 V, limited to 0.5 A, and turn it on for ten minutes." Claude makes these calls:

   ```text
   supply_configure(channel="CH1", volts=5, amps=0.5)
   supply_preview_output_on(channels=["CH1"], timer_s=600)
   ```

   If the preview's `arguments` is null, `blocked` says why and what to do.
2. Claude passes the `arguments` unchanged to `supply_output_on`, and Claude Code asks you. The prompt shows this:

   ```json
   {
     "channels": ["CH1"],
     "expect": {"CH1": {"volts": 5.0, "amps": 0.5}},
     "timer_s": 600.0,
     "notes": [
       "Beamfind is untested on this supply. Stay within reach of its keys.",
       "After your Yes, power can take 15 seconds to come on. Leave the panel alone until then.",
       "Beamfind tries to turn CH1 off within 600 s of switching it on. CH1 stays on if Beamfind, the computer or USB fails.",
       "CH1's over-voltage shutoff goes from off to 6 V, give or take 0.53 V.",
       "CH1's over-current shutoff goes from off to 1 A, give or take 0.51 A.",
       "CH1 comes on at 5 V, limited to 0.5 A."
     ]
   }
   ```

3. Read it, line by line:
   - **`channels`** are the outputs that come on, in that order. Is something still connected to one of them from an earlier job?
   - **`expect`** is what each is set to now. If it has changed by the time you say yes, nothing is turned on.
   - **"After your Yes …"** Beamfind first reads everything again and sets the shutoffs. [Don't touch the panel](#from-your-yes-until-power-is-on) until the result is there.
   - **"Beamfind tries to turn CH1 off …"** is the [timer](#the-timer). With `"none"` the line says that CH1 can stay on for good.
   - **The two shutoff lines** say what your Yes does to the [supply's own shutoffs](#the-supplys-own-shutoffs), and how inexact they are.
   - **The last line** is what happens. It stands last because a long prompt opens at its end.
4. The result says which outputs read on, what each gives, and when the timer ends. Read its `notes`: if something didn't go as you approved, it's there. Look at every output, not only the ones you named.
5. When you've finished, have Claude call `supply_output_off()`, and check that every output reads off.

**A prompt can have more lines:**

| Line | What it means |
|---|---|
| "CH1 is set to 5 V, so it may shut off at once." | The volts are so close to the over-voltage shutoff that it can act straight away. Raise the limit, or set less |
| "CH1's over-voltage shutoff has tripped. Yes clears it. Do you know why it tripped?" | It shut the output off earlier. Find the cause first |
| "… stays at 3.6 V, give or take 0.52 V, tighter than your limit." | It's already set lower, at the panel or from an earlier limit. Beamfind leaves it |
| "… stays at 5.2 V, give or take 0.53 V, set at the supply." | It's on at the supply, though the bench file doesn't ask for it. Beamfind leaves it |
| "If one doesn't come on, the others stay on without it." | You're turning on more than one |
| "Its network port is known to hang. Then only its power switch turns it off." | The supply is on [its network port](#over-your-network). Stay near its power switch |
| `high_voltage`: "CH1: 48 V, above your 30 V high-voltage line" | The output is above the bench file's [high-voltage line](bench-file.md) |

**If the result says that an output may be on, or reads unknown, treat it as on. The same goes for an error.** Call `supply_output_off`. If you still can't confirm off, use the power switch.

### Several outputs

Name them in one call, such as `channels=["CH1", "CH2"]`. They come on in that order, one right after the other. If one doesn't come on, the others stay on, and the result says so first. You can turn on another later, with a call of its own.

### From your Yes until power is on

**Leave the panel alone. Changed your mind? Use the power switch.** The On/Off key would turn the output on.

Beamfind looks at the volts, the amps and the shutoffs a last time about 2 seconds before power comes on, or 6 seconds with three outputs. It looks at timers, delayers, trigger inputs, tracking and sync up to 15 seconds before. These times are for a supply that takes 0.2 s to answer, which is our guess. <!-- untested: dp800-answer-time -->

- **If somebody changes the volts, the amps or a shutoff after that,** the output comes on all the same. The result then says that it isn't as you approved it, and how to turn it off.
- **If somebody switches on tracking, sync, a timer, a delayer or a trigger input after that,** Beamfind doesn't notice.

## Change an output that's on

`supply_set_live` changes the volts, the amps or both. With `timer_s` it also sets a new timer, or none. Without it the timer that's running goes on. It asks you each time. For example, this takes CH1 from 5 V to 4.5 V:

```text
supply_set_live(channel="CH1", expect_before={"volts": 5, "amps": 0.5}, timer_s=600, volts=4.5)
```

Check in the prompt what CH1 is set to now (`expect_before`), the new timer if there is one, and the new value at the end. The prompt has no notes, so it doesn't warn you if the new volts are close to a shutoff, or if `"none"` leaves the output on for good. If CH1 isn't on, or isn't set to that any more, nothing is changed. This never turns an output on, and never changes the supply's own shutoffs.

If the new volts are above the output's [high-voltage line](bench-file.md), the call needs `high_voltage` too, with the line that a turn-on's prompt would show, such as `CH1: 36 V, above your 30 V high-voltage line`. Without it nothing is changed, and the refusal gives the text for the next call.

## The supply's own shutoffs

The panel calls them OVP, for over-voltage, and OCP, for over-current. With one on, the supply turns an output off by itself when it goes over that level. Your bench file asks for them with `supply_volts_cap` and `supply_amps_cap`.

- **Beamfind sets them only as it turns an output on,** to your bench limits. It never loosens one that's on and tighter, and never switches one off.
- **They aren't exact.** Rigol gives 0.5% and 0.5 V, or 0.5% and 0.5 A, either way (UG p. 5-3). For the DP822 it gives no figure.
  - **An over-current shutoff under about 0.5 A tells little.** One at 0.3 A may act only at 0.8 A, or with hardly any current. The current you set still limits the output, and far more exactly.
  - **Leave room above the voltage you use.** With 5 V and a shutoff at 5.5 V, the output can shut off at once. We suggest 1 V.
- **The most you can set is then a step below your limit.** With 6 V, that's 5.99 V, or 5.999 V on a supply with Rigol's high-resolution option.
- **If one trips,** the output goes off. `supply_status` doesn't say why: the next preview does. Find the cause. Then the next `supply_output_on` clears it, and its prompt says so.
- **After a trip the output may stay blocked.** Rigol's guide can be read that way (PG pp. 2-59 and 2-93), and nobody has tried. The result says so. Then switch the supply off and on at its power switch. <!-- untested: dp800-blocked-after-trip -->
- **Beamfind doesn't watch between calls.** After a trip its timer goes on, so call `supply_output_off` too.

## The timer

**Beamfind runs this timer, not the supply.** Choose `timer_s` from 30 to 60,000 seconds, or `"none"`. A turn-on has a timer only if you ask for a time or the bench file has `timer_default_s`. Without one, the output stays on until something turns it off.

**An output can stay on past its deadline.** Beamfind can't turn it off while its service is stopped, the lab machine sleeps, the cable is out or the supply doesn't answer. It tries again every 10 seconds, when the supply is back and after a restart. Have `~/.local/bin/beamfind doctor` check that the service keeps running after you log out.

- **An output that you turn on at the panel has no timer,** unless Beamfind's is still running for it. Once read, it's under `no_timer` in `bench_status`. One that's switched off and on again keeps its timer: only a turn-off by Beamfind that reads off ends it, or a new turn-on or live change that worked.
- **If a turn-on or a change is uncertain,** the earliest deadline holds.
- **When the service stops,** it first tries to turn off every output that has a timer. One without a timer stays on.

## Limits

The [bench file](bench-file.md#limits-for-a-rigol-dp800) has them for each output. They bound what Claude can set and turn on. **They don't bind the panel.**

- **To lower one,** `supply_limits_lower(limits={"CH1": {"volts": 5}})` needs no approval. An output that's on has to fit the new limits already.
- **To raise one,** you approve `supply_limits_raise`. Its last line says what changes, such as `supply CH1 volts 6 V → 12 V`.
- **A raise leaves the supply's own shutoffs where they are.** Beamfind never loosens one that's on, so raise it at the panel too: press **Back** if the supply is in remote, select the output, press **OVP** or **OCP**, type the new level and press **OK** briefly.

## What it refuses, and why

| Refused | Why, and what to do |
|---|---|
| Any call but a turn-off | The bench file has no `unconfirmed = true`. With that line you accept that [nobody has confirmed this supply](safety.md#an-instrument-that-nobody-has-confirmed) |
| Setting an output that's on | `supply_configure` is only for one that's off. `supply_set_live` asks you |
| Turning on or changing while a timer, a delayer or a trigger input is on, or tracking or sync for CH1 and CH2 | An output could change without your approval. Switch it off at the panel |
| More than the bench limit, or less than a step below a shutoff that the bench file asks for | Set less, or raise the limit |
| Turning on at volts that aren't a step below an over-voltage shutoff that's on | It would shut off at once. Raise it at the panel, or set less |
| Turning on what couldn't be read | Beamfind doesn't guess. Try again |
| A turn-on when Beamfind's own timer has stopped | Nothing would turn the output off. Turn everything off and restart Beamfind |

**A turn-off is never refused.** If an output you name doesn't read off, all of them get an OFF, and the result says so.

## The panel

While a computer has control (remote), Rigol says that only the On/Off keys, the power switch and **Back** work (PG p. 2-121). Its guide doesn't say whether every command brings that about. So **Beamfind gives the panel back after every call,** and you can use it between calls. <!-- untested: dp800-panel-back --> If the supply is still in remote, press **Back**. That can happen after Beamfind has just started, after the cable was out, or as long as the bench file has no `unconfirmed = true`.

What you change at the panel, Beamfind finds at its next call.

## Over your network

**Use USB if you can. Over the network, only the power switch may be left to turn an output off.** Owners report that this supply's network port hangs, and that some supplies froze altogether, panel included, until somebody switched them off and on. An output that's on then stays on, past its timer too.

Beamfind can use that port in place of USB. The A models have it from the factory, and the others with Rigol's LAN option (PG p. 2-25). **Nobody has tried it with Beamfind yet.** <!-- untested: dp800-network --> If you want it all the same:

- **Stay near the power switch while anything is on,** and connect only what can stay powered without harm.
- **Keep mDNS off that network.** Devices use it to find each other, and it's the likely cause: two owners traced the hang to it, and one who then kept it off the network saw none for a day. iPhones send it, and so does avahi-daemon, which many Linux machines run. **The lab machine may be one of them,** so stop avahi-daemon there or keep it off the port that leads to the supply. A network of its own for the two is best.
- **There may be other causes.** One owner saw a hang after a reply that never came, and one after a connection had been open for 15 minutes with nothing sent. Beamfind keeps one open while it runs. Firmware 1.16 helped some owners, but it's no full cure.
- **Anybody on your network can turn an output on,** with another program and without Beamfind's prompts. Keep the supply on a network you trust.
- **A turn-on can take longer.** The prompt says 30 seconds after your Yes there, not 15. <!-- untested: dp800-answer-time --> After that Beamfind sends no ON any more.
- **Its address** is under Utility > I/O Config > LAN (UG p. 2-52). It gets one by DHCP unless you change that (UG p. 2-53), and **Def Cfg** there puts the network settings back (UG p. 2-55). Its [entry in the bench file](bench-file.md#an-instrument-on-its-own-network-port) has the rest.

**If it hangs while an output is on, switch the supply off at its power switch.** Beamfind can't turn that output off. Once a call or a timer finds the port dead, `bench_status` shows every output as unknown, never as off, and nothing can be turned on. A stop that you asked for, or a timer that's due, goes on every 10 seconds, with a notice there until the outputs read off. A restart of Beamfind waits for such a stop if something was on there, and for the timer. `beamfind restart --force` ends the stop, but not the timer.

**Once it's on again, don't turn on an output at the panel while that notice stands.** If that output is one of those that Beamfind is trying to stop, its next try turns it off. If Beamfind still refuses other calls after that, have Claude call `supply_output_off`. If that doesn't help either, switch the supply off and on.

[Part 6 of the bench sheet](../bench-sheets/rigol-dp800.md#part-6-by-its-own-network-port-45-minutes) tries all this at 1 V.

## If you also have a Keithley

| | Keithley 2220 or 2230 | Rigol DP800 |
|---|---|---|
| **A turn-on lights** | every enabled channel, so the call has to name them all | the outputs it names, and no other |
| **The timer** | runs in the supply, so it counts even if Beamfind stops | runs in Beamfind |
| **Turning on a second output** | not while another is on | at any time |
| **To stop at the panel** | the power switch, or [its own steps](supply.md#read-this-first) | the power switch, or the **On/Off** key of each output that's on |
| **After a call** | stays in remote while a session holds it | the panel is yours again |
| **In series or parallel** | a mode of the supply, with limits of its own | your wiring only: Beamfind doesn't know |
| **The supply's own protection** | a highest voltage that can be set | shutoffs for volts and amps |
| **An arming grant** | covers turn-ons and live changes | never covers it |

## Limitations

- **Outputs wired in series or parallel.** On a DP832 Rigol allows only CH1 with CH2 or with CH3, never CH2 with CH3 (UG p. 2-8). Beamfind doesn't know of the wiring, and switches the outputs one after the other. Choose limits whose sum is safe, and say so in `wiring`.
- **Not supported:** tracking, on/off sync, the supply's own timer and delayer, triggers, saved settings and presets, the recorder, the analyzer and the monitor.
- **Not over RS232 or GPIB.**
- **CH2 of a DP821 or DP822 has remote sense,** which Beamfind doesn't read. Check it at the panel.
- **Trigger outputs stay live.** On a supply with the trigger option, D0 to D3 can go on giving up to 3.5 V after `bench_safe` (UG p. 2-40). Results list them under `cannot_switch`.
- **With a stopped fan no output comes on** (UG p. 2-4), and with OTP on, the supply turns outputs off when it gets too hot (UG p. 2-57). Beamfind sees only that they're off. Look at the screen.
- **After a power cycle,** Rigol says that the outputs stay off (PG p. 2-123). With its power-on setting at `LAST`, the supply comes back with its old settings, a running delayer or trigger input included, which may turn an output on. <!-- untested: dp800-power-on-last --> `supply_status` with `full` shows the setting.
- **The DP831, DP813 and DP811 aren't supported.** Beamfind recognises them and says so.
