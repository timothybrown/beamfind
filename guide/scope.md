# Using the scope

For a steady signal, start it and confirm it's running before calling `scope_capture(channels=["CH1"])`. The result includes a capture ID and voltage statistics. Use `capture_window` for the saved samples, or `capture_info` with `preview=true` for the outline of the whole record.

| Tool | Effect | What it does |
|---|---|---|
| `scope_status` | PASSIVE | Read the channels, digital lines, timebase, trigger, acquisition and any pending arm |
| `scope_configure` | CONFIGURE | Set channels, digital lines, timebase, trigger or acquisition, and run or stop the scope |
| `scope_capture` | CONFIGURE | Take a Single in Sample or Average, enabling requested channels and digital lines as needed, and leave the scope stopped |
| `scope_arm` | CONFIGURE | Start a Sample Single and wait until the scope is ready for a transient |
| `scope_fetch` | CONFIGURE | Retrieve this session's armed record and report the trigger timing |
| `scope_setup_snapshot` | PASSIVE | Save the current setup on the lab machine |
| `scope_setup_list` | PASSIVE | List the saved setups for this scope |
| `scope_setup_restore` | CONFIGURE | Save the current setup, restore one from the same model and firmware, and leave the scope stopped |
| `scope_screenshot` | CONFIGURE | Return the screen as a PNG, restoring any image settings it changed |

For a transient, call `scope_arm` first, then cause the event, then call `scope_fetch`. [Leave the scope's panel alone](../INSTRUMENTS.md#while-the-scope-is-armed) until the fetch finishes, because Beamfind doesn't notice every change made there. You can switch the stimulus off before the fetch. If the session sent other instruments anything since the arm, turn-offs included, and the trigger came before all of it, Beamfind refuses the fetch, but the record is still on the scope to read with `record="on_screen"`. Otherwise a note names the last thing sent before the trigger, and anything sent too close to it to tell which came first. With no trigger, a new capture or fetch fails by default. Request `if_no_trigger="force"` to allow a forced trigger, labelled `forced`. To inspect an existing trace, use `scope_capture(channels=["CH1"], record="on_screen")` with the scope stopped and CH1 already enabled. That record is labelled `reused`.

**A warning can outlast its cause.** After Beamfind stops a Single that hadn't finished, reading the screen warns that the data may be partial. After a setup restore turns a channel on, or stops a running scope, Beamfind refuses to read what the restore may have touched. A new capture ends both. So does reading the screen when the scope's acquisition count shows a later whole record. The count can't show one if it comes back to the number it had: a Single after a Single reads 1 again, and most changes of settings make it 0. After a stop whose count Beamfind doesn't know, the first read can also take a good record's count for the old one. So the warning or refusal can stay after you've taken a good record at the panel, and even after a power cycle. Take a new capture to clear it. Restarting Beamfind makes it forget both, so take a new capture after a restart too.

Beamfind assumes `volts_per_div` and `offset_v` refer to the probe tip and divides both by `probe_ratio` (10 for a 10× probe) to check the scope input (Tektronix programmer manual, p. 2-105). Even after applying a new ratio or scale, `scope_configure` refuses a vertical offset if it can't read either setting or if the requested or rounded offset exceeds the input limit of ±1 V at 2–200 mV/div or ±25 V above 200 mV/div through 5 V/div (pp. 2-102, 2-109). `position_div` moves a trace up or down, from -4 to 4 divisions, so that several channels don't draw on top of each other. It doesn't change the volts of a new recording, but it takes room from the side it moves towards: a recording reaches about 5 divisions either way of the screen's center, and what goes past that is cut off, with a warning. The voltage at the center is `offset_v` minus `position_div` × `volts_per_div`. A move can also shift an analog trigger level that would leave the screen, and the result says so. Move the trace back, and the scope returns to the level you asked for (pp. 2-102 and 2-103, and the bench).

The panel stays live. The fixed PROBE COMP signal stays on even after `bench_safe` (Tektronix user manual 077-0724-00, p. 38). Beamfind saves the setup before the first change in a [lease](safety.md#sharing-the-bench-leases-and-the-front-panel) and restores it only on request.

## Saved captures

| Tool | Effect | What it does |
|---|---|---|
| `capture_list` | PASSIVE | List up to 50 saved scope captures, newest first |
| `capture_info` | PASSIVE | Read a saved capture's metadata, voltage statistics for each analog channel (with `preview=true`, the signal's outline too), and its digital lines' statistics, first 16 changes and file paths |
| `capture_window` | PASSIVE | Read samples over a time range relative to the trigger, with minima and maxima for longer windows, or the changes on digital lines |
