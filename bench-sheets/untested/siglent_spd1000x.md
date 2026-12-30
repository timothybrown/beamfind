# Siglent SPD1305X and SPD1168X (`siglent_spd1000x`)

[How to use this list](README.md). UM is Siglent's *SPD1000X User Manual*, UM0501X-E03B. "The sheet" is [siglent-spd1000x.md](../siglent-spd1000x.md).

**Most of the code is the SPD3303X's,** so these entries of [its list](siglent_spd.md) count here too: `spd-volts-witness`, `spd-pauses`, `spd-volts-fall`, `spd-keys` and `spd-usb-only`. An owner of an SPD1168X with firmware 2.1.1.9R1 saw a new measurement every 0.34 seconds, and the volts take 1 to 1.4 seconds to fall with nothing connected.

## spd1000x-off-caveat

- **What we do:** A turn-on's prompt and each stop that reads off say that nobody has compared this supply's "off" with a meter. The notice, the page and setup say it too.
- **What isn't known:** Whether the output is off each time the supply says so. An owner of an SPD3303X saw that fail. By a dealer's post a relay switches this one only above 4.4 V, and below that its transistors do it alone.
- **What settles it:** The sheet, steps 3 and 4, which try it at 3.33 V and at 6 V.
- **If it turns out fine:** Take out `OFF_CAVEAT` with `off_caveat`, the first half of `unsure`, the box and the point on the page, and the first point of its section in `src/beamfind/guides/setup.md`.

## spd1000x-line-feed

- **What we do:** The notice and the page say that we aren't sure whether a firmware older than 2.1.1.9 obeys each OFF. Beamfind ends each command with a line feed, and an output that didn't take its OFF reads on.
- **What isn't known:** What that firmware did wrong. By a dealer's post 2.1.1.9 fixed a bug with the character that ends a command. An owner's SPD1305X ignored an OFF with a line feed over the network. Of USB nobody has said so.
- **What settles it:** The sheet, steps 3 and 4 on a supply with an older firmware.
- **If it turns out fine:** Take the second half out of `unsure` and off the page.

## spd1000x-lock

- **What we do:** The page says that a lock may stop a turn-off over USB too, and a stop that fails names the power switch.
- **What isn't known:** Whether it does. UM says that a lock stops the other keys (p. 47), and of the command for it that this stops settings here or over the link (p. 63).
- **What settles it:** The sheet, step 7.
- **If it turns out fine:** Take the sentence off the page. If a lock does stop an OFF, say so in `keys_return` too, which the prompt has.

## spd1000x-sense

- **What we do:** While 4-wire sense is on, a turn-on's prompt and a full status say that the output can go up to 1 V too high without its sense leads. It blocks nothing.
- **What isn't known:** What the output does with the leads off, and how fast the supply shuts it off then (UM p. 38). Also what it says that it measures: that may be at the sense terminals.
- **What settles it:** No step yet. It takes a scope and a load that can take the extra volt.
- **If it turns out fine:** Keep the sentence, with what was seen.

## spd1000x-trip-unknown

- **What we do:** If the output doesn't come on, `stays_off` names the shutoffs as a guess. If the status goes on saying "on" after a trip, Beamfind calls the output on.
- **What isn't known:** What the status says after a trip. UM says only that the output is closed (p. 47).
- **What settles it:** The sheet, step 10.
- **If it turns out fine:** Say what the status does then. If a trip can be told, block a turn-on on it.

## spd1000x-shutoffs

- **What we do:** Beamfind neither sets nor reads the supply's shutoffs, and refuses `OVP` and `OCP` as direct commands.
- **What isn't known:** Which firmware answers them. UM has both (p. 57), and its edition of 2020 neither. An owner's SPD1168X with 2.1.2.11 answered `OCP?`. One that doesn't know them may give no answer, and that costs the connection.
- **What settles it:** No step yet. It takes a program of the person's own, on an older and a newer firmware.
- **If it turns out fine:** Read them by firmware, and let the bench file ask for the caps.

## spd1000x-power-on

- **What we do:** The page says that a person looks at the light first. The pretend supply starts with its output off.
- **What isn't known:** Whether it comes back on after a power cut. UM doesn't say. Two people found theirs off, and one of them calls that a panel setting.
- **What settles it:** The sheet, step 9.
- **If it turns out fine:** Say on the page what was seen.

## spd1000x-network

- **What we do:** Only an entry for USB is taken. The page says that its network port isn't supported.
- **What isn't known:** Whether a stop gets through there. An owner's supply took one connection at a time, and after one that broke off it refused all until it was switched off and on.
- **What settles it:** No step yet.
- **If it turns out fine:** Add `Vxi11(untried=True)` to `reached_by`, with the words for its own port.

## spd1000x-usb-id

- **What we do:** Beamfind looks for both models under the USB ID `f4ec:1410`, and takes only `Siglent Technologies` for the maker.
- **What isn't known:** Whether every one has them. The ID is in the programs of five owners, for both models, and four owners' supplies gave that name. In UM's examples the ID is `f4ec:1300` (p. 73), which owners know from a spectrum analyzer of Siglent's, and the maker is `Siglent` (p. 54).
- **What settles it:** The first lines of a bench report, or what `bench_scan` shows of a real one.
- **If it turns out fine:** Take the comment out of the driver, and this entry.
