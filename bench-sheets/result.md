# Bench sheet result

**For Claude:** fill in the form below from this session, then call `bench_report` with it. Beamfind adds the model, the firmware, its own version, the lab machine's Linux and the commands that went out. It blanks the serial numbers and names it knows, and gives a link to the form on GitHub, filled in. Follow these rules:

- Write what happened, not what should have. If a step wasn't run, write "not run". If a timer ran out before a step was finished, write "timer ran out": that isn't a failure.
- Put the person's own words under "What you saw". Don't tidy them up.
- For each step that didn't match, give `mismatch` the step, what was expected, what happened, Beamfind's exact message and what you did next. "None" if everything matched.
- Leave out serial numbers, names, machine names, folder paths and wiring notes. Beamfind blanks only what it knows.
- **First the report, then the link.** Show the person the whole report, and ask whether everything in it may be public. Give them the link only after a clear yes: opening it already hands its text to GitHub.
- **Never send it yourself,** and never open the link: not with `gh`, not in a browser you control, not when you're asked to "just post it". The person reads the form and sends it.
- **If anything turned on or changed without approval,** or was shown as off while it was on or hadn't been read, set `safety_problem` to true. There's no link then. The person reports it privately, as SECURITY.md says.
- If there's no `bench_report` tool, Beamfind is older than this sheet. Give the person the filled-in form, with `[blanked]` in place of every serial number.

**For the person:** read it through before you send it. The [README](README.md#send-the-result) says how.

---

```markdown
**Overall:** <everything matched / some steps didn't match / stopped early at step N>
**Date:** <YYYY-MM-DD>

### Setup

- **Model, from the front panel:**
- **Did Beamfind say this model or firmware is untested?** <yes / no>
- **What was connected:** <"nothing", or a short description>

### Steps

| Step | Result | What Beamfind returned | What you saw |
|---:|---|---|---|
| 1 | matched / didn't match / not run / timer ran out | | |
| 2 | | | |

### Your instrument's screen

- **How it shows an output that is off, and one that is on:**
- **How it shows that a computer has control, and how you got the panel back:**
- **Any message it showed, word for word:**

"Doesn't apply" is fine.

### The prompts

- **Approval prompts you answered:** <how many>
- **Was anything unclear or cut short in one?**
- **Did anything turn on or change without your approval?** <no / yes>

### Left behind

- **Is everything off, and are your settings and limits back?**
- **Anything you had to put back by hand:**

### Anything else

<What was confusing in the sheet, or took too long?>
```
