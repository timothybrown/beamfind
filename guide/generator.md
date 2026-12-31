# Using the generator

The AFG2021 has one switchable output, CH1 (Tektronix *AFG2021 Quick Start User Manual*, 071-2926-00, p. 1). **Treat Trigger Out as live** even when CH1 reads off or `bench_safe` reports `all_off`. It can drive 0 to 3.5 V. Pulses stop in DC mode. The generator's power switch stops both outputs: each read 0 V on the AFG2021 we tested. Beamfind lists Trigger Out under `fixed_outputs` in `afg_status` and `cannot_switch` after a stop.

**A [Siglent SDG2000X or SDG1000X](siglent-sdg.md), a [Rigol DG1000Z](rigol-dg1000z.md), a [Rigol DG800 or DG900](rigol-dg800.md), and a [Keysight 33210A or 33220A](keysight33220a.md) each have a page of their own,** with their channels and their Output keys. This one is about the Tektronix generators.

## Read this first

**Learn this before you turn anything on. Channel On/Off is a toggle: pressed while CH1 is off, it turns it on.** Cancel doesn't switch the output.

**To stop a Tektronix AFG2021 generator. Not sure? Switch off the generator,** which stops CH1 and Trigger Out. Otherwise:<br>
**1.** If the panel is locked, press **Cancel** twice.<br>
**2.** Press **Channel On/Off** only if CH1 shows on. The key toggles (Tektronix *AFG2021 Quick Start User Manual*, 071-2926-00, pp. 23 and 33).<br>
**Trigger Out can still drive 3.5 V with CH1 off.**

### The AFG3021B

**We haven't tested the AFG3021B's driver on a real one yet.** It was written from Tektronix's manuals, its turn-off too, so stay within reach of the panel. We still have some questions, above all whether its panel locks while Beamfind uses it. <!-- untested: afg3000-panel-lock --> **If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose).** And if you have one, please run its [bench test](../bench-sheets/generator.md) with your Claude, so that we can improve the driver. [Stricter rules](safety.md#an-instrument-that-nobody-has-confirmed) hold until then, and no grant covers it. The other AFG3000 models aren't supported yet.

**To stop it at the panel:**

**1.** Press **Cancel** twice if the panel is locked.<br>
**2.** Press the channel's **On** key, but only if it's lit (Tektronix *AFG3000 Series Quick Start User Manual*, 077-0957-02, pp. 25 and 38).<br>
**Treat Trigger Out as live, even with CH1 off.** The manuals don't say whether it stops. They call it TTL and give no highest voltage, so connect it only to an input that can take 5 V. <!-- untested: afg3000-trigger-out -->

The rest of this page applies too, with these ranges. Beamfind checks all but the last before it sends a setting, but not the limits you've set on the generator itself. <!-- untested: afg3000-ranges -->

| | Range | Source |
|---|---|---|
| Sine | up to 25 MHz, in a burst 12.5 MHz | *Specifications*, pp. 6 and 8 |
| Square, pulse | up to 12.5 MHz | *Specifications*, pp. 6 and 7 |
| Stored waveform | up to 12.5 MHz, in a burst 6.25 MHz | *Specifications*, pp. 7 and 8 |
| Other shapes | up to 250 kHz | *Specifications*, p. 7 |
| Phase | −180° to +180° | *Programmer Manual*, p. 2-61 |
| Sweep, FSK, PM | only a sine, a square, a ramp or a stored waveform | *Programmer Manual*, pp. 2-53, 2-58 and 2-65 |
| A stored waveform that modulates | only its first 4,096 points count for AM, and 2,048 for FM, PM and PWM | *Specifications*, p. 16 |

*Specifications* is Tektronix's *AFG3000 Series Specifications and Performance Verification*, 077-0691-01. *Programmer Manual* is the *AFG3000 Series Programmer Manual*, 077-0743-02.

## Set up a signal and turn it on

For a generator named `afg`, try a 1 kHz sine wave only after checking the [wiring and load](bench-file.md#generator-wiring-and-limits). Reserve the generator for the job, read `afg_status` and verify CH1 is off. Beamfind releases a panel lock it finds on connection. The panel stays usable during USB control, so leave it alone while Beamfind works.

```text
afg_configure(channel="CH1", shape="sine", frequency=1000, amplitude=0.5, offset=0)
afg_preview_output_on(channels=["CH1"], timer_s=120)
```

1. Check the settings read back, including any changes to other settings. Use internal modulation sources and leave the external add input off. While CH1 is off, the generator can accept levels outside the bench limits. Check the levels before using the panel to switch on. Beamfind checks them before turning on. It reports the generator's own limits but leaves them alone.
2. Read the preview's `expect` and `notes` inside `arguments`. If `arguments` is null, follow `blocked` and preview again. For example, `afg_configure()` restores the declared load and Vpp display without changing the signal.
3. Check the **envelope** and timer. The envelope is the voltage range you allow at the declared load, including both endpoints. It must contain the signal's peaks and fit within the bench limits. The preview proposes the signal's own peaks and what the display may round away, here **CH1 −0.251 V to +0.251 V at High Z**. For changes beyond them without another prompt, request a wider `envelope` in the preview.
4. Have Claude pass the returned `arguments` unchanged to `afg_output_on`. Check the entire range in the permission prompt. Beamfind rechecks the signal and approval text before switching on. Confirm CH1 reads on before measuring.
5. When finished, use `afg_output_off()`, verify CH1 reads off and release the reservation. If you used a grant, that [doesn't end it](#grant-a-range-for-repeated-calls). If a stop fails, use `bench_safe` or [stop at the panel](#read-this-first).

Beamfind calculates settled peaks from the offset plus and minus half the peak-to-peak amplitude. For DC both peaks equal the offset. Check the actual voltage where it matters. **The envelope does not bound switching transients.** A peak can land a few millivolts past a limit (about 1 mV, or 8 mV at 10 Vpp and above), because the display rounds.

## Change a live signal

After a confirmed turn-on, `afg_status` shows your session's approved range as `cover`. **Within that range, levels, frequency, shape and modulation can change without another safety prompt.** For example, use `afg_configure(frequency=2000)` or fire a burst or sweep with `afg_trigger`. For these unmarked live changes, Beamfind checks the starting signal, each intermediate setting and the final signal against both the approved envelope and the current limits using the rounding rule above. Beamfind checks the readback after each setting. Neither tool extends the timer.

Cover ends when Beamfind reads CH1 as off or unknown or a read of it fails, accepts a turn-off of the generator or runs `bench_safe`. It also ends at the timer deadline, when the grant that authorized it ends, when the instrument reconnects, when an identity check fails (a limits raise's included) or when the service restarts. Cover from a prompt belongs to your session's token and lasts across the session's reconnects: if the same token reconnects after a goodbye or a grace expiry, the cover still holds. It never reaches past the approved range. A pending timer can still turn CH1 off after cover ends.

If you switch CH1 off and back on at the panel between readings, Beamfind misses the interruption and cover stays in place. A turn-off that names no output the generator has is refused, sends nothing and leaves cover in place. Panel changes can take the signal outside the approved range even while cover exists.

If CH1 is already on without cover, or you need a different range, use `afg_preview_set_live(change={"amplitude": 0.8}, timer_s=120)` with the settings you want. Check `before`, the change, envelope and notes. Copy the returned `arguments` into `afg_set_live`. This marked call never switches CH1 on. Success replaces the cover, and the timer too if you gave `timer_s`. Without it the timer that's running goes on. After each step, the signal must fit both the bench limits and the range spanning the starting peaks and the new approved range. An armed call must also keep each step within its grant. The same [rounding rule](#set-up-a-signal-and-turn-it-on) applies. If no safe order of writes fits, turn CH1 off, configure it and preview a new turn-on.

## Grant a range for repeated calls

Pass a range such as `grant={"CH1": {"low": -0.5, "high": 1}}` to either preview. For `bench_arm`, put that range under `afg` in `envelope` and copy `grant_notes` into `notes`. Check the signed range, load, Trigger Out and timer warning before approving. Preview again under the grant. Use `bench_armed_call` with `afg_output_on` or `afg_set_live` and the preview's arguments. The entire envelope must fit the grant. If the grant has a time limit, the timer must fit the time left, and the preview sets aside 30 seconds for the intervening calls.

**Turning CH1 off, or releasing the generator, [doesn't end the grant](safety.md#arming-one-approval-for-a-bounded-envelope).** Claude can turn it on again without asking. When you've finished, and before you touch the wiring, turn CH1 off and call `bench_release(instruments=["afg"], end_approval=true)`: it ends this session's grant and releases the generator. If another session may have a grant too, or you aren't sure, run `bench_safe`: it ends every grant and asks every switchable output on the bench to stop, whoever uses it. Check that CH1 reads off, and treat Trigger Out as live.

## The generator timer

**Beamfind runs this timer in software.** For `afg_output_on` or `afg_set_live`, choose `timer_s` from 1 to 60,000 seconds. The countdown starts just before Beamfind commits the call, so the time left after the write can be shorter. A turn-on has a timer only if you ask for a time or the bench file has `timer_default_s`. Without one, CH1 stays on until something turns it off. Under a grant there's always one. Check the deadline and time left in `afg_status`.

Sleep counts toward the deadline, but Beamfind cannot switch off CH1 while the lab machine sleeps, the service is stopped or its link to the generator is lost. **CH1 can stay on past the deadline.** Beamfind tries an overdue stop when it can run again. If it cannot confirm off, it retries after 10 seconds or on reconnection. After a restart it reconstructs pending timers from the journal and saved turn-off records using the recorded wall-clock deadlines. A clock change can affect the restored time. Check for notices if those records could not be read. If the timer itself stops unexpectedly, a notice says so, and Beamfind refuses every turn-on and `afg_set_live`, even with `"none"`, until `bench_restart`. `afg_output_off` and `bench_safe` still work.

Changing settings at the panel, even switching CH1 off and back on, leaves the timer pending. Reading off alone doesn't cancel it. Beamfind must send a turn-off and read back off. A successful new turn-on, or an `afg_set_live` with a `timer_s`, replaces the previous timer. If the outcome is uncertain, the earliest pending deadline applies. If the timer runs out while a call is changing the generator, that call sends no further setting and says so. CH1 is off by then, so look at `afg_status` before you ask again.

## Over your network or GPIB

An AFG3021B has a network port and a GPIB port built in (its *Quick Start User Manual*, p. 1). An AFG2021 has them only with option GL (its *Quick Start User Manual*, pp. 16 and 33): look for the two sockets on its back. Beamfind can use either in place of USB, the GPIB port through an adapter that speaks VXI-11. **Nobody has tried that with Beamfind yet, its turn-off included.** <!-- untested: afg2021-links --> <!-- untested: afg3000-links --> On an AFG2021 a notice says so. Stay near the panel. The entry is for [the network port](bench-file.md#an-instrument-on-its-own-network-port) or [the adapter](bench-file.md#an-instrument-behind-a-network-adapter). An AFG3021B's needs `unconfirmed = true`, as over USB, and an AFG2021's takes none. Have one? [Part 6 or 7 of the bench sheet](../bench-sheets/generator.md#part-6-by-its-own-network-port-20-minutes) tries it.

- **Where to find the address.** Press **Utility**, then **I/O Interface**. **Ethernet** has DHCP and the IP address. **GPIB** has the address, from 0 to 30, and its **Configuration** has to say **Talk/Listen** (AFG2021 pp. 17, 18 and 20, AFG3021B pp. 18 to 20).
- **Anybody on your network can turn CH1 on,** from another program and without Beamfind's prompts or limits. Keep the generator, or the adapter, on a network you trust.
- **CH1 stays on if the network or the adapter fails,** past its timer too. Beamfind goes on trying, and turns it off once it gets through. Until then, [stop at the panel](#read-this-first).
- **After a lost reply only a turn-off gets through.** Beamfind closes the connection and takes CH1 as unknown. `afg_output_off` or `bench_safe` then opens a new one, asks the generator who it is and turns CH1 off. After that the other calls work again.
- **Beamfind loads a waveform only while CH1 reads off.** If the upload is cut short, the generator may take whatever comes next for the rest of it, a turn-off too. Then switch the generator off and on. <!-- untested: afg-cut-upload --> 131,072 points are 262 kB, and Beamfind gives up after 30 seconds, so the link has to carry about 10 kB a second.
- **Before you switch the generator off and on behind an adapter, run `bench_safe`.** The adapter stays connected meanwhile. Beamfind sees the generator's power-on message only in its next call. That ends the approved range for live changes and any [grant](#grant-a-range-for-repeated-calls), as over USB or its own network port.
- **What nobody knows yet:** whether the panel locks while Beamfind uses the network or GPIB, and whether CH1 changes as a connection comes or goes. The manuals don't say. <!-- untested: afg-panel-over-link -->

## Use an arbitrary waveform

First turn off any channel that might play edit memory, including through modulation. Use `afg_arb_load` to replace edit memory with one cycle of 2 to 131,072 integer samples from 0 to 16,382. Select it with `afg_configure(shape="edit")`. To save a copy, approve `afg_arb_save` for an unlocked slot from `user1` through `user4` that no channel or active modulator has selected. This overwrites the slot (Tektronix *AFG2021 Programmer Manual*, 077-0587-01, pp. 2-89 to 2-92 and 4-2 to 4-4).

### Waveform files

`afg_arb_load` also takes the samples from a file. Give its absolute path on the machine running Beamfind as `file`. It has to be UTF-8 text or CSV of at most 4 MiB.

- **One sample on each line:** a whole number from 0 to 16382, and 2 to 131,072 of them.
- **An index or a time may come before it,** as a number, with a comma, spaces or tabs between them. Then every line needs one.
- **A header needs a word in it.** A first line of numbers alone is taken for data. pandas labels an unnamed column `0`, so name the column or pass `header=False`.
