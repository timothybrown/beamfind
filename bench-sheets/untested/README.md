# Precautions for what nobody has tested

Some of what a driver does is there only because nobody has tried it on a real instrument: an extra wait, an OFF sent twice, something refused, a sentence in a prompt. Here's one list for each driver, so that a good bench test can take such things out again. What would stay after a good test isn't in it.

**Each entry has a name, and each place that belongs to it has that name in a tag:** `# untested: <name>` in code, `<!-- untested: <name> -->` on a page or a sheet, and a line `untested: <name>` in the simulator's assumptions. Where a tag would end up in a prompt, as in `src/beamfind/guides/setup.md`, there is none, and the entry names the place.

**After a bench report:**

1. For each entry that it settles, find the places: `git grep "untested: <name>"`
2. **If it turned out fine,** change what the entry says, and the tests that ask for it. If it didn't, write into the entry who saw what, and leave the tags.
3. Settle the simulator's entry in `tests/sim/assumptions/`, with the date.
4. Take the entry out, and its tags. A place that several drivers share can have a tag from each: what it does stays until the last one is gone.

**A new driver gets its list in the same change,** with about 5 to 12 entries.

## from-manual

- **What we do:** A model whose commands come from its manual has stricter rules. It needs `unconfirmed = true`, no grant covers it, and a notice stands. This entry is for all of them, so it isn't in their lists.
- **What isn't known:** Whether its commands do what the manual says.
- **What settles it:** The model's bench sheet, if its report ends with "Every cited query was answered, with no error".
- **If it turns out fine:** Follow [Confirm a model from a report](../../drivers/from-manual.md#confirm-a-model-from-a-report). The rules then end by themselves for that model and firmware, and this entry stays for the others.
