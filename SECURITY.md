# Security and safety

Beamfind lets an AI agent switch real power into real circuits, so a safety bug here is a security bug. Please report both the same way.

## How to report

Use GitHub's private vulnerability reporting: open the repository's **Security** tab and choose **Report a vulnerability**. The report stays private between you and the maintainer.

Please don't open a public issue, discussion or pull request for a safety or security problem until it's fixed. There is no email address for reports.

## What counts

Safety bugs come first. Report anything that could:

- **energize without an approval:** turn an output on, or change what a live output delivers, without the user approving that call in Claude Code's prompt or inside an arming grant they approved;
- **exceed the bench file's limits,** or loosen a protection Beamfind installed on an instrument, such as a voltage cap or an output timer;
- **leave an output on that should be off:** a turn-off that reports success while an output is still on, or anything that blocks or delays turning outputs off with `bench_safe` or `beamfind safe` (or `<instrument>_output_off`, beyond its refusal while another session holds the instrument, which [the safety page](guide/safety.md#turning-off-is-never-blocked) describes);
- **report unknown as off:** any result, status or log that shows an output as off without a reading that says so;
- **let one session change an instrument another holds,** or take an instrument back from the user after they pressed its local key, without their approval of `bench_reclaim`.

Also in scope:
- a tool that can energize or overwrite something but isn't marked `_meta["anthropic/requiresUserInteraction"]`, or a marked tool whose prompt doesn't show what it will do;
- a direct command that reaches an instrument when the catalog should have refused it;
- a session token that reaches a log, a result or any other output;
- a way for another local user to reach the service's socket.

**Not in scope,** because [the safety page](guide/safety.md#what-it-doesnt-protect-against) states them as limits of the design:
- MCP clients other than Claude Code, which may ignore the approval mark;
- an agent or person with a shell on the lab machine as the service's user, or control of the computer where Claude Code runs;
- drop-in drivers and bench files, which are trusted code and configuration;
- faults in instruments, wiring or loads.

If you're not sure whether something counts, report it.

## What to include

- the commit you ran (on the lab machine, `cat ~/.local/share/beamfind/current/RELEASE`);
- whether it happened on real hardware or the simulator (`beamfindd --simulate`), and the instrument model and firmware;
- the steps, the tool calls and their results, and the relevant lines of `beamfind log`;
- your bench file, with serial numbers and anything personal removed.

Please reproduce it on the simulator rather than on a bench, if you can. If you must use real hardware, use a load that can take the full output, and know the instrument's stop action.

## Supported versions

The latest release, and the latest commit on `main`. Fixes go to `main` and into the next release. Older releases don't get fixes.

## Response

Beamfind is a small project, so responses are best effort, with no set timescale. There is no bug bounty. Credit in the fix's commit message is yours if you want it.
