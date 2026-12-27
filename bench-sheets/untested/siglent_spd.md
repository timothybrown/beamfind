# Siglent SPD3303X and SPD3303X-E (`siglent_spd`)

[How to use this list](README.md). QS is Siglent's quick start for both, EN_02A. "The sheet" is [siglent-spd3303x.md](../siglent-spd3303x.md). "The script" is the one in [issue 3](https://github.com/timothybrown/beamfind/issues/3), which works without Beamfind.

## spd-off-caveat

- **What we do:** A turn-on's prompt and each stop that reads off say that nobody has compared this supply's "off" with a meter. The notice, the page and setup say it too.
- **What isn't known:** Whether an output is off each time the supply says so. An owner's CH2 stayed on after two quick turn-offs, while the supply said that it was off.
- **What settles it:** The sheet, steps 3 and 4.
- **If it turns out fine:** Take out `OFF_CAVEAT` with `off_caveat`, the first half of `unsure`, the box and the point on the page, and the first point of its section in `src/beamfind/guides/setup.md`.

## spd-volts-witness

- **What we do:** An output that says "off" is called `unknown` if it still gives 20 mA. It's also `unknown` if it has 0.5 V or more, unless that's clearly below what it's set to: by more than 0.2 V and 1 %. So only a battery or a rail at about the set volts, or above, keeps it from reading off.
- **What isn't known:** Whether the supply's word can be trusted without that, if each command has its pause. How near its volts are to the setting while an output is on. Also how far its amps are from 0 while an output is off. An SPD3303X-E shows them in steps of 10 mA, so one step passes.
- **What settles it:** The sheet, step 4 for its word, step 3 for the volts, and step 1 for the amps. No step for a battery: the sheet keeps batteries away until "off" itself is settled.
- **If it turns out fine:** Let the two status words decide in `judged`, and leave the volts to the class, which names them on an output that's off (`voltage_line`). If the amps of one that's off come to 20 mA, raise `LIVE_AMPS`. The page's part on batteries then changes.

## spd-pauses

- **What we do:** The link waits 0.1 s behind an answer and 0.3 s behind anything else, also before a stop. A stop of the whole supply takes about 3 s, and the prompt and the page name 5 and 2 seconds.
- **What isn't known:** How short these can be, and whether another OFF helps after one that came too soon. An owner found 100 ms too short at times and 300 ms enough. Siglent asks for 10 to 100 ms.
- **What settles it:** The script, which tries 0, 0.1 and 0.3 s. The sheet can't, since Beamfind always waits.
- **If it turns out fine:** Shorten both in `reached_by`, and correct the seconds in `comes_on` and on the page. If another OFF helps, a stop may call `hurry()` and send two, as `korad_ka.py` does.

## spd-volts-fall

- **What we do:** While an output says "off" and its volts still fall, it's asked again for up to 3 s before it's called `unknown`.
- **What isn't known:** How long the volts take with nothing connected.
- **What settles it:** The sheet, step 3.
- **If it turns out fine:** Set `FALL_ROUNDS` to what was seen, with some room, or take it out.

## spd-independent-only

- **What we do:** Any mode bits but `01` block each setting and each turn-on. In such a mode an output is off only if the other one is too.
- **What isn't known:** What the status says in series, which QS doesn't list (p. 31). Two owners' notes have both bits set.
- **What settles it:** The sheet, step 6, which writes down both words.
- **If it turns out fine:** Name the mode in the status. To drive the supply in series is a feature of its own.

## spd-ch3-off

- **What we do:** A stop of CH1 and CH2 together sends CH3 an OFF too, last. It's listed under `cannot_switch` each time, and the notice says that we aren't sure that it goes off.
- **What isn't known:** Whether that OFF works. Nothing that the supply answers is about CH3 (QS pp. 28 and 31).
- **What settles it:** The sheet, step 5.
- **If it turns out fine:** Take the second half out of `unsure`. The OFF and the line under `cannot_switch` stay, since nothing can read it.

## spd-keys

- **What we do:** The prompt and the status say that the keys go on working while Beamfind uses the supply, and how to unlock them. A stop that fails sends the person to the keys first, then to the power switch.
- **What isn't known:** Whether they do. QS has no word of a remote mode, and says only that the lock makes every key invalid (p. 21).
- **What settles it:** The sheet, step 8.
- **If it turns out fine:** Keep the sentence. If not, say what was seen in `keys_return` and `BY_HAND`.

## spd-trip-unknown

- **What we do:** If an output doesn't come on, `stays_off` names the over-current shutoff as a guess. If the status goes on saying "on" after a trip, Beamfind calls the output on.
- **What isn't known:** What the status says after a trip. QS says only that the output is closed (p. 12).
- **What settles it:** The sheet, step 11.
- **If it turns out fine:** Say what the status does then. If a trip can be told, block a turn-on on it.

## spd-power-on

- **What we do:** The page says that nobody knows it, and that a person looks at the lights first. The pretend supply starts with every output off.
- **What isn't known:** Whether outputs come back on after a power cut. QS says only that the supply starts with its default settings (p. 3).
- **What settles it:** The sheet, step 10.
- **If it turns out fine:** Say on the page what was seen.

## spd-usb-only

- **What we do:** Only an entry for USB is taken. The page says that its network port isn't supported.
- **What isn't known:** Whether its turn-off is safe over the network. One owner's `OUTPut` did nothing there with a line feed behind it, and another's came late.
- **What settles it:** No step yet.
- **If it turns out fine:** Add `Vxi11(untried=True)` to `reached_by`, with the words for its own port.

## spd-steps

- **What we do:** Volts and amps go in steps of 1 mV and 1 mA on the SPD3303X, and of 10 mV and 10 mA on the SPD3303X-E.
- **What isn't known:** Whether each takes these steps over USB. They're from Siglent's data sheet, and QS doesn't have them.
- **What settles it:** The sheet, step 2.
- **If it turns out fine:** Nothing changes but this entry.

## spd-usb-ids

- **What we do:** Setup asks a device with `f4ec:1430` or `0483:7540` who it is. The second vendor ID is a chip maker's, which other devices can have too. Such a device is refused by its name.
- **What isn't known:** Which supplies have which pair. The first is from owners' programs, the second from an example on Siglent's website.
- **What settles it:** The first lines of a bench report.
- **If it turns out fine:** Note in the row which pair was seen. Take one out only if both models have shown the other.
