# Rigol MSO5000 (`rigol_mso5000`)

[How to use this list](README.md). "The sheet" is [scope-mso5000.md](../scope-mso5000.md). PG is Rigol's *MSO5000 Programming Guide*, PGA25105-1110, and UG its *MSO5000 User Guide*, UGA25103-1110. The waits, the trigger mode before a Single, reading a recording twice and average are as on the [DHO800](rigol_dho800.md), and its entries hold here too.

## mso5000-usb-id

- **What we do:** Beamfind looks for these scopes under `1ab1:0515`.
- **What isn't known:** Whether each model has that. Three programs of owners have it. The guides' own examples have 0514 (PG) and 3514 (UG).
- **What settles it:** The sheet, step 1, over USB.
- **If it turns out fine:** Take the tag out, and the paragraph off the page.

## mso5000-usb-reads

- **What we do:** Over USB Beamfind asks for 4,096 bytes at a time at most.
- **What isn't known:** Whether the link holds with that, and with more. One owner reads 50 million points that way and warns of other sizes. Another project asks for a megabyte at once, through a driver of its own.
- **What settles it:** The sheet, step 12 and the pictures after the report.
- **If it turns out fine:** Take the sentence off the page. Leave `MOST_AT_ONCE`.

## mso5000-network

- **What we do:** The scope's own network port is marked as not tried, and the page says so.
- **What isn't known:** Whether Beamfind works over it. Two owners' programs do, over the same protocol.
- **What settles it:** No step yet: the sheet is for USB.
- **If it turns out fine:** Take `untried=True` out of `reached_by`, and the sentence off the page.

## mso5000-new-recording

- **What we do:** Each new recording comes with a note that nobody has tried this way on a real scope.
- **What isn't known:** Whether a recording that Beamfind calls new always is. The scope has no count, so Beamfind forces one, takes the next and compares the two.
- **What settles it:** The sheet, steps 7 to 9.
- **If it turns out fine:** Take `unsure` out and the doubt off the page. The comparison stays.

## mso5000-step

- **What we do:** The volts go by the step that the scope gives for its points. If that's more than 15 % off a 25th of the scale, the result says so.
- **What isn't known:** How far apart the two can be. The guide only says that the scope works with the scale that it really has (PG p. 2-248).
- **What settles it:** The sheet, step 6: compare the volts at several scales.
- **If it turns out fine:** If they never differ, compare them as strictly as on the DS1000Z, and take the note out.

## mso5000-stopped-settings

- **What we do:** With `run` true a stopped scope is started before a new `record_length` or acquisition mode goes out. Without it Beamfind refuses them.
- **What isn't known:** Whether each firmware ignores them while it's stopped. An owner's MSO5074 did, without an error.
- **What settles it:** The sheet, step 10.
- **If it turns out fine:** If it takes them, set `runs_for_settings` to False. No other scope sets it.

## mso5000-hidden-channel

- **What we do:** A channel is switched on before its other settings go out. If it stays off, an error says that its scale or offset wasn't taken.
- **What isn't known:** Whether each firmware ignores those of a channel that's off. One owner's did.
- **What settles it:** The sheet, step 11.
- **If it turns out fine:** If it takes them, set `shows_first` to False.

## mso5000-four-channels

- **What we do:** An MSO5072 or MSO5102 is asked how many channels it has, in the first call that somebody makes on a connection. With four, CH3 and CH4 can be used.
- **What isn't known:** What such a scope answers with the option, and whether `*IDN?` still gives the two-channel model then.
- **What settles it:** The sheet, step 1, on one with that option.
- **If it turns out fine:** Take the tag out.

## mso5000-roll

- **What we do:** Beamfind takes the scope to be in roll mode only if it says so.
- **What isn't known:** Whether it says so when it went there by itself, from 200 ms a division on (UG p. 4-4). If it doesn't, a new recording there ends with an error, or says that nothing triggered.
- **What settles it:** The sheet, step 9.
- **If it turns out fine:** If it never says so, treat it like the DHO800's.

## mso5000-picture

- **What we do:** A picture comes as a BMP of 1.8 MB, and Beamfind makes a PNG of it.
- **What isn't known:** How the BMP is built. An owner's program takes 24 and 32 bits a point.
- **What settles it:** The sheet, step 12.
- **If it turns out fine:** Take the tag out.

## mso5000-no-generator-option

- **What we do:** The user says whether the scope has the generator option, and that picks the driver. The plain one never asks about the generator.
- **What isn't known:** What a scope without the option answers when it's asked about GI. If it gives no answer, only a turn-off would go on, and that never reads off. The way out is then to remove the scope and add it with the other driver, as the page says.
- **What settles it:** No step yet: with `rigol_mso5000_s` on a scope without the option, `scope_status()` either works or is refused.
- **If it turns out fine:** If it answers `0`, one driver is enough, and the question in setup can go.

## mso5000-bode

- **What we do:** A Bode plot counts as on for both outputs. Each turn-off ends it first, and then sends an OFF to the output. Off means that both read off.
- **What isn't known:** Whether the scope carries out an OFF at any time, whether a plot's end leaves the outputs as they were before, what GII does during one, and whether a Bode plot runs without the generator option.
- **What settles it:** The sheet, steps 13 to 15.
- **If it turns out fine:** Take `UNCHECKED` out of `scope/with_generator.py`, once the other families are settled too.

## mso5000-answers-in-time

- **What we do:** With the generator's driver, points may take 5 s and a picture 10 s, since a turn-off waits for them.
- **What isn't known:** How long a real scope takes. An owner's gave a picture in 0.6 s.
- **What settles it:** The sheet, step 12.
- **If it turns out fine:** Shorten both to a little more than what was seen.
