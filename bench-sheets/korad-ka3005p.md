# Korad KA3005P sheet

For the person at the bench, and the Claude Code session that runs the steps with them.

> **You approve every prompt yourself, in Claude Code.** Claude must never ask you to approve something in the chat, and nothing you type in the chat counts as approval.

**For:** a Korad KA3003P, KA3005P or KA6003P, an RND 320-KA3005P, or a Tenma 72-2535, 72-2540 or 72-2550. No step sets more than 5 V or 0.5 A.

**You may be the first to try this.** Beamfind's commands for these supplies come from the makers' sheets and from what owners have written, and nobody has sent them to a real one through Beamfind. That includes the turn-off, so **stay within reach of the supply's power button the whole time.** In doubt, use it at once.

**What it shows:** whether the output is really off when the supply says so. The full sheet also tries the timer, a pulled cable, the keys and the power button.

| | Parts | Time | Approval prompts |
|---|---|---|---:|
| **Short version** | 1 and 2 | About 15 minutes | 3 |
| **Full sheet** | 1 to 4 | About 35 minutes | 7 |

## What you need

- The supply, already in Beamfind's bench file, with limits of 6 V and 1 A or more. If it's set to more than your limits now, write that down: Beamfind can't put it back, but you can at the panel. If it isn't there, type `/mcp__beamfind__setup` first.
- **A multimeter,** set to DC volts.

## Wiring

**Take everything off the output, and put the multimeter across it.** It stays there for the whole sheet. Never a battery.

## How to stop

**In doubt, press the supply's power button. Don't wait for Claude,** and don't rely on its output key: it can be dead while Beamfind uses the supply. Otherwise say "stop". Claude calls `psu_output_off()` first and asks questions afterwards.

**If something looks wrong,** stop it, end the sheet there, and send what you have.

## Rules for Claude

The rules in the [Rigol sheet](rigol-dp800.md#rules-for-claude) hold here too, with `psu` for `supply` and CH1 alone. **After every turn-on and turn-off, ask for the OUT light and the meter before you say what Beamfind read.** If one of them says on while Beamfind says off, that's a **Stop**, and the most useful thing this sheet can find.

---

## Part 1: read it and set it, with the output off

**1. Read everything.** `bench_status()`, then `psu_status(full=true)`.
- **Expect:** the model and firmware, and CH1 `off`. <!-- untested: korad-name-twice -->
- **Ask:** "Is the OUT light off? What does the meter show?" **Write down** the volts and amps that are set, to put back at the end.
- **If not:** if CH1 is on, **Stop**.

**2. Set it.** `psu_configure(channel="CH1", volts=5, amps=0.5)`, then the same with `volts=3.33, amps=0.123`.
- **Expect:** each result gives the same numbers back.
- **Ask:** "Does the display show 3.33 V and 0.123 A?"

## Part 2: does off mean off?

**3. Turn it on and off, three times. Prompt, each time.** `psu_preview_output_on(channels=["CH1"], timer_s=300)`, then `psu_output_on` with its `arguments`. Then `psu_output_off()`.
- **Before the first call, ask:** "The prompt should name CH1 at 3.33 V and 0.123 A, with a timer of 300 seconds. Is anything unclear in it?"
- **After each turn-on, ask:** "Is the OUT light on? What does the meter show?" **Expect:** CH1 `on`, about 3.33 V.
- **After each turn-off, ask the same. Expect:** CH1 `off`, the light out, and near 0 V. **Write down** what Beamfind says that it gave. <!-- untested: korad-off-caveat -->
- **If not:** **Stop**.

**That's the short version.** To finish here, go to [Put it back](#put-it-back).

## Part 3: a change, the timer and the keys

**4. A live change. Prompt, twice.** Turn it on as in step 3, then `psu_set_live(channel="CH1", expect_before={"volts": 3.33, "amps": 0.123}, volts=4, timer_s=60)`.
- **Ask:** "What does the meter show? Did the OUT light go out in between?" **Expect:** about 4 V, and it stayed on.
- Then don't touch anything. **Expect:** it goes off by itself after about a minute. **Ask** for the light and the meter.

**5. The keys.** `psu_status()`. Right after it, the person presses the output key every few seconds, for up to two minutes.
- **Ask:** "After how long did the key work?" **We'd like to know this.** <!-- untested: korad-dead-keys --> If the output is on now, the person presses the key once more. Then `psu_output_off()`.
- **Expect:** CH1 `off`, the light out.

**Now make the report, before part 4.** Fill in the form in [result.md](result.md) and call `bench_report` with it, as it says there. It names the queries that are still missing. Send each of those once with `command_query`, and call `bench_report` again.
- **Why now:** a lost cable leaves an error in the log, and a report with an error in it can't confirm your model.

## Part 4: faults

This part gets no report of its own. The person adds what it showed to the issue, as a comment.

**6. A pulled cable. Prompt.** Turn it on with `timer_s=60`. The person pulls the cable at the supply and waits two minutes.
- **Ask:** "Is the output still on?" **We expect that it is.** Plug the cable in again and wait 30 seconds.
- **Expect:** it goes off by itself. If it doesn't, `psu_output_off()`, and in doubt the power button.

**7. The power button. Prompt.** Turn it on with `timer_s=300`. The person switches the supply off with its power button, waits 5 seconds, switches it on again, and waits 10 more.
- **Ask:** "Is the OUT light off? What does the meter show?" Then `psu_status()`. If that's refused, `psu_output_off()`, and `psu_status()` again.
- **Expect:** CH1 `off`, at the volts of its memory M1. **Write down** what the first status said.

## Put it back

`psu_output_off()`, and `psu_configure` with the settings from step 1. If they're above your limits, set them at the panel once its keys work again. **Ask** for the light and the meter once more. If you haven't made the report yet, fill in the form in [result.md](result.md) and call `bench_report`.

## One more, without Beamfind

**Can an OFF get lost?** Beamfind sends each one twice, so it can't show that. [This small script](https://github.com/timothybrown/beamfind/issues/6) can. <!-- untested: korad-off-twice --> <!-- untested: korad-pauses --> It switches the output on and off some 50 times at 3 V and 0.1 A, and takes about ten minutes. Stop Beamfind first with `systemctl --user stop beamfind.socket beamfind.service`, since only one program can use the cable, and start it again afterwards with `systemctl --user start beamfind.socket`.
