# Keysight InfiniiVision 2000 X, 3000 X and 3000T (`keysight_infiniivision`)

[How to use this list](README.md). "The sheet" is [scope-infiniivision.md](../scope-infiniivision.md). The guide is Keysight's 2000 X-Series programmer's guide, 02.66 (2X), with 3X for the 3000 X-Series' and 3T for the 3000T's.

## infiniivision-marks

- **What we do:** A recording is new if the scope's marks show a trigger, a start and no key just before the stop. Until the scope was seen running, a "stopped" counts only 2 s after the single. Every new recording comes with a note that nobody has tried this.
- **What isn't known:** Whether a real scope sets its marks as the guides say (2X pp. 145, 170, 187, 200), whether forcing sets the trigger's, which keys set the key's, and whether its state is ever late. If a stop were shown half a second late, a Run and a Stop at the panel during the wait could pass unseen. Whether keys pressed in the scope's page in a browser set the key's mark isn't known either.
- **What settles it:** The sheet, steps 5, 6, 8 and 9.
- **If it turns out fine:** Take `UNTRIED` out of `scope/events.py` for this scope, `unsure` and the page's doubt. If the state is never late, a capture needn't wait for `FOLLOWS_S`.

## infiniivision-single-in-auto

- **What we do:** In the trigger mode auto a new recording's trigger is "not known".
- **What isn't known:** Whether a single in auto waits for its trigger. The user's guide says that the scope goes to normal for it (2000 X, p. 178).
- **What settles it:** The sheet, step 7.
- **If it turns out fine:** Let `EventScope` say "triggered" in auto too.

## infiniivision-no-recording

- **What we do:** Beamfind asks how many points there are first. At none, it asks for nothing more and says that there's no recording.
- **What isn't known:** What the scope answers about its points when it has none.
- **What settles it:** The sheet, step 6.
- **If it turns out fine:** Nothing to take out.

## infiniivision-short-preamble

- **What we do:** After a preamble that isn't one the channel is read once more, and then left out.
- **What isn't known:** Whether every model does what an owner's DSO-X 2022A did: now and then it answered only +0.
- **What settles it:** The sheet, step 13, on several scopes.
- **If it turns out fine:** Nothing to take out: the class does it for each such scope.

## infiniivision-condensed

- **What we do:** A running scope, average, peak and roll give a condensed record, and the result says that a short pulse can be missing.
- **What isn't known:** How the scope makes that record (2X p. 742), and whether it's always there.
- **What settles it:** The sheet, step 11.
- **If it turns out fine:** Say in `others_are` what a sheet has shown.

## infiniivision-other-settings

- **What we do:** If the points' own numbers don't fit the scope's settings, the result says to compare them with the screen. Each on-screen read says that a changed setting can make it wrong.
- **What isn't known:** Whether a stopped scope's points and preamble follow a setting that's changed after the stop.
- **What settles it:** The sheet, step 14.
- **If it turns out fine:** Take the sentence out of `points_are` if both follow.

## infiniivision-peak-pairs

- **What we do:** In peak mode a note says that the points come in pairs, and an answer with twice as many values as points is taken, too.
- **What isn't known:** Whether they do in the condensed record too, whether a pair counts as one point or two (2X p. 731), and whether the times are right. Another program had them wrong by two.
- **What settles it:** The sheet, step 12.
- **If it turns out fine:** Keep the note: it's how the points are. Take only the number of values that a real scope sends.

## infiniivision-high-resolution

- **What we do:** Points come in 8 bits, and a note says what's lost.
- **What isn't known:** Whether two bytes would hold more in a stopped scope's own samples. An owner's program says that they aren't averaged.
- **What settles it:** The sheet, step 12, and a try with WORD.
- **If it turns out fine:** Read two bytes in high resolution.

## infiniivision-times

- **What we do:** The time offset is worked out from the scope's position and its reference point.
- **What isn't known:** Whether a position above 0 shows what's later (2X p. 644), also with the reference at the left or right.
- **What settles it:** The sheet, step 4.
- **If it turns out fine:** Nothing to take out.

## infiniivision-codes

- **What we do:** Volts go by the scope's own preamble alone. Only a step that's more than 30 % off the scale's gets a note, and a setting may read back 1/25 of a division off.
- **What isn't known:** Whether a division has 32 codes, as the guide has it (2X p. 744), or 25, as people remember from real ones.
- **What settles it:** The sheet, step 4.
- **If it turns out fine:** Put the right number into `LEVELS`, take `FEWEST_LEVELS` out and make the bound 2 %.

## infiniivision-not-valid

- **What we do:** In XY nothing is asked about the time settings, and with a TV trigger nothing about the noise reject.
- **What isn't known:** Whether the scope answers there. The guide says that they aren't available or valid (2X pp. 643, 663).
- **What settles it:** The sheet, step 16.
- **If it turns out fine:** Nothing to take out: they mean nothing there.

## infiniivision-read-back

- **What we do:** A setting counts as taken if it differs only in what three digits hide.
- **What isn't known:** How many digits the answers have. The guide's examples have one to six.
- **What settles it:** The sheet, step 4.
- **If it turns out fine:** Take `digits_read` out.

## infiniivision-usb-ids

- **What we do:** Eight USB IDs count for all models, and the name decides.
- **What isn't known:** Which model has which. They're from owners' programs and one example in 3X.
- **What settles it:** The sheet, step 1, from many scopes.
- **If it turns out fine:** Add each new one. A model whose ID is known can have it in its row.

## infiniivision-names

- **What we do:** Each model is taken with either maker's name.
- **What isn't known:** Which firmware says Agilent and which Keysight, and whether the name has its hyphen and space.
- **What settles it:** The sheet, step 1.
- **If it turns out fine:** Take the maker that no scope gives out of `_ROWS`.

## infiniivision-network

- **What we do:** The network module is offered as not tried.
- **What isn't known:** Whether it works over VXI-11 as in Keysight's examples (2X p. 885), and how long the first answer takes. Another program allows 10 s.
- **What settles it:** The sheet, step 1.
- **If it turns out fine:** Take `untried` out of `reached_by`.

## infiniivision-speed

- **What we do:** Up to 4 million points of a channel are read, whatever that takes, up to a minute.
- **What isn't known:** How fast points come over USB and the network. An owner's 3034T took 17 s for 5 MB. With the generator's driver it's 500,000 points at most, in 5 s.
- **What settles it:** The sheet, step 13.
- **If it turns out fine:** Correct the page.

## infiniivision-50-ohms

- **What we do:** 50 ohms need the highest voltage named, 5 V at most. The status tells if the scope has switched them off.
- **What isn't known:** Whether every 3000 X has them. One page of the guide has them only from 300 MHz on (3X p. 227).
- **What settles it:** The sheet, step 15.
- **If it turns out fine:** Nothing to take out.

## infiniivision-generator

- **What we do:** Off is what the output's switch reads. The status and each stop say that nobody has checked it on a real scope.
- **What isn't known:** Whether a real scope takes the command and gives the answer (2X p. 785, 3T p. 1156), also while it records.
- **What settles it:** The sheet, steps 17 to 19.
- **If it turns out fine:** Nothing to take out for this scope alone: `UNCHECKED` in `scope/with_generator.py` is every such scope's.

## infiniivision-options

- **What we do:** The user says whether the scope has the generator, by the driver's name. The scope's own list of options is read once a connection, and a driver that doesn't fit is named.
- **What isn't known:** How the list looks with a trial or a bundle, and whether a scope without the option answers a question about the output at all (2X p. 855).
- **What settles it:** The sheet, step 20, on scopes with and without it.
- **If it turns out fine:** If a scope without the option answers, one driver could do for both.

## infiniivision-rejection-test

- **What we do:** On a 3000 X and 3000T each stop names a power supply rejection test among what it can't switch.
- **What isn't known:** What the output's switch reads during such a test (3X p. 584, 3T p. 618), and whether OFF ends it.
- **What settles it:** A scope with the Power option: start the test, then `scope_gen_output_off()`.
- **If it turns out fine:** Take `REJECTION_TEST` out if OFF ends it and it then reads off.

## infiniivision-picture

- **What we do:** The status of the ink saver is read with each picture, and a note tells of inverted colours.
- **What isn't known:** Whether the picture is a whole PNG, how large it is and how long it takes.
- **What settles it:** The sheet, step 3.
- **If it turns out fine:** Correct the room for it in the catalog.
