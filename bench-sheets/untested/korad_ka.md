# Korad KA3005P and its kin (`korad_ka`)

[How to use this list](README.md). "The sheet" is [korad-ka3005p.md](../korad-ka3005p.md). "The script" is the one in [issue 6](https://github.com/timothybrown/beamfind/issues/6), which the sheet names at its end and which works without Beamfind.

## korad-off-caveat

- **What we do:** A turn-on's prompt and each stop that reads off say that nobody has compared this supply's "off" with a meter. The notice, the page and setup say it too.
- **What isn't known:** Whether the output is off each time the supply says so. Every owner's program that we found goes by that word, and none of them says that somebody looked with a meter.
- **What settles it:** The sheet, steps 3, 4, 6 and 7.
- **If it turns out fine:** Take out `OFF_CAVEAT` with `off_caveat`, the doubt in `unsure`, the box and the point on the page, and the first point of the Korad's section in `src/beamfind/guides/setup.md`. No other supply sets `off_caveat`, so the class can lose it too.

## korad-off-twice

- **What we do:** Each stop sends its OFF twice, the second time after the whole pause behind a set.
- **What isn't known:** Whether an OFF ever gets lost. Owners lost commands that came too soon, without a sign. For these models nobody names an OFF among them.
- **What settles it:** The script, part 2. The sheet can't, since Beamfind always sends two.
- **If it turns out fine:** If none got lost, not even right behind another command, send one: take the loop out of `send_off`. Beamfind then says "off" 0.6 s sooner.

## korad-pauses

- **What we do:** Beamfind waits 0.25 s after an answer and 0.6 s after a command that gets none.
- **What isn't known:** How short these can be. Owners needed from 15 to 530 ms, on different models and firmware.
- **What settles it:** The script, part 2, which tries pauses from 0.02 to 0.6 s.
- **If it turns out fine:** Shorten `after_reply_s` and `after_set_s` in `line_framing` to what lost nothing on every firmware tried, with some room. Then correct the seconds in `comes_on` and on the page.

## korad-read-back-each

- **What we do:** Each setting is read back before the next one goes out. If one didn't take, nothing more is sent.
- **What isn't known:** Whether a setting still gets lost with the pauses above.
- **What settles it:** No step yet. A lost one would show in step 2 of the sheet, but four settings are too few to say that none gets lost.
- **If it turns out fine:** Send both and leave the reading back to the class, as `rigol_dp800.py` does in `write_setpoint`.

## korad-battery-unknown

- **What we do:** An output that says "off" is called `unknown` if it still has 0.5 V or 10 mA. So with a battery connected no stop ever reads off, and a turn-on is refused.
- **What isn't known:** Whether the supply's word can be trusted without that, and whether the volts that it gives while off are measured or only printed as 0.
- **What settles it:** For its word, the sheet, step 3. For the battery no step yet: the sheet keeps batteries away until "off" itself is settled.
- **If it turns out fine:** Let `judged` say off, and leave the volts to the class, which names them on an output that's off (`voltage_line`). `HELD` and the page's point on batteries then change. Keep the two statuses. Weigh first that the volts also catch stray bytes on a bad line, where one can look like an "off".

## korad-trip-unknown

- **What we do:** An answer of 0xFF counts as `unknown`. Results warn that clearing a trip at its key may bring the power back, and the page says to clear one with the power button.
- **What isn't known:** What the supply answers after a trip of OVP or OCP, and whether the output comes back once that's cleared. One owner of an RND V2.0 saw 0xFF, and one of a KA3005P V1.3 saw 0x30, which reads as off.
- **What settles it:** No step yet. While the output reads `unknown`, Beamfind's own tries to stop it keep the keys locked, so the second half takes a program of its own.
- **If it turns out fine:** Have `judged` name the trip by the answer that was seen, and say off if a meter agreed. If the power stays off, take out `CLEARED`, and let the page clear a trip at its key.

## korad-dead-keys

- **What we do:** The status, the prompt and each stop that fails say that its keys may be dead, and send the person to the power button.
- **What isn't known:** How long the keys stay locked after Beamfind's last question. Korad's guide says only that they're locked while a computer has control (p. 15). Owners found from 10 seconds to over a minute.
- **What settles it:** The sheet, step 5.
- **If it turns out fine:** Say the time in `keys_return` and on the page. If the output key works at any time, name it in `BY_HAND`, as a second way to stop.

## korad-name-twice

- **What we do:** Setup asks for the name twice, and refuses a supply that answers only once.
- **What isn't known:** Which firmware does that. The owner of a V5.8 found that some answers only the first question for its name after each power-up, and didn't say which.
- **What settles it:** The sheet, step 1, on a firmware from about V5. That it gets that far shows it, since every call asks for the name.
- **If it turns out fine:** Once several of these have answered each time, take `twice=True` out of `identity_sequence`, the point off the page, and change what CLAUDE.md says of the Korad's first contact.

## korad-other-models

- **What we do:** The Tenma 72-2550 and the Korad KA6002P and KA6005P are refused by name.
- **What isn't known:** Whether these commands work on them. Nobody has shown it for the 72-2550, and Korad's guide contradicts itself on the other two.
- **What settles it:** For the 72-2550, the script. No step yet for the other two.
- **If it turns out fine:** Give the model a row in `_ROWS`, take it out of `REFUSED`, and correct the page, the sheet and INSTRUMENTS.md.
