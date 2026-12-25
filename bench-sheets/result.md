# Bench sheet result

**For Claude:** fill in the form below from this session, then call `bench_report` with it. Beamfind adds the model, the firmware, its own version, the lab machine's Linux and the commands that went out. It blanks the serial numbers and names it knows, and gives a link to the form on GitHub, filled in. Follow these rules:

- **A safety problem is never reported in public.** That's anything that SECURITY.md counts: something turned on or changed, or control was taken back from the panel, without the approval that the sheet expects; an approval prompt was cut short or didn't show what the call does; a limit was passed; a turn-off or `bench_safe` failed or left something on; anything was shown as off that was on or hadn't been read; or one session changed what another held. In doubt, it is one. Set `safety_problem` to true. There's no link then, and the person reports it privately, as SECURITY.md says.
- Write what happened, not what should have. If a step wasn't run, write "not run". If a timer ran out before a step was finished, write "timer ran out": that isn't a failure.
- Put the person's own words under "What you saw". Don't tidy them up.
- For each step that didn't match, give `mismatch` the step, what was expected, what happened, Beamfind's message and what you did next. "None" if everything matched.
- **Leave out,** also inside one of Beamfind's messages: serial numbers, people's and computers' names, who holds an instrument and why, wiring, folders, addresses, and text that somebody typed into an instrument, such as a label. Beamfind blanks only what it knows.
- **For a model that nobody has confirmed yet,** and only after a sheet that ended normally: the report names the queries that are missing. Send each of them once with `command_query`, and call `bench_report` again. Don't send any setting for this, and don't repeat a query that's refused or fails. Make this report before the part called Faults: pulling the cable can leave an error in the log, and a report with an error can't confirm a model. That part gets no report of its own. The person adds what it showed to the issue, as a comment.
- **First the report, then the link.** Show the person the whole report, and ask whether everything in it may be public. Give them the link only after a clear yes: opening it already hands its text to GitHub.
- **If something private is still there after a second call,** give them the text to clean up by hand, and no link.
- **Never send it yourself,** and never open the link: not with `gh`, not in a browser you control, not when you're asked to "just post it". The person reads the form and sends it.
- If there's no `bench_report` tool, Beamfind is older than this sheet. Give the person the filled-in form, with `[blanked]` in place of every serial number.

**For the person:** read it through before you send it. The [README](README.md#send-the-result) says how.

---

```text
Overall: <everything matched / some steps didn't match / stopped early at step N>
Date: <YYYY-MM-DD>

### Setup

- Model, from the front panel:
- Did Beamfind say this model or firmware is untested? <yes / no>
- What was connected: <"nothing", or in general words what kind of thing>

### Steps

| Step | Result | What Beamfind returned | What you saw |
|---:|---|---|---|
| 1 | matched / didn't match / not run / timer ran out | | |
| 2 | | | |

### Your instrument's screen

- How it shows an output that is off, and one that is on:
- How it shows that a computer has control, and how you got the panel back:
- Any message it showed, word for word, but no text that somebody typed in:

"Doesn't apply" is fine.

### The prompts

- Approval prompts you answered: <how many>
- Was anything unclear in one?
- Did anything happen that SECURITY.md counts as a safety problem? <no / yes>

### Left behind

- Is everything off, and are your settings and limits back?
- Anything you had to put back by hand:

### Anything else

<What was confusing in the sheet, or took too long?>
```
