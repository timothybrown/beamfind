# Rigol DS1000Z (`rigol_ds1000z`)

[How to use this list](README.md). "The sheet" is [scope-ds1000z.md](../scope-ds1000z.md). PG is Rigol's *MSO1000Z/DS1000Z Programming Guide*, PGA19110-1110. The DS1202Z-E and DS1102Z-E are from the *DS1000Z-E Programming Guide*, PGA27101-1110. Much of the code is in the class that the DHO800 and the SDS800X HD use too.

## ds1000z-new-recording

- **What we do:** Each new recording comes with a note that nobody has tried this way on a real scope. The notice and the page say that we aren't sure how the scope shows that a recording is new, and its table has two things that we don't know.
- **What isn't known:** Whether a recording that Beamfind calls new always is: what the scope keeps after a Stop in the wait, and whether it triggers before the part ahead of the trigger is full.
- **What settles it:** The sheet, parts 3 and 4, step 16 above all. For the early trigger no step yet.
- **If it turns out fine:** Take the doubt out of `unsure` and off the page, and for this scope the first sentence of `UNTRIED` in `scope/uncounted.py`. If part 3 shows that the trigger's position belongs to the recording, that could replace the comparison, which is a task of its own.

## ds1000z-read-twice

- **What we do:** Before a new recording Beamfind reads the forced one twice, and calls nothing new if the two reads differ.
- **What isn't known:** Whether a stopped scope always gives the same points for one recording.
- **What settles it:** The sheet, step 8.
- **If it turns out fine:** Read it once: take `steady` out of `_reference` and `_judge` in `scope/uncounted.py`. That's one of three reads less for each recording.

## ds1000z-average

- **What we do:** With average on, Beamfind refuses a new recording, and the page says why. What's on the screen can still be read.
- **What isn't known:** Whether the scope begins a new average with each Single. If it goes on with the old one, a new recording would be a mix of the one that Beamfind forced and the real one.
- **What settles it:** No step yet, since Beamfind refuses it. It takes a program of its own: average 16 on a flat line, a Single and a force, then a Single that one step triggers. The step has its full height if the average began anew.
- **If it turns out fine:** Take `average` out of `_reference` in `scope/uncounted.py`, and the sentence off the page.

## ds1000z-waits

- **What we do:** Beamfind believes that the scope has stopped only once it has said so for 2 s. So a recording takes about 4 s at least.
- **What isn't known:** For how long the scope can still show its old state after a start. Owners found 0.1 to 0.2 s. The 2 s are from another make, which did so for 1.4 s.
- **What settles it:** No step yet. Steps 14 and 19 of the sheet can show that 2 s are enough, not that less would be.
- **If it turns out fine:** Shorten `FOLLOWS_S` in `scope/uncounted.py`, which the other two scopes use as well, and correct the seconds on the page.

## ds1000z-no-answer

- **What we do:** The page and several messages say that the scope may have nothing to send if it waits, if its screen was cleared, or for a channel that was switched on after the stop.
- **What isn't known:** What it sends then. One owner got no answer while it waited, and another's program counts on the recording from before. For a channel that was off, one got noise.
- **What settles it:** The sheet, steps 12 and 31.
- **If it turns out fine:** If something always comes, take the words out of `ABSENT_NEXT_STEP` here and off the page. The class's own words stay for the DHO800, which has them too.

## ds1000z-usb-reads

- **What we do:** Over USB Beamfind asks for 48 bytes at a time, on every scope of this driver. The page says so, and to take the network port if answers come cut off or not at all.
- **What isn't known:** Whether the scope sends the rest of an answer when it's asked for 48 bytes at a time, and how long a picture takes then. A DS1202Z-E's owner asked for 500, with a program that reads the USB packets itself. With Linux's own `read()`, which Beamfind uses, they got 52 bytes of an answer and lost the rest. That one had firmware 00.06.04. A DS1054Z's owner reports the cause there too: packets of 64 bytes where the standard has 512, which Rigol confirmed in 2017.
- **What settles it:** The sheet, steps 3 and 6 over USB: the picture is whole, and the points come.
- **If it turns out fine:** Take the tag out, and leave `MOST_AT_ONCE`. More would only be safe on scopes with other packets.

## ds1000z-picture-text

- **What we do:** Beamfind takes the texts out of a picture if their checksum is wrong. The image's own parts still have to be right.
- **What isn't known:** Whether only the texts are wrong. That's a DS1202Z-E's owner's report, with firmware 00.06.04.
- **What settles it:** The sheet, step 3: a whole picture.
- **If it turns out fine:** Nothing to take out: without wrong texts it does nothing. If the image's own parts are wrong too, take the picture as a BMP24, which that owner found to be right.

## ds1000z-e-errors

- **What we do:** On a DS1202Z-E or DS1102Z-E Beamfind never asks for the scope's list of errors. A setting that the scope refused shows only in what it reads back.
- **What isn't known:** Whether the question really gets no answer after a setting that the scope ignored. One owner's DS1202Z-E did that, with firmware 00.06.04. The next question worked again.
- **What settles it:** No step yet, since Beamfind can't send it there. It takes a program of its own: a record length that the scope doesn't have, then `:SYSTem:ERRor?`.
- **If it turns out fine:** Take `read_errors` out of `rigol_ds1000z.py`, and the sentence off the page. The catalog needs that question's page for these two then (DS1000Z-E PG p. 2-116).

## ds1000z-e-usb-id

- **What we do:** Beamfind looks for a DS1202Z-E or DS1102Z-E under the USB ID `1ab1:0517`.
- **What isn't known:** Whether every one has it. Rigol's guide shows the DS1000Z's `1ab1:04ce` in an example (p. 1-4), and the programs of nine owners have `0517`.
- **What settles it:** What `bench_scan` shows of a real one.
- **If it turns out fine:** Take the comment out of the driver, and this entry.

## ds1000z-network

- **What we do:** The scope's own network port is marked as not tried, and the page says so. It also says to unplug the USB cable first.
- **What isn't known:** Whether Beamfind works over it, an S model's turn-off included. Owners' own programs do, over the same protocol. Whether the port really is silent while a USB cable is plugged in, as one owner found.
- **What settles it:** The sheet, step 32, and for an S model steps 28 and 29 over the network.
- **If it turns out fine:** Take `untried=True` out of `reached_by`, and the sentence off the page. If the port answers with the USB cable in, take that sentence off too, and out of `ABSENT_NEXT_STEP`.

## ds1000z-screen-only

- **What we do:** Beamfind reads only the 1,200 points of the screen, and refuses `points="memory"`.
- **What isn't known:** What the memory's points mean. The guide gives no formula for their volts (PG p. 2-228), and owners found different times for the first one.
- **What settles it:** No step yet. Beamfind can't read the memory, so it takes a program of its own.
- **If it turns out fine:** Reading the memory can be built. That's a task of its own.

## ds1000z-stopped-length

- **What we do:** The page says that a stopped scope may take a new record length only as it starts, and a refusal says to call again with the scope running.
- **What isn't known:** Whether it does that. The guide doesn't say.
- **What settles it:** No step yet: the sheet sets the length only on a running scope.
- **If it turns out fine:** If a stopped scope takes it, take the sentence off the page. The refusal's words are for all three scopes and stay.

## ds1000z-generator

- **What we do:** An S model has a driver of its own, `rigol_ds1000z_s`, which reads the generator's two outputs and switches them off. Each result of a turn-off says that nobody has checked it on a real scope, and the page says to look at the scope too.
- **What isn't known:** How an S model writes its name in `*IDN?`. We take the guide's, with spaces or hyphens. And whether the scope carries out an OFF at any time, also while it waits for a trigger, and right after an answer that came too late: a turn-off's last resort is a clear of the USB link, which could also hang it until it's plugged in again.
- **What settles it:** For the name, that setup could add an S model at all. For the OFF the sheet, steps 28 and 29.
- **If it turns out fine:** Take `UNCHECKED` out of `scope/with_generator.py`, once the other family is settled too, and the sentence off the page.

## ds1000z-answers-in-time

- **What we do:** On an S model, an answer with points may take 5 s and one with a picture 10 s, in place of 30 s, since a turn-off waits for it. After that the connection counts as lost.
- **What isn't known:** How long a real scope takes, over USB at 48 bytes a time above all. We expect well under a second for the points, and a few for a picture.
- **What settles it:** The sheet, steps 3 and 27: how long a picture took.
- **If it turns out fine:** Shorten both to a little more than what was seen. If a picture took longer than 10 s, give it that.
