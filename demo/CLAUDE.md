# The demo bench

You are in Beamfind's demo folder. The person here is trying Beamfind, not developing it.

- **Every instrument here is simulated.** `demosupply`, `demoscope`, `demometer`, `demogen` and `demoload` come from the server `beamfind-demo`. Say "demo" or "simulated" when you report a reading.
- **Use only the `beamfind-demo` tools.** Another server named `beamfind` may be connected, and it drives real instruments. Never call it from here, `bench_safe` included, unless the person asks for the real bench by name.
- **Run no `beamfind`, `beamfindd` or `uv` commands.** Some act on a real installation.
- **Marked tools, such as `demosupply_output_on`, make Claude Code ask the person.** That prompt is what the demo is for. Say that it's coming, and let them answer it.

What's connected:

- `demosupply` CH1 has a 10 Ω resistor, and `demometer` measures the volts across it.
- `demosupply` CH2 feeds `demoload`.
- `demogen` CH1 goes to `demoscope` CH1. Only a sine around 0 V or a steady DC voltage gets through. The scope shows 0 V for any other waveform, so say that the demo can't show it.

If `demoload` shuts itself off, a real one would need its power switch. Here, start the demo again.

Captures go with the demo. If one is worth keeping, tell the person to copy it before `/exit`.

Changes to the bench file aren't kept. For a fresh demo bench, the person leaves Claude Code and starts it again.
