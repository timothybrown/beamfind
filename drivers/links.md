# Which links lead to an instrument, and how it says who it is

**Read [the overview](../DRIVERS.md) first.** You need this page unless your instrument is on plain USB and one
`*IDN?` is all that it takes to identify it.

## Say which links lead to it

`reached_by` names them, from `src/beamfind/transports/open.py`, the usual one first. Every driver needs it, and
`check_driver` refuses one without:

| Link | For |
|---|---|
| `Usbtmc()` | USB, found by the driver's `vid`, the rows' `pid` and the entry's `usb_serial` |
| `Serial(LineTransport)` | a serial line with plain replies, through a USB-serial cable or the instrument's own USB port |
| `Serial()` | the same for the Fluke 45 family, which answers each line with a prompt |
| `Vxi11(behind_adapter=True)` | an instrument on a GPIB bus, behind a network adapter |
| `Ar488()` | an instrument alone behind an AR488, a GPIB adapter on USB. It has to say who it is, have no outputs and answer in single lines that end with the bus's end signal |
| `UsbGpib()` | an instrument alone behind a UsbGpib, a GPIB adapter that's a USBTMC device. It has to say who it is, have no outputs and end each reply with the bus's end signal |
| `Vxi11()` | an instrument on a network port of its own that speaks VXI-11, found by the entry's `address` |

- **Give a transport of your own only if the wire isn't plain,** as `Usbtmc(TekAFGTransport)` and
  `Serial(OwonOELTransport)` do. The one that's named opens the instrument for the service, for setup and for the
  simulator, so there's nothing else to write.
  For one that loses what comes too soon after the message before, `Usbtmc(after_reply_s=0.1, after_set_s=0.3)` has the
  link wait that long behind a reply, and behind a message that gets none. After the transport's `hurry()` the next message
  waits only `after_reply_s`, whatever came before it. A stop may call `hurry()` only where a second OFF mends one that
  came too soon, as `korad_ka.py`. `siglent_spd.py` doesn't.
  For an instrument whose USB link breaks at a long read, say how much may be asked for at once:
  `Usbtmc(max_request=16_384)`. A longer reply is then read in parts.
  For one that can hold its GPIB bus after a read's time is over, `late_s` in `Vxi11` says how much longer to wait
  for the adapter's answer, as in `tek_2400.py`.
  With `no_class_requests` only the plain `UsbtmcTransport` goes, since Beamfind can't keep such a request from a transport it
  doesn't know.
- **If it's found in another way,** derive a link from `Usbtmc` or `Serial`, with a `to_unit` of its own for the
  entry in the bench file and a `to_node` for setup. Beamfind opens every instrument itself, so a driver with an
  `open_transport` or a `transport_to` of its own is refused.
- **With several links** the entry in the bench file picks one, by its fields: line settings mean a cable, `link` an
  adapter (with `usb_vid` an AR488, with only `usb_serial` a UsbGpib), `address` alone the instrument's own network port, and otherwise it's USB. The driver keeps the rules of each. Beside a network link it needs an
  `identity_sequence`, and declares its own if setup is to ask through it. Over a network Beamfind asks only its question, once: an opening message, an error
  list or a second try in it is for the other link. A driver with USB can't have `again_if_silent`. With USB and a serial line the simulator needs the methods of both `SimDevice` and
  `SimLineDevice`, for whichever link an entry picks. `hp34401a.py` has a network link and a serial line: ask
  `kind_of(unit, type(self))` in `__init__` for what differs between them, such as whether the panel can be given back.
- **Say which link nobody has tried,** as `Vxi11(untried=True)`, until somebody's bench report shows that it works. A
  confirmed model on such a link shows a notice that says so, and keeps its rules. A driver with one link leaves it out:
  whoever confirms the model confirms the link.
- **On a plain serial line** a query's `reply` in the catalog says how its answer ends: `line` at a line feed,
  `count` after exactly `max_bytes` bytes and then silence, `quiet` by silence alone. `line_framing` has the line
  end that you send, `after_reply_s`, `after_set_s` and `quiet_s`. Before a stop, call the transport's `hurry()`, which
  shortens the wait, also behind stray bytes. No form there can have a `block` or `binary` reply, and none on any
  other link `count` or `quiet`.
  **For one that may not answer before it's in remote,** `IdentitySequence(again_if_silent=True, remote="…")` names
  the catalog entry that puts it there. It goes out after a silent `*IDN?` in a call that somebody made. With
  `known_by_its_cable` a stop may also send it in front of its OFF.
  **The link can't tell a stray byte from a one-byte answer.** So never take an output for off on one such answer:
  ask twice, and something else besides.

## Find a serial instrument

A driver with only a serial link leaves `vid` and every row's `pid` at `None`. The cable has its own `usb_vid`,
`usb_pid` and `usb_serial` in the bench file. On each open, `src/beamfind/transports/discovery.py` looks for its
`ttyUSB*` or `ttyACM*` node by them, and refuses more than one match. The link opens it at the entry's line
settings, with the family's `line_framing`. Set `fixed_line = True` if the instrument has no menu for those settings.

`bench_scan` lists cables under `serial_ports` without opening them. Only the instrument can supply its identity.

**For a new serial family, set `clear_byte=None` in `line_framing`.** The default sends Ctrl-C on each open,
before `*IDN?`, and only the Fluke 45 family may do that. `LineFraming`'s other defaults are the Fluke's
too, so check the line ending, prompts and longest line.

**A cable with no USB serial number** can be found by the USB port it's plugged in to. Set
`allow_usb_port = True`, and the bench file then takes `usb_port`, such as `1-2`, in place of
`usb_serial`. Exactly one of the two is allowed. The link looks at that port alone, and needs the configured USB IDs and exactly one serial node there.
Anything else counts as not plugged in. The port says nothing about what is behind it, so this needs
`clear_byte=None` too. If the family also has limits, set `serial_preview_settings` to cable IDs and line settings that it
accepts, so setup can show proposed limits. `bench_scan` names the family as a hint for a cable
with those USB IDs. Leave the IDs out if its cables have no usual ones.

**An instrument that gives nothing but zeros as its serial number** isn't told from another of its kind by that,
so Beamfind goes by the cable. You need do nothing for it, and the entry has the zeros as `instrument_serial`.
**That's only for one without outputs or limits.** Timers, limits and the journal go by the serial number, so a
second supply, generator or load that gives zeros too is refused.

## Reach an instrument behind a network adapter

`reached_by = (Vxi11(behind_adapter=True),)` is for an instrument on a GPIB bus, behind an adapter that speaks
VXI-11. `src/beamfind/transports/vxi11.py` says what the transport sends and what it never does.

**If it answers `*IDN?`,** declare `identity_sequence = IdentitySequence()`, no `first_listen`, and a row for each model.
On each connection Beamfind asks the adapter, whose serial number has to be the entry's `gateway_serial`, and then the
instrument, whose make and model have to fit. Its serial number isn't checked, and the entry has none. The rest is as over USB,
but its link is open only while a call runs, there's no clear, and after a lost reply the worker opens a new connection.
**A power cycle between two calls goes unnoticed,** since the connection is the adapter's. So don't rely on what
`on_connect` set: ask again before anything that depends on it.

**If its manual has another question for that,** such as `ID?`, declare `IdentitySequence(question="ID?")`, give the
catalog's `common.idn` the same wire, and read the reply in `identity_fields`: maker, model, `none` if it has no serial
number, and a firmware of at most 40 characters without a comma. Read another maker's reply too, so that a stranger
is asked only once. A question from before SCPI may have no `?`, such as `U0X`: its pattern is that program code, and
the form is `internal`. The adapter still gets `*IDN?`, and the instrument never does.
`tests/test_identity_question.py` has an example. The project's safety rules name each such family.

**For the simulator,** put your device behind a `SimGateway` (`src/beamfind/sim/vxi11.py`), as
`sim_adapter` in `src/beamfind/sim/hp66xx.py` does.

**If it can't say who it is,** `src/beamfind/instruments/hp3456a.py` is the example, and the rest of this section is for you.

- **The adapter stands in for the instrument.** The entry gives `address`, `link` and `gateway_serial`. The
  base class opens the connection and accepts the adapter's `*IDN?` by its serial number. So the driver
  has exactly one model row, no `vid`, no `identity_sequence` and no `no_class_requests`, and doesn't override
  `check_identity`. The firmware reads `not reported`.
- **Check the form of every reply,** since nothing else tells you that another instrument is at that address.
- **`ctx.listen(contract)`** takes a reading that the instrument sends unasked. It passes the same identity
  gate as a query, and the audit log says `listened, nothing sent`. `NothingHeard` means that none came in
  time, which is no fault: say what to do at the panel.
- **`*IDN?` goes to the adapter, and every other message to the instrument.** The transport sees to that. It sends
  the instrument nothing until `ctx.listen` has opened its link on this connection. Before the first message on a
  connection, hear a reply in the instrument's own form, as `_check_it_is_one` does, since the adapter's
  serial number says nothing about what is behind it. If the instrument tells its settings, ask for those and check
  every bit of the answer, as `_ask` in `hp3478a.py` does.
- **An instrument from before SCPI takes program codes,** such as `F1`. Give each one an entry whose `pattern`
  is the code itself, or `W10STI` for a number stored in a register, with its page, and send those that belong
  together as one message with `ctx.send_codes([...])`. Leave out of the catalog what must never go out.
- **An ordered reading comes with `ctx.listen` too.** Then a reading that doesn't come leaves the connection usable, and
  you can still put the instrument back.
- **Expect that somebody else changed the instrument between two calls,** since others can use the bus then. After a
  lost reply the instrument may still hold an old one. Allow for both.
- **For setup, declare `first_listen`.** `bench_identify_network` asks the adapter who it is, listens to your
  instrument once, and offers an entry only if `knows` takes what came. So it has to refuse everything that isn't in
  your instrument's own form.

**One with outputs has two conditions,** and `check_driver` refuses it without them:

- **It says who it is.** Beamfind asks it in each call, since the adapter stays connected when somebody puts another
  instrument at that address. An ordinary call asks first. A stop sends its OFF first and asks right after, and what
  it reads counts only if the answer fits. The worker does that, so your driver needs nothing for it.
- **Its class says `over_network = True`,** which it may once it passes `tests/test_behind_adapter.py`.

**On a network port of its own** it's asked once on each connection, serial number included, since a connection leads to
one instrument. A stop on a new connection asks first, as over USB. The same tests run on such a port.

**To add a class there,** write a rig like `SUPPLY` and put it in `BUS_RIGS`, and `on_port` of it in `RIGS`. The tests stay as they are. A rig names a
driver of the class, its limits, its simulator, the calls that set it up, turn it on and stop it, how its ON and OFF look
on the wire, and the names of others that could sit at its address. The tests then hold the bus, refuse it, lose replies
and swap instruments. For a family of a class that says it already, add a rig only if its commands work in another way.

An ON that was lost with its connection can still arrive within 5 s, also after the OFF. We accept that.

## Declare the identity sequence

`identity_sequence` states everything the family sends to learn who an instrument is, so that setup can
ask one that isn't in the bench file yet. `bench_identify` sends it to a USBTMC instrument. Once the user has
approved it, `bench_identify_port` sends it to one on a serial cable, and `bench_identify_network` sends its question
over a network. With `None`, the default,
each connection asks `*IDN?` once and setup can't identify the instrument, so `bench_file_edit` adds it
without checking the entry against it, and says so.

- `IdentitySequence()` is one `*IDN?` and nothing else. That's right for most families.
- `question` is for an instrument on a serial line or behind an adapter whose manual has another one in its
  place. On a serial line, `in_words` says in setup's prompt what it is, as for the BK 8500's `X6A?`.
- `opening` is what opening the link sends by itself, in the words the transport reports it by. For a
  serial family that's the `clear_byte` in its `line_framing`. A transport of your own must report it in
  `opening_clear`, also when the open fails. Otherwise setup takes the failure for one with nothing sent,
  and lets the instrument be asked again.
- `again_after` lists the errors after which `*IDN?` is sent once more. Each must mean that the spoiled
  reply was read to its end.
- `again_if_silent=True` asks `*IDN?` once more if no whole reply came, after silence. Only over a serial line
  without a clear byte, and a model from its manual may have it too. Such an instrument may just have woken up.
- `twice=True` has setup ask `*IDN?` a second time, and refuse an instrument that then says nothing or something else.
  It's for a family whose older ones answer only once after each power-up. An ordinary connection doesn't do it.
- `error_list` and `read_errors` empty the error list afterwards. `read_errors` yields each error as it
  takes it out, and raises `ErrorsRemain` if it can't read the list to its end. Use them only if
  identifying leaves an error there that the next connection would report. A family whose connection empties an error list for
  that reason must declare it.

**Setup and an ordinary connection must send the same.** An `identify` or `read_identity` of the family's
own must ask through `ask_identity`. If the family overrides `check_identity`, override `found_identity` too,
which reads the same reply with no bench file entry. A link of the family's own gets a `check` in `to_node`. It
raises if the open port is another device's, so run it before anything is sent: wrap the function that opens
the port in `checked_open`.
`check_driver` refuses a sequence without them. A subclass doesn't take part with a sequence that it
inherits, so declare it again. If another driver lists the same USB IDs, setup asks only if both declare the
same sequence, have the same link by USB, and both or neither have `no_class_requests`. Setup leaves an instrument alone if its USB IDs and serial
are an entry's, so if yours finds its instrument another way, its first connection can wait up to about
30 s while setup asks that same instrument.

**For a serial family,** the prompt tells the user what is sent and what opening the port does, in words made
from `identity_sequence` and `line_framing`. `open_serial_port` lowers DTR and RTS if `lower_dtr_rts` is set
there, and opening raises them otherwise. A transport that opens its port another way must do what the flag
says. If `validate_unit` (or a load's `unit_problem`) refuses some USB IDs or line settings, refuse them in
`line_problem` too, so that setup opens no port for an entry that couldn't be added. `check_driver` can't
check either of these.

If the instrument's menu has several baud rates, list them in `menu_speeds` under each of the driver's
names, the factory's first. One approval can then cover them all: `bench_identify_port` sends the clear
byte once at each, on one opening of the port, and `*IDN?` only at the first that gives `=>`. This needs a
`clear_byte`, prompts and a `SerialTransport`. The prompt says that `*IDN?` can take 2 s, the catalog's
default deadline, and that the first speed, at 8N1, is the factory setting.
