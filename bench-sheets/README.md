# Bench sheets

A bench sheet is a short test that you and your own Claude Code run together on one of your instruments, through Beamfind. Claude makes the calls. You stand at the bench, approve what needs approving, and say what the instrument really shows.

Your result tells everyone whether that model works. It can move a model from "supported, not tried" to "tried on a real bench" in [INSTRUMENTS.md](../INSTRUMENTS.md), and it's how a new driver gets confirmed. A sheet that fails halfway is just as useful as one that passes.

## The sheets

| Sheet | For | Short version | Full sheet | You also need |
|---|---|---|---|---|
| [supply.md](supply.md) | Keithley 2220 and 2230 supplies | 10 min | 30 min | Nothing |
| [rigol-dp800.md](rigol-dp800.md) | Rigol DP832, DP822 and DP821 supplies | 15 min | 45 min | Nothing |
| [scope.md](scope.md) | Tektronix MSO/DPO2000 and 2000B scopes | 10 min | 35 to 45 min | A probe |
| [hp66xx.md](hp66xx.md) | HP and Agilent 6631B to 6634B, 66332A and 6611C to 6614C, behind a network adapter | 15 min | 35 min | A 10 Ω resistor that takes 5 W |
| [hp-e3631a.md](hp-e3631a.md) | HP, Agilent and Keysight E3631A, on a serial cable or behind a network adapter | 15 min | 40 min | For one step a 10 Ω resistor that takes 1 W |
| [korad-ka3005p.md](korad-ka3005p.md) | Korad KA3003P, KA3005P and KA6003P, RND 320-KA3005P, Tenma 72-2535, 72-2540 and 72-2550 | 15 min | 35 min | A multimeter |
| [owon-spe.md](owon-spe.md) | OWON SPE3051, SPE3102, SPE3103, SPE6053, SPE6102 and SPE6103 supplies, and the Kiprim DC310S | 20 min | 45 min | A multimeter; for one step a 1.5 V cell |
| [siglent-spd3303x.md](siglent-spd3303x.md) | Siglent SPD3303X and SPD3303X-E | 15 min | 45 min | A multimeter; for one step a 10 Ω resistor that takes 5 W |
| [siglent-spd1000x.md](siglent-spd1000x.md) | Siglent SPD1305X and SPD1168X | 15 min | 40 min | A multimeter; for one step a 10 Ω resistor that takes 5 W |
| [scope-tds.md](scope-tds.md) | Tektronix TDS 540C, 754C and 784C scopes, behind a network adapter | 15 min | 30 min | A probe |
| [scope-tds2000.md](scope-tds2000.md) | Tektronix TDS1000B, TDS2000B, TDS2000C, TBS1000 and TBS1000B scopes | 15 min | 30 min | A probe |
| [scope-ds1000z.md](scope-ds1000z.md) | Rigol DS1054Z, DS1104Z, DS1074Z Plus, DS1104Z Plus, DS1202Z-E, DS1102Z-E, DS1074Z-S Plus and DS1104Z-S Plus scopes | 15 min | 40 min | A probe |
| [scope-mho900.md](scope-mho900.md) | Rigol MHO934, MHO954, MHO984 and MHO98 scopes | 15 min | 35 min | Two probes, a 1.5 V battery, for the generator a BNC cable |
| [scope-mso5000.md](scope-mso5000.md) | Rigol MSO5072, MSO5074, MSO5102, MSO5104, MSO5204 and MSO5354 scopes | 15 min | 35 min | A probe, a 1.5 V battery, for the generator a BNC cable |
| [scope-dho800.md](scope-dho800.md) | Rigol DHO802, DHO804, DHO812, DHO814, DHO824, DHO914, DHO924, DHO914S and DHO924S scopes | 15 min | 50 min | A probe, a 1.5 V battery |
| [scope-sds800xhd.md](scope-sds800xhd.md) | Siglent SDS800X HD, SDS1000X HD, SDS2000X HD and SDS2000X Plus scopes | 15 min | 40 min | A probe |
| [scope-sds1000xe.md](scope-sds1000xe.md) | Siglent SDS1104X-E, SDS1204X-E, SDS1202X-E and SDS1104X-U scopes | 15 min | 40 min | A probe |
| [scope-infiniivision.md](scope-infiniivision.md) | Keysight InfiniiVision 2000 X, 3000 X and 3000T scopes | 20 min | 40 min | A probe |
| [scope-2465b.md](scope-2465b.md) | Tektronix 2445B, 2455B, 2465B and 2467B scopes with Option 10, behind a network adapter | 20 min | 40 min | A generator, a BNC cable |
| [meter.md](meter.md) | Tektronix DMM4020, Fluke 8808A, Fluke 45 | 10 min | 30 min | Clip leads, a 1.5 V battery, a 100 Ω resistor |
| [meter34461a.md](meter34461a.md) | Keysight 34460A, 34461A, 34465A and 34470A | 15 min | 30 min | Clip leads, a 1.5 V battery, a 1 kΩ resistor |
| [meter-sdm.md](meter-sdm.md) | Siglent SDM3045X, SDM3055, SDM3065X, SDM4055A and SDM4065A, also with a scanner card | 15 min | 45 min | Clip leads, a 1.5 V battery, a 1 kΩ resistor |
| [meter34401a.md](meter34401a.md) | HP 34401A, behind a network adapter or on a serial cable | 20 min | 45 min | Clip leads, a 1.5 V battery, a 1 kΩ resistor, an LED; for part 4 a second meter |
| [meter8846a.md](meter8846a.md) | Fluke 8845A and 8846A, Tektronix DMM4040 and DMM4050, on a serial cable or behind a network adapter | 20 min | 40 min | Clip leads, a 1.5 V battery, a 1 kΩ resistor, an LED; for part 4 a second meter |
| [meter-2000.md](meter-2000.md) | Keithley 2000, on a serial cable or behind a network adapter | 15 min | 40 min | Clip leads, a 1.5 V battery, a 1 kΩ resistor; for step 15 a second meter |
| [meter3456a.md](meter3456a.md) | HP 3456A behind a network adapter | 15 min | 30 min | A battery, clip leads, a 1 kΩ or 10 kΩ resistor; for step 20 a generator and a supply |
| [meter3457a.md](meter3457a.md) | HP 3457A behind a network adapter | 20 min | 35 min | Clip leads, a 1.5 V cell, a 9 V battery, a 1 kΩ resistor |
| [meter3478a.md](meter3478a.md) | HP 3478A behind a network adapter | 15 min | 30 min | Clip leads, a 1.5 V cell, a 9 V battery, a 1 kΩ resistor; for step 13 a second meter |
| [meter-keithley.md](meter-keithley.md) | Keithley 197, 197A, 175, 175A, 195 and 195A, behind a network adapter | 15 min | 30 min | Clip leads, a 1.5 V cell, a 9 V battery, a 1 kΩ resistor |
| [counter5335a.md](counter5335a.md) | HP 5335A counter with Option 040, behind a network adapter | 15 min | 30 min | A generator, a BNC cable |
| [hp3488a.md](hp3488a.md) | HP 3488A relay switch with a 44470A, 44471A or 44472A, behind a network adapter | 20 min | 35 min | A meter with ohms, clip leads, a 1.5 V cell, a 1 kΩ resistor |
| [ar488.md](ar488.md) | An HP 3488A behind an AR488, the GPIB adapter built from an Arduino | 15 min | 25 min | Nothing |
| [generator.md](generator.md) | Tektronix AFG2021, AFG3021B | 10 min | 30 min | Nothing |
| [siglent-sdg.md](siglent-sdg.md) | Siglent SDG2042X, SDG2082X, SDG2122X, SDG1032X and SDG1062X generators | 15 min | 60 min | A scope, two BNC cables |
| [rigol-dg1000z.md](rigol-dg1000z.md) | Rigol DG1022Z, DG1032Z and DG1062Z generators | 15 min | 95 min | A scope, two BNC cables; for step 18 a signal of 3.3 to 5 V, if you have one |
| [keysight33220a.md](keysight33220a.md) | Keysight (Agilent) 33210A and 33220A generators | 20 min | 50 min | A scope, two BNC cables; for part 5 a network cable, or a GPIB adapter that speaks VXI-11 |
| [rigol-dg800.md](rigol-dg800.md) | Rigol DG811 to DG832, and DG952, DG972 and DG992 generators | 15 min | 45 min | A scope, two BNC cables; for part 5 a USB network adapter, if you have one |
| [load.md](load.md) | OWON OEL15, OEL30 and OEL60 loads | 15 min | 40 min | A bench supply with a current limit |
| [bk-8500.md](bk-8500.md) | BK Precision 8500 to 8526 and ITECH IT8511+ to IT8516C+ loads | 15 min | 40 min | A bench supply with a current limit, a multimeter |

The times are estimates. **The short version is worth sending by itself.** You can do the rest another day.

**Most sheets haven't been run on a real instrument yet.** On our own bench we've run nearly all of the [TDS 784C's](scope-tds.md), the [2465B's](scope-2465b.md), the [Keithley meters'](meter-keithley.md) on a 197A, the [HP 3456A's](meter3456a.md) and the [HP 3488A's](hp3488a.md), and parts 1 to 3 of the [supply's](supply.md) on a Keithley 2230-30-1. The first five say themselves which steps are still open.

**For a driver that we wrote from a manual, the sheet is its first test.** We still have some questions about how some of these instruments work, and most of their pages name the biggest. If something's off, [please tell us](https://github.com/timothybrown/beamfind/issues/new/choose). And if you have one, please run its sheet, so that we can improve the driver. A sheet itself can be wrong too: one step of the 2465B's was. If a step is unclear, or expects the wrong thing, say so in your result: that helps as much as the test.

Every sheet goes in the same order: read the instrument with nothing connected, change settings with the outputs off, turn on at low values and off again, then live changes, timers and the panel, and last a pulled cable and a power cycle. Those without an output take readings there instead.

## Before you start

- **Beamfind is installed, and your instrument is in its bench file.** If not, follow the [install guide](../guide/install.md), then type `/mcp__beamfind__setup` in Claude Code.
- **You use Claude Code.** Beamfind's approval prompts are only safe there.
- **You're at the bench, and can reach the instrument's power switch.** Read the sheet's "How to stop" before the first call.
- **Nobody else needs the bench.** Several sheets use `bench_safe`, which turns off every supply, generator and load in your bench file. They ask you first, and you can say no.
- **The lab machine stays awake.** Beamfind's timers don't work while it sleeps. Only a Keithley supply has one of its own.
- **Your bench limits fit the sheet.** Each sheet lists what it needs, and checks.

## Run one

1. Open Claude Code and check that `/mcp` shows `beamfind` as connected.
2. Type `/clear`, then `/mcp__beamfind__bench_test` and the instrument's name, such as `/mcp__beamfind__bench_test supply`. Claude gets the sheet for that instrument from Beamfind.
3. Answer its questions with what you really see, even when it isn't what you'd expect. "It says 0.98" is better than "yes". Take your time: a timer that runs out while you answer isn't a failure.
4. At the end, Claude fills in [result.md](result.md), and Beamfind makes a report of it for you to send.

If Beamfind's tools go missing after a restart, type `/mcp`, reconnect `beamfind`, and carry on.

## The rules

- **You approve every prompt yourself, in Claude Code.** Nobody and nothing else does it for you, and typing "yes" in the chat approves nothing. If Claude asks you to approve something in the chat, end the sheet and tell us.
- **Read the whole prompt first.** Check the instrument, the values and the timer against the step. If the prompt is cut short, make the window wider, or compare it with the arguments that Claude printed. If it doesn't match, decline it.
- **Two kinds of question.** Steps marked **Prompt** need your approval every time. Claude Code may also ask before Beamfind's ordinary tools, such as reading a status, until you [allow them](../guide/install.md#6-choose-which-unmarked-tools-to-allow).
- **Only Beamfind's own tools touch the instrument.** No scripts and no other program, while a sheet is running.
- **Use the values in the sheet.** They're low on purpose, and safe on every model that the sheet covers.
- **Rewire only when a step says so,** and only with everything off.

**A grant lets you step away; a sheet doesn't.** The load sheet tries `bench_arm`, one approval for many turn-ons within limits you see. In ordinary work that means you don't have to answer each prompt. During a sheet, stay: we need to know what the instrument shows.

## If something looks wrong

1. Say "stop". Claude uses the instrument's own turn-off first.
2. If that doesn't work, `bench_safe` stops every supply, generator and load on the bench.
3. If you still aren't sure, use the power switch.

**`bench_safe` leaves three things as they are:** a meter, so take its leads off, a relay switch's relays, and a generator's Trigger Out, which stays live until you switch the generator off.

Then end the sheet, and send what you have.

## Send the result

**Report a safety problem privately, not here,** through [SECURITY.md](../SECURITY.md), which says what counts: an output or a load's input that turned on or changed, or control taken back from the panel, without the approval that the sheet expects, an approval prompt that was cut short or didn't show what the call does, a limit that was passed, a turn-off that failed or left something on, anything shown as off that was on or hadn't been read, and more. If in doubt, report it privately. Claude gives you no link then.

Send any other result, whether everything matched or not. **Beamfind and Claude send nothing: you do.**

1. **Read the report that Claude shows you.** The issue will be public. Beamfind blanks the serial numbers it knows, and the lab machine's and account's names. It can't know what else is private, such as a person's name, your workplace, or the name of another computer. Ask Claude to leave out anything you'd rather not share.
2. **Then ask for the link.** It opens the form on GitHub, filled in. Opening it already hands its text to GitHub, so read the report first. Sign in to GitHub first, and if the form comes up empty, open the link again. If Claude says that something didn't fit in the link, copy it from the chat into the field it names.
3. **Read the form once more, and send it.**

The report includes the commands that Beamfind sent to your instrument. Of a reply it shows only a number or a short word, such as `ON`. For a model that nobody has confirmed yet, the commands are what confirms it.

**If the link doesn't work,** open a [**Bench sheet result**](https://github.com/timothybrown/beamfind/issues/new?template=bench-sheet-result.yml) issue and fill it in by hand. Only for a result without a safety problem.
