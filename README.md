<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/beamfind-wordmark-dark.svg">
    <img alt="Beamfind" src="assets/beamfind-wordmark-light.svg" width="360">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/timothybrown/beamfind/actions/workflows/checks.yml"><img alt="Checks" src="https://github.com/timothybrown/beamfind/actions/workflows/checks.yml/badge.svg?branch=main"></a>
</p>

Beamfind lets Claude Code read and drive the instruments on your test bench, over serial, USB, LAN and GPIB (VXI-11 over your network): power supplies, electronic loads, signal generators, oscilloscopes, multimeters, frequency counters and a relay switch. For example, you ask:

> Turn on CH1 of the supply at 3.3 V, limited to 0.5 A, for ten minutes.

Claude sets up the channel, and Claude Code asks you to approve the turn-on. If you do, Claude can report that CH1 is on at 3.3 V, draws 0.33 A and will turn off after 600 seconds. (Those values are from our simulated supply, with 10 Ω on CH1.)

<p align="center">
  <img src="assets/christmas-scene.jpg" width="480" alt="The screen of an analog oscilloscope, drawn in green: MERRY CHRISTMAS above a string of lights, a moon, falling snow, fir trees, and a small house with a candle in its window">
  <br>
  <em>One waveform of 131,072 points. Claude loaded it into a Tektronix AFG2021 generator and turned the output on through Beamfind, after we approved it in Claude Code's prompt. The screen is an analog Tektronix 2465B, which Beamfind supports too, since version 0.5.0.</em>
</p>

Your instruments connect to a Linux computer, the **lab machine**: by USB, by serial through a USB-serial cable, or over your network. Over the network that's a GPIB adapter, or an instrument's own port, so far for the Keysight and Siglent meters, the MSO/DPO2000 and DHO800 scopes, the Tektronix, Siglent and Rigol generators and the Rigol supplies. Either has to speak VXI-11. Beamfind runs there as a service and gives Claude Code tools to use them, over MCP (Model Context Protocol). Claude Code runs there too, or on another computer over ssh. No VISA library or vendor driver is needed.

> [!WARNING]
> **Beamfind can turn on power.**
>
> - **Use it only with Claude Code, version 2.1.246 or newer.** Beamfind relies on Claude Code to ask you before a call that can energize something or loosen protection. Another client may run it with no prompt at all, because Beamfind takes the call as one you approved. We don't know how older versions of Claude Code behave. We tested with 2.1.358.
> - **Approve only in Claude Code's permission prompt.** Typing "yes" in the chat approves nothing.
> - **Keep Claude Code's shell permissions for the lab machine tight.** Beamfind can't stop an agent that has a shell there, or control of your computer: it could open the instruments itself, edit the limits or answer the prompt. Answer every prompt yourself, and never let an agent do it.
>
> Before a first turn-on, read [Before you turn anything on](#before-you-turn-anything-on) and the [bench safety rules](guide/safety.md#bench-safety-rules).

## Is my instrument supported?

| Kind | Models | Tried on a real bench |
|---|---|---|
| Supply | Keithley 2220-30-1 and 2230-30-1, and their G, J and GJ versions | 2230-30-1, firmware 1.15-1.03 |
| Supply | [Rigol DP832, DP822 and DP821](guide/rigol-dp800.md), with or without an A, by USB or, [less safely](guide/rigol-dp800.md#over-your-network), their own network port, an option on those without an A. Written from Rigol's manuals | Not tested yet. [Run its test](bench-sheets/rigol-dp800.md) |
| Supply | [HP and Agilent 6631B to 6634B, 66332A and 6611C to 6614C](guide/hp66xx.md), from their manuals, behind a GPIB adapter that speaks VXI-11 | Not tested yet. [Run its test](bench-sheets/hp66xx.md) |
| Supply | [Korad KA3003P, KA3005P and KA6003P](guide/korad-ka3005p.md), and the RND 320-KA3005P and Tenma 72-2535 and 72-2540 that are the same inside, on their USB or RS-232 port. From Korad's and Tenma's manuals | Not tested yet. [Run its test](bench-sheets/korad-ka3005p.md) |
| Supply | [OWON SPE3051, SPE3102, SPE3103, SPE6053, SPE6102 and SPE6103](guide/owon-spe.md) on their USB cable, from OWON's manual | Not tested yet. [Run its test](bench-sheets/owon-spe.md) |
| Supply | [Siglent SPD3303X and SPD3303X-E](guide/siglent-spd3303x.md) over USB, from Siglent's quick start: CH1 and CH2, each on its own. Not in series or parallel. CH3 can't be read, so Beamfind only ever sends it an OFF | Not tested yet. [Run its test](bench-sheets/siglent-spd3303x.md) |
| Oscilloscope | Tektronix MSO/DPO2000 and 2000B, by USB or, with the DPO2CONN module, their own network port, and [TDS 540C, 754C and 784C](guide/tek-tds.md) behind a GPIB adapter that speaks VXI-11. From Tektronix's manuals: the small [TDS1000B, TDS2000B, TDS2000C, TBS1000 and TBS1000B](guide/tek-tds2000.md) over USB, and the analog [2445B, 2455B, 2465B and 2467B](guide/tek-2465b.md) with Option 10, behind the same kind of adapter, without recordings | MSO2024B, firmware v1.56, digital lines included, so far only over USB. TDS 784C, firmware v5.0e (ours is a 754C, upgraded to a 784C). 2465B, firmware FV10. Not tested yet: the TDS 540C and an ordinary 754C, the 2445B, 2455B and 2467B, [the small ones](bench-sheets/scope-tds2000.md) |
| Oscilloscope | [Rigol DS1054Z, DS1104Z, DS1074Z Plus and DS1104Z Plus](guide/rigol-ds1000z.md) over USB, from Rigol's manual: settings, screenshots, what's on the screen, and new recordings by best guess: it compares the screen before and after, and says when it can't tell | Not tested yet. [Run its test](bench-sheets/scope-ds1000z.md) |
| Oscilloscope | [Rigol DHO802, DHO804, DHO812, DHO814, DHO914 and DHO924](guide/rigol-dho800.md) over USB or their own network port, from Rigol's manual: settings, screenshots, what's on the screen, and new recordings by best guess, as on the DS1000Z | Not tested yet. [Run its test](bench-sheets/scope-dho800.md) |
| Oscilloscope | [Siglent SDS802X HD to SDS824X HD](guide/siglent-sds800x-hd.md) over USB, from Siglent's programming guide: settings, screenshots, the scope's own points, and new recordings by best guess, as on the Rigol | Not tested yet. [Run its test](bench-sheets/scope-sds800xhd.md) |
| Meter | Tektronix DMM4020, Fluke 8808A and Fluke 45. From their manuals: Keysight 34461A, without current, by USB or its own network port, [HP 34401A](guide/meter.md#the-hp-34401a), also without current, on a serial cable or behind a GPIB adapter that speaks VXI-11, and behind such an adapter the [HP 3456A](guide/meter.md#the-hp-3456a-behind-a-network-adapter) | DMM4020, firmware 2.5 D2.0. HP 3456A: DC volts, through our own adapter. Not tested yet: the [34461A](bench-sheets/meter34461a.md) and the [34401A](bench-sheets/meter34401a.md) |
| Meter | [Siglent SDM3045X, SDM3055 and SDM3065X](guide/siglent-sdm.md), without current, by their own network port or USB, from Siglent's programming guide: readings, and function, range and speed for volts, ohms, frequency, continuity and diodes. Not the scanner card's channels | Not tested yet. [Run its test](bench-sheets/meter-sdm.md) |
| Meter | [Keithley 2000](guide/keithley-2000.md), without current, on a serial cable or behind a GPIB adapter that speaks VXI-11, from Keithley's manual: readings, and function, range and speed for volts, ohms, frequency, continuity and diodes. Not its scanner card | Not tested yet. [Run its test](bench-sheets/meter-2000.md) |
| Meter | [Keithley 197, 197A, 175 and 175A with their IEEE-488 interface, and 195 and 195A](guide/keithley-197-195.md), behind a GPIB adapter that speaks VXI-11, from Keithley's manuals: readings in volts, ohms and amps, and settings in volts and ohms. Beamfind never puts one into current | One 197A, through our own adapter: DC and AC volts, ohms, ranges, REL and dB. In amps Beamfind only listened, as it should. Not tested yet: the 175, 195 and 195A. [Run their test](bench-sheets/meter-keithley.md) |
| Counter | [HP 5335A](guide/counter.md) with Option 040, from its manual, behind a GPIB adapter that speaks VXI-11 | HP 5335A, through our own adapter: frequency, period, totals and trigger levels on input A, at 1 MΩ and 50 Ω, and frequency on input B |
| Generator | Tektronix AFG2021 and AFG3021B, by USB, [their own network port or GPIB](guide/generator.md#over-your-network-or-gpib). An AFG2021 has the last two only with option GL | AFG2021 over USB, firmware 1.1.9, but not its panel or a stuck USB link. Nobody has tried a generator over the network or GPIB. Not tested yet: the [AFG3021B](bench-sheets/generator.md) |
| Generator | [Siglent SDG2042X, SDG2082X, SDG2122X, SDG1032X and SDG1062X](guide/siglent-sdg.md), both channels, by their own network port or USB, from Siglent's programming guide: sine, square, ramp, pulse and DC, with sweep, burst and FM, without other modulation or stored waveforms | Not tested yet. [Run its test](bench-sheets/siglent-sdg.md) |
| Generator | [Rigol DG1022Z, DG1032Z and DG1062Z](guide/rigol-dg1000z.md), both channels, by their own network port or USB, from Rigol's programming guide: sine, square, ramp, pulse and DC, with sweep, burst and FM, without other modulation or stored waveforms | Not tested yet. [Run its test](bench-sheets/rigol-dg1000z.md) |
| Load | OWON OEL15, OEL30 and OEL60 families | OEL1520, firmware V1.5.0, up to 60 V and 1.5 A |
| Load | [BK Precision 8500 to 8526 and ITECH IT8511+ to IT8516C+](guide/bk-8500.md), on the makers' USB adapter, from their manuals. **Never on an ordinary RS-232 cable,** which can damage them | Not tested yet. [Run its test](bench-sheets/bk-8500.md) |
| Relay switch | [HP 3488A](guide/hp3488a.md) with its relay cards 44470A, 44471A and 44472A, from HP's manual, behind a GPIB adapter that speaks VXI-11. You name in the bench file what's wired, and Claude selects by that name. **Closing a relay never asks you,** whatever is wired to it | One 3488A with all three cards, through our own adapter: relays closed and opened, the old one always first. Not seen yet: a relay that sticks |

**Not tested yet?** Where the last column says so, we wrote the driver from the maker's manual and haven't tried it on a real one. We still have some questions about how some of these work, and most of their pages name the biggest. **If something's off, please [tell us](https://github.com/timothybrown/beamfind/issues/new/choose). And if you have one, please run its [bench test](bench-sheets/README.md) with your Claude,** so that we can improve the driver. Beamfind asks you before it uses such a driver.

**Also not tried:** the other models here and other firmware (accepted with a warning), and real instruments on any Linux but Arch. The service installs on Ubuntu 26.04 and Debian 13, but no instrument has been connected there. The OEL85 load isn't supported. We've mostly used Claude Code on a Mac over ssh. With Claude Code on the lab machine itself, we've only read the supply so far. Version 0.5.0 is a preview.

[INSTRUMENTS.md](INSTRUMENTS.md) lists every model.

> [!TIP]
> **Not listed? Your own agent can add it,** if it has a serial port, a USB port that speaks USBTMC, or a network port that speaks VXI-11. So can an instrument on GPIB, behind an adapter that speaks VXI-11. Give Claude the instrument's programming manual and [DRIVERS.md](DRIVERS.md): it writes the driver, and you do the checks at the bench. Look the driver over before you use it, because it has full control of the instrument. Rather not? [Ask for it](#contributing).

## Try the demo

It takes about five minutes. You need Linux or macOS, git, [uv](https://docs.astral.sh/uv/) and Claude Code, but no instruments or `sudo`. First check that `claude --version` says 2.1.246 or newer.

```sh
git clone https://github.com/timothybrown/beamfind.git
cd beamfind && uv sync
cd demo && claude
```

`uv sync` downloads Python 3.14 if needed. Claude Code asks whether you trust the folder, and whether to use its server, `beamfind-demo`. Both questions start on "no", so don't just press Enter: pick **Yes, I trust this repository**, then **Use this MCP server**. You then have a simulated bench of five instruments: `demosupply`, `demoscope`, `demometer`, `demogen` and `demoload`. Nothing in it is real. If you also have a real `beamfind` connected, approve only calls to `beamfind-demo`.

**1. Ask Claude:** "What's on the demo bench?" Claude Code asks its ordinary permission, as for any new tool. It worked if Claude lists the five instruments, with every switchable output off.

**2. Then ask:** "On the demo bench, set CH1 to 3.3 V and 0.5 A and turn it on for ten minutes." Claude says that CH2 and CH3 come on too, at 1 V: as with the Output key, every enabled channel lights. Let them. Claude Code then asks you to approve `demosupply_output_on`, in auto mode too. **That prompt is Beamfind's approval.** It stands between Claude and a real output, so read each channel's volts and amps and the seconds, then approve. Claude should report about 3.3 V and 0.33 A on CH1, which has a simulated 10 Ω resistor.

**More to try:** "Put a 1 kHz sine from the demo generator on the demo scope and show me", or "Draw 0.3 A from the demo supply's CH2 with the demo load".

**When you're done,** leave Claude Code with `/exit`. The demo stops and removes its temporary files, captures included, so copy any you want to keep first. If `/mcp` shows `beamfind-demo` as failed, run `uv sync` again in the `beamfind` folder, then choose **Reconnect** there.

## Connect a real instrument

These steps connect a Keithley 2220 or 2230 to Claude Code on the lab machine, and only read it. **Reading a supply this way works on our lab machine, but nobody has followed these steps from the start yet.** For another instrument or computer, or if a step fails, see [guide/install.md](guide/install.md).

You need Linux with systemd, git and the `beamfind` folder. If you don't have the folder from the demo, get it with `git clone https://github.com/timothybrown/beamfind.git`. Before you start:

- **Turn the supply's outputs off and disconnect everything from them.**
- **Turn Output Recall off** (Menu > User Settings). With it on, outputs that were on when the supply lost power, or were turned off a second or two before, come back on when it powers up. Check them after every power cycle.
- **Plug in its USB cable.**

**Connecting a meter instead?** Check its leads first. Never connect both current jacks, and never put a current input across a source. Resistance, continuity and diode tests pass current without your approval: isolate and discharge the circuit before them. Some changes into or out of current measurement need no approval either, and can close or open the circuit. For a DMM4020, 8808A or Fluke 45, the USB-serial cable must report a serial number of its own, as FTDI cables do. The steps are in [guide/install.md](guide/install.md#5-set-up-the-bench-with-claude), and the rest is on [the meter's page](guide/meter.md).

**1. Install the service.** Switch the supply on, then run this in the `beamfind` folder:

```sh
sh deploy/install.sh
```

It ends with a check that sends the supply nothing. Paste the lines it gives for each `fix`, then the line it gives to check again. Lines with `sudo` ask for your password: they install a rule that lets your account open Beamfind's instruments. It worked if nothing says `fix`, and one line says that the service can open the supply.

**2. Connect Claude Code,** for all your projects. `/mcp` should show `beamfind` as connected.

```sh
claude mcp add --scope user beamfind -- "$HOME/.local/bin/beamfind-bridge"
claude
```

Start `claude` in the folder you work in, not in `demo`: there, Claude is told to use only the simulated bench.

**3. Add the supply.** Run `/mcp__beamfind__setup` and answer Claude's questions.

- **Compare the serial number that Claude reads from the supply with the one on its label or in its menus.** If they differ, stop: it may be another instrument.
- **Say nothing is connected,** and choose low limits, such as 5.5 V and 0.5 A. Don't ask for the supply's own voltage cap: with one, even a read can lower the setpoint of a channel that's off.
- **Read every value in the `bench_file_edit` prompt** before you approve it. It changes the bench file, may restart Beamfind to load the supply, and turns nothing on. Claude Code also asks its ordinary permission for each new tool, such as `bench_scan` and `supply_status`. Those turn nothing on, so allow them. Say no to every other request in [the list below](#before-you-turn-anything-on) for now.
- **When Claude offers to allow `bench_safe` and `supply_output_off` for good, say yes.** Then a turn-off doesn't wait for a prompt.

**4. Let Claude restart the service,** if it hasn't yet, so that it loads the supply. If Beamfind refuses, it says why. If it names an output that's on or unknown, or a missing instrument, check at the instrument first ([more](guide/install.md#updating)). Then type `/mcp`, pick `beamfind` and choose **Reconnect**: Claude Code doesn't see the new tools until you do.

**5. Ask Claude:** "Show me the supply's status." It worked if Claude gives the supply's model and firmware and says every channel is off, as its display does. It may show REM for a moment. If they disagree, believe the display, approve nothing and [report it](#contributing).

**Stop here.** Before you turn anything on, read the next section, the [bench safety rules](guide/safety.md#bench-safety-rules) and [how to stop the supply](guide/supply.md#read-this-first). The rest of both pages is for when you do more. Then type `/clear`: it starts a fresh conversation, in which Claude has Beamfind's notes on your supply.

## Before you turn anything on

**What needs your approval.** Claude Code's ordinary permission covers any tool, and you can allow a tool for good. Check [which](guide/install.md#6-choose-which-unmarked-tools-to-allow) first: some can change a live generator or load, or pass current through a meter. Beamfind's marked tools are different: Claude Code asks every time. They:

- turn on a supply or generator output, or a load's input
- change a live supply output, or give a live generator a new range
- open or close a meter's current path, except some 10 A cases on a DMM4020 or 8808A
- loosen a limit, or change the load declared for a generator
- edit the bench file, take control again after you took a panel back, or overwrite a saved setup or waveform
- open a serial port during setup, to ask a meter or a load who it is
- connect to an instrument or an adapter on your network during setup, to ask who it is

**Read the tool name and every value in the prompt.** For a generator or a load, it also says what Claude may change later without asking.

**A grant** is one approval for repeated work, for 1 to 60 minutes. It covers only turning on a supply, generator or load, and changing a live supply or generator, within the values you approve, with [some exceptions](guide/safety.md#arming-one-approval-for-a-bounded-envelope). **Turning an output off doesn't end it:** Claude could turn it on again without asking.

**Check the bench.**

- You are responsible for what's connected, for the limits you set and for every approval you give. Check the wiring yourself, and approve at the bench or within reach of it.
- Use fuses and current limits that suit the circuit. Check that whatever you power can take the instrument's full output if something goes wrong. Limit the source that feeds a load too: more current can flow before the load shuts itself off. If it does, find the cause, then switch it off and on at its power switch: Beamfind won't turn it on before that. At some of its limits a BK 8500 or ITECH IT8500+ only holds, and goes on drawing.
- A limit of `"none"` allows the instrument's full rating.
- A generator, a load or a Rigol supply can stay on, even past its timer, if Beamfind stops, the lab machine sleeps or its link drops. Don't leave a battery on a load unattended.
- Before you touch the wiring, run `bench_safe`, which ends every grant. Check that everything reads off, treat unknown as on, and isolate the circuit from its sources.

**To stop an instrument,** switch its power off, or ask Claude to run `bench_safe` (`beamfind safe` in a shell on the lab machine). A supply with Output Recall on turns its outputs back on when its power returns. For a load, disconnecting its source is surest. What can catch you out:

- **A meter:** `bench_safe` skips it, and its power switch may not open a current path, so isolate the circuit from its sources.
- **A generator's Trigger Out** stays live after `bench_safe`, until you switch the generator off. The sockets on the back of a Siglent SDG or a Rigol DG1000Z can stay live too.
- **CH3 of a Siglent SPD3303X** can't be read. `bench_safe` sends it an OFF, so look at its key.
- **Output keys on the panel toggle.** Pressed while the output is off, they turn it on. Learn the panel steps for your [Keithley](guide/supply.md), [Rigol](guide/rigol-dp800.md) or [Siglent](guide/siglent-spd3303x.md) supply, [Tektronix](guide/generator.md), [Siglent](guide/siglent-sdg.md) or [Rigol](guide/rigol-dg1000z.md) generator or load ([OWON](guide/load.md), [BK or ITECH](guide/bk-8500.md)) first.

## Contributing

- **Tried your model, or want another supported?** [Tell us](https://github.com/timothybrown/beamfind/issues/new/choose), with serial numbers removed. The [bench sheets](bench-sheets/README.md) are short tests that Claude runs with you, 10 to 15 minutes each: type `/mcp__beamfind__bench_test` and the instrument's name.
- **Want to add one, or change something?** Open an issue first, then see [DRIVERS.md](DRIVERS.md) and [DEVELOPMENT.md](DEVELOPMENT.md).
- **Found a safety problem?** Don't open a public issue for anything that could turn on an output without approval, pass a limit, leave an output on, report unknown as off or let one session change an instrument another holds. Use **Report a vulnerability** in the repository's **Security** tab ([SECURITY.md](SECURITY.md)).

## More

- **Guides:** [safety](guide/safety.md), [install and update](guide/install.md), [bench file](guide/bench-file.md), [simulator and testing](guide/simulator.md)
- **By instrument:** [Keithley supply](guide/supply.md), [Rigol supply](guide/rigol-dp800.md), [HP and Agilent supply](guide/hp66xx.md), [Korad supply](guide/korad-ka3005p.md), [OWON supply](guide/owon-spe.md), [Siglent supply](guide/siglent-spd3303x.md), [scope](guide/scope.md), [TDS 540C, 754C and 784C](guide/tek-tds.md), [small TDS and TBS scopes](guide/tek-tds2000.md), [Rigol DS1000Z](guide/rigol-ds1000z.md), [Rigol DHO800 and DHO900](guide/rigol-dho800.md), [Siglent SDS800X HD](guide/siglent-sds800x-hd.md), [analog 2465B](guide/tek-2465b.md), [meter](guide/meter.md), [Siglent SDM](guide/siglent-sdm.md), [Keithley 2000](guide/keithley-2000.md), [Keithley 197 and 195](guide/keithley-197-195.md), [counter](guide/counter.md), [generator](guide/generator.md), [Siglent SDG](guide/siglent-sdg.md), [Rigol DG1000Z](guide/rigol-dg1000z.md), [load](guide/load.md), [BK 8500 and ITECH IT8500+](guide/bk-8500.md), [HP 3488A](guide/hp3488a.md)

**License.** [Apache License 2.0](LICENSE). Beamfind is provided "as is", with no warranty of any kind and no liability for damage to equipment or anything else. Keithley, Rigol, Siglent, Tektronix, Fluke, HP, Agilent, Keysight, OWON, BK Precision, ITECH, Korad, RND and Tenma are trademarks of their owners. Beamfind is not affiliated with or endorsed by them. Built with Claude Code, and partly with OpenAI's Codex, under the author's direction and review.
