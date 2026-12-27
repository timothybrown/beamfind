# Rigol DP800 (`rigol_dp800`)

[How to use this list](README.md). "The sheet" is [rigol-dp800.md](../rigol-dp800.md). PG is Rigol's *DP800 Programming Guide*, PGH03109-1110. Some of the code is in the class that the HP's and the Korad's drivers use too.

## dp800-trip-state

- **What we do:** The notice and the page say that we aren't sure what the supply says of an output after a shutoff has tripped. A turn-on or a live change counts as done only if no shutoff says that it tripped, also if the output reads on.
- **What isn't known:** Whether the output's switch reads on or off then. Rigol's guides don't say.
- **What settles it:** The sheet, step 12.
- **If it turns out fine:** If it reads off, take the doubt out of `unsure` and off the page. If it goes on reading on, set `trip_reads_on` to True, as `hp66xx.py` does. The look at the shutoffs after a turn-on stays either way, since it names the one that tripped.

## dp800-blocked-after-trip

- **What we do:** Beamfind clears a trip as part of a turn-on. The result and the page warn that the output may stay blocked until the supply is switched off and on.
- **What isn't known:** Whether the clear that we send frees the output, or takes only the label away. The guide can be read both ways (PG pp. 2-55 and 2-59, 2-86 and 2-93). The other one that it has also turns the output on, so we never send it.
- **What settles it:** The sheet, step 13, and for an over-current shutoff step 19.
- **If it turns out fine:** Take the point off the page, and give `stays_off` another reason, such as the output's key, the heat or a stopped fan. The class needs one.

## dp800-clear-only

- **What we do:** If a turn-on cleared a trip and then sent no ON, Beamfind says that the output may be on unless it reads off, and leaves its timer running.
- **What isn't known:** Whether the clear always leaves the output off. The guide only sets it apart from the other command, which turns the output on (PG pp. 2-55 and 2-59).
- **What settles it:** No step yet. Beamfind sends the clear only right before an ON, so it takes a program of its own.
- **If it turns out fine:** Let such a call end as `failed` in `_switch_on`, which ends the timer. So far no other supply sends a clear.

## dp800-answer-time

- **What we do:** The prompt says that power can take 15 seconds to come on, and 30 over the network. The page and the safety page say how long before that Beamfind takes its last looks.
- **What isn't known:** How long the supply takes to answer. We count with 0.2 s, the pause in one of Rigol's own programs (PG p. 4-17).
- **What settles it:** The sheet, step 4, over USB. No step yet for the network.
- **If it turns out fine:** If it's faster, shorten the seconds in `comes_on`, `OWN_PORT_S` in `supply/driver.py`, both pages and step 9 of the sheet. `_approval` finds the words "15 seconds" in `comes_on` to change them for the network, so change them there too.

## dp800-panel-back

- **What we do:** Beamfind gives the panel back after every call, also after one that only read, and says that the supply may still be in remote where it couldn't.
- **What isn't known:** Whether a question alone puts the supply in remote. The guide doesn't say (PG pp. 2-121 and 2-123).
- **What settles it:** The sheet, step 7: whether an icon comes up while Beamfind only reads.
- **If it turns out fine:** If none comes up, a call that only reads needn't give the panel back, and an answer needn't count as a sign of remote in `observe_reply`. Other supplies share that, so it has to become the family's word.

## dp800-on-after-off

- **What we do:** After its OFFs a stop also asks for every delayer and trigger input, and warns if one can turn an output on again.
- **What isn't known:** Whether a delayer goes on after an OFF, and whether a level that's still at an input turns the output on again. The guide says how both work (PG pp. 2-12 and 2-149), not what an OFF does to them.
- **What settles it:** No step yet. The sheet has them all switched off.
- **If it turns out fine:** Take what an OFF ends out of `restarters`, and a stop is over sooner. It stays in `movers`, so a turn-on is still refused while it's on.

## dp800-power-on-last

- **What we do:** If the power-on setting is `LAST`, the first result and the page warn that a delayer or a trigger input may turn an output on when the supply is switched on.
- **What isn't known:** Whether it does. The guide says that everything comes back but whether an output was on (PG p. 2-123), and nothing of what a delayer or an input then does.
- **What settles it:** No step yet. Step 24 of the sheet switches the supply off and on, but with both of them off.
- **If it turns out fine:** Take the warning out of `connected` and off the page.

## dp800-steps

- **What we do:** Beamfind takes the lowest level of an over-current shutoff for its step, and has the DP822's steps from the decimals in a table. What it sets goes down to these steps.
- **What isn't known:** The real ones. Rigol's guides give no step for an over-current shutoff (PG p. 2-52), and none at all for the DP822 (PG p. 2-8).
- **What settles it:** The sheet, step 2, by the digits that the screen shows.
- **If it turns out fine:** Take the word "guess" out of the comment on `_FIGURES`. If a step is another, correct it there.

## dp800-network

- **What we do:** The supply's own network port is marked as not tried, and the page says to use USB.
- **What isn't known:** Whether Beamfind works over it, and how often the port hangs then.
- **What settles it:** The sheet, part 6.
- **If it turns out fine:** Take `untried=True` out of `reached_by`, and "Nobody has tried it with Beamfind yet" off the page. The warnings that the port can hang stay: owners saw it, and one good run doesn't end that.
