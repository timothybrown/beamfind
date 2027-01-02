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

Your instruments connect to a Linux computer, the **lab machine**: by USB, by serial through a USB-serial cable, or over your network. Over the network that's a GPIB adapter or an instrument's own port, and either has to speak VXI-11. An AR488, a GPIB adapter on USB, works for two instruments so far, and we've tried one of them. A UsbGpib, another one, works for those two and three Tektronix scopes, and nobody has tried it yet. Beamfind runs there as a service and gives Claude Code tools to use them, over MCP (Model Context Protocol). Claude Code runs there too, or on another computer over ssh. No VISA library or vendor driver is needed.

[benchtop](benchtop/README.md) is a web page that shows your bench and can stop it, on a screen or your phone. Claude can put plots and pictures on it for you. Your own program can [look at the bench, have it read and stop it](guide/door.md), too.

> [!WARNING]
> **Beamfind can turn on power.**
>
> - **Use it only with Claude Code, version 2.1.246 or newer.** Beamfind relies on Claude Code to ask you before a call that can energize something or loosen protection. Another client may run it with no prompt at all, because Beamfind takes the call as one you approved. We don't know how older versions of Claude Code behave. We tested with 2.1.358.
> - **Approve only in Claude Code's permission prompt.** Typing "yes" in the chat approves nothing.
> - **Keep Claude Code's shell permissions for the lab machine tight.** Beamfind can't stop an agent that has a shell there, or control of your computer: it could open the instruments itself, edit the limits or answer the prompt. Answer every prompt yourself, and never let an agent do it.
>
> Before a first turn-on, read [Before you turn anything on](#before-you-turn-anything-on) and the [bench safety rules](guide/safety.md#bench-safety-rules).

## Is my instrument supported?

| Kind | Models | Connects by | Tried on a real one |
|---|---|---|---|
| **Supply** | [Keithley 2220-30-1 and 2230-30-1](guide/supply.md), and their G, J and GJ versions | USB | 2230-30-1 |
| | [Rigol DP832, DP822 and DP821](guide/rigol-dp800.md), with or without an A | USB or, [less safely](guide/rigol-dp800.md#over-your-network), its network port | [Not yet](bench-sheets/rigol-dp800.md) |
| | [HP and Agilent 6631B to 6634B, 66332A and 6611C to 6614C](guide/hp66xx.md) | GPIB | [Not yet](bench-sheets/hp66xx.md) |
| | [HP, Agilent and Keysight E3631A](guide/hp-e3631a.md). One switch turns all three outputs on and off | RS-232 or GPIB | [Not yet](bench-sheets/hp-e3631a.md) |
| | [Korad KA3003P, KA3005P and KA6003P](guide/korad-ka3005p.md), RND 320-KA3005P, Tenma 72-2535, 72-2540 and 72-2550 | USB or RS-232 | [Not yet](bench-sheets/korad-ka3005p.md) |
| | [OWON SPE3051, SPE3102, SPE3103, SPE6053, SPE6102 and SPE6103](guide/owon-spe.md), Kiprim DC310S | USB | [Not yet](bench-sheets/owon-spe.md) |
| | [Siglent SPD3303X and SPD3303X-E](guide/siglent-spd3303x.md), CH1 and CH2. CH3 can only be turned off, not read | USB | [Not yet](bench-sheets/siglent-spd3303x.md) |
| | [Siglent SPD1305X and SPD1168X](guide/siglent-spd1000x.md) | USB | [Not yet](bench-sheets/siglent-spd1000x.md) |
| **Oscilloscope** | [Tektronix MSO/DPO2000 and 2000B](guide/scope.md) | USB or, with a DPO2CONN, its network port | MSO2024B, over USB |
| | [Tektronix TDS 540C, 754C and 784C](guide/tek-tds.md) | GPIB | TDS 784C |
| | [Tektronix TDS1000B, TDS2000B, TDS2000C, TBS1000 and TBS1000B](guide/tek-tds2000.md) | USB | [Not yet](bench-sheets/scope-tds2000.md) |
| | [Tektronix 2445B, 2455B, 2465B and 2467B](guide/tek-2465b.md) with Option 10. They're analog, so without recordings | GPIB | 2465B |
| | [Rigol DS1054Z, DS1104Z, DS1074Z Plus, DS1104Z Plus, DS1202Z-E, DS1102Z-E, DS1074Z-S Plus and DS1104Z-S Plus](guide/rigol-ds1000z.md) | USB or its network port | [Not yet](bench-sheets/scope-ds1000z.md) |
| | [Rigol DHO802, DHO804, DHO812, DHO814, DHO824, DHO914, DHO924, DHO914S and DHO924S](guide/rigol-dho800.md) | USB or its network port | [Not yet](bench-sheets/scope-dho800.md) |
| | [Rigol MSO5072, MSO5074, MSO5102, MSO5104, MSO5204 and MSO5354](guide/rigol-mso5000.md) | USB or its network port | [Not yet](bench-sheets/scope-mso5000.md) |
| | [Rigol MHO934, MHO954, MHO984 and MHO98](guide/rigol-mho900.md) | USB or its network port | [Not yet](bench-sheets/scope-mho900.md) |
| | [Siglent SDS800X HD, SDS1000X HD, SDS2000X HD and SDS2000X Plus](guide/siglent-sds800x-hd.md) | Its network port or USB | [Not yet](bench-sheets/scope-sds800xhd.md) |
| | [Siglent SDS1104X-E, SDS1204X-E, SDS1202X-E and SDS1104X-U](guide/siglent-sds1000x-e.md) | Its network port or USB, and the SDS1202X-E its network port only | [Not yet](bench-sheets/scope-sds1000xe.md) |
| | [Keysight InfiniiVision 2000 X, 3000 X and 3000T](guide/keysight-infiniivision.md) | USB, or the network with its LAN/VGA module | [Not yet](bench-sheets/scope-infiniivision.md) |
| **Meter** | [Tektronix DMM4020, Fluke 8808A and Fluke 45](guide/meter.md) | RS-232 | DMM4020 |
| | [Keysight 34460A, 34461A, 34465A and 34470A](guide/meter.md#the-keysight-34461a) | USB or its network port. The 34470A by its network port only, so far | [Not yet](bench-sheets/meter34461a.md) |
| | [HP 34401A](guide/meter.md#the-hp-34401a) | RS-232 or GPIB | [Not yet](bench-sheets/meter34401a.md) |
| | [HP 3456A](guide/meter.md#the-hp-3456a-behind-a-network-adapter) | GPIB | HP 3456A, in DC volts and ohms |
| | [HP 3457A](guide/meter.md#the-hp-3457a-behind-a-network-adapter) | GPIB | [Not yet](bench-sheets/meter3457a.md) |
| | [HP 3478A](guide/meter.md#the-hp-3478a-behind-a-network-adapter) | GPIB | [Not yet](bench-sheets/meter3478a.md) |
| | [Siglent SDM3045X, SDM3055, SDM3065X, SDM4055A and SDM4065A](guide/siglent-sdm.md) | Its network port or USB. The last two by their network port only, so far | [Not yet](bench-sheets/meter-sdm.md) |
| | [Keithley 2000](guide/keithley-2000.md) | RS-232 or GPIB | [Not yet](bench-sheets/meter-2000.md) |
| | [Fluke 8845A and 8846A, Tektronix DMM4040 and DMM4050](guide/fluke-8846a.md) | RS-232 or GPIB | [Not yet](bench-sheets/meter8846a.md) |
| | [Keithley 197, 197A, 175 and 175A with their IEEE-488 interface, and 195 and 195A](guide/keithley-197-195.md) | GPIB | 197A |
| **Counter** | [HP 5335A](guide/counter.md) with Option 040 | GPIB | HP 5335A |
| **Generator** | [Tektronix AFG2021 and AFG3021B](guide/generator.md) | USB, [its network port or GPIB](guide/generator.md#over-your-network-or-gpib) | AFG2021, over USB |
| | [Siglent SDG2042X, SDG2082X, SDG2122X, SDG1032X and SDG1062X](guide/siglent-sdg.md) | Its network port or USB | [Not yet](bench-sheets/siglent-sdg.md) |
| | [Rigol DG1022Z, DG1032Z and DG1062Z](guide/rigol-dg1000z.md) | Its network port or USB | [Not yet](bench-sheets/rigol-dg1000z.md) |
| | [Rigol DG811, DG812, DG821, DG822, DG831, DG832, DG952, DG972 and DG992](guide/rigol-dg800.md) | USB, or a USB network adapter | [Not yet](bench-sheets/rigol-dg800.md) |
| | [Keysight 33210A and 33220A](guide/keysight33220a.md) | USB, its network port or GPIB | [Not yet](bench-sheets/keysight33220a.md) |
| **Load** | [OWON OEL15, OEL30 and OEL60](guide/load.md) | USB or RS-232 | OEL1520, up to 60 V and 1.5 A |
| | [BK Precision 8500 to 8526 and ITECH IT8511+ to IT8516C+](guide/bk-8500.md) | The makers' USB adapter. **Never an ordinary RS-232 cable,** which can damage them | [Not yet](bench-sheets/bk-8500.md) |
| **Relay switch** | [HP 3488A](guide/hp3488a.md) with its cards 44470A, 44471A and 44472A. **Closing a relay never asks you,** whatever is wired to it | GPIB | HP 3488A, with all three |

- **Not yet** means that we wrote the driver from the maker's manual, its turn-off included, and nobody has tried it on a real one. Beamfind asks you before it uses such a driver. **If you have one, please run its bench test with your Claude:** that's the link. And if something's off, [tell us](https://github.com/timothybrown/beamfind/issues/new/choose).
- **GPIB** takes an adapter on your network that speaks VXI-11. We've only used our own. The HP 34401A and the HP 3488A can also be behind [an AR488](guide/bench-file.md#an-instrument-behind-an-ar488) on USB. We've tried the HP 3488A that way, on one Arduino Uno. We aren't sure yet about the HP 34401A or other boards: please tell us. Those two and the TDS 540C, 754C and 784C can also be behind [a UsbGpib](guide/bench-file.md#an-instrument-behind-a-usbgpib). We aren't sure yet that a UsbGpib works with a real instrument: please tell us.
- **RS-232** takes a USB-serial cable.
- **The Rigol and Siglent scopes** can't say whether a recording is new. Beamfind compares the screen before and after, and says when it can't tell.
- **[INSTRUMENTS.md](INSTRUMENTS.md) has every model,** what exactly was tried and on which firmware, and what isn't supported. Another model or firmware is accepted with a warning.

**Also not tried:** real instruments on any Linux but Arch. The service installs on Ubuntu 26.04 and Debian 13, but no instrument has been connected there. We've mostly used Claude Code on a Mac over ssh. With Claude Code on the lab machine itself, we've only read the supply so far. Version 0.7.1 is a preview.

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

**Connecting a meter instead?** Check its leads first. Never connect both current jacks, and never put a current input across a source. Resistance, continuity and diode tests pass current without your approval: isolate and discharge the circuit before them. Measuring current needs no approval either. A lead in a current jack shorts what it touches, and a change in current can open the circuit. For a DMM4020, 8808A or Fluke 45, the USB-serial cable must report a serial number of its own, as FTDI cables do. The steps are in [guide/install.md](guide/install.md#5-set-up-the-bench-with-claude), and the rest is on [the meter's page](guide/meter.md).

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

**4. Let Claude restart the service,** if it hasn't yet, so that it loads the supply. If Beamfind refuses, it says what it's still doing ([more](guide/install.md#updating)). An output that you turned on stays on, and an instrument that's switched off is no problem. Then type `/mcp`, pick `beamfind` and choose **Reconnect**: Claude Code doesn't see the new tools until you do.

**5. Ask Claude:** "Show me the supply's status." It worked if Claude gives the supply's model and firmware and says every channel is off, as its display does. It may show REM for a moment. If they disagree, believe the display, approve nothing and [report it](#contributing).

**Stop here.** Before you turn anything on, read the next section, the [bench safety rules](guide/safety.md#bench-safety-rules) and [how to stop the supply](guide/supply.md#read-this-first). The rest of both pages is for when you do more. Then type `/clear`: it starts a fresh conversation, in which Claude has Beamfind's notes on your supply.

## Before you turn anything on

**What needs your approval.** Claude Code's ordinary permission covers any tool, and you can allow a tool for good. Check [which](guide/install.md#6-choose-which-unmarked-tools-to-allow) first: some can change a live generator or load, or pass current through a meter. Beamfind's marked tools are different: Claude Code asks every time. They:

- turn on a supply or generator output, or a load's input
- change a live supply output, or give a live generator a new range
- loosen a limit, or change the load declared for a generator
- edit the bench file, take control again after you took a panel back, or overwrite a saved setup or waveform
- open a serial port during setup, to ask what's on it, or behind an AR488 on it, who it is
- connect to an instrument or an adapter on your network during setup, to ask who it is

**Read the tool name and every value in the prompt.** For a generator or a load, it also says what Claude may change later without asking.

**A grant** is one approval for repeated work. It lasts until the session ends, or for up to 60 minutes if you'd rather set an end. It covers only turning on a supply, generator or load, and changing a live supply or generator, within the values you approve, with [some exceptions](guide/safety.md#arming-one-approval-for-a-bounded-envelope). **Turning an output off or releasing an instrument doesn't end it:** Claude could turn it on again without asking.

**Check the bench.**

- You are responsible for what's connected, for the limits you set and for every approval you give. Check the wiring yourself, and approve at the bench or within reach of it.
- Use fuses and current limits that suit the circuit. Check that whatever you power can take the instrument's full output if something goes wrong. Limit the source that feeds a load too: more current can flow before the load shuts itself off. If it does, find the cause, then switch it off and on at its power switch: Beamfind won't turn it on before that. At some of its limits a BK 8500 or ITECH IT8500+ only holds, and goes on drawing.
- A limit of `"none"` allows the instrument's full rating.
- A generator, a load or any supply but a Keithley can stay on, even past its timer, if Beamfind stops, the lab machine sleeps or its link drops. Don't leave a battery on a load unattended.
- Before you touch the wiring, run `bench_safe`, which ends every grant. Check that everything reads off, treat unknown as on, and isolate the circuit from its sources.

**To stop an instrument,** switch its power off, or ask Claude to run `bench_safe` (`beamfind safe` in a shell on the lab machine). A supply with Output Recall on turns its outputs back on when its power returns. For a load, disconnecting its source is surest. What can catch you out:

- **A meter or a relay switch:** `bench_safe` skips both. A meter's power switch may not open a current path, and a relay stays as it is, so isolate the circuit from its sources.
- **A generator's Trigger Out** stays live after `bench_safe`, until you switch the generator off. The sockets on the back of a Siglent SDG or a Rigol DG1000Z, DG800 or DG900 can stay live too. So can the Sync socket at the front of a Keysight 33210A or 33220A, which is on from the factory.
- **CH3 of a Siglent SPD3303X** can't be read. `bench_safe` sends it an OFF, so look at its key.
- **The WaveGen output of a Siglent SDS2000X HD or Plus, and Siglent's USB generator module,** aren't switched off by Beamfind or `bench_safe`, which names them. Switch them off at the scope.
- **The generator in a Rigol DS1000Z-S Plus, DHO914S, DHO924S, MSO5000, MHO900 or MHO98, or a Keysight InfiniiVision** is switched off by `bench_safe`, but nobody has tried that on a real scope. Look at the scope too. An MSO5000's, MHO900's or InfiniiVision's is only switched off if you told setup that it's there.
- **Output keys on the panel toggle.** Pressed while the output is off, they turn it on. Learn the panel steps on your instrument's page first. [The table above](#is-my-instrument-supported) links to it.

## Contributing

- **Tried your model, or want another supported?** [Tell us](https://github.com/timothybrown/beamfind/issues/new/choose), with serial numbers removed. The [bench sheets](bench-sheets/README.md) are tests that Claude runs with you, 10 to 20 minutes each in their short version: type `/mcp__beamfind__bench_test` and the instrument's name.
- **Want to add one, or change something?** Open an issue first, then see [DRIVERS.md](DRIVERS.md) and [DEVELOPMENT.md](DEVELOPMENT.md).
- **Found a safety problem?** Don't open a public issue for anything that could turn on an output without approval, pass a limit, leave an output on, report unknown as off or let one session change an instrument another holds. Use **Report a vulnerability** in the repository's **Security** tab ([SECURITY.md](SECURITY.md)).

## More

- **Guides:** [safety](guide/safety.md), [install and update](guide/install.md), [bench file](guide/bench-file.md), [simulator and testing](guide/simulator.md)
- **By instrument:** the links in [the table above](#is-my-instrument-supported)

**License.** [Apache License 2.0](LICENSE). Beamfind is provided "as is", with no warranty of any kind and no liability for damage to equipment or anything else. Keithley, Rigol, Siglent, Tektronix, Fluke, HP, Agilent, Keysight, OWON, BK Precision, ITECH, Korad, RND, Tenma and Kiprim are trademarks of their owners. Beamfind is not affiliated with or endorsed by them. Built with Claude Code, and partly with OpenAI's Codex, under the author's direction and review.
