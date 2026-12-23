# Bench sheet result

**For Claude:** copy the form below into the chat, fill it in from this session, and give it to the person to send. Then follow these rules:

- Write what happened, not what should have. If a step wasn't run, write "not run". If a timer ran out before a step was finished, write "timer ran out": that isn't a failure.
- Put the person's own words under "What you saw". Don't tidy them up.
- For each step that didn't match, paste Beamfind's exact message.
- **Leave out every serial number.** `bench_scan`, `bench_file_read`, `bench_log`, and the status of a meter, generator or load all contain them. Write `[blanked]` in place of one. Then search the finished form for each serial you've seen.
- **Don't look up the three lines marked "optional" yourself,** with a shell or any other way. No Beamfind tool gives them. Ask the person, and leave out what they'd rather not look up.
- Leave out names, machine names, folder paths and wiring notes.

**For the person:** read it through before you post it. The [README](README.md#send-the-result) says where it goes.

---

```markdown
## Bench sheet result

**Sheet:** <supply, scope, meter, generator or load>
**Parts done:** <for example 1 to 3>
**Overall:** <everything matched / some steps didn't match / stopped early at step N>
**Date:** <YYYY-MM-DD>

### Setup

- **Model, from the front panel:**
- **Model, as Beamfind reads it:**
- **Firmware, as Beamfind reads it:**
- **Did Beamfind say this model or firmware is untested?** <yes / no>
- **Beamfind version (optional):** <in a shell on the lab machine: cat ~/.local/share/beamfind/current/RELEASE>
- **Claude Code version (optional):** <in a shell where Claude Code runs: claude --version>
- **Lab machine's Linux (optional):** <in a shell on the lab machine: grep PRETTY_NAME /etc/os-release>
- **What was connected:** <"nothing", or a short description>

### Steps

| Step | Result | What Beamfind returned | What you saw |
|---:|---|---|---|
| 1 | matched / didn't match / not run / timer ran out | | |
| 2 | | | |

### What didn't match

For each one:

- **Step:**
- **Expected:**
- **What happened:**
- **Beamfind's exact message:**
- **What you did next:**

"None" if everything matched.

### Your instrument's screen

- **How it shows an output that is off, and one that is on:**
- **How it shows that a computer has control, and how you got the panel back:**
- **Any message it showed, word for word:**

"Doesn't apply" is fine.

### The prompts

- **Approval prompts you answered:** <how many>
- **Was anything unclear or cut short in one?**
- **Did anything turn on or change without your approval?** <no / yes: don't post this. Report it privately, as SECURITY.md says.>

### Left behind

- **Is everything off, and are your settings and limits back?**
- **Anything you had to put back by hand:**

### Anything else

<What was confusing in the sheet, or took too long?>

- [ ] I read this through, and there are no serial numbers or private details in it.
```
