# A model that nobody on the project has

**Read [the overview](../DRIVERS.md) first.** You need this page if the commands come from the manual alone, and
again when a bench report comes in.

## A model from its manual

A driver can be written for an instrument that nobody on the project owns. `from_manual=True` on its
row holds it to stricter rules until an instrument's firmware is in the row's `bench_checked`
(`Identity.unconfirmed`). [The safety guide](../guide/safety.md#an-instrument-that-nobody-has-confirmed)
says what they are for the person at the bench. It's a fact about a model, so a family can have
confirmed models beside it. For the driver they mean this:

- **Give the new model a catalog of its own.** A form in a shared one has a `verified_on_bench` record of
  the other model, and can't take the `verified_by_profile` record that confirming this one needs.
- **Cite the manual for every command, sets included,** in the form's `manual_by_profile`: for the row's
  `profile`, each text that may go out, such as `{"dp832": [":OUTPut? CH1", ":OUTPut? CH2"]}`. Name
  a query by its exact text, and a set by what comes before its arguments, with each infix filled:
  `OUTPut1` covers on and off. Nothing else goes out. A `verified_by_profile` record of the same
  profile counts too, but `verified_on_bench` names no profile, so it doesn't.
- **A list of texts takes its entry's `page`,** in the manual that the catalog's `guide` names once, such
  as `"guide": "DP800 PG"`. Write out a citation from another page or manual:
  `{"dp832": {":OUTPut? CH1": "DP800 PG p. 2-64"}}`. Profiles that have the same texts can share a list,
  as `"dp822, dp821"`.
- **Every command that a stop sends must be cited,** its error read too, or the stop fails in the middle.
  Run each kind of stop in the simulator.
- **The name in `*IDN?` is often a guess too.** Override `unlisted` if the manual gives another name than
  the row's, so that the refusal asks for the reply. `src/beamfind/instruments/tek_afg3000.py` does.
- **Declare these on the class,** or `check_driver` refuses it: a `profile` on the row,
  `identity_sequence = IdentitySequence()`, `no_class_requests` with the reason, for USBTMC, and `idle_read`
  if it has outputs. Leave `reauthorize_on_quarantine` false.
- **Open a plain `UsbtmcTransport`.** One of your own can't be barred from class requests, so nothing
  would open it. A family that resyncs its link as it opens, like the AFG2021's, can't take part: give the
  new model a small class of its own.
- **Beamfind doesn't call your `recover` or `emergency_off` for it.** After a lost reply the worker opens
  the connection again for a stop, checks the identity and then runs `make_safe`, your own turn-off or the
  timer's, with `ctx.identity_delegated` false. `ctx.set_aside` is true then. With outputs and
  `no_class_requests` or `reopens_after_lost_reply`, or on a network, that stays once the model is confirmed.
- **On such a connection every reply has to make sense,** or the stop reports each output as unknown: an
  output reads on or off, and `SYSTem:ERRor?` answers a number, a comma or space, then the message.
  Beamfind doesn't look at an error query of another name. No reading there ends a timer.
- **An output that never reads on or off leaves no way back after a lost reply.** Every stop then reports
  each output as unknown, a pending timer tries for good, and only `beamfind restart --force` helps. So a
  bench sheet reads each output on and off first.
- **One without outputs, such as a scope, is absent after a lost reply,** and its next call opens it again,
  with `*IDN?` first. A type's own work in the background, such as the watch on a scope's arm, must send
  nothing either: see `by_itself` in `src/beamfind/scope/watch.py`. If only a power cycle ends a hang, say so in
  `absent_next_step`: the usual text only asks whether the instrument is on and connected.
- **`on_connect` waits for somebody's first call.** Start-up only runs `idle_read`, so that must read the
  outputs and nothing else.
- **Write down what's there only because nobody has tried it,** in the same change: a list of the driver's own in
  `bench-sheets/untested/`, and a tag at every place that belongs to an entry. [How that works](../bench-sheets/untested/README.md),
  with the lists of other drivers beside it.

**To confirm a model,** follow [the steps below](#confirm-a-model-from-a-report). From then
on a query needs its bench record: a page in the manual doesn't count any more. So the service doesn't
start with a query that's cited for a confirmed model's profile and has no record there. It says which.
Nor does it start if a model that isn't from its manual has the same profile, or if a raw form is cited.

## Confirm a model from a report

A model whose commands come from its manual (`from_manual`) is confirmed on one firmware by a
[bench sheet result](../bench-sheets/README.md) for that model. The report ends with the commands.

1. Read the last line. **Only "Every cited query was answered, with no error" confirms the model.**
   "Every other" means that a line above names queries that weren't seen and that `command_query` doesn't
   take: only a tool may send them, the catalog cites them without their argument, or the supply
   lacks the option they need. Look at each.
   Otherwise it says INCOMPLETE and why, such as an error, a gap in the log or a query that's missing, and
   it takes another run.
2. Check the steps, and read the line "Settings not tried". Nobody has seen those work on this model: they
   still rest on the manual's page. If one of them matters, ask for it before you confirm the model.
3. In the catalog, copy each query's text into `verified_by_profile` under the row's profile, with the issue's
   number as its record.
4. Add the report's firmware, exactly as it stands there, to the row's `bench_checked`. Change
   `checked_text` with it.
5. Go through the driver's list in [`bench-sheets/untested/`](../bench-sheets/untested/README.md). For each precaution
   that the report settles, change what its entry says, and take the entry and its tags out. A report can settle
   one without confirming the model.
6. Release it. The `unconfirmed` line in people's bench files is then no longer needed.
