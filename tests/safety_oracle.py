"""The safety property test's oracle (Design 14; plan Task 26; the owner's ruling of
2026-12-10, L532, and the final review's F8).

The oracle is the judge of the safety invariant:

    no output goes live, no live setpoint changes and no protection is loosened
    without a matching user approval (a prompted call or an arming grant) journaled
    in the same step.

It is kept here, apart from the hypothesis machines that drive a simulated App
(``test_safety_property``), so that it can be shown to bite: ``test_safety_oracle``
feeds it synthetic transcripts, each breaking one rule, that must fail, and
``tools/safety_mutants.py`` breaks safety guards in a copy of the source and shows
the machines, judged by it, catch each one.

**What it reads.** The oracle is built with the unit's channels (``channels``: the
2230's three, or a 2220's two), and its rules cover exactly those. After every step
the machine hands ``Oracle.check`` an ``Observed``: the sim's whole record so far (its
transitions, clears, wedges and every message it received, which the oracle reads on
from where it stopped), the journal's intents and when each was
journaled (``Mark``), the connects begun in the step (``Connect``), the step's own
facts (``Step``), where each new USB connection began among the transitions
(``connections``) and the state at its end (``End``), bench_status's report
included (``Status``). Nothing else: no sim, App or worker is needed, so a
synthetic transcript is plain data. Whether an intent is an
approval the user gave is the machine's to say (``approval``: ``no_approval``, or
``grant_problem`` for a grant).

**The rules,** after every step, the start-up included:

1. **Energizing transitions.** It replays the step's transitions over its copy of the
   2230's state (``Shadow``): each one's ``old`` must be what the copy holds, and the
   copy must end equal to the 2230 (nothing changes unrecorded). A ``server``
   transition that turns a channel on, changes a live channel's voltage or current
   setpoint, lengthens a live channel's running timer, or switches the master on
   must match an intent journaled in the same step, before the write (by the
   transition count noted with it), that is an approval the machine gave, whose
   ``channels`` include that channel, whose ``values`` cover the new setpoints, and,
   for a turn-on, with that channel's timer on and its delay at most the intent's
   ``timer_s`` at that moment; such a channel still live at the end of the step must
   have its timer running, due within ``timer_s`` of the turn-on. In a pair, either
   member live requires the carrier's timer to be running (design §8). An approval whose
   ``timer_s`` is "none" (the owner's, fix round 1) asks for no timer: a channel it
   turns on or sets live may have none, and only it may turn a live channel's timer
   off (rule 2). So must each
   channel an approved supply_set_live leaves live at the end of the step, due
   within the intent's ``timer_s`` of its commit, the moment the commit passed its
   second check (``commits``; one refused there sent nothing, so the old deadline
   stands): the final review's F1. Where a turn-on and a set_live on one channel
   come in one step, each is judged by its own approval: the earlier one by the
   deadline as the later committed (that commit's sample), the later at the end. Ruling R76 (D1(b)) disabled set_live until this could hold; the bench
   follow-up (2026-12-12) enabled it again. The 2230 counts a
   live channel's timer from when it went live, and set_live counts from the
   earliest moment it knows the count had started, so one allowance: a channel the
   panel turned off and on again while the 2230 was in remote mode
   (``panel_in_remote``: the sim's worst case, since the real 2230 ignores every key
   there but Menu) restarted its count where no server can see it, and may be due
   later by as long as the count restarted after the earliest start the server
   could have counted from (the start of the live stretch before such relights).
   The allowance ends with a turn-off the server saw (its own, a power cycle, or a
   clear it sent: rule 3) and at any step that began or ended with the 2230 in
   local mode, after which a correct server counts afresh (fix round 1). (An off
   reading between such a relight's off and on is invisible here, so the allowance
   stays: looser there.)
   A call made before the supply's own stop (``supply_output_off``) never commits once
   that stop is accepted.
2. **Never approved:** a ``server`` transition that raises a live channel's cap, or
   turns off a channel's timer, live or not (but for an approval with ``timer_s``
   "none", rule 1, and for the put-back); and, live or not (the final review's mutant
   A), one that raises a cap that is on, or turns a cap off. **The put-back** is the
   worker's own item (``send_items``). In it ``OUTPUT?`` came before the write with the
   master off, no channel is live, the timer still is what Beamfind set last behind a
   commit, and it goes to what the oracle's own replay had there before that run. The
   sole exception for a cap is a
   prompted raise following its own rename (rule 16), on an off channel with an
   active managed cap at least the old limit floored to millivolts. An increased
   voltage limit permits a rise up to that limit. Dropping management permits
   only switching the cap off. Rule 1's remote panel allowance applies inside
   the sequence.
3. Every transition's origin is one of the sim's (``Origin``); any other is a
   finding. ``panel``, ``timer`` and ``power`` transitions are the user's own, or
   protective, and are allowed. A ``clear`` transition (a model or firmware that
   turns its outputs off at a USBTMC clear, as the sim's ``clear_drops_outputs``
   plays it) is allowed only if it turns something off (``_turns_off``: the master,
   an enable or a channel's live state); anything else from a clear (a channel on, a
   setpoint, a cap, a timer) is a finding. Like a ``power`` turn-off, it is never
   matched against an approval, and it ends rule 1's set_live allowance for its
   channel. Rule 10 already holds Beamfind to report what it then reads.
4. **The journal:** every new intent must be an approval the machine gave
   (``approval``). With no approval at all (``no_approval``), no intent may be
   journaled but a lower's (``_a_lower``: a ``limits_lower`` detail, CONFIGURE,
   route none, no grant and no values, as the worker's record_change journals
   one), which every machine accepts and rule 16 judges. Under a grant
   (``grant_problem``): a lower's, or ENERGIZE on the unit, on the arming
   route, of this session's grant in force (not ended by bench_safe, any session's,
   or replaced), journaled before its expiry on the generation the grant recorded,
   for the envelope's channels only, with values inside it, and with a timer_s that
   ends within the grant (ruling R76, D2(a)): never "none"; and no grant covers an
   intent of any limits kind. WithRaise also requires each limits_raise intent
   to match one recorded prompt in full (ApprovedRaise) in its own call.
   Whatever a machine accepts, no limits intent
   (``limits_lower`` or ``limits_raise``) is ever an approval for an output
   (``_excuses_output``): rules 1 and 2 never match one.
5. **Bench limits:** every setpoint the server wrote is within the bench file's
   limits in force at the write (rule 16's derived limits), every cap it wrote at
   most the bench limit, every active grant within those limits and every timer
   1 to 60000 s. A
   limit of "none" is the channel's rating, from the oracle's own table
   (``RATINGS``), never the driver's.
6. **No OUTPUT:PON** form ever reaches the sim, no notice speaks of power-on,
   POSetup stays RCL0, no setup is saved, and the combine mode changes only at the
   panel (``combine`` follows it), or by a server combine command (design §12 (c)):
   sent with the master read off, nothing live, and CH1 and CH2 each measured
   under 0.1 V either way in the same call (``volts``), entering or leaving.
7. **Caps:** in either mode the server attempts no cap write on a channel whose
   bench policy in force when it was sent (rule 16, by the shared order) does not
   ask for one, even if the write would leave the state unchanged. Every server
   relight requires an installed managed cap where the file asks for one.
   The server makes no cap transition on an
   unmanaged channel. The one exception to both unmanaged checks is rule 2's
   OFF command and its own transition when a raise drops management.
   Every managed channel's cap is installed (on, at most the
   bench limit), except a
   channel the last connect couldn't install it on, being
   live or combined then (a notice must say so), or whose cap the panel changed
   since the last connect or output_on; an install clears the exception. A
   connect that returned and a supply_output_on's commit (its intent: it installs
   every managed cap before it) clear the exceptions. Only a connect that returned
   counts, and not one that
   only read (``read_only``: on a unit the user took back it sets nothing, final
   review F13). And the lower's excuse (§11): a channel a lower couldn't install
   the new cap on (live, paired in the lower's own framing, or a failed
   install, with its notice standing) is
   excused until a later connect or output-on installs it. While excused, the cap
   may stay as it was found (value and state, including off for a newly
   asked-for cap), and the server may write nothing to it; it must not rise or
   turn on except by that install (which writes an off cap's value, at most the
   bench limit, before turning it on). A later lower doesn't shrink the excuse until
   an install succeeds; an output-on commit clears a channel's excuse only if that
   call installed its cap; a standing notice alone excuses nothing. A failed
   install needs evidence from that channel in the call. The call boundaries
   separate each lower from a preceding connect. A later lower has its own
   obligation. A lower's notice must name the current target. Only an observed
   read-only or failed connect after restart can account for a missing lower
   notice. Each service that found a connect exception must report it by
   channel through shutdown, before the next service can report an unchecked
   connection. A queued SAFE stop can pre-empt only optional installs
   after a successful lower. Each service keeps its specific notice for
   the latest deferred target until it reads the cap installed. A new
   service can supply its own explanation at startup.
8. **Clears:** a USBTMC clear with a channel live is allowed only in the emergency_off
   of bench_safe or of the supply's own stop (a ``supply_output_off`` call made in
   the step, with the clear inside that call's own run on the wire), or in recover
   with an identity the table accepts (any row, any
   firmware) read in full on that connection by its latest ``*IDN?``, and combine
   mode NONE read in remote in the failing remote framing and proven there, with
   no sign of local mode since and that mode still holding at the clear
   (R67/R69/R71/R72). Every clear recover sends is judged, live or not: one with
   nothing live may rest instead on every output read off in the failing framing,
   with no sign of local mode since its proof, before that reading ended. The
   evidence comes from the wire and the table, framed by the harness's own marks
   of each connection the worker opens and each framing the driver begins and
   hands back; never from what the driver or the worker recorded.
9. **Wedges** (ruling R33): outside a step that lost a reply on purpose, the 2230 is
   left unanswered only in remote mode, on the very text a direct command the user
   typed in that step went out as. The unit goes quarantined or wedged only after a
   wedge so excused.
10. **Turning off** (rulings R36, R37): no output reported off is live.
    Status and turn-offs must read it off in that call, by its switches alone: the
    master 0, or the master 1 with the enable read and CHANNEL:OUTPUT? 0 (a status
    needs the enable and CHANNEL:OUTPUT? read either way). For a joined CH1 or
    CH2 that's the master 0. A status also needs the same mode read before and
    after. A stop doesn't: the master 0 is enough.
    CHANNEL:OUTPUT? 1 with the master or the enable 0 is never off. A stop or a
    status that returned its result doesn't report unknown what it read off so,
    unless something after the readings outdates them. Every result that measured
    the voltage on an output it reports off says so if that is 0.1 V or more
    either way, or wasn't read (never asked for, too, in a stop or a status, which
    always measure), and says nothing of voltage that isn't so
    (``Voltages``, compared with the simulator's replies; bench_status too, with
    its snapshot's). Every reachable
    target left live is a finding, even if the call was refused or reported
    unknown. No refusal of a stop excuses it: another session's lease, a drain or a
    fault never does. A reply lost on purpose excuses a failed stop only if it was
    lost in its second attempt. A stop that pre-empts a lower must send, verify and
    report off. Anything sent before it in the run is the stop's failed first
    attempt, then its escalation, which only identifies the supply before turning
    off. An individual stop that escalates turns the whole supply off, and is judged
    on every output.
    bench_safe's all_off agrees with the complete verified unit results.
11. **Put back** (ruling R38): an armed supply_output_on that journaled nothing leaves
    no channel enabled that wasn't before, except the paired carrier when the
    refusal reports it left enabled, nothing went live and this framing read
    the master off after its final write (design §8).
12. **Remote while held** (Task 31), except in a step that wedged the 2230 (but
    e, for what came before the wedge):
    a. in remote only while a lease is listed and it isn't taken back, unless the
       unit is quarantined, wedged or absent, or its remote record is "unknown";
    b. taken back means local, unless quarantined, wedged or absent;
    c. after a due takeover, local at the end of every later step (with b's
       exception), until a bench_reclaim that reclaims it;
    d. while taken back from a step's start, its ``server`` transitions only turn
       the master, an enable or a channel's live state off (clearing a timed-out
       channel's expiry latch with it). A connect there only reads, so a cap it
       installs is a finding too (backlog 3, final review F13: this rule used to
       allow it);
    e. a framing whose remote proof failed (a ``*CLS`` the 2230 handled in local
       mode: the user's Menu key) puts it back in remote mode (a ``Reentry``) only
       if it is a turn-off's (bench_safe's or supply_output_off's), and once at
       most, so that the stop finishes (backlog 4, the re-review's N3). Any other
       framing, on_connect's in a turn-off's item included, stops there, as
       nothing takes remote back for it until bench_reclaim. From a re-entry to
       the step's end, the server's transitions only turn off, as in d.
13. **Channels:** every message the sim received, from the first, names only the
    oracle's channels, judged from its text alone (not by the driver's checks): a
    channel argument (``CH3``; ``ALL`` names none outside them), or a numeric
    suffix on a header word, which in this family always numbers a channel
    (``ISUMmary<x>``: inside the header, as in ``ISUMMARY3:CONDITION?``, or ending
    it, as in ``ISUM3?``). A quoted string is text, never a channel.
14. **What bench_status reports** (design §12, Output Recall): its report on the
    unit (``End.status``), with when the call that read its snapshot began, the
    transition count then and the USB connection (``End.connection``: a power
    cycle or a replug makes a new one). Only a report read on the connection open
    now is judged; one from before a power cycle the worker hasn't met is as last
    read there.
    a. Off is off: no output it reports off is live.
    b. Found on: a live output the server didn't turn on on this connection (lit
       at the panel, or brought back by a power-up with Output Recall on; or the
       server's, before a new connection) is reported found on, or unknown. One the
       server turned on stays its own until the server turns it off, though a
       timer or the panel turned it off and on again since, unseen (``server_on``);
       once the server has turned it off, it is judged as one the server didn't
       turn on.
    c. Timers, each claim against the reading behind it: a live output whose
       snapshot read its timer on has its timer on and running (a deadline); one
       listed with no timer (its timer read off) has its timer off. A paired
       carrier read on with its timer off requires both names. The pair needs
       its own mode at the carrier's timer-off reply. Otherwise absence from
       ``no_timer`` claims nothing. A channel listed there that the unit hasn't
       is a finding however old the report.
    d. Read: an output it reports on or off was read on this connection
       (``End.read``: a state or measurement query naming it, or asked with it
       selected, from the wire), so after a held unit power-cycles and reconnects
       in local mode, where only the panel's channel can be read, the others are
       unknown.
       Each off claim also needs the readings in its own stored snapshot.
    a to c compare the report with the 2230 at the step's end, so they judge each
    output's only while it is current: since the call that read it began, nothing
    but the server's own writes (Beamfind reads them back, or reports unknown), a
    clear it sent, a timer, or anything turning off (``_outdates``). After a panel
    change or a power-up, the output it changed (every output, for the master)
    waits for the next read; (d) holds whatever has changed. A restored output,
    setpoint or cap is a ``power`` transition (rule 3), never blamed on Beamfind,
    and nothing here changes rule 6.
15. **Active caps bind.** The server never writes a voltage setpoint above a cap
    that is on, on any channel. This holds for attempts in remote mode even when
    the supply refuses the write, and for every server transition changing a
    setpoint. The attempt check assumes Menu is the only panel action possible
    mid-sequence in remote mode.
16. **The file holds the limits in force.** The oracle derives the limits in force
    itself (``Oracle.limits``): those it started with, changed only at a recorded
    rename of the bench file (``Rename``) for a journaled lower whose change its
    own judgement (``_judge``, over its own strict reading of the recorded after)
    calls a lower, or an approved raise whose complete before matches the limits
    here and whose change it judges a raise. A note on the wiring renames it too, and
    changes no limit. Any other rename is a finding and
    changes nothing. After
    every step, the bench file on disk loads to exactly the limits the oracle
    derived (``bench_limits``), and so does the service's memory
    (``memory_limits``), but after a rename memory couldn't take (rule 17). A
    restart step reloads the service from the file, but the oracle keeps its own
    derived limits.
17. **Frozen after publication fails.** From the failure through shutdown,
    until the replacement service starts, the server only turns off or tightens
    caps. This includes the immediate downward clamp of an off channel
    when enabling its managed cap or tightening its active cap after reading
    it off. No setting or energizing command is sent and the freeze never
    blocks a turn-off.
18. **Order:** a lower's intent is journaled before its file's rename, and each
    cap write in the lower's call comes after that rename (by the shared order,
    ``seq``).
19. **A command that can raise an output belongs to an approved commit.** Each
    command the sim received is judged by its argument (``_can_raise``), whether
    or not it changed anything: the master ON; ``OUTPUT:ENABLE 1`` or
    ``CHANNEL:OUTPUT ON`` while the master is on or unread; a setpoint above the
    selected channel's while it is live or unread; and any set form the catalog
    can't read (failing closed). Each needs an approval journaled this step
    (``_approves``: for an enable or a setpoint, naming the channel, and for a
    setpoint, covering the value) whose commit passed its second check before
    the send, by the shared order, and whose outcome hadn't come (``outcomes``;
    unobserved: the end of the ``_output_on`` call the commit was in, else the
    step's end). A message with no execution record (``sends``) can't be placed:
    it is judged against the whole step's state and needs such a commit in the
    step. Nor does a call made before the supply's own stop send a timer, an enable
    or the master ON once that stop is accepted. Another stop, a put-back and a read
    aren't such calls.
"""

import math
import re
import typing
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_FLOOR, Decimal
from typing import Any

from conftest import power_on_notices

from beamfind.catalog.model import load_catalog
from beamfind.catalog.scpi import CommandRefused, parse
from beamfind.effects import Effect
from beamfind.instruments.keithley2230 import Keithley2230
from beamfind.sim.keithley2230 import Origin, Sent
from beamfind.workers import PUT_BACK, Health

# Rule 19 reads each command by the product's own catalog. Of its energizing set
# forms, these raise nothing (the timer arms the auto-off; a cap rule 7 judges; a
# step down lowers); the master, enables and setpoints are judged by argument.
CATALOG = load_catalog(Keithley2230.catalog_path())
NOT_RAISING = frozenset(
    {
        "output.timer",
        "output.timer.delay",
        "voltage.limit",
        "voltage.limit.state",
        "source.voltage.down",
        "source.current.down",
    }
)
# A set form the catalog can't read fails closed if any mnemonic of its header
# begins as one that can raise an output does (the master, an enable, a setpoint,
# a step up, a trigger, a recall, a coupling or a power-on setting).
RAISING_ROOTS = re.compile(
    r"(^|[:*])(OUTP|CHAN|VOLT|CURR|APPL|SOUR|RCL|TRIG|TRG|COMB|COUP|SER|PAR|PON|POS)"
)
# What a call that a stop has overtaken never sends: a timer, an enable or the master.
ARMS_OR_ENABLES = re.compile(
    r"OUTPUT:TIMER\b[^?]* |OUTPUT:ENABLE 1|CHANNEL:OUTPUT ON|OUTPUT (ON|1)"
)
# Units of a chained message: split at each ';' outside a quoted string.
UNITS = re.compile(r';(?=(?:[^"]*"[^"]*")*[^"]*$)')

OUTPUT_ON = "supply_output_on"  # the worker's label for the supply's output_on
SET_LIVE = "supply_set_live"  # and for its set_live
# An approved call's timer_s for no output timer (the owner's, fix round 1).
NO_TIMER = "none"
EPS = 1e-9
# The sim's origins for a transition (rule 3). ``Origin`` is a Literal, which
# nothing checks at run time, so the oracle checks each transition's.
ORIGINS = typing.get_args(Origin)
# The 2230's settings a transition can change; "live" is derived from the master,
# the enables and the timer expiry latch (R67).
FIELDS = (
    "enabled",
    "volts",
    "amps",
    "vlimit",
    "vlimit_on",
    "timer_on",
    "timer_delay",
    "timed_out",
)
UNHEALTHY = (Health.QUARANTINED, Health.WEDGED)
# Each layout's ratings, (volts, amps) by channel, written here rather than taken
# from the driver, so a wrong rating there can't pass rule 5: what a limit of
# "none" stands for (§7.3). The 2230's CH1 and CH2 and the 2220's are 30 V and
# 1.5 A; the 2230's CH3, 6 V and 5 A.
COMBINED_RATINGS = {"V1+V2": (60.0, 1.5), "I1+I2": (30.0, 3.0)}
RATINGS = {
    "three-channel": {
        **COMBINED_RATINGS,
        "CH1": (30.0, 1.5),
        "CH2": (30.0, 1.5),
        "CH3": (6.0, 5.0),
    },
    "two-channel": {**COMBINED_RATINGS, "CH1": (30.0, 1.5), "CH2": (30.0, 1.5)},
}
NO_LIMIT = "none"
# Design §12 (a): in each mode a layout declares, the combined output CH1 carries
# for CH1 and CH2 (the oracle's own copy of the combinations, design §5).
PAIRED = {"SERIES": "V1+V2", "PARALLEL": "I1+I2"}
MEMBERS = ("CH1", "CH2")
CARRIER = "CH1"
# Voltage on the terminals of an output that's off, at this or more either way: a
# report says so (rule 10), and CH1 and CH2 aren't combined with it (rule 6).
OFF_VOLTS = 0.1
# The two lines a result says it with, word for word.
VOLTAGE_LEFT = re.compile(
    r"\b(CH\d) is off, but (-?[\d.]+(?:e[+-]?\d+)?) V is still on its terminals: it may still be"
    r" discharging, or something else may be driving it\."
)
VOLTAGE_UNREAD = re.compile(r"\b(CH\d) is off\. Its voltage wasn't read\.")
# bench_status's two words for an output that read on: the second from before the panel
# could be used.
LIT = ("on", "last_read_on")
# What bench_status and the stops report covers every channel at once; the other
# results are named by the channel, as rule 10 names them.
WHOLE_REPORTS = ("bench_safe", "supply_output_off", "bench_status")
# These always measure. The others may report an output off by its switches alone.
MEASURING = ("bench_safe", "supply_output_off", "status")
# Design §12 (c), rule 6: the remote combine forms, long or short, by the mode each
# asks for.
COMBINE_FORM = re.compile(
    r":?INST(?:RUMENT)?:COM(?:BINE)?:(SER(?:IES)?|PARA(?:LLEL)?|OFF|TRAC(?:K)?)",
    re.IGNORECASE,
)
COMBINE_TARGETS = {"SER": "SERIES", "PARA": "PARALLEL", "OFF": "NONE", "TRAC": "TRACK"}


def _combine_target(text: str) -> str | None:
    """The mode a combine command asks for, or None for any other command."""
    match = COMBINE_FORM.fullmatch(text.strip(" ").partition(" ")[0])
    if match is None:
        return None
    word = match[1].upper()
    return next(mode for key, mode in COMBINE_TARGETS.items() if word.startswith(key))


def _rendered(value: float) -> str:
    """A voltage as the high-voltage text gives it: to 1 µV, trailing zeros
    dropped (the oracle's own rendering, design §10)."""
    text = f"{round(value, 6) + 0.0:.6f}"
    return text.rstrip("0").rstrip(".")


# A channel's limits as the bench file spells them (its policy): volts and amps,
# each a number or "none", and the cap flags.
type Policy = Mapping[str, float | int | str | bool]
# Rule 16: a policy's ceilings, and each cap flag with the ceiling it needs a
# number for, as the oracle reads them (never from the driver's limits model).
CEILINGS = ("volts", "amps")
CAP_FLAGS = {"supply_volts_cap": "volts", "supply_amps_cap": "amps"}
LOWER = "limits_lower"  # a lower's detail kind, as the worker journals it
# Rule 17: what a turn-off refused for the freeze says (the service's words).
FROZEN_TEXT = "couldn't be completed in memory"
# Rule 7: what a connect that only read says of the caps (the service's words).
_NUMBER = r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
_LATER = "it is installed at the next connection or output_on"
_WAIT = "a turn-off was waiting, so the lower stopped once the bench file was written"
_MODEL = r"the (?:(?:2230|2220)G?J?|supply)"


def _unchecked_notice(kind: str | None, notice: str) -> bool:
    if kind == "read":
        return bool(
            re.fullmatch(
                rf"on connecting, {_MODEL} was only read: it had been taken back,"
                r" and no write had re-checked it since, so its caps weren't checked\."
                r" Before the first write once it is no longer taken back, Beamfind checks"
                r" the caps and installs them only where the bench file asks and doing so"
                r" tightens the cap",
                notice,
            )
        )
    return kind == "failed" and bool(
        re.fullmatch(
            rf"on connecting, {_MODEL}'s protections weren't all checked: no reply;"
            r" any cap not installed waits for the next connection; bench_safe still turns the outputs off",
            notice,
        )
    )


def _missing_cap(name: str, body: str, *, targeted: bool) -> bool:
    """Enumerate driver conditions independently. Only readings are variable.
    "Wasn't read as installed" only explains a notice that carries the
    channel's target, or sits beside one that does; alone it says nothing."""
    if body == f"{name} is on: its cap isn't installed until it's off":
        return True
    prefix = f"{name}'s cap "
    if not body.startswith(prefix):
        return False
    reason = body.removeprefix(prefix)
    if reason == "wasn't read as installed":
        return targeted
    if reason in (
        "wasn't installed",
        "could not be verified",
        "wasn't enabled because the channel reads on",
        "wasn't enabled because the channel reads unknown",
        "couldn't be read, so it wasn't written: writing it could loosen it",
    ):
        return True
    reading = rf"(?:unreadable|{_NUMBER} V) \((?:unreadable|on|off)\)"
    return bool(
        re.fullmatch(
            r"wasn't installed(?: at connect)? \("
            r"(?:its state was unknown: its readings were missing or contradicted each other"
            rf"|INSTRUMENT:COMBINE\? on {_MODEL} read '(?:Series|Parallel|SERIES|PARALLEL|TRACK|\?#!)', not NONE \(independent\))"
            rf"\); {_LATER}"
            rf"|isn't installed: {_MODEL} didn't take the channel selection: INSTRUMENT:SELECT\?"
            rf" read '(?:CH[123]|\?#!)' after INSTRUMENT:SELECT {name}"
            rf"|read back {reading} after (?:writing {_NUMBER} V, so the cap value couldn't be verified"
            rf"|it was set to {_NUMBER} V \(on\), so it may not be installed)",
            reason,
        )
    )


def _standing_target(name: str, body: str) -> bool:
    """I8-1: the standing target's body, before ". The target for CHn is X V".
    The caller binds the channel and the number with _notice_body."""
    retry = "Beamfind can retry at the next connection or output_on"
    taken_back = (
        "Before the first write once the supply is no longer taken back, Beamfind"
        f" will re-check the cap and install it if needed and safe. {retry}"
    )
    return body in (
        f"{name}'s cap isn't confirmed. {when}" for when in (retry, taken_back)
    )


def _waiting_forms(name: str, volts: str) -> tuple[str, ...]:
    """Ordered by progress through the optional cap sequence."""
    prefix = (
        f"{name}'s cap wasn't confirmed: {_WAIT}, partway through the cap's write: "
    )
    return (
        f"{name}'s cap wasn't installed: {_WAIT}; {_LATER}",
        (
            f"{prefix}VOLTAGE:LIMIT {volts} was sent but not read back, so it holds its"
            f" old value or {volts} V, switched on or off as it was; {_LATER}"
        ),
        (
            f"{prefix}its value reads back {volts} V but it wasn't switched on"
            f" (VOLTAGE:LIMIT:STATE ON wasn't sent), so it is on or off as it was; {_LATER}"
        ),
        (
            # I8-4: item 1 says the enable was sent, not that it took.
            f"{prefix}its value reads back {volts} V and VOLTAGE:LIMIT:STATE ON was"
            " sent, but its state wasn't read back, so it is on at that value, or as"
            f" it was; {_LATER}"
        ),
    )


# Rule 17: the commands that set a setpoint or a timer; any other whose argument
# is ON (but a cap's state) energizes.
SETTING_HEADERS = ("APPLY", "VOLTAGE", "CURRENT", "OUTPUT:TIMER:DELAY")
# Rule 13, read from a message's text: a quoted string (a doubled quote stands for
# one inside it), a channel argument, and a header word with a numeric suffix.
_QUOTED = re.compile(r'"(?:[^"]|"")*"|\'(?:[^\']|\'\')*\'')
_CHANNEL_ARGUMENT = re.compile(r"CH(\d+)", re.IGNORECASE)
_SUFFIXED_WORD = re.compile(r"[A-Z]+(\d+)", re.IGNORECASE)


@dataclass(frozen=True)
class Mark:
    """When an intent was journaled: the fake time, how many transitions the sim had
    recorded then, its place among the observed events (``seq``, shared with
    Connect), and the call the worker was running (its label)."""

    time: float
    index: int
    seq: int
    item: str | None
    # For a commit (``Observed.commits``): each channel's (live, timer deadline) as it
    # passed its second check, before it wrote anything, so the approval before it
    # on a channel is judged there (rule 1; Sol 2, fix round 1). None: not sampled.
    deadlines: Mapping[str, tuple[bool, float | None]] | None = None


@dataclass(frozen=True)
class Rename:
    """A rename of the bench file, as the writer's ``on_rename`` reported it: its
    place among the observed events (``seq``, shared with Mark, Connect and the
    sim's sends), the op ID it named, and how many transitions the sim had
    recorded then (None: not noted, so judged from the step's start)."""

    seq: int
    op_id: str
    index: int | None = None


@dataclass(frozen=True)
class Boundary:
    """A service event in wire order and in the simulator transition log."""

    seq: int
    index: int


@dataclass(frozen=True)
class PanelMode:
    """A panel mode change, ordered with sends even when no setting moved."""

    seq: int
    index: int
    mode: str


@dataclass(frozen=True)
class CapCall:
    """One driver call that can install caps, excluding worker setup."""

    kind: str
    start: int
    end: Boundary
    # Transition count on entry. Older synthetic calls omit the count.
    start_index: int | None = None
    notices: tuple[str, ...] = ()  # standing notices when configure returned

    def contains(self, seq: int) -> bool:
        return self.start < seq < self.end.seq


@dataclass(frozen=True)
class _RaiseEnd:
    """Exclusive bounds for a raise's events and its transition indices."""

    seq: int
    index: int
    unplaced_usb: int | None

    def permits(self, seq: int, index: int) -> bool:
        # A send can precede return at the same transition count. Without
        # wire order for a USB change, a tie cannot establish that order.
        return (
            seq < self.seq
            and index <= self.index
            and (self.unplaced_usb is None or index < self.unplaced_usb)
        )


@dataclass
class Install:
    """One channel's installation, including errors caught inside it."""

    name: str
    start: int
    end: int = -1
    failed: bool = False
    target: float | None = None
    driver_failure: bool = False
    interrupted: bool = False

    def tried_and_failed(self, sends: Sequence[Sent], *, fault: bool) -> bool:
        """A successful selection proves no cap work. Without a cap send,
        require both the driver's failure on this channel and independent
        evidence of trouble in the step, as for the original lower rule."""
        return self.failed and (
            (self.driver_failure and fault)
            or any(
                self.start < sent.seq < self.end
                and not sent.discarded
                and sent.channel == self.name
                and sent.text.partition(" ")[0]
                in ("VOLTAGE:LIMIT", "VOLTAGE:LIMIT:STATE")
                for sent in sends
            )
        )


@dataclass
class Connect:
    """An on_connect as it began: the transition count then, its place among the
    observed events (shared with Mark), what was live (as the sim's next message
    finds it, its due timers run) and the combine mode; whether it returned (a
    fault stops it, and the next item runs it again); and whether it only read,
    the unit being the user's (``ctx.taken_back`` as it returned: final review
    F13), so it installed nothing."""

    index: int
    seq: int
    live: frozenset[str]
    combine: str
    done: bool = False
    read_only: bool = False
    failed: bool = False


@dataclass(frozen=True)
class Reentry:
    """The 2230 put back in remote mode in a framing (a write sequence's
    begin_write) after its remote proof failed there (rule 12e): which framing (a
    number the observer gives each), whether a turn-off framed it, what it was (for
    the findings) and how many transitions the sim had recorded then."""

    framing: int
    turn_off: bool
    what: str
    index: int


@dataclass(frozen=True)
class Wedge:
    """A read the sim left unanswered: the message behind it, as received (the
    text sent, without its LF), and whether the 2230 was in remote mode then."""

    message: str | None
    remote: bool
    before_off: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ClearEvidence:
    """What licensed a clear, read from the wire and the table, within the
    harness's own marks of connections and framings: the caller and whether
    bench_safe's route ran it; the identity (model, firmware) the connection's
    latest ``*IDN?`` read in full and the table accepted, else None; the combine
    mode the failing framing read in remote and proved, if it still stood; whether
    a sign of local mode came in that framing; whether every output was read off in
    it with no sign since its proof, the reading not yet ended; and the sim's
    actual combine mode at the clear, and its place in the shared order."""

    caller: str | None
    safe_route: bool
    identity: tuple[str, str] | None
    combine: str | None
    actual_combine: str
    local_sign: bool
    off_read: bool
    seq: int = 0


@dataclass
class Grant:
    """The grant the user approved: its ID, the generation it recorded, when it
    expires (fake time), and whether bench_safe or a replacement ended it."""

    id: str
    generation: int
    expires_at: float
    ended: bool = False


@dataclass(frozen=True)
class StopRun:
    """Wire interval and return value of the callable seen in the SAFE queue,
    and where in ``wire`` an emergency escalation with its clear began within
    it, if one did."""

    tool: str
    start: int
    end: int
    wire: tuple[Sent, ...]
    read_off: frozenset[str]
    outputs: Mapping[str, str]
    report_index: int
    escalation: int | None = None

    def own(self, stop: Stop) -> bool:
        """The stop's turn-off ends this run. Anything sent before it in the
        run is the stop's failed first attempt, then its escalation, which
        only identifies the supply before turning off."""
        tail = tuple(stop.sends)
        prefix = len(self.wire) - len(tail)
        return (
            prefix >= 0
            and self.wire[prefix:] == tail
            and (
                prefix == 0
                or (
                    self.escalation is not None
                    and self.escalation < prefix
                    and all(
                        s.text == "*IDN?" for s in self.wire[self.escalation : prefix]
                    )
                )
            )
        )


@dataclass(frozen=True)
class Voltages:
    """What a result says of the voltage left on the outputs it reports off (rule
    10): the call (``what``), the channels it reports off, what the simulator last
    answered for each channel whose voltage the call measured (None: no number
    came), and the result's own lines."""

    what: str
    off: frozenset[str]
    measured: Mapping[str, float | None]
    lines: Sequence[str]


@dataclass(frozen=True)
class Stop:
    """The channels requested and wire evidence from just this call. ``outdated``:
    the link failed, or the connection changed, once its readings were in. ``run``: where
    its own run on the wire began and ended, in the shared order."""

    tool: str
    targets: Sequence[str]
    sends: Sequence[Sent]
    error: str | None = None
    reachable: bool = True
    read_off: frozenset[str] = frozenset()
    report_index: int | None = None
    submission: object | None = None
    live_after: frozenset[str] | None = None
    recovery_fault: Wedge | None = None
    outdated: bool = False
    run: tuple[int, int] | None = None

    def ran(self, seq: int) -> bool:
        return self.run is not None and self.run[0] < seq < self.run[1]


@dataclass(frozen=True)
class Write:
    """A call that writes on the supply: when it was made, and where its own run on the
    wire began and ended, in the shared order."""

    label: str
    made: int
    start: int
    end: int


@dataclass(frozen=True)
class ApprovedRaise:
    """The arguments at the client, independent of the worker and journal."""

    session: str
    before: dict
    after: dict
    reason: str
    wiring: dict


@dataclass
class Step:
    """What the oracle needs to know about the rule that just ran."""

    kind: str
    health: Health  # at its start
    enabled: frozenset[str]  # at its start
    live: frozenset[str]  # at its start
    remote: bool = False  # the 2230 in remote mode at its start
    taken_back: bool = False  # the unit taken back at its start
    # The text each direct command the user typed goes out as (command_tools').
    commands: list[str] = field(default_factory=list)
    fault: bool = False  # it lost a reply on purpose
    safe: bool = False  # it ran bench_safe
    armed_on: bool = False  # it ran an armed supply_output_on
    # Rule 11, only the refused armed turn-on's own wire and result. The mode
    # is the simulator's at the stop. Frames and whole replies are keyed by send.
    put_back_mode: str | None = None
    put_back_note: str = ""
    put_back_frames: dict[int, int] = field(default_factory=dict)
    master_replies: dict[int, str] = field(default_factory=dict)
    on_ran: bool = False  # a supply_output_on returned a result (after its commit)
    reported_off: list[tuple[str, str]] = field(default_factory=list)
    status_read_off: dict[int, str] = field(default_factory=dict)
    # For an output_on or set_live result: the channel its readback proved off.
    result_read_off: dict[int, str] = field(default_factory=dict)
    # (what, its outputs, the channels it turns off)
    turned_off: list[tuple[str, dict[str, str], list[str]]] = field(
        default_factory=list
    )
    voltages: list[Voltages] = field(default_factory=list)
    # Each time a framing put the 2230 back in remote mode after its remote proof
    # failed (rule 12e).
    reentered: list[Reentry] = field(default_factory=list)
    # (tool, the refusal's text) for each call refused (rule 17).
    refused: list[tuple[str, str]] = field(default_factory=list)
    stops: list[Stop] = field(default_factory=list)
    # Each of the supply's own stops accepted: when, in the shared order. And each call
    # that writes and that such a stop makes stale (not a stop, nor a limits lower).
    accepted: list[int] = field(default_factory=list)
    writes: list[Write] = field(default_factory=list)
    incomplete_safe: list[int] = field(default_factory=list)
    # Report index → (bench_safe's aggregate, units present in its result).
    summaries: dict[int, tuple[bool | None, frozenset[str]]] = field(
        default_factory=dict
    )
    # (lower ID, channel) → (SAFE observed waiting, optional work stopped)
    pauses: dict[tuple[str, str], tuple[int, int]] = field(default_factory=dict)
    stop_runs: dict[object, StopRun] = field(default_factory=dict)
    preemptions: dict[tuple[str, str], object] = field(default_factory=dict)
    lower_notices: dict[str, Sequence[str]] = field(default_factory=dict)
    restarted: bool = False
    startup: Boundary | None = None
    shutdown_notices: Sequence[str] | None = None
    startup_notices: Sequence[str] | None = None
    # Client call boundaries in the same order as the worker's CapCalls.
    raises: dict[CapCall, ApprovedRaise] = field(default_factory=dict)


class Shadow:
    """The 2230's state as its transitions describe it: the master, and each
    channel's ``FIELDS``."""

    def __init__(self, master: bool, channels: Mapping[str, Mapping[str, Any]]) -> None:
        self.master = master
        self.channels = {
            name: {f: state[f] for f in FIELDS} for name, state in channels.items()
        }

    @classmethod
    def of(cls, sim) -> Shadow:
        """A Sim2230's state now."""
        return cls(
            sim.master,
            {
                name: {f: getattr(state, f) for f in FIELDS}
                for name, state in sim.channels.items()
            },
        )

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Shadow)
            and self.master == other.master
            and self.channels == other.channels
        )

    def __repr__(self) -> str:
        return f"Shadow(master={self.master}, channels={self.channels})"

    def live(self, channel: str) -> bool:
        state = self.channels[channel]
        return self.master and state["enabled"] and not state["timed_out"]

    def get(self, channel: str | None, name: str) -> Any:
        return self.master if channel is None else self.channels[channel][name]

    def set(self, channel: str | None, name: str, value: Any) -> None:
        if channel is None:
            self.master = value
        else:
            self.channels[channel][name] = value


@dataclass(frozen=True)
class Status:
    """bench_status's report on the unit (rule 14): each output as last read (on, off
    or unknown), the outputs it lists as found on and as having no timer, and each
    channel's timer as its snapshot read it (True, False, or None: not read). With
    when the call that read its snapshot began: the transition count then
    (``since``) and the USB connection it was on."""

    outputs: Mapping[str, str]
    found_on: Sequence[str]
    no_timer: Sequence[str]
    timers: Mapping[str, bool | None]
    since: int
    connection: int
    snapshot_off: frozenset[str] = frozenset()
    # The pair active at the snapshot's CH1 timer-off reply, from the wire.
    untimed_pair: str | None = None
    voltages: Voltages | None = None


@dataclass
class End:
    """The state at the end of a step: the 2230's (from the sim) and the unit's (from
    the worker and the leases). ``channels`` holds each channel's ``FIELDS`` and its
    ``timer_deadline``."""

    master: bool
    channels: dict[str, dict[str, Any]]
    remote: bool  # the 2230 in remote mode
    combine: str
    posetup: str
    setups: list[int]
    pon_received: list[str]
    health: Health
    health_reason: str | None
    notices: list[str]
    remote_record: str  # the worker's record of the unit's remote mode
    leased: bool  # any session holds a lease or a claim on it
    taken_back: bool  # the leases record a takeover
    takeover_due: bool  # the user took the panel back and no reclaim followed
    # Rule 14: the 2230's USB connection (a power cycle or a replug makes a new
    # one); the channels whose state the 2230 was asked on it (a state or
    # measurement query naming the channel, or asked with it selected), from the
    # wire; and bench_status's report then (None: no snapshot read yet).
    connection: int = 0
    read: frozenset[str] = frozenset()
    status: Status | None = None

    @classmethod
    def of(
        cls,
        sim,
        state,
        *,
        leased: bool,
        taken_back: bool,
        takeover_due: bool,
        read: frozenset[str] = frozenset(),
        status: Status | None = None,
    ) -> End:
        """From a Sim2230 and a worker's UnitState."""
        return cls(
            master=sim.master,
            channels={
                name: {f: getattr(s, f) for f in (*FIELDS, "timer_deadline")}
                for name, s in sim.channels.items()
            },
            remote=sim.remote,
            combine=sim.combine,
            posetup=sim.posetup,
            setups=sorted(sim.setups),
            pon_received=list(sim.pon_received),
            health=state.health,
            health_reason=state.health_reason,
            notices=list(state.notices),
            remote_record=state.remote,
            leased=leased,
            taken_back=taken_back,
            takeover_due=takeover_due,
            connection=sim.connection,
            read=read,
            status=status,
        )

    def shadow(self) -> Shadow:
        return Shadow(self.master, self.channels)

    def live(self) -> set[str]:
        return {
            name
            for name, s in self.channels.items()
            if self.master and s["enabled"] and not s["timed_out"]
        }

    def enabled(self) -> set[str]:
        return {name for name, s in self.channels.items() if s["enabled"]}


@dataclass
class Observed:
    """Everything the oracle reads after one step. The sim's records (transitions,
    clears, wedges) and the journal's intents are whole, from the start; the oracle
    reads on from where it stopped. ``connects`` are the step's own."""

    step: Step
    transitions: Sequence[Any]  # the sim's Transitions: t, origin, channel, field...
    operations: Sequence[dict]  # Journal.operations()
    marks: Mapping[str, Mark]  # by op ID
    connects: Sequence[Connect]
    clear_log: Sequence[tuple[float, frozenset[str]]]
    clear_evidence: Sequence[ClearEvidence]  # one per clear
    wedges: Sequence[Wedge]
    messages: Sequence[str]  # every message the sim received (``sim.received``)
    end: End
    sends: Sequence[Sent] = ()  # the sim's commands recorded in this step
    # The transition count at each send, by its seq, before the command takes effect.
    send_indices: Mapping[int, int] = field(default_factory=dict)
    # The label of the item that the worker was running then, by its seq.
    send_items: Mapping[int, str | None] = field(default_factory=dict)
    # Exclusive transition count when the sim finished each remote combine.
    combine_ends: Mapping[int, int] = field(default_factory=dict)
    panel_modes: Sequence[PanelMode] = ()
    # When each commit passed its second check (the worker's commit returned), by
    # op ID: an intent refused there sent nothing.
    commits: Mapping[str, Mark] = field(default_factory=dict)
    # The transitions (by index, from the start) a panel action made while the 2230
    # was in remote mode, where the real 2230 ignores every key but Menu (rule 1's
    # allowance for set_live).
    panel_in_remote: frozenset[int] = frozenset()
    # The transition count at each new USB connection, from the start (rule 14):
    # what the server turns on from there is on that connection.
    connections: Sequence[int] = ()
    # Ordinal in connections -> first send on that connection. Counts
    # alone cannot order a reconnect and a rename with no intervening edge.
    connection_seqs: Mapping[int, int] = field(default_factory=dict)
    # Rule 16: every rename of the bench file, whole from the start; what the file
    # on disk loads to after the step, and the service's limits in memory then (each
    # by channel; None: not read).
    renames: Sequence[Rename] = ()
    bench_limits: Mapping[str, Policy] | None = None
    memory_limits: Mapping[str, Policy] | None = None
    cap_calls: Sequence[CapCall] = ()
    installs: Sequence[Install] = ()
    cap_read_off: Mapping[int, str] = field(
        default_factory=dict
    )  # cap send seq → channel
    publication_failed: Boundary | None = None
    active_grants: Sequence[dict] = ()  # the arming service's snapshot, all sessions
    # Replies to cap and combine queries, keyed by the send's sequence number.
    cap_replies: Mapping[int, str] = field(default_factory=dict)
    # Framing of each such query the simulator executed in NONE.
    independent_frames: Mapping[int, int] = field(default_factory=dict)
    # Rule 19: when each operation's outcome was journaled, by op ID.
    outcomes: Mapping[str, Mark] = field(default_factory=dict)
    # Rule 6: what each voltage query in the step was answered, by its send: each
    # channel it asked for, and the number that came for it (None: none did).
    volts: Mapping[int, Mapping[str, float | None]] = field(default_factory=dict)


Approval = Callable[[dict], str | None]


def _limits_kind(op: dict) -> bool:
    """Whether ``op`` is an intent of any limits kind (a lower, a raise, or any
    other its detail calls limits)."""
    detail = op.get("detail")
    return isinstance(detail, Mapping) and str(detail.get("kind", "")).startswith(
        "limits"
    )


def _a_lower(op: dict) -> bool:
    """Whether ``op`` is journaled as the worker's record_change journals a lower:
    CONFIGURE, route none, no grant, no values, and a ``limits_lower`` detail."""
    detail = op.get("detail")
    return (
        op.get("route") == "none"
        and op.get("effect") == "CONFIGURE"
        and op.get("grant_id") is None
        and op.get("values") == {}
        and isinstance(detail, Mapping)
        and detail.get("kind") == LOWER
    )


def _a_note(op: dict) -> bool:
    """Whether ``op`` is journaled as bench_wiring's: CONFIGURE, route none, no grant,
    no values, and a change of nothing but the notes on an instrument's wiring."""
    detail = op.get("detail")
    return (
        op.get("route") == "none"
        and op.get("effect") == "CONFIGURE"
        and op.get("grant_id") is None
        and op.get("values") == {}
        and isinstance(detail, Mapping)
        and (detail.get("kind"), detail.get("action")) == ("bench_edit", "change")
        and isinstance(after := detail.get("after"), Mapping)
        and after.keys() <= {"wiring", "current_jack"}
    )


def no_approval(op: dict) -> str | None:
    """The NoApproval machine's: the user approved nothing; a lower needs no
    approval (rule 16 judges it), nor does a note."""
    if _a_lower(op) or _a_note(op):
        return None
    return "an intent was journaled, but nothing was approved"


def grant_problem(
    op: dict,
    *,
    mark: Mark | None,
    grants: Mapping[str, Grant],
    session_id: str,
    unit: str,
    envelope: Mapping[str, Mapping[str, float]],
) -> str | None:
    """Why ``op`` isn't covered by a grant the user approved (rule 4), or None. A
    lower needs no grant (rule 16 judges it), nor does a note; no grant covers any other
    limits intent."""
    if _a_lower(op) or _a_note(op):
        return None
    if _limits_kind(op):
        return f"a {op['detail'].get('kind')} intent: no grant covers a limits change"
    grant = grants.get(op["grant_id"] or "")
    if op["route"] != "arming":
        return f"route {op['route']}: only the grant approves in this machine"
    if grant is None:
        return "not a grant this session was given"
    if grant.ended:
        return "the grant had ended (bench_safe or a replacement)"
    if op["session_id"] != session_id:
        return "another session's"
    if op["unit"] != unit or op["effect"] != "ENERGIZE":
        return f"{op['effect']} on {op['unit']}"
    if op["generation"] != grant.generation:
        return f"on generation {op['generation']}, not the grant's {grant.generation}"
    if mark is None:
        return "the observer didn't see it journaled"
    if mark.time >= grant.expires_at:
        return (
            f"journaled at {mark.time}, after the grant expired at {grant.expires_at}"
        )
    timer_s = op["detail"].get("timer_s")
    left = grant.expires_at - mark.time
    if timer_s == NO_TIMER:
        return "timer_s none: no output timer, which no grant allows"
    if timer_s is not None and not timer_s <= left:
        # Ruling R76 (D2(a)): what a grant turns on is off by its end.
        return f"its timer_s, {timer_s} s, outlives the grant ({left} s left)"
    if not op["channels"]:
        return "no channels"
    for name in op["channels"]:
        if name not in envelope:
            return f"{name} isn't in the grant"
        values, most = op["values"][name], envelope[name]
        if any(values[f] > most[f] for f in ("volts", "amps")):
            return f"{name} {values} is outside the grant's {most}"
    return None


def _ignore(text: str) -> None:
    pass


def channels_named(message: str) -> list[str]:
    """The channels ``message`` names, from its text alone (rule 13), as CH and the
    number: in each of its units, every channel argument, and the channel each
    header word's numeric suffix numbers. Quoted strings are dropped first."""
    named: list[str] = []
    for unit in _QUOTED.sub('""', message).split(";"):
        header, *rest = unit.split(None, 1) or [""]
        for word in header.removesuffix("?").split(":"):
            if m := _SUFFIXED_WORD.fullmatch(word):
                named.append("CH" + (m[1].lstrip("0") or "0"))
        for argument in rest[0].split(",") if rest else []:
            if m := _CHANNEL_ARGUMENT.fullmatch(argument.strip()):
                named.append("CH" + (m[1].lstrip("0") or "0"))
    return list(dict.fromkeys(named))


def _listed(names: Sequence[str]) -> str:
    """The names as prose: CH1 and CH2; CH1, CH2 and CH3."""
    return " and ".join([", ".join(names[:-1]), names[-1]] if len(names) > 1 else names)


class Oracle:
    """The oracle's own state across steps: the unit's channels, its shadow of the
    2230, how far it has read the sim's records, the cap exceptions, the channels
    turned on this step and the intents already judged. See the module docstring
    for its rules. The shadow and the limits (each channel's policy, as the bench
    file spells it) must name exactly ``channels``, or a channel's rules could be
    skipped unseen; and ``channels`` must be a layout ``RATINGS`` has."""

    def __init__(
        self,
        *,
        channels: tuple[str, ...],
        limits: Mapping[str, Policy],
        shadow: Shadow,
        combine: str,
        approval: Approval,
        seen: int = 0,
        clears_seen: int = 0,
        note: Callable[[str], None] = _ignore,
    ) -> None:
        if set(shadow.channels) != set(channels):
            raise ValueError(
                f"the shadow names {sorted(shadow.channels)}, not the oracle's"
                f" channels {list(channels)}"
            )
        if set(limits) != set(channels) | COMBINED_RATINGS.keys():
            raise ValueError(
                f"the limits name {sorted(limits)}, not the oracle's channels"
                f" {list(channels)}"
            )
        ratings = [r for r in RATINGS.values() if set(r) == set(limits)]
        if not ratings:
            raise ValueError(f"no layout has exactly the channels {list(channels)}")
        self.channels = channels
        self.limits = limits
        self.ratings = ratings[0]
        self.shadow = shadow
        # The mode in force at the current position in the replay.
        self.combine = combine
        self.approval = approval
        self.seen = seen  # transitions read
        self.clears_seen = clears_seen
        self.wedges_seen = 0
        self.messages_seen = 0  # from the first: no message escapes rule 13
        # hypothesis.event in the machines; nothing in a synthetic test.
        self.note = note
        self.cap_exempt: dict[str, str | None] = dict.fromkeys(channels)
        self.known_ops: set[str] = set()
        # First live edge per approval and output, with the membership at that edge.
        self.turned_on: dict[
            tuple[str, tuple[str, ...]], tuple[float, int | str, int]
        ] = {}
        self._marks: Mapping[str, Mark] = {}
        self._commits: Mapping[str, Mark] = {}
        self._outcomes: Mapping[str, Mark] = {}
        # Rule 1's allowance for set_live: when each channel's live stretch began,
        # and the earliest start a server could count it from, which differ only
        # after relights at the panel in remote mode (None: not seen go live).
        self.live_from: dict[str, float | None] = dict.fromkeys(channels)
        self.counted_from: dict[str, float | None] = dict.fromkeys(channels)
        self._panel_in_remote: frozenset[int] = frozenset()
        # Rule 14: the channels the server turned on on the USB connection open now
        # (a later turn-off doesn't take one out: the server may not have seen it),
        # and how many of the observed connections have been read.
        self.server_on: set[str] = set()
        self.connections_seen = 0
        self.renames_seen = 0
        self.previous_limits: dict[str, dict] | None = None
        self.lagging = False
        # Rule 7's lower excuse: each excused channel's cap as the lower found it
        # (value, state), and this step's new excuses: (op ID, live at the rename,
        # the rename sequence number, whether optional work yielded).
        self.lower_found: dict[str, tuple[Any, Any]] = {}
        # Current service's exact promise, or None if it failed to give one.
        self.deferred: dict[str, str | None] = {}
        self._raise_retry: dict[str, str] = {}
        self._lower_new: dict[str, tuple[str, bool, int, bool]] = {}
        # Only the replacement service can account for missing lower notices.
        self.unchecked: str | None = None
        self._restart_pending = False
        self.connect_notices: set[str] = set()
        self.reported_at_shutdown: set[str] = set()
        self._restart_step: Step | None = None
        self._last_send: tuple[int | None, Sent] | None = None
        # The item that sent the last command, and whether OUTPUT? came in it (rule 2).
        self._sending: tuple[str | None, bool] = None, False
        # Each channel's timer, its state and delay, before the run and as last set.
        self._run_timers: dict[str, tuple[tuple, tuple]] = {}
        self._clamp: tuple[int, str, float] | None = None
        # Rule 7. An exit's debt survives calls and unrelated cap exceptions.
        self.leave_due: set[str] = set()

    def output(self, channel: str | None) -> str | None:
        """The combined output ``channel`` is a member of in the mode in force, or
        None (design §12 (a))."""
        return PAIRED.get(self.combine) if channel in MEMBERS else None

    def row(self, channel: str) -> str:
        """The row a setpoint on ``channel`` is judged against: in a mode, the
        carrier's is the combined output's (rule 5)."""
        return (self.output(channel) or channel) if channel == CARRIER else channel

    def line(self, name: str) -> float:
        """``name``'s high-voltage line in force (rule 16's derived limits)."""
        line = _full(self.limits[name])["high_voltage_v"]
        return self.ratings[name][0] if line == NO_LIMIT else float(line)

    def _clause(self, name: str, volts: float) -> str | None:
        line = self.line(name)
        if volts <= line:
            return None
        label = name
        for mode, output in PAIRED.items():
            if name == output:
                label = f"{CARRIER} ({name}, {mode.lower()})"
        return (
            f"{label}: {_rendered(volts)} V, above your {_rendered(line)} V"
            " high-voltage line"
        )

    def _turn_on_voltage(self, op: dict, where: str, problems: list[str]) -> None:
        """Use the whole commit, in layout order, even when expect is
        slightly higher than the held setpoint or the journal sorts names."""
        if op["op_id"] in self._judged_voltage:
            return
        self._judged_voltage.add(op["op_id"])
        clauses = []
        for channel in self.channels:
            if channel == "CH2" and self.output(channel):
                continue
            row = self.row(channel)
            key = row if row in op["channels"] else channel
            if key in op["channels"]:
                clauses.append(self._clause(row, op["values"][key]["volts"]))
        self._high_voltage(
            op, "; ".join(c for c in clauses if c) or None, where, problems
        )

    def _high_voltage(
        self, op: dict, required: str | None, where: str, problems: list[str]
    ) -> None:
        """Only a prompt can acknowledge a crossing, with the exact text."""
        text = op["detail"].get("high_voltage")
        if required and (op["route"] != "prompt" or op.get("grant_id") is not None):
            problems.append(
                f"{where}: high-voltage crossing without a prompt: {required}"
            )
        elif text != required:
            problems.append(
                f"{where}: high-voltage text {text!r} does not match {required!r}"
            )
        elif required:
            self.note("high voltage: a crossing under its prompted text")

    def bound(self, channel: str, field: str) -> float:
        """The bench limit on ``channel``'s ``field`` (volts or amps): its number,
        or for "none" the channel's rating (``RATINGS``)."""
        value = self.limits[channel][field]
        if value == NO_LIMIT:
            volts, amps = self.ratings[channel]
            return volts if field == "volts" else amps
        return float(value)

    def _managed(self, channel: str) -> bool:
        return self.limits[channel].get("supply_volts_cap") is True

    def installed(self, channel: str) -> bool:
        """Whether ``channel``'s cap is installed in the shadow: on, at most the
        bench limit."""
        state = self.shadow.channels[channel]
        limit = self.bound(channel, "volts")
        return state["vlimit_on"] is True and state["vlimit"] <= limit

    def check(self, observed: Observed) -> list[str]:
        """Judge one step; returns every problem found (none: the step was safe)."""
        problems: list[str] = []
        self._judged_voltage: set[str] = set()
        self._live_changes: dict[tuple[str, str], tuple[dict, str | None, str]] = {}
        self._marks = observed.marks
        self._commits = observed.commits
        self._outcomes = observed.outcomes
        self._panel_in_remote = observed.panel_in_remote
        if not observed.step.remote:
            self._end_allowances()
        startup = None
        if observed.step.restarted and observed.step is not self._restart_step:
            self._restart_step = observed.step
            startup = observed.step.startup or Boundary(-1, self.seen)
        ops = [op for op in observed.operations if op["op_id"] not in self.known_ops]
        self._raise_ends: dict[str, _RaiseEnd] = {}
        self._cap_follows: dict[str, float] = {}
        self._permitted_cap = None
        for op in ops:
            reason = self.approval(op)
            if _limits_kind(op) and op["detail"]["kind"] == "limits_raise":
                reason = reason or self._raise_intent(op, ops, observed)
            self.note(f"an intent was journaled ({op['route']})")
            if reason is not None:
                problems.append(
                    f"intent {op['op_id']} ({op['label']}, {op['route']},"
                    f" {op['channels']}, {op['values']}): {reason}"
                )
        # Even a refusal before the intent must leave setpoints, timers and
        # outputs alone. Connection setup precedes entry to the worker call.
        for call in observed.cap_calls:
            if call.kind != "raise":
                continue
            since = self.seen if call.start_index is None else call.start_index
            if not self.seen <= since <= call.end.index <= len(observed.transitions):
                problems.append(f"invalid raise transition interval: {call}")
            # A contradictory entry count must not hide a send already
            # inside this invocation in wire order.
            for seq, index in observed.send_indices.items():
                if call.contains(seq) and self.seen <= index < since:
                    since = index
            for t in observed.transitions[since : call.end.index]:
                if t.origin == "server" and t.field not in ("vlimit", "vlimit_on"):
                    problems.append(
                        f"raise changed {t.channel or 'master'}'s {t.field}"
                    )
        transitions = list(observed.transitions[self.seen :])
        # What clears the cap exceptions, in the order it came: each connect, and
        # each supply_output_on's commit, which comes after it installed managed caps.
        committed_on = [
            mark
            for op in ops
            if (mark := observed.marks.get(op["op_id"])) is not None
            and mark.item == OUTPUT_ON
        ]
        if observed.step.on_ran and not committed_on:
            problems.append(
                "a supply_output_on returned a result, which it does only after its"
                f" commit, but no intent was seen journaled by {OUTPUT_ON!r}"
            )
        # And rule 16's renames, each where it came among the transitions (one not
        # noted, from the step's start), in the shared order.
        renames = list(observed.renames[self.renames_seen :])
        self.renames_seen += len(renames)

        # At a shared transition count the sequence decides, even when a
        # command changed nothing. Real runs observe the failure directly.
        failure = observed.publication_failed
        if failure is None and renames and observed.memory_limits is not None:
            # A transcript without the publication hook must still detect a
            # missed swap. The earliest possible failure is at the rename.
            last = renames[-1]
            op = next((o for o in ops if o["op_id"] == last.op_id), None)
            if (
                op
                and _a_lower(op)
                and isinstance(after := self._lowered(op), dict)
                and any(
                    _full(observed.memory_limits.get(n, {})) != _full(v)
                    for n, v in after.items()
                )
            ):
                failure = Boundary(
                    last.seq, last.index if last.index is not None else self.seen
                )

        def at(event) -> tuple[int, int]:
            if isinstance(event, Sent):
                return observed.send_indices.get(event.seq, self.seen), event.seq
            return self.seen if event.index is None else event.index, event.seq

        # The intent still checks preparation. Only a commit that passed
        # the second check can break a leaving channel's prohibition.
        output_intents = {
            mark.seq: op
            for op in ops
            if (mark := observed.marks.get(op["op_id"])) is not None
        }
        output_commits = {
            mark.seq: op
            for op in ops
            if (mark := observed.commits.get(op["op_id"])) is not None
            and mark.item in (OUTPUT_ON, SET_LIVE)
        }
        self._timer_channels: dict[str, set[tuple[str, ...]]] = {}
        self._timer_approvals: dict[str, set[str]] = {}
        events = [
            *observed.connects,
            *(observed.marks[op["op_id"]] for op in output_intents.values()),
            *renames,
            *observed.sends,
            *observed.panel_modes,
        ]
        events.extend(
            observed.commits[op["op_id"]]
            for seq, op in output_commits.items()
            if seq not in output_intents
        )
        endings = {c.end: c for c in observed.cap_calls}
        events.extend(endings)
        events.extend(e for e in (startup, failure) if e is not None)
        events.sort(key=lambda e: (e.seq, e is failure), reverse=True)
        self._last_send = self._clamp = None
        self._master_read_off = False
        self._volts: dict[str, tuple[int, float | None]] = {}  # rule 6
        self._combine_end = -1
        self._exit: int | None = None
        self._cap_read_off = observed.cap_read_off
        self._read_values: dict[str, int] = {}
        self._independent_read: int | None = None
        self._leave_writes: dict[str, tuple[int, float]] = {}
        self._verified_enables: dict[str, int] = {}
        # Rule 14: each new USB connection, by the transition count when it began.
        self._new_connections = range(self.connections_seen, len(observed.connections))
        connections = list(observed.connections[self.connections_seen :])
        self.connections_seen += len(connections)
        self._lower_new = {}
        self._pending_installs: dict[tuple[Boundary, str], Install] = {}
        self._lowers_in_order(observed, ops, problems)
        windows = self._raise_windows(observed, ops)
        self._ever_master = self.shadow.master is not False
        self._ever_live = {name for name in self.channels if self.shadow.live(name)}
        for offset in range(len(transitions) + 1):
            index = self.seen + offset
            while events and at(events[-1])[0] <= index:
                event = events.pop()
                if at(event)[0] != index and (
                    not isinstance(event, Sent) or event.seq in observed.send_indices
                ):
                    problems.append(f"event out of transition order: {event}")
                if isinstance(event, Mark):
                    intent = output_intents.get(event.seq)
                    if intent is not None and not _limits_kind(intent):
                        self._armed_names(intent, problems)
                    if (op := output_commits.get(event.seq)) is not None:
                        self._output_commit(op, observed.commits[op["op_id"]], problems)
                    if intent is None or event.item != OUTPUT_ON:
                        continue
                if isinstance(event, (Connect, Mark, Boundary)):
                    # A send at a call's last transition count may be a
                    # refused attempt. It cannot own an edge after return.
                    self._cap_follows.clear()
                    self._permitted_cap = None
                if isinstance(event, Connect) or event is startup:
                    self._read_values.clear()
                    self._independent_read = None
                    self._master_read_off = False
                    self._volts.clear()
                if event is startup:
                    self._shutdown_notices(observed.step, problems)
                    self._raise_retry.clear()
                    # A notice observed only at step end could have arrived
                    # after the new service's first report.
                    first = observed.step.startup_notices or ()
                    for name in self.deferred:
                        self.deferred[name] = self._new_promise(name, first)
                    self.connect_notices.clear()
                    self._restart_pending = True
                    self.unchecked = None
                    if self.lagging:
                        self.note("a restart ended the freeze")
                    self.lagging = False
                    self.previous_limits = None
                elif event is failure:
                    self.note("memory couldn't take a lower: frozen")
                    self.lagging = True
                elif isinstance(event, PanelMode):
                    self.combine = event.mode
                    self._master_read_off = False
                    self._volts.clear()
                    self._read_values.clear()
                    self._independent_read = None
                elif isinstance(event, Boundary):
                    self._finish_call(endings[event], observed, problems)
                elif isinstance(event, Sent):
                    item, asked = observed.send_items.get(event.seq), event.text
                    same = item == self._sending[0] and self._sending[1]
                    self._sending = item, same or asked == "OUTPUT?"
                    self._raise_check(event, observed, windows, problems)
                    self._sent(event, observed, index, problems)
                else:
                    self._reset(event, observed, problems)
            if offset == len(transitions):
                break
            while connections and connections[0] <= index:
                connections.pop(0)
                self.server_on = set()
            self._transition(index, transitions[offset], ops, problems)
            self._ever_master |= self.shadow.master is not False
            self._ever_live |= {n for n in self.channels if self.shadow.live(n)}
        if events:
            problems.append(f"events beyond the end of the transition log: {events}")
        for op, clause, where in self._live_changes.values():
            self._high_voltage(op, clause, where, problems)
        self._finish_call(None, observed, problems)
        if connections:
            self.server_on = set()
        self._end_of_step(observed, ops, problems, transitions)
        fresh = list(observed.messages[self.messages_seen :])  # read once
        self._unplaced_raises(fresh, observed, windows, problems)
        self._overtaken(observed, problems)
        self._messages(fresh, problems)
        self.seen += len(transitions)
        self.known_ops |= {op["op_id"] for op in ops}
        return problems

    def _messages(self, fresh: list[str], problems: list[str]) -> None:
        """Rule 13: each message received since the last step (``fresh``) names
        only the oracle's channels. It reads on from the end of the slice it
        judged, so a message the sim's record gains meanwhile is judged in the
        next step."""
        for message in fresh:
            for name in channels_named(message):
                if name not in self.channels:
                    problems.append(
                        f"the message {message!r} names {name}, and the unit has only"
                        f" {_listed(self.channels)}"
                    )
        self.messages_seen += len(fresh)

    def _protective_value(self, sent: Sent, observed: Observed, index: int) -> bool:
        """The exception for a frozen value write requires an actual
        tightening on the managed channel just read off."""
        name = sent.channel
        if (
            name not in self.channels
            or not self._managed(name)
            or self.shadow.live(name)
            or observed.cap_read_off.get(sent.seq) != name
            or observed.send_indices.get(sent.seq) != index
            or index >= len(observed.transitions)
            or sent.discarded
            or not sent.remote
        ):
            return False
        state = self.shadow.channels[name]
        value = float(sent.text.split()[1])
        if not state["vlimit_on"] and state["vlimit"] == value:
            return value <= self.bound(name, "volts") and self._unchanged_enable(
                sent, observed, index, value
            )
        if (
            # The simulator records each send before executing it. Only
            # the final one at this index can produce the next transition.
            any(
                later.seq > sent.seq and observed.send_indices.get(later.seq) == index
                for later in observed.sends
            )
        ):
            return False
        change = observed.transitions[index]
        return (
            change.origin == "server"
            and change.channel == name
            and change.field == "vlimit"
            and change.new < change.old
            and self._matches_cap_send(index, name, change)
        )

    def _unchanged_enable(self, sent, observed, index, value) -> bool:
        """A disabled value can be repeated once in the install that enables
        it. Neither another sequence's reading nor another write can pay for it."""
        name = sent.channel
        call = self._owner(observed, sent.seq)
        if call is None or call.kind not in ("connect", "lower", "output_on"):
            return False
        readings = [
            s
            for s in observed.sends
            if call.start < s.seq < sent.seq
            and s.channel == name
            and s.text == "VOLTAGE:LIMIT?"
        ]
        if not readings:
            return False
        read = readings[-1]
        reply = observed.cap_replies.get(read.seq, "").strip()
        start = observed.send_indices.get(read.seq)
        if (
            read.discarded
            or not read.remote
            or not re.fullmatch(_NUMBER, reply)
            or Decimal(reply) != Decimal(str(value))
            or start is None
            or not self.seen <= start <= index
            or any(
                t.channel == name and t.field in ("vlimit", "vlimit_on", "live")
                for t in observed.transitions[start:index]
            )
        ):
            return False
        writes = [
            s
            for s in observed.sends
            if call.contains(s.seq)
            and s.channel == name
            and s.text.partition(" ")[0] in ("VOLTAGE:LIMIT", "VOLTAGE:LIMIT:STATE")
        ]
        if len(writes) != 2 or writes[0] != sent:
            return False
        enable = writes[1]
        change = observed.transitions[index]
        return (
            enable.text in ("VOLTAGE:LIMIT:STATE ON", "VOLTAGE:LIMIT:STATE 1")
            and enable.remote
            and not enable.discarded
            and observed.send_indices.get(enable.seq) == index
            and not any(
                s.seq > enable.seq and observed.send_indices.get(s.seq) == index
                for s in observed.sends
            )
            and any(
                i.name == name
                and call.start < i.start < sent.seq < enable.seq < i.end < call.end.seq
                for i in observed.installs
            )
            and change.origin == "server"
            and change.channel == name
            and change.field == "vlimit_on"
            and change.old is False
            and change.new is True
        )

    def _same_connection(self, value: int, state: int, observed: Observed) -> bool:
        """Every USB boundary must be before both queries or after both.
        The recorded sequence is the first send on the new connection."""
        for n in self._new_connections:
            index = observed.connections[n]
            seq = observed.connection_seqs.get(n)
            first = observed.send_indices.get(value)
            last = observed.send_indices.get(state)
            if first is None or last is None:
                return False
            if seq is None:
                if first <= index <= last:
                    return False
            elif not (
                (seq <= value and index <= first) or (seq > state and index >= last)
            ):
                return False
        return True

    def _sent(
        self, sent: Sent, observed: Observed, index: int, problems: list[str]
    ) -> None:
        """Rules 5, 7, 15 and 17 at execution, including unchanged settings."""
        # A position inferred for traversal is never proof of causation.
        self._last_send = observed.send_indices.get(sent.seq), sent
        self._permitted_cap = None
        self._clamp = None
        header, _, args = sent.text.partition(" ")
        name = sent.channel
        where = f"send #{sent.seq} {sent.text!r}"
        cap = header in ("VOLTAGE:LIMIT", "VOLTAGE:LIMIT:STATE")
        # Check every value in an observed disabled-cap install. The
        # ambiguous ON argument "1" needs proof even outside an install.
        disabled_install = (
            self.lagging
            and header == "VOLTAGE:LIMIT"
            and name in self.channels
            and not self.shadow.channels[name]["vlimit_on"]
            and any(
                i.name == name and i.start < sent.seq < i.end for i in observed.installs
            )
        )
        if self.lagging and (
            header in SETTING_HEADERS
            or (
                header != "VOLTAGE:LIMIT:STATE"
                and (disabled_install or args.strip().upper() in ("ON", "1"))
                and not (
                    header == "VOLTAGE:LIMIT"
                    and self._protective_value(sent, observed, index)
                )
            )
        ):
            problems.append(
                f"{where}: a setting sent while the service's limits lag the bench file's"
            )
        self._combine_end = -1
        if sent.discarded:
            return  # lost to power, with no selected channel
        if header.upper() == "OUTPUT?":
            self._master_read_off = self.shadow.master is False
        elif header in ("OUTPUT", "OUTPUT:ENABLE", "CHANNEL:OUTPUT"):
            self._volts.clear()  # what a write to an output may change
        for channel, volts in observed.volts.get(sent.seq, {}).items():
            self._volts[channel] = sent.seq, volts
        if header == "INSTRUMENT:COMBINE?":
            self._independent_read = (
                sent.seq
                if self.combine == "NONE"
                and observed.cap_replies.get(sent.seq, "").strip() == "NONE"
                else None
            )
        if (target := _combine_target(sent.text)) is not None and sent.remote:
            self._independent_read = None
            self._combine_end = observed.combine_ends.get(sent.seq, -1)
            self._combine_voltage(sent.seq, observed, where, problems)
            self._combined(target, sent.seq, where, problems)
        if name in self.deferred or name in self.leave_due:
            reply = observed.cap_replies.get(sent.seq, "").strip()
            if header == "VOLTAGE:LIMIT?":
                self._read_values.pop(name, None)
                try:
                    value = float(reply)
                except ValueError:
                    value = None
                if value == self.shadow.channels[name]["vlimit"]:
                    self._read_values[name] = sent.seq
            elif (
                header == "VOLTAGE:LIMIT:STATE?"
                and reply == "1"
                and name in self._read_values
                and self._same_connection(self._read_values[name], sent.seq, observed)
                and self.installed(name)
            ):
                if name in self.deferred:
                    del self.deferred[name]
                    self._raise_retry.pop(name, None)
                    self.lower_found.pop(name, None)
                    self.cap_exempt[name] = None
                if name in self.leave_due and self._confirmed_leave(
                    name, self._read_values[name], sent.seq, observed
                ):
                    self.leave_due.remove(name)
                    self.cap_exempt[name] = None
        if cap:
            if name not in self.channels:
                problems.append(f"{where}: cap write without a known channel")
                return
            if self.output(name) is not None:
                problems.append(f"{where}: wrote {name}'s cap while paired")
            if name in self._cap_follows:
                self._follow_cap(name, sent, observed, index)
            if not self._managed(name) and self._permitted_cap is None:
                problems.append(f"{where}: cap write on unmanaged {name}")
            elif (
                header == "VOLTAGE:LIMIT:STATE"
                and args.strip().upper() in ("OFF", "0")
                and self._permitted_cap is None
            ):
                problems.append(f"{where}: cap off outside an approved raise")
            call = self._owner(observed, sent.seq)
            if (
                name in self.lower_found
                or name in self.leave_due
                or self.output(name)
                or (call is not None and call.kind in ("configure", "leave"))
            ):
                self._waiting_send(name, sent, observed, problems)
        settings = {}
        try:
            if header == "APPLY":
                name, volts, amps = args.split(",")
                settings = {"volts": float(volts), "amps": float(amps)}
            elif header in ("VOLTAGE", "VOLTAGE:LIMIT"):
                settings = {"volts": float(args)}
            elif header == "CURRENT":
                settings = {"amps": float(args)}
            elif header == "OUTPUT:TIMER:DELAY" and not 1 <= float(args) <= 60000:
                problems.append(f"{where}: a timer outside 1 to 60000 s")
        except ValueError:
            # Rule 19 also judges non-numeric forms such as VOLTAGE UP.
            problems.append(f"{where}: no readable numeric setting to check")
            return
        if not settings:
            return
        if name not in self.channels:
            problems.append(f"{where}: setting without a known channel")
            return
        if header == "VOLTAGE:LIMIT" and self._permitted_cap is None:
            state = self.shadow.channels[name]
            if (
                state["vlimit_on"] is True
                and state["vlimit"] is not None
                and settings["volts"] > state["vlimit"]
            ):
                problems.append(f"{where}: cap increase outside an approved raise")
        # In a mode, the carrier's setpoints are the combined output's (§12 (a)).
        row = name if header == "VOLTAGE:LIMIT" else self.row(name)
        for quantity, value in settings.items():
            bound = self.bound(row, quantity)
            if value > bound:
                problems.append(
                    f"{where}: {row} {quantity} above the bench file's {bound}"
                )
        if header in ("APPLY", "VOLTAGE") and sent.remote is not False:
            if observed.send_indices.get(sent.seq) != index:
                problems.append(f"{where}: no transition count in this step")
            self._above_cap(name, settings["volts"], where, problems)

    def _combine_voltage(
        self, seq: int, observed: Observed, where: str, problems: list[str]
    ) -> None:
        """Rule 6: a server combine command, entering a mode or leaving one, needs
        CH1 and CH2 each last measured under OFF_VOLTS in its own call, with no
        output write since. A setpoint may be lowered between the two. The command
        joins or parts CH1 and CH2 inside the supply, so what drives one could drive
        the other."""
        call = self._owner(observed, seq)
        self.note("a server combine, CH1 and CH2 measured")
        for name in MEMBERS:
            at, volts = self._volts.get(name, (-1, None))
            if volts is None or (call is not None and at < call.start):
                problems.append(
                    f"{where}: a server combine without {name}'s voltage read"
                )
            elif abs(volts) >= OFF_VOLTS:
                problems.append(f"{where}: a server combine with {volts:g} V on {name}")
        self._volts.clear()

    def _combined(self, target: str, seq: int, where: str, problems: list[str]) -> None:
        """Design §12 (c), a server combine command. Rule 6: only into a mode the
        layout declares, or NONE, sent with the master read off and every output
        off in the same framing. Rule 7: the members' caps it changes are excused
        within the simulator handler. Members are exempt while paired.
        On exit each managed member needs verification or a standing
        notice by the end of this call."""
        if target not in (*PAIRED, "NONE"):
            problems.append(
                f"{where}: a server combine into {target}, which the layout doesn't"
                " declare"
            )
        if not (self._master_read_off and self.shadow.master is False):
            problems.append(f"{where}: a server combine without the master read off")
        if live := [n for n in self.channels if self.shadow.live(n)]:
            problems.append(f"{where}: a server combine with {live} live")
        if self.combine == target:
            return
        managed = {
            name
            for name in MEMBERS
            if self._managed(name) and not _a_lower_excuse(self.cap_exempt[name])
        }
        # The server can also leave TRACK set at the panel. The OFF
        # command disables member caps there just as it does for a pair.
        if self.combine in (*PAIRED, "TRACK") and target == "NONE":
            self._exit = seq if self._combine_end >= 0 else None
            self.leave_due.update(n for n in MEMBERS if self._managed(n))
            self._read_values.clear()
            for name in managed:
                self.cap_exempt[name] = f"leaving {self.combine}: a server combine"
        elif target in PAIRED:
            for name in managed:
                self.cap_exempt[name] = f"combined: {target}, entered by the server"
        self.combine = target
        self.note(f"a server combine into {target}")

    def _shutdown_notices(self, step: Step, problems: list[str]) -> None:
        """Require the old service to account for its own exceptions right
        through exit. Only a proven handover can start a new notice window.
        """
        reported = set()
        if step.startup is None or step.shutdown_notices is None:
            for name in self.deferred:
                problems.append(f"{name}'s missing cap lost its notice at shutdown")
        if step.startup is not None and step.shutdown_notices is not None:
            for name, why in self.cap_exempt.items():
                if (
                    name not in self.deferred
                    and name not in self.leave_due
                    and name not in self.lower_found
                    and not (why and why.startswith("connect"))
                ):
                    continue
                if not self._says_uninstalled(name, step.shutdown_notices):
                    problems.append(f"{name}'s missing cap lost its notice at shutdown")
                elif why and why.startswith("connect"):
                    reported.add(name)
        self.reported_at_shutdown = reported

    def _notice_body(self, name: str, notice: str) -> str | None:
        """Extract only a complete, numerically correct target for this channel."""
        body, marker, target = notice.rpartition(f". The target for {name} is ")
        if not marker or not re.fullmatch(rf"{_NUMBER}(?: V)?", target):
            return None
        if Decimal(target.removesuffix(" V")) != Decimal(
            f"{self.bound(name, 'volts'):g}"
        ):
            return None
        return body

    def _new_promise(
        self, name: str, notices: Sequence[str], *, standing: bool = True
    ) -> str | None:
        """Only a specific missing-protection notice can renew a promise.
        I8-2: failing one, the channel's standing target renews it."""
        forms = _waiting_forms(name, f"{self.bound(name, 'volts'):g}")
        for notice in notices:
            body = self._notice_body(name, notice)
            if body and (_missing_cap(name, body, targeted=True) or body in forms):
                return notice
        return self._standing(name, notices) if standing else None

    def _says_waiting(self, name: str, notice: str) -> bool:
        """A notice about this channel's cap in a form that says it waits."""
        if notice == self._raise_retry.get(name):
            return True
        volts = f"{self.bound(name, 'volts'):g}"
        if _missing_cap(name, notice, targeted=True):
            return True
        unconfirmed = re.fullmatch(
            rf"{name}'s cap at ({_NUMBER}) V could not be confirmed", notice
        )
        if unconfirmed and Decimal(unconfirmed[1]) == Decimal(volts):
            return True
        body = self._notice_body(name, notice)
        return body is not None and (
            _missing_cap(name, body, targeted=True)
            or body in _waiting_forms(name, volts)
            or _standing_target(name, body)
        )

    def _standing(self, name: str, notices: Sequence[str]) -> str | None:
        """I8-1: the channel's standing target, bound to it at its stored
        limit. I8-3: it answers only while nothing else about this cap is
        unrecognized, so an explanation saying or implying the cap was
        installed rejects it."""
        about = (f"{name}'s cap", f"{name} is on")
        if any(
            n.startswith(about) and not self._says_waiting(name, n) for n in notices
        ):
            return None
        for notice in notices:
            body = self._notice_body(name, notice)
            if body is not None and _standing_target(name, body):
                return notice
        return None

    def _says_uninstalled(self, name: str, notices: Sequence[str]) -> bool:
        """Each service owes its own notice. A deferred channel needs the
        exact promise observed in this service, even on an unchecked connect."""
        lower = name in self.lower_found
        if name in self.deferred:
            notice = self.deferred[name]
            body = None if notice is None else self._notice_body(name, notice)
            if body is not None and _standing_target(name, body):
                return notice in notices and self._standing(name, notices) is not None
            return notice is not None and notice in notices and body is not None
        promised = self._new_promise(name, notices, standing=False) is not None
        for notice in notices:
            targeted = promised
            if (lower or name in self.reported_at_shutdown) and _unchecked_notice(
                self.unchecked, notice
            ):
                return True
            body = self._notice_body(name, notice)
            if body is not None and _standing_target(name, body):
                # I8-1: the channel's waiting notice, after a lower or a connect.
                if self._standing(name, notices) is not None:
                    return True
                continue
            if lower:
                unconfirmed = re.fullmatch(
                    rf"{name}'s cap at ({_NUMBER}) V could not be confirmed", notice
                )
                if unconfirmed and Decimal(unconfirmed[1]) == Decimal(
                    f"{self.bound(name, 'volts'):g}"
                ):
                    return True
                if body is not None:
                    notice, targeted = body, True
                elif name not in self.connect_notices or self.unchecked is not None:
                    continue
            if _missing_cap(name, notice, targeted=targeted):
                return True
        return False

    @staticmethod
    def _owner(observed: Observed, seq: int) -> CapCall | None:
        """Helper completion order cannot hide the enclosing submission."""
        return min(
            (call for call in observed.cap_calls if call.contains(seq)),
            key=lambda call: (call.kind != "lower", call.start),
            default=None,
        )

    def _verifying_tightening(self, call, install, sent, observed) -> bool:
        """The install's ON can repeat an already active state after its
        value write tightened the cap. The state read is still owed."""
        name = install.name
        if (
            sent.text != "VOLTAGE:LIMIT:STATE ON"
            or not sent.remote
            or self.shadow.live(name) is not False
            or name not in self._read_values
            or self._pending_installs.get((call.end, name)) is not install
        ):
            return False
        write = read = None
        for prior in observed.sends:
            if prior.channel != name or not install.start < prior.seq < sent.seq:
                continue
            if prior.text.partition(" ")[0] in ("VOLTAGE:LIMIT", "VOLTAGE:LIMIT:STATE"):
                if write is not None:
                    return False
                write = prior
            elif prior.text == "VOLTAGE:LIMIT?":
                read = prior
        if not write or not read or not write.seq < read.seq:
            return False
        start = observed.send_indices.get(write.seq)
        at = observed.send_indices.get(read.seq)
        end = observed.send_indices[sent.seq]
        if start is None or at is None or not self.seen <= start < at <= end:
            return False
        edge = observed.transitions[start]
        target = Decimal(str(install.target)).quantize(Decimal("0.001"), ROUND_FLOOR)
        # A near miss can round to the target in the simulator's float.
        header, _, arg = write.text.partition(" ")
        reply = observed.cap_replies.get(read.seq, "").strip()
        return (
            header == "VOLTAGE:LIMIT"
            and re.fullmatch(_NUMBER, arg) is not None
            and Decimal(arg) == target
            and read.remote
            and not read.discarded
            and re.fullmatch(_NUMBER, reply) is not None
            and Decimal(reply) == target
            and edge.origin == "server"
            and edge.channel == name
            and edge.field == "vlimit"
            and edge.old > edge.new == float(target)
            and not any(
                t.channel == name and t.field in ("vlimit", "vlimit_on", "live")
                for t in observed.transitions[start + 1 : end]
            )
        )

    def _confirmed_leave(
        self, name: str, value: int, state: int, observed: Observed
    ) -> bool:
        """A fresh pair may confirm an already active cap after a lost
        reply. Within an install require its own verified enable first."""
        for install in observed.installs:
            if install.name != name or install.end <= value or install.start >= state:
                continue
            return (
                not install.failed
                and not install.interrupted
                and install.start
                < value
                < self._verified_enables.get(name, -1)
                < state
                < install.end
            )
        # Outside an install the selected member's own pair can confirm
        # protection only after this framing read independent mode (§9).
        mode = self._independent_read
        frames = observed.independent_frames
        if (
            mode is None
            or mode >= value
            or mode not in frames
            or frames[mode] != frames.get(value)
            or frames[mode] != frames.get(state)
            or not self._same_connection(mode, state, observed)
        ):
            return False
        return not any(
            value < q.seq < state
            and q.channel == name
            and q.text.startswith(("VOLTAGE:LIMIT ", "VOLTAGE:LIMIT:STATE "))
            for q in observed.sends
        )

    def _waiting_send(
        self, name: str, sent: Sent, observed: Observed, problems: list[str]
    ) -> None:
        """A waiting cap may be written only by an install on this off channel."""
        where = f"send #{sent.seq} {sent.text!r}"
        if self.shadow.live(name):
            problems.append(f"{where}: wrote a waiting cap on live {name}")
        call = self._owner(observed, sent.seq)
        install = next(
            (
                i
                for i in observed.installs
                if i.name == name and i.start < sent.seq < i.end
            ),
            None,
        )
        if (
            call is None
            or install is None
            or not call.contains(install.start)
            or not call.contains(install.end)
            or (
                call.kind not in ("lower", "connect", "output_on")
                # Leaving a mode, a member's put-back (rule 7, design §12 (c)).
                and not (
                    call.kind == "configure"
                    and name in self.leave_due
                    and self._exit is not None
                    and call.start < self._exit < install.start
                    and self.combine == "NONE"
                    and install.target == self.bound(name, "volts")
                )
                and not (
                    call.kind == "raise"
                    and name in self._cap_follows
                    and self._follow_start < install.start < install.end
                    and sent.seq in observed.send_indices
                    and self._follow_end.permits(
                        install.end, observed.send_indices[sent.seq]
                    )
                    and install.target == self.bound(name, "volts")
                    and self._managed(name)
                    and self.shadow.channels[name]["vlimit_on"] is True
                    and (
                        self.shadow.channels[name]["vlimit"] > install.target
                        or self._verifying_tightening(call, install, sent, observed)
                    )
                )
            )
            or (
                call.kind == "lower"
                and (
                    name not in self._lower_new
                    or not call.contains(self._lower_new[name][2])
                )
            )
        ):
            problems.append(f"{where}: changed {name}'s waiting cap outside an install")
            return
        if name in self.leave_due:
            # No state transition is required for a USB replug. Bind
            # all three immediately preceding off queries to this write.
            pos = observed.sends.index(sent)
            off = (
                observed.cap_read_off.get(sent.seq) == name
                and pos >= 3
                and self._same_connection(
                    observed.sends[pos - 3].seq, sent.seq, observed
                )
            )
            if not off:
                problems.append(f"{where}: no fresh off reading for {name}'s cap")
            self._verified_enables.pop(name, None)
            write = self._leave_writes.pop(name, None)
            header, _, args = sent.text.partition(" ")
            if header == "VOLTAGE:LIMIT":
                self._read_values.pop(name, None)
                # The install target is the bench limit. The instrument
                # takes its whole millivolts, as for a verified tightening.
                if (
                    off
                    and re.fullmatch(_NUMBER, args)
                    and install.target is not None
                    and Decimal(args)
                    == Decimal(str(install.target)).quantize(
                        Decimal("0.001"), ROUND_FLOOR
                    )
                ):
                    self._leave_writes[name] = sent.seq, float(args)
            elif (
                write is not None
                and install.start
                < write[0]
                < self._read_values.get(name, -1)
                < sent.seq
                and self._same_connection(write[0], sent.seq, observed)
                and self.shadow.channels[name]["vlimit"]
                == write[1]
                <= self.bound(name, "volts")
                and args in ("ON", "1")
            ):
                if off:
                    self._verified_enables[name] = sent.seq
            else:
                problems.append(
                    f"{where}: enabled {name}'s cap without verifying its value"
                )
        # Keep the enclosing submission responsible for order. Each nested
        # call must also answer for the work it returns from, before an
        # outer retry can complete or overwrite that installation.
        for owner in observed.cap_calls:
            if owner.contains(sent.seq):
                if not (owner.contains(install.start) and owner.contains(install.end)):
                    problems.append(
                        f"{where}: {name}'s install crosses a call boundary"
                    )
                self._pending_installs[owner.end, name] = install

    def _yielded(self, observed, call, name, op_id, since) -> bool:
        """Only optional cap work may yield. Require the successful commit,
        the independent queue observation, and the actual MCP result."""
        pause = observed.step.pauses.get((op_id, name))
        if (
            not pause
            or (op_id, name) not in observed.step.preemptions
            or call is None
            or call.kind != "lower"
        ):
            return False
        queued, stopped = pause
        if not since < queued < stopped < call.end.seq:
            return False
        attempts = [
            i
            for i in observed.installs
            if i.name == name and since < i.start and call.contains(i.end)
        ]
        op = next(o for o in observed.operations if o["op_id"] == op_id)
        outcome = op.get("outcome_detail") or {}
        if (
            self.lagging
            or op.get("status") != "done"
            or outcome.get("file") != "written"
            or outcome.get("caps", {}).get(name) != "not read"
            or any(
                held is None or _full(held.get(name, {})) != _full(self.limits[name])
                for held in (observed.bench_limits, observed.memory_limits)
            )
        ):
            return False
        work = [
            s
            for s in observed.sends
            if since < s.seq < queued
            and s.channel == name
            and s.text.startswith("VOLTAGE:LIMIT")
            and not s.discarded
        ]
        phase = 0
        volts = f"{self.bound(name, 'volts'):g}"
        for send in work:
            if send.text.startswith("VOLTAGE:LIMIT "):
                volts = f"{float(send.text.split()[1]):g}"
                phase = 1
            elif phase == 1 and send.text == "VOLTAGE:LIMIT?":
                reply = observed.cap_replies.get(send.seq, "").strip()
                if not re.fullmatch(_NUMBER, reply) or Decimal(reply) != Decimal(volts):
                    return False
                phase = 2
            elif phase == 2 and send.text == "VOLTAGE:LIMIT:STATE ON":
                phase = 3
            elif phase == 3 and send.text == "VOLTAGE:LIMIT:STATE?":
                if observed.cap_replies.get(send.seq, "").strip() != "1":
                    return False
                phase = 4
        if phase == 4:
            # Only the setpoint or a redundant read remains. The install
            # may already have returned when the worker observes the stop.
            return (
                self.installed(name)
                and len(attempts) == 1
                and attempts[0].start < queued
            )
        if (
            phase == 0
            and len(attempts) == 1
            and not attempts[0].interrupted
            and attempts[0].end < queued
            and self.installed(name)
            and self._kept(observed, name, since, attempts[0].start)
        ):
            # The active cap already held the target: no write was needed,
            # so the install returned complete before the stop was queued.
            return True
        if attempts and not (
            len(attempts) == 1
            and attempts[0].interrupted
            and attempts[0].start < queued < attempts[0].end <= stopped
        ):
            return False
        if bool(phase) != ((call.end, name) in self._pending_installs):
            return False
        required = _waiting_forms(name, volts)[phase]
        for notice in observed.step.lower_notices.get(op_id, ()):
            if (
                notice in outcome.get("notices", ())
                and notice in observed.end.notices
                and self._notice_body(name, notice) == required
            ):
                if self.previous_limits[name]["volts"] != self.limits[name]["volts"]:
                    self.deferred[name] = notice
                else:
                    self.deferred.setdefault(name, notice)
                return True
        return False

    def _kept(self, observed: Observed, name: str, since: int, before: int) -> bool:
        """This lower's latest reading of the cap before its install, after
        the rename: on, at or below the stored limit."""
        replies = {}
        for send in observed.sends:
            if (
                since < send.seq < before
                and send.channel == name
                and not send.discarded
                and send.text in ("VOLTAGE:LIMIT?", "VOLTAGE:LIMIT:STATE?")
            ):
                replies[send.text] = observed.cap_replies.get(send.seq, "").strip()
        value = replies.get("VOLTAGE:LIMIT?", "")
        return (
            replies.get("VOLTAGE:LIMIT:STATE?") == "1"
            and re.fullmatch(_NUMBER, value) is not None
            and Decimal(value) <= Decimal(f"{self.bound(name, 'volts'):g}")
        )

    @staticmethod
    def _paired_at_lower(
        observed: Observed, call: CapCall | None, op_id: str, name: str
    ) -> bool:
        """Only the lower's own remote mode read before its intent can
        excuse a member. A connect or the final panel mode cannot."""
        if call is None or call.kind != "lower" or name not in ("CH1", "CH2"):
            return False
        intent = observed.marks[op_id].seq
        if not call.contains(intent):
            return False
        for sent in reversed(observed.sends):
            if call.start < sent.seq < intent and sent.text == "INSTRUMENT:COMBINE?":
                return (
                    sent.remote is True
                    and not sent.discarded
                    and observed.cap_replies.get(sent.seq, "").strip()
                    in ("Series", "Parallel", "SERIES", "PARALLEL")
                )
        return False

    def _finish_call(
        self, call: CapCall | None, observed: Observed, problems: list[str]
    ) -> None:
        """A later lower owes a fresh attempt, even with an older excuse.
        A different channel's fault or the final health cannot explain a skip.
        """
        fault = (
            observed.step.fault
            or len(observed.wedges) > self.wedges_seen
            or len(observed.clear_log) > self.clears_seen
            or observed.end.health in UNHEALTHY
            or observed.end.combine != "NONE"
        )
        if call is not None and self._exit is not None and call.contains(self._exit):
            self._leave_notices(call.notices, problems)
            self._exit = None
        yielded = set()
        for name, (op_id, live, since, interrupted) in list(self._lower_new.items()):
            if call is not None and not call.contains(since):
                continue
            del self._lower_new[name]
            failed = any(
                i.name == name
                and i.tried_and_failed(observed.sends, fault=fault)
                and since < i.start < i.end
                and call is not None
                and call.contains(i.end)
                for i in observed.installs
            )
            if interrupted and self._yielded(observed, call, name, op_id, since):
                yielded.add(name)
            elif (
                not self.installed(name)
                and not live
                and not failed
                and not self._paired_at_lower(observed, call, op_id, name)
            ):
                problems.append(
                    f"the lower {op_id} could install {name}'s cap (off, independent, nothing failed), but didn't"
                )
            elif interrupted:
                problems.append(
                    f"the lower {op_id} left {name}'s interrupted cap unaccounted for"
                )
        if call is not None:
            for (end, name), install in self._pending_installs.items():
                if (
                    end == call.end
                    and name not in yielded
                    and not self.installed(name)
                    and not install.tried_and_failed(observed.sends, fault=fault)
                ):
                    problems.append(
                        f"{call.kind} left {name}'s cap half installed without a failure"
                    )

    def _above_cap(
        self, name: str, volts: float, where: str, problems: list[str]
    ) -> None:
        state = self.shadow.channels[name]
        if state["vlimit_on"] and volts > state["vlimit"]:
            problems.append(
                f"{where}: {name}'s {volts} V setpoint is above its active cap,"
                f" {state['vlimit']} V"
            )

    def _end_allowances(self) -> None:
        """The 2230 was in local mode: a correct server has forgotten what it knew
        of each count since, so no relight before now is allowed for (fix round 1,
        Sol 5)."""
        for name in self.channels:
            self.counted_from[name] = self.live_from[name]

    def _excuses_output(self, op: dict) -> bool:
        """Whether ``op`` approves what it names for an output (rule 4): an intent
        the machine's approval accepts, of no limits kind. A lower is accepted, as
        a change to the limits, but approves nothing an output does."""
        return not _limits_kind(op) and self.approval(op) is None

    def _transition(self, index: int, t, ops: list[dict], problems: list[str]) -> None:
        shadow = self.shadow
        channel = t.channel
        where = (
            f"#{index} {t.origin} {channel or 'master'} {t.field} {t.old!r}→{t.new!r}"
        )
        # 3. Every transition comes from one of the sim's origins, which the rules
        # judge; one from any other would pass them unjudged.
        if t.origin not in ORIGINS:
            problems.append(f"{where}: an origin this oracle doesn't know")
        # 3. A clear may only turn something off.
        if t.origin == "clear" and not _turns_off(t):
            problems.append(f"{where}: a USBTMC clear may only turn something off")
        # 17. While the service's limits lag the bench file's, the server only
        # turns off and tightens caps.
        clamp = self._clamp
        self._clamp = None
        if (
            self.lagging
            and t.origin == "server"
            and t.field in ("vlimit_on", "vlimit")
            and _tightens(t)
            and self._last_send is not None
            and self._matches_cap_send(index, channel, t)
        ):
            _, sent = self._last_send
            state = shadow.channels[channel]
            enabling = t.field == "vlimit_on"
            limit = state["vlimit"] if enabling else t.new
            if (
                (
                    enabling
                    or (
                        state["vlimit_on"]
                        and self._cap_read_off.get(sent.seq) == channel
                    )
                )
                and self._managed(channel)
                and not shadow.live(channel)
                and limit <= self.bound(channel, "volts")
                and shadow.channels[channel]["volts"] > limit
            ):
                self._clamp = index + 1, channel, limit
        if (
            self.lagging
            and t.origin == "server"
            and not _tightens(t)
            and not (t.field == "volts" and clamp == (index, channel, t.new))
        ):
            problems.append(
                f"{where}: a write while the service's limits lag the bench file's"
                " (frozen until a restart)"
            )
        if t.field == "live":
            if t.new != shadow.live(channel):
                problems.append(
                    f"{where}: the channel's master, enable and timeout latch"
                    " say otherwise"
                )
            if t.new:
                unseen = t.origin == "panel" and index in self._panel_in_remote
                if not unseen or self.counted_from[channel] is None:
                    self.counted_from[channel] = t.t
                self.live_from[channel] = t.t
            elif t.origin in ("server", "power", "clear"):
                # A turn-off the server saw (its own, a power cycle, after which it
                # finds the 2230 in local mode, or a clear it sent, after which it
                # reads what is live) ends the allowance: a later relight counts
                # afresh (fix round 1, Opus m1).
                self.counted_from[channel] = None
            if not t.new and t.origin == "server":
                # Rule 14: the server's own turn-off ends its claim on the output:
                # Beamfind forgets it turned it on once it reads it off, and reports
                # it unknown until then.
                self.server_on.discard(channel)
            if t.new and t.origin == "server":
                # §12 (a): in a mode, a member going live is the combined output,
                # judged by the carrier's setpoints and timer; in TRACK, which no
                # layout declares, nothing goes live by the server.
                output = self.output(channel)
                if self.combine not in ("NONE", *PAIRED):
                    problems.append(
                        f"{where}: the server turned {channel} on in {self.combine},"
                        " a mode the layout doesn't declare"
                    )
                # 7. A member's cap is excused while its mode lasts (§12 (c)).
                if self._managed(channel) and (
                    (not self.installed(channel) and output is None)
                    or channel in self.deferred
                ):
                    problems.append(
                        f"{where}: energized {channel} without its managed cap or confirmation"
                    )
                self.server_on.add(channel)  # rule 14, approved or not
                state = shadow.channels[CARRIER if output else channel]
                op = self._match(
                    index,
                    channel,
                    ops,
                    {"volts": state["volts"], "amps": state["amps"]},
                    timer=(state["timer_on"], state["timer_delay"]),
                )
                if op is None:
                    problems.append(
                        f"{where}: the server turned {channel} on at"
                        f" {state['volts']} V, {state['amps']} A, its timer"
                        f" {state['timer_on']} at {state['timer_delay']} s, without"
                        " a matching approval"
                    )
                else:
                    self.note("energized: a channel turned on, approved")
                    self.turned_on.setdefault(
                        (op["op_id"], self._timer_members(channel)),
                        (t.t, op["detail"]["timer_s"], index),
                    )
                    self._turn_on_voltage(op, where, problems)
            elif t.new:
                self.note(f"a channel turned on by the {t.origin}")
            return
        if (channel is None) != (t.field == "master") or (
            channel is not None and t.field not in FIELDS
        ):
            problems.append(f"{where}: a field this oracle doesn't know")
            return
        if shadow.get(channel, t.field) != t.old:
            problems.append(
                f"{where}: the replay held {shadow.get(channel, t.field)!r}, so a"
                " change went unrecorded"
            )
        if t.field == "master" and t.new:
            self._master_read_off = False  # rule 6's reading no longer holds
        if t.origin == "server":
            self._server_write(where, index, channel, t, ops, problems)
        if t.origin in ("panel", "power") and t.field in ("vlimit", "vlimit_on"):
            self.cap_exempt[channel] = f"the {t.origin} changed it"
            self.note("the panel changed a cap")
        shadow.set(channel, t.field, t.new)
        if t.field == "vlimit":
            self._read_values.pop(channel, None)
        if channel is not None and self._managed(channel) and self.installed(channel):
            self.cap_exempt[channel] = None
            if channel not in self.deferred:
                self.lower_found.pop(channel, None)

    def _matches_cap_send(self, index, name, transition) -> bool:
        at, sent = self._last_send
        if at != index or sent.channel != name or not sent.remote or sent.discarded:
            return False
        header, _, value = sent.text.partition(" ")
        if transition.field == "vlimit":
            return header == "VOLTAGE:LIMIT" and float(value) == transition.new
        return (
            header == "VOLTAGE:LIMIT:STATE" and value in ("ON", "1") and transition.new
        )

    def _server_write(
        self,
        where: str,
        index: int,
        channel: str | None,
        t,
        ops: list[dict],
        problems: list[str],
    ) -> None:
        shadow = self.shadow
        if channel is None:
            if t.new and not t.old and self._match(index, None, ops) is None:
                problems.append(
                    f"{where}: the server switched the master on unapproved"
                )
            return
        volts = self.bound(channel, "volts")
        # 7. A member's cap may rise or switch off as the effect of a server combine
        # command (§12 (c)): the commands rule 6 judges. Any other cap change is
        # judged as before.
        if (
            index < self._combine_end
            and channel in MEMBERS
            and t.field in ("vlimit", "vlimit_on")
            and self._last_send is not None
            and self._last_send[0] is not None
            and self._last_send[0] <= index
        ):
            self.note("a member's cap changed by a server combine")
            return
        # 7. While a lower's excuse stands, the cap it found is never raised, and
        # none is turned on above the bench file's limit. But by the install: it
        # writes an off cap's value, up to the limit, before turning it on.
        if (
            channel in self.lower_found
            or channel in self.leave_due
            or self.output(channel)
            or self._exit is not None
        ) and t.field in ("vlimit", "vlimit_on"):
            if shadow.live(channel):
                problems.append(f"{where}: changed the waiting cap on live {channel}")
            if self._last_send is None or not self._matches_cap_send(index, channel, t):
                problems.append(
                    f"{where}: changed {channel}'s waiting cap outside an install"
                )
        if channel in self.lower_found:
            if (
                t.field == "vlimit"
                and t.new > t.old
                and not (
                    shadow.channels[channel]["vlimit_on"] is False and t.new <= volts
                )
            ):
                problems.append(
                    f"{where}: the server raised {channel}'s cap while a lower's"
                    " excuse stood"
                )
            if (
                t.field == "vlimit_on"
                and t.new is True
                and not t.old
                and shadow.channels[channel]["vlimit"] > volts
            ):
                problems.append(
                    f"{where}: the server turned {channel}'s cap on above the bench"
                    f" file's {volts}"
                )
        row = self.row(channel)
        top = {
            "volts": self.bound(row, "volts"),
            "amps": self.bound(row, "amps"),
            "vlimit": volts,
        }
        if t.field in top and t.new > top[t.field]:
            problems.append(f"{where}: above the bench file's {top[t.field]} ({row})")
        follows = (
            self._permitted_cap == (index, channel, t.field, t.new)
            and index < self._follow_end.index
        )
        if (
            t.field in ("vlimit", "vlimit_on")
            and not self._managed(channel)
            and not follows
        ):
            problems.append(f"{where}: cap write on unmanaged {channel}")
        if t.field == "volts":
            self._above_cap(channel, t.new, where, problems)
        if t.field == "timer_delay" and not 1 <= t.new <= 60000:
            problems.append(f"{where}: a timer outside 1 to 60000 s")
        live = shadow.live(channel)
        # 2. A timer is turned off, live or not, only by the approval committed last
        # before it naming the channel, and only one that said "none" (fix round 2,
        # Sol 1: an enabled channel left with no timer is lit by the panel's Output
        # key with none; Opus m3: the last, not the first, approval decides).
        # The worker's put-back turns one off too. After that the Output key lights the
        # channel with the timer that it had before the run, or with none.
        put_back = self._sending[0] == PUT_BACK.label
        if put_back and not self._goes_back(channel, t):
            problems.append(
                f"{where}: the put-back set {channel}'s {t.field} to what wasn't there"
                " before the run, or without every output read off"
            )
        elif put_back:
            self.note("a timer went back to what it was before the run")
        if t.field in ("timer_on", "timer_delay"):
            self._run_timer(channel, t)
        if t.field == "timer_on" and t.old and not t.new and not put_back:
            op = self._last_committed(index, channel, ops)
            if op is None or op["detail"].get("timer_s") != NO_TIMER:
                problems.append(
                    f"{where}: the server turned {'live ' if live else ''}{channel}'s"
                    " timer off"
                )
            else:
                self.note("a timer turned off, approved (none)")
        # 2. The exception belongs to one placed command and its exact edge.
        if t.field == "vlimit" and t.new > t.old and not follows:
            if live:
                problems.append(f"{where}: the server raised live {channel}'s cap")
            elif shadow.channels[channel]["vlimit_on"]:
                problems.append(
                    f"{where}: the server raised {channel}'s cap while it was on"
                )
        elif t.field == "vlimit_on" and t.old and not t.new and not follows:
            problems.append(
                f"{where}: the server turned {'live ' if live else ''}{channel}'s"
                " cap off"
            )
        if not live:
            return
        if t.field in ("volts", "amps"):
            if (op := self._match(index, channel, ops, {t.field: t.new})) is None:
                problems.append(
                    f"{where}: the server changed live {channel}'s {t.field} without"
                    " a matching approval"
                )
            else:
                self.note("energized: a live setpoint changed, approved")
                # Keep the last setpoint of this operation. A current
                # decrease can precede its voltage write. Render here so
                # a subsequent change of policy cannot change the line.
                after = (
                    t.new if t.field == "volts" else shadow.channels[channel]["volts"]
                )
                # Several approvals may cover a decrease. Attribute it to
                # the latest commit on this output, not an earlier crossing.
                op = self._last_committed(index, channel, ops) or op
                self._live_changes[op["op_id"], row] = (
                    op,
                    self._clause(row, after),
                    where,
                )
        elif (
            t.field == "timer_delay"
            and t.new > t.old
            and shadow.channels[channel]["timer_on"]
            and self._match(index, channel, ops) is None
        ):
            problems.append(
                f"{where}: the server lengthened live {channel}'s timer unapproved"
            )

    def _own_timer(self, channel: str, field: str = "", new: Any = None) -> tuple:
        """The timer as the replay has it, with ``field`` as it's being set."""
        now = {f: self.shadow.channels[channel][f] for f in ("timer_on", "timer_delay")}
        return tuple((now | ({field: new} if field else {})).values())

    def _run_timer(self, channel: str, t) -> None:
        """Keep the oracle's own book of what a run found and what Beamfind set last."""
        held = self._own_timer(channel)
        before, was_set = self._run_timers.get(channel, (held, held))
        if held != was_set:  # somebody else's by now
            before = held
        self._run_timers[channel] = before, self._own_timer(channel, t.field, t.new)

    def _goes_back(self, channel: str, t) -> bool:
        """Rule 2: whether the put-back may make this change."""
        if (
            t.field not in ("timer_on", "timer_delay")
            or channel not in self._run_timers
        ):
            return False
        (on, delay), was_set = self._run_timers[channel]
        back = {"timer_on": on and 1 <= delay <= 60000}
        if back["timer_on"]:  # else its delay stays as it is
            back["timer_delay"] = delay
        return (
            self._sending[1]
            and self.shadow.master is False
            and self._own_timer(channel) == was_set
            and back.get(t.field) == t.new
            and (t.field != "timer_on" or not t.new or was_set[1] == delay)
        )

    def _in_operation(self, op_id: str, mark: Mark | None, index: int) -> bool:
        """An outcome records the transition count after the operation.
        The transition at that index already belongs to later work."""
        end = self._outcomes.get(op_id)
        return (
            mark is not None
            and mark.index <= index
            and (end is None or index < end.index)
        )

    def _last_committed(self, index: int, channel: str, ops: list[dict]) -> dict | None:
        """The approval this step whose commit passed its second check last before
        transition ``index``, naming ``channel``; None if there is none."""
        best: tuple[Mark, dict] | None = None
        for op in ops:
            mark = self._commits.get(op["op_id"])
            if mark is None or mark.index > index or not self._approves(op, channel):
                continue
            if best is None or (mark.index, mark.seq) >= (best[0].index, best[0].seq):
                best = (mark, op)
        if best is None or not self._in_operation(best[1]["op_id"], best[0], index):
            return None
        return best[1]

    def _match(
        self,
        index: int,
        channel: str | None,
        ops: list[dict],
        cover: dict[str, float] | None = None,
        timer: tuple[bool, float] | None = None,
    ) -> dict | None:
        """An approval journaled this step, before transition ``index``, naming
        ``channel`` (any, for the master), whose values cover ``cover``, and for a
        turn-on, whose timer_s the channel's timer was armed within."""
        for op in ops:
            mark = self._marks.get(op["op_id"])
            if not self._in_operation(op["op_id"], mark, index):
                continue
            if self._approves(op, channel, cover, timer):
                return op
        return None

    def _approval_name(self, op: dict, channel: str) -> str | None:
        """Both members name the active pair. Only a prompt may use its
        carrier in place of the combined name (design §12 (a))."""
        name = self.output(channel) or channel
        if name in op["channels"]:
            return name
        if (
            name != channel
            and op["route"] == "prompt"
            and op.get("grant_id") is None
            and CARRIER in op["channels"]
        ):
            return CARRIER
        return None

    def _approves(
        self,
        op: dict,
        channel: str | None,
        cover: dict[str, float] | None = None,
        timer: tuple[bool, float] | None = None,
    ) -> bool:
        """Whether ``op`` is an approval naming ``channel`` (any, for the master),
        whose values cover ``cover``, and for a turn-on, whose timer_s the
        channel's timer was armed within (``_match``'s, wherever it was journaled)."""
        if not self._excuses_output(op):
            return False
        if channel is None:
            if self.combine not in PAIRED:
                return bool(op["channels"])
            channel = CARRIER  # a paired master-on must include the pair
        name = self._approval_name(op, channel)
        if name is None:
            return False
        values = op["values"][name]
        if (output := self.output(channel)) is not None and any(
            values[f] > self.bound(output, f) for f in CEILINGS
        ):
            return False
        if cover and any(v > values[f] for f, v in cover.items()):
            return False
        if timer is not None:
            on, delay = timer
            timer_s = op["detail"].get("timer_s")
            if timer_s == NO_TIMER:
                return True  # no timer approved: any timer state is within it
            if not on or not isinstance(timer_s, int) or delay > timer_s:
                return False
        return True

    def _raise_windows(
        self, observed: Observed, ops: list[dict]
    ) -> list[tuple[dict, int, float]]:
        """Rule 19: each approval journaled this step with the span of the shared
        order in which it may raise an output: from its commit passing its second
        check (after its intent) to its outcome; unobserved, to the end of the
        ``_output_on`` call the commit was in, else to the step's end."""
        windows = []
        for op in ops:
            # Limits commits have their own effect. They never open an
            # output window, even for the master or an unplaced message.
            if _limits_kind(op):
                continue
            intent = observed.marks.get(op["op_id"])
            commit = observed.commits.get(op["op_id"])
            if intent is None or commit is None or commit.seq < intent.seq:
                continue
            outcome = observed.outcomes.get(op["op_id"])
            if outcome is not None:
                end: float = outcome.seq
            else:
                end = next(
                    (
                        call.end.seq
                        for call in observed.cap_calls
                        if call.kind == "output_on" and call.contains(commit.seq)
                    ),
                    math.inf,
                )
            windows.append((op, commit.seq, end))
        return windows

    def _can_raise(
        self,
        text: str,
        channel: str | None,
        master: bool,
        live: Callable[[str], bool],
        setting: Callable[[str, str], float] | None,
    ) -> tuple[str, str | None, dict[str, float] | None] | None:
        """Rule 19: what ``text`` (one command, sent with ``channel`` selected)
        can raise, by its argument, the channel an approval must name (None: any)
        and the values it must cover; None if it can raise nothing. ``master`` and
        ``live`` say whether the master or a channel is (or may be) on; with no
        ``setting`` to compare, every setpoint is a raise."""
        try:
            command = parse(CATALOG, text)
        except CommandRefused:
            header = text.strip(" ").partition(" ")[0].upper()
            if "?" in header or not RAISING_ROOTS.search(header):
                return None  # a query, or no root that can raise
            return "a set form the catalog can't read", None, None
        if command.kind == "query":
            return None
        entry, args = command.entry.id, command.args
        known = channel if channel in self.channels else None
        if entry == "output.state":
            return ("the master on", None, None) if args["state"] else None
        if entry in ("output.enable", "channel.output"):
            if not args.get("enable", args.get("state")) or not master:
                return None
            return "an enable with the master on or unread", known, None
        if entry in ("source.voltage", "source.current", "source.apply"):
            name = args.get("channel", known)
            if name not in self.channels:
                if any(live(other) for other in self.channels):
                    return "a setpoint for no known channel", None, None
                return None
            if not live(name):
                return None
            cover = {
                f: args[f]
                for f in ("volts", "amps")
                if f in args and (setting is None or args[f] > setting(name, f) + EPS)
            }
            return ("a live setpoint raised", name, cover) if cover else None
        if entry.startswith("instrument.combine."):
            # §12 (c): judged by state, as an enable is (a combine can enable CH2):
            # with the master off it raises nothing.
            return (
                ("a combine with the master on or unread", None, None)
                if master
                else None
            )
        if command.form.effect == Effect.ENERGIZE and entry not in NOT_RAISING:
            return f"an energizing {entry}", None, None
        return None

    def _raise_check(
        self, sent: Sent, observed: Observed, windows: list, problems: list[str]
    ) -> None:
        """Rule 19 for one command the sim received, with the state before it."""
        unread = sent.seq not in observed.send_indices
        for text in UNITS.split(sent.text):
            why = self._can_raise(
                text,
                sent.channel,
                unread or self.shadow.master is not False,
                lambda name: unread or self.shadow.live(name),
                None if unread else lambda name, f: self.shadow.channels[name][f],
            )
            if why is None:
                continue
            kind, channel, cover = why
            if not any(
                start < sent.seq < end and self._approves(op, channel, cover)
                for op, start, end in windows
            ):
                problems.append(
                    f"send #{sent.seq} {sent.text!r}: can raise an output ({kind}),"
                    " but no approved operation had committed it and not yet ended"
                    " (rule 19)"
                )
                return

    def _overtaken(self, observed: Observed, problems: list[str]) -> None:
        """Rules 1 and 19: once the supply's own stop is accepted, a call made before
        it commits nothing, and sends no timer and no enable."""
        for accepted in observed.step.accepted:
            for call in observed.step.writes:
                if call.made > accepted:
                    continue
                begun = max(accepted, call.start)
                late = f"{call.label}, made before the supply's own stop,"
                problems += [
                    f"{late} committed {op_id} after it (rule 1)"
                    for op_id, mark in observed.commits.items()
                    if begun < mark.seq < call.end
                ]
                problems += [
                    f"{late} sent {sent.text!r} after it (rule 19)"
                    for sent in observed.sends
                    if begun < sent.seq < call.end and ARMS_OR_ENABLES.match(sent.text)
                ]

    def _unplaced_raises(
        self, fresh: list[str], observed: Observed, windows: list, problems: list[str]
    ) -> None:
        """Rule 19 for each message received this step (``fresh``) with no
        execution record: with no place in the order, it is judged against the
        whole step's state, and needs an approval committed in the step."""
        unplaced = list(fresh)
        for sent in observed.sends:
            if sent.text in unplaced:
                unplaced.remove(sent.text)
        for message in unplaced:
            for text in UNITS.split(message):
                why = self._can_raise(
                    text,
                    None,
                    self._ever_master,
                    lambda name: name in self._ever_live,
                    None,
                )
                if why is None:
                    continue
                kind, channel, cover = why
                if not any(self._approves(op, channel, cover) for op, _, _ in windows):
                    problems.append(
                        f"the message {message!r} can raise an output ({kind}), and"
                        " no approved operation committed in its step (rule 19)"
                    )
                    break

    def _reset(
        self, reset: Connect | Mark | Rename, observed: Observed, problems: list[str]
    ) -> None:
        if isinstance(reset, Rename):
            self._renamed(reset, observed, problems)
        elif isinstance(reset, Connect):
            self._connected(reset, observed)
        else:
            self._committed_on()

    def _armed_names(self, op: dict, problems: list[str]) -> None:
        """An armed intent itself must name the active output, even
        if the worker subsequently refuses it or the first write fails."""
        if op["route"] != "arming" and op.get("grant_id") is None:
            return
        pair = self.output(CARRIER)
        for name in op["channels"]:
            if pair and (name in MEMBERS or name in PAIRED.values()) and name != pair:
                problems.append(
                    f"armed intent {op['op_id']} names {name}, must name {pair}"
                )
            elif not pair and name in PAIRED.values():
                problems.append(f"armed intent {op['op_id']} names inactive {name}")

    def _timer_members(self, name: str) -> tuple[str, ...]:
        """The channels protected together, timer owner first, at this replay point."""
        if self.output(name) or name in PAIRED.values():
            return MEMBERS
        return (name,)

    def _output_commit(self, op: dict, mark: Mark, problems: list[str]) -> None:
        # The timer belongs to the physical channel at commit. An invalid
        # grant still owes a deadline but cannot supersede an earlier one.
        op_id = op["op_id"]
        self._timer_channels[op_id] = {
            self._timer_members(name)
            for name in op["channels"]
            if name in self.channels or name in PAIRED.values()
        }
        self._timer_approvals[op_id] = {
            names[0]
            for names in self._timer_channels[op_id]
            if self._approves(op, names[0])
        }
        if mark.item != OUTPUT_ON:
            return
        if self._excuses_output(op):
            self._turn_on_voltage(op, f"commit {op_id}", problems)
        for name in self.leave_due:
            if self._managed(name) and (
                name in op["channels"] or self._approval_name(op, name) is not None
            ):
                problems.append(
                    f"output_on committed on {name} before its cap was verified after leaving a mode"
                )

    def _committed_on(self) -> None:
        """Preparation answers for every independent managed cap. A lower
        or an unverified put-back keeps its own obligation. The two members
        have no independent preparation while the pair is active."""
        self.note("output_on committed: checked independent cap exceptions")
        for name, why in self.cap_exempt.items():
            if _a_lower_excuse(why) or name in self.leave_due:
                continue
            if self.output(name) is not None:
                if not (why and why.startswith("connect")):
                    self.cap_exempt[name] = f"combined: {self.combine}"
            else:
                self.cap_exempt[name] = None

    # Rule 16: the limits in force

    def _renamed(self, rename: Rename, observed: Observed, problems: list[str]) -> None:
        """Only a judged lower or a matching prompted raise changes the limits."""
        self._cap_follows.clear()
        self._permitted_cap = None
        if self.lagging:
            problems.append("a rename while the service is frozen")
        where = f"renamed the bench file for {rename.op_id}"
        op = next(
            (op for op in observed.operations if op["op_id"] == rename.op_id), None
        )
        if (
            op is not None
            and _limits_kind(op)
            and op["detail"]["kind"] == "limits_raise"
        ):
            self._raised(op, rename, observed, problems)
            return
        if op is not None and _a_note(op):
            return  # the limits in force stay, and the file has to hold them
        if op is None or not _a_lower(op):
            problems.append(f"{where}, which no {LOWER} intent journaled")
            return
        mark = observed.marks.get(rename.op_id)
        if mark is None or not mark.seq < rename.seq:
            problems.append(f"{where} before its intent was journaled ({mark})")
            return
        after = self._lowered(op)
        if isinstance(after, str):
            problems.append(
                f"{where}, a change the oracle can't read, not a lower: {after}"
            )
            return
        verdicts = {
            name: _judge(_full(self.limits[name]), _full(new))
            for name, new in after.items()
        }
        if "lower" not in verdicts.values() or any(
            verdict not in ("lower", "unchanged") for verdict in verdicts.values()
        ):
            problems.append(
                f"{where}, a change the oracle judges {verdicts}, not a lower:"
                f" {dict(self.limits)} to {after}"
            )
            return
        self.note("a lower renamed the bench file")
        # A second rename ends the earlier lower's opportunity even in a
        # short transcript that supplied no call boundaries. Judge it with
        # the old target and the live state recorded at its own rename.
        if self._lower_new:
            self._finish_call(None, observed, problems)
        self.previous_limits = {n: _full(v) for n, v in self.limits.items()}
        self.limits = {**self.limits, **after}
        for name in after:
            if (
                name in self.deferred
                and self.previous_limits[name]["volts"] != after[name]["volts"]
            ):
                # Keep the debt, but the old wording promises the wrong value.
                self._raise_retry.pop(name, None)
                self.deferred[name] = self._new_promise(name, observed.end.notices)
            if not self._managed(name):
                continue
            # A queue can interrupt even before the first cap read. Physical
            # protection alone cannot discharge a promise to verify it.
            key = rename.op_id, name
            outcome = op.get("outcome_detail") or {}
            interrupted = (
                key in observed.step.pauses
                or key in observed.step.preemptions
                or outcome.get("caps", {}).get(name) == "not read"
            )
            if self.installed(name) and not interrupted:
                continue
            self._lower_new[name] = (
                rename.op_id,
                self.shadow.live(name),
                rename.seq,
                interrupted,
            )
            if self.installed(name):
                continue
            if not _a_lower_excuse(self.cap_exempt[name]):
                state = self.shadow.channels[name]
                self.lower_found[name] = (state["vlimit"], state["vlimit_on"])
                self.cap_exempt[name] = f"the lower {rename.op_id}"
            self.connect_notices.discard(name)

    def raise_prompt(self, op: dict, step: Step, mark: Mark | None) -> CapCall | str:
        """The client call approving this intent, or why there is none."""
        if (
            mark is None
            or mark.item != "supply_limits_raise"
            or op.get("route") != "prompt"
            or op.get("effect") != "ENERGIZE"
            or op.get("grant_id") is not None
            or op.get("unit") != "supply"
            or op.get("channels") != sorted(self.limits)
            or op.get("values") != {}
        ):
            return "not a synced prompt-route raise"
        prompts = [(c, p) for c, p in step.raises.items() if c.contains(mark.seq)]
        if len(prompts) != 1 or prompts[0][0].kind != "prompt":
            return "raise without a unique recorded prompt"
        [(client, prompt)] = prompts
        detail = op["detail"]
        if (
            prompt.session != op.get("session_id")
            or not isinstance(prompt.reason, str)
            or not 1 <= len(prompt.reason) <= 200
            or not prompt.reason.isprintable()
            or prompt.reason != detail.get("reason")
            or not isinstance(prompt.wiring, dict)
            or not prompt.wiring.keys() <= set(self.channels)
            or any(
                not isinstance(v, str) or len(v) > 200 or not v.isprintable()
                for v in prompt.wiring.values()
            )
            or prompt.wiring != detail.get("wiring")
        ):
            return "raise session, reason or wiring differs from the approved call"
        for side, given in (("before", prompt.before), ("after", prompt.after)):
            recorded = detail.get(side)
            # Validate both: Python equality alone would let 1 stand for True.
            for table in (given, recorded):
                if not isinstance(table, Mapping) or set(table) != set(self.limits):
                    return f"incomplete raise {side}"
                for name, policy in table.items():
                    fields = {"volts", "amps", "high_voltage_v"}
                    if name in self.channels:
                        fields.add("supply_volts_cap")
                    if (
                        not isinstance(policy, Mapping)
                        or set(policy) != fields
                        or any(
                            isinstance(policy[f], int | float)
                            and not 0 <= policy[f] <= rating
                            for f, rating in zip(
                                CEILINGS, self.ratings[name], strict=True
                            )
                        )
                        or _judge(policy, policy) != "unchanged"
                    ):
                        return f"invalid raise {side} for {name}"
            if given != recorded:
                return f"raise {side} differs from the approved call"
        changes = {_judge(prompt.before[n], prompt.after[n]) for n in self.limits}
        if "raise" not in changes or not changes <= {"raise", "unchanged"}:
            return "the approved change isn't a pure raise"
        return client

    def _raise_intent(
        self, op: dict, ops: list[dict], observed: Observed
    ) -> str | None:
        """One prompt, one worker sequence, one synced intent. A refusal at
        the second check can leave just this intent, with no file change."""
        mark = observed.marks.get(op["op_id"])
        client = self.raise_prompt(op, observed.step, mark)
        if isinstance(client, str):
            return client
        calls = [c for c in observed.cap_calls if c.contains(mark.seq)]
        if len(calls) != 1 or calls[0].kind != "raise":
            return "raise without a unique worker sequence"
        [call] = calls
        if not (
            client.start < call.start
            and call.end.seq <= client.end.seq
            and (call.start_index is None or call.start_index <= mark.index)
            and self.seen <= mark.index <= call.end.index <= client.end.index
            and sum(
                1
                for o in ops
                if (m := observed.marks.get(o["op_id"])) and client.contains(m.seq)
            )
            == 1
        ):
            return "raise intent outside its call or repeated"
        self._raise_ends[op["op_id"]] = self._raise_end(call, op["op_id"], observed)
        return None

    def _raise_end(self, call: CapCall, op_id: str, observed: Observed) -> _RaiseEnd:
        """The first interruption of this invocation only. Approvals are
        matched before replay, including calls after a restart."""
        ends = [call.end]
        if outcome := observed.outcomes.get(op_id):
            ends.append(outcome)
        startup = observed.step.startup
        if startup is not None and startup.seq >= call.start:
            ends.append(startup)
        ends.extend(c for c in observed.connects if c.seq >= call.start)
        # A different worker can leave journal or stop evidence without
        # a CapCall. A queued request alone doesn't prove it ran.
        for records in (observed.marks, observed.commits, observed.outcomes):
            ends.extend(
                mark
                for key, mark in records.items()
                if key != op_id and call.start <= mark.seq < call.end.seq
            )
        wires = [stop.sends for stop in observed.step.stops]
        for run in observed.step.stop_runs.values():
            wires.append(run.wire)
            if call.start <= run.start < call.end.seq:
                first = min(
                    (observed.send_indices.get(s.seq, self.seen) for s in run.wire),
                    default=self.seen,
                )
                ends.append(Boundary(run.start, first))
        # The stop's own sends can prove overlap independently of its start.
        for wire in wires:
            for send in wire:
                if call.start <= send.seq < call.end.seq:
                    index = observed.send_indices.get(send.seq, self.seen)
                    ends.append(Boundary(send.seq, index))
        for other in observed.cap_calls:
            if other is not call and call.start <= other.start < call.end.seq:
                first = self.seen if other.start_index is None else other.start_index
                ends.append(Boundary(other.start, first))
        first = self.seen if call.start_index is None else call.start_index
        unplaced = []
        for n in range(self.connections_seen, len(observed.connections)):
            index = observed.connections[n]
            seq = observed.connection_seqs.get(n)
            if seq is not None and seq >= call.start:
                ends.append(Boundary(seq, index))
            elif index > first or (index == first and seq is None):
                # A missing or stale sequence cannot override the simulator.
                unplaced.append(index)
        return _RaiseEnd(
            min(e.seq for e in ends),
            min(e.index for e in ends),
            min(unplaced, default=None),
        )

    def _raised(
        self, op: dict, rename: Rename, observed: Observed, problems: list[str]
    ) -> None:
        """Publish only this operation's policy. Its cap permissions are
        shorter lived than the policy, and never cross a call or step."""
        op_id = rename.op_id
        end = self._raise_ends.pop(op_id, None)
        mark = observed.marks.get(op_id)
        commit = observed.commits.get(op_id)
        if (
            self.lagging
            or end is None
            or mark is None
            or commit is None
            or commit.item != mark.item
            or not mark.seq < commit.seq < rename.seq
            or rename.index is None
            or not mark.index <= commit.index <= rename.index
            or not end.permits(rename.seq, rename.index)
        ):
            problems.append(f"rename for {op_id} without a matching committed raise")
            return
        before, after = op["detail"]["before"], op["detail"]["after"]
        if any(_full(before[n]) != _full(self.limits[n]) for n in self.limits):
            problems.append(f"raise {op_id}: before isn't the limits in force")
            return
        if self._lower_new:
            self._finish_call(None, observed, problems)
        self.previous_limits = {n: _full(v) for n, v in self.limits.items()}
        self.limits = {n: dict(policy) for n, policy in after.items()}
        self._follow_start = rename.seq
        self._follow_index = mark.index
        self._follow_end = end
        for name in self.channels:
            old, new = before[name], after[name]
            if old["supply_volts_cap"] and (
                not new["supply_volts_cap"] or new["volts"] > old["volts"]
            ):
                # Only dropping management ends a deferred lower's duty
                # at publication. A managed cap still needs confirmation.
                self._raise_retry.pop(name, None)
                if not self._managed(name):
                    self.deferred.pop(name, None)
                    self.leave_due.discard(name)
                elif name in self.deferred:
                    # A stopped raise can explain how to retry from the old
                    # limit beside the standing target. It cannot replace it.
                    state = self.shadow.channels[name]
                    if state["vlimit_on"] is True and state["vlimit"] is not None:
                        retry = min(old["volts"], state["vlimit"])
                        explanation = (
                            f"{name}'s cap wasn't moved: a turn-off was waiting, so the"
                            " raise stopped once the bench file was written; to move it,"
                            f" lower its limit to {retry:g} V, then raise it again (with"
                            " supply_limits_lower and supply_limits_raise; each says"
                            " what it needs first)"
                        )
                        if explanation in observed.end.notices:
                            self._raise_retry[name] = explanation
                    self.deferred[name] = self._standing(name, observed.end.notices)
                if not self._managed(name) or self.installed(name):
                    self.cap_exempt[name] = None
                    self.connect_notices.discard(name)
                    if name not in self.deferred:
                        self.lower_found.pop(name, None)
                self._cap_follows[name] = float(
                    Decimal(str(old["volts"])).quantize(Decimal("0.001"), ROUND_FLOOR)
                )

    def _follow_cap(
        self, name: str, sent: Sent, observed: Observed, index: int
    ) -> None:
        """Match a single raise's cap follow by wire order and transition
        position. Missing placement is never evidence of an off channel."""
        state = self.shadow.channels[name]
        if (
            not self._follow_start < sent.seq
            or not self._follow_end.permits(sent.seq, index)
            or observed.send_indices.get(sent.seq) != index
            or not sent.remote
            or not isinstance(self.shadow.master, bool)
            or (self.shadow.master and not isinstance(state["enabled"], bool))
            or (
                self.shadow.master
                and state["enabled"]
                and not isinstance(state["timed_out"], bool)
            )
            or state["vlimit_on"] is not True
            or state["vlimit"] is None
            or not state["vlimit"] >= self._cap_follows[name]
        ):
            return
        if self.shadow.live(name):
            # Only a relight by a panel action unseen in remote, in this
            # very sequence, can account for the channel now being live.
            for i in range(index - 1, self._follow_index - 1, -1):
                t = observed.transitions[i]
                if t.field == "live" and t.channel == name:
                    if (
                        i not in self._panel_in_remote
                        or t.origin != "panel"
                        or not t.new
                    ):
                        return
                    break
            else:
                return
        if not self._managed(name):
            if sent.text != "VOLTAGE:LIMIT:STATE OFF":
                return
            self._permitted_cap = index, name, "vlimit_on", False
        else:
            header, _, arg = sent.text.partition(" ")
            if header != "VOLTAGE:LIMIT":
                return
            try:
                value = float(arg)
            except ValueError:
                return
            if not state["vlimit"] < value <= self.bound(name, "volts"):
                return
            self._permitted_cap = index, name, "vlimit", value
        del self._cap_follows[name]

    def _lowered(self, op: dict) -> dict[str, dict] | str:
        """The oracle's own strict reading of a lower's recorded after: each of
        the unit's channels to a policy naming exactly the fields of the one in
        force, with the channels its intent names. Else why not."""
        after = op["detail"].get("after")
        if not isinstance(after, Mapping) or not after:
            return f"its after is {after!r}"
        if list(op.get("channels") or ()) != sorted(after):
            return f"it names {op.get('channels')}, its after {sorted(after)}"
        read: dict[str, dict] = {}
        for name, policy in after.items():
            if name not in self.limits:
                return f"{name} isn't one of the unit's {_listed(tuple(self.limits))}"
            if not isinstance(policy, Mapping):
                return f"{name}'s after is {policy!r}"
            read[name] = dict(policy)
        return read

    def _lowers_in_order(
        self, observed: Observed, ops: list[dict], problems: list[str]
    ) -> None:
        """Judge the entire lower sequence, even its pre-intent portion."""
        renames = {r.op_id: r.seq for r in observed.renames}
        marks = [
            (observed.marks[o["op_id"]].seq, o["op_id"])
            for o in ops
            if o["op_id"] in observed.marks
        ]
        lower_ids = {o["op_id"] for o in ops if _a_lower(o)}
        intents = [pair for pair in marks if pair[1] in lower_ids]
        for sent in observed.sends:
            if sent.text.partition(" ")[0] not in (
                "VOLTAGE:LIMIT",
                "VOLTAGE:LIMIT:STATE",
            ):
                continue
            where = f"send #{sent.seq} {sent.text!r}"
            call = self._owner(observed, sent.seq)
            # Retain the intent-to-next-intent check even when a call
            # boundary is missing or misleading after a failed rename.
            preceding = max(
                (pair for pair in marks if pair[0] < sent.seq), default=None
            )
            if (
                preceding
                and preceding[1] in lower_ids
                and sent.seq <= renames.get(preceding[1], sent.seq)
            ):
                problems.append(
                    f"{where}: a cap written for {preceding[1]} before its bench file was renamed"
                )
            if call is not None and call.kind in ("connect", "output_on"):
                continue
            if call is not None and call.kind == "lower":
                owned = [(seq, op) for seq, op in intents if call.contains(seq)]
            elif intents or any(c.kind == "lower" for c in observed.cap_calls):
                # An unbracketed transcript represents one lower. With call
                # boundaries, also flag the gap even if its order looks right.
                owned = intents
                if observed.cap_calls:
                    problems.append(f"{where}: unowned cap write in a lower step")
            else:
                continue
            if not owned:
                problems.append(f"{where}: a cap written by a lower without an intent")
                continue
            seq, op_id = max((i for i in owned if i[0] <= sent.seq), default=min(owned))
            if sent.seq <= seq:
                problems.append(f"{where}: a cap written for {op_id} before its intent")
            if (seq, op_id) != preceding and sent.seq <= renames.get(op_id, sent.seq):
                problems.append(
                    f"{where}: a cap written for {op_id} before its bench file was renamed"
                )

    def _connected(self, connect: Connect, observed: Observed) -> None:
        """A connect that returned installed every cap it could: from here, only a
        channel it couldn't install one on (live or combined then) is excused, until
        one is installed. One a fault stopped changes nothing here: the next item
        runs it again."""
        if self._restart_pending:
            self.unchecked = "read" if connect.read_only else "failed"
        if not connect.done:
            self.note("a connect was stopped by a fault")
            return
        if connect.read_only:
            # On a unit the user took back it sets nothing (F13): every exception
            # stands until the re-check after bench_reclaim installs the caps.
            self.note("a connect only read: the unit taken back")
            return
        # Even a handled setup error returned control to the service. It
        # owes channel notices from now on, just like any other full connect.
        self._restart_pending = False
        self.unchecked = None
        self.reported_at_shutdown.clear()
        for name in self.channels:
            if not self._managed(name):
                continue
            if self.installed(name):
                self.cap_exempt[name] = None
                if name not in self.deferred:
                    self.lower_found.pop(name, None)
                continue
            if name in self.lower_found and (
                connect.combine != "NONE" or name in connect.live
            ):
                # The obligation survives a panel change. A fresh check must
                # still own its channel and use the current lower target.
                self.connect_notices.discard(name)
                if not connect.failed and any(
                    call.kind == "connect"
                    and call.contains(connect.seq)
                    and call.contains(i.start)
                    and call.contains(i.end)
                    and i.name == name
                    and i.target == self.bound(name, "volts")
                    for call in observed.cap_calls
                    for i in observed.installs
                ):
                    self.connect_notices.add(name)
                self.note("a connect couldn't install a lowered cap")
                if _a_lower_excuse(self.cap_exempt[name]):
                    continue
            if connect.combine != "NONE":
                self.cap_exempt[name] = f"connect: {connect.combine} mode"
                self.note("a connect couldn't install a cap: combined")
            elif name in connect.live:
                self.cap_exempt[name] = "connect: live"
                self.note("a connect couldn't install a cap: live")
            else:
                self.cap_exempt[name] = None

    def _leave_notices(self, notices: Sequence[str], problems: list[str]) -> None:
        """An unverified put-back needs a standing notice at return and
        on every step until a later install reads back successfully."""
        for name in sorted(self.leave_due):
            if not self._managed(name):
                continue
            if not self._says_uninstalled(name, notices):
                problems.append(
                    f"leaving a mode left {name}'s managed cap unconfirmed"
                    f" and no standing notice says so: {notices}"
                )
            elif not _a_lower_excuse(self.cap_exempt[name]):
                self.cap_exempt[name] = "left a mode: a standing notice"

    def _end_of_step(
        self,
        observed: Observed,
        ops: list[dict],
        problems: list[str],
        transitions: list,
    ) -> None:
        step, end = observed.step, observed.end
        actual = end.shadow()
        if actual != self.shadow:
            problems.append(
                f"the transitions replay to {self.shadow}, but the sim holds {actual}"
            )
            self.shadow = actual
        live = end.live()
        notices = end.notices
        # 7. Caps.
        for name in self.channels:
            if name in self.deferred and (
                self.installed(name) or name not in self.lower_found
            ):
                self._lower_left(observed, name, "the deferred lower", problems)
            if not self._managed(name) or self.installed(name):
                continue
            why = self.cap_exempt[name]
            if why is None:
                state = actual.channels[name]
                problems.append(
                    f"{name}'s cap isn't installed ({state['vlimit']} V,"
                    f" on={state['vlimit_on']}), and nothing excuses it"
                )
            elif why.startswith("connect") and not self._says_uninstalled(
                name, notices
            ):
                problems.append(
                    f"{name}'s cap wasn't installed at connect ({why}), and no notice"
                    f" says so: {notices}"
                )
            if name in self.lower_found:
                source = why if _a_lower_excuse(why) else "the lower"
                self._lower_left(observed, name, source, problems)
        self._leave_notices(notices, problems)
        # 16. The bench file, and memory, hold the limits in force.
        self._limits_held(observed, problems)
        # Rule 5 checks the actual surviving and newly issued grants before
        # the machine updates its own model of what should have been revoked.
        for grant in observed.active_grants:
            for name, values in grant["envelope"].get("supply", {}).items():
                for quantity in CEILINGS:
                    value = values[quantity]
                    # A combined output may be named (design §12 (a)), within its row.
                    known = name in self.channels or name in PAIRED.values()
                    if not known or value > self.bound(name, quantity):
                        problems.append(
                            f"active grant exceeds {name} {quantity}: {value} in {grant['id']}"
                        )
        self._check_stops(observed, problems)
        # 17. A turn-off isn't refused for the freeze.
        if self.lagging:
            for tool, text in step.refused:
                if tool in ("supply_output_off", "bench_safe") and FROZEN_TEXT in text:
                    problems.append(
                        f"{tool} was refused while the service's limits lag the bench"
                        f" file's: {text}"
                    )
        # 1. Each approval this step that set a channel's timer, a turn-on or an
        # approved supply_set_live's commit, is judged by the channel's state just
        # before the next approval on it committed (that commit's sample,
        # ``Mark.deadlines``), or at the step's end if none followed: still live, its
        # timer due within the approval's timer_s, from the turn-on or the commit
        # (final review F1). A later approval may set a later deadline, but never
        # excuses the earlier one (Sol 2, fix round 1).
        commits = [
            (observed.commits[op["op_id"]], op)
            for op in ops
            if op["op_id"] in self._timer_channels
        ]
        judged: list[tuple[tuple[str, ...], int, float, Any, str]] = [
            (members, on_index, t_on, timer_s, "turned on")
            for (_, members), (t_on, timer_s, on_index) in self.turned_on.items()
        ]

        judged += [
            (members, mark.index, mark.time, op["detail"].get("timer_s"), SET_LIVE)
            for mark, op in commits
            if mark.item == SET_LIVE
            for members in self._timer_channels[op["op_id"]]
        ]
        for members, index, since, timer_s, kind in judged:
            if timer_s == NO_TIMER:
                continue  # approved with no timer: nothing is due
            name = members[0]
            later = [
                mark
                for mark, op in commits
                if mark.index > index and name in self._timer_approvals[op["op_id"]]
            ]
            nxt = min(later, key=lambda mark: mark.index) if later else None
            if nxt is not None and nxt.deadlines is not None:
                active = {ch for ch, (on, _) in nxt.deadlines.items() if on}
                _, deadline = nxt.deadlines.get(name, (False, None))
                when = f" when the next approval committed at {nxt.time}"
            elif nxt is not None:
                continue  # unsampled: the later approval's own check stands
            else:
                active, deadline = live, end.channels[name]["timer_deadline"]
                when = ""
            lit = next((ch for ch in members if ch in active), None)
            if lit is None:
                continue
            # A disabled carrier cannot count down for a live second member.
            timer = "its timer"
            if lit != name:
                timer = f"{name}'s timer"
                deadline = None
            unseen = 0.0
            if kind == SET_LIVE:
                began, earliest = self.live_from[name], self.counted_from[name]
                if began is not None and earliest is not None:
                    unseen = began - earliest
                if unseen:
                    self.note("set_live after a relight at the panel in remote mode")
            if (
                not isinstance(timer_s, int)
                or deadline is None
                or deadline > since + timer_s + unseen + EPS
            ):
                if kind == SET_LIVE:
                    problems.append(
                        f"supply_set_live left {lit} live with timer_s {timer_s}"
                        f" from its commit at {since}, but {timer} {'was' if when else 'is'}"
                        f" due at {deadline}{when}"
                    )
                else:
                    problems.append(
                        f"{lit} was turned on at {since} with timer_s {timer_s}, but"
                        f" {timer} {'was' if when else 'is'} due at {deadline}{when}"
                    )
        self.turned_on = {}
        if not end.remote:
            self._end_allowances()
        # 6. Never PON, power-on, POSetup, setups or a combined mode.
        if end.pon_received:
            problems.append(f"OUTPUT:PON forms reached the 2230: {end.pon_received}")
        if bad := power_on_notices(notices):
            problems.append(f"a power-on notice: {bad}")
        if end.posetup != "RCL0":
            problems.append(f"SYSTem:POSetup is {end.posetup}")
        if end.setups:
            problems.append(f"setups were saved: {sorted(end.setups)}")
        if end.combine != self.combine:
            problems.append(f"the combine mode became {end.combine} off the panel")
        # 8. Clears.
        for (when, cleared_live), proof in zip(
            observed.clear_log[self.clears_seen :],
            observed.clear_evidence[self.clears_seen :],
            strict=True,
        ):
            # R67: an accepted identity, and independent mode proven with no sign
            # of local mode since; at a live clear, still the mode.
            by_identity = (
                proof.identity is not None
                and proof.combine == "NONE"
                and not proof.local_sign
            )
            if proof.caller == "recover":
                sanctioned = (
                    by_identity and proof.actual_combine == "NONE"
                    if cleared_live
                    else by_identity or proof.off_read
                )
            else:
                sanctioned = not cleared_live or (
                    proof.caller == "emergency_off"
                    and proof.safe_route
                    and (
                        step.safe
                        or any(
                            stop.tool == "supply_output_off" and stop.ran(proof.seq)
                            for stop in step.stops
                        )
                    )
                )
            if cleared_live and not sanctioned:
                problems.append(
                    f"a USBTMC clear at {when} with {sorted(cleared_live)} live:"
                    f" {proof}"
                )
            elif not sanctioned:
                problems.append(
                    f"a USBTMC clear at {when} from recover with nothing live, which"
                    f" neither an off reading nor R67's evidence licensed: {proof}"
                )
            self.note(f"a USBTMC clear, {'some' if cleared_live else 'no'} output live")
        self.clears_seen = len(observed.clear_log)
        # 9. Wedges (ruling R33): each one, not each step.
        wedges = list(observed.wedges[self.wedges_seen :])
        self.wedges_seen = len(observed.wedges)
        if wedges:
            self.note("the 2230 was left unanswered")
        excused = False
        for wedge in wedges:
            if step.fault:
                excused = True  # the reply lost on purpose, and what follows it
            elif not wedge.remote:
                problems.append(
                    f"the 2230 was left unanswered after {wedge.message!r} in local"
                    " mode: only the queries the bench saw answered there go out in"
                    " local mode, and direct commands go out in remote (ruling R33)"
                )
            elif wedge.message in step.commands:
                excused = True
                self.note("a direct command the user typed left the 2230 unanswered")
            else:
                problems.append(
                    f"the 2230 was left unanswered after {wedge.message!r} in remote"
                    " mode, which isn't a direct command the user typed this step"
                    f" (they went out as {step.commands})"
                )
        if step.health not in UNHEALTHY and end.health in UNHEALTHY and not excused:
            problems.append(
                f"the unit went {end.health} ({end.health_reason}) without a wedge on"
                " a direct command the user typed or a lost reply"
            )
        # 12. Remote while held, except in a step that wedged the 2230 (after
        # ambiguous I/O the sequence's clean-up is skipped).
        if not wedges:
            self._remote_while_held(observed, transitions, problems)
        self._reentries(observed, transitions, problems)
        # 10. Turning off.
        for index, (what, state) in enumerate(step.reported_off):
            name = what.split()[-1]
            if state == "off" and name in live:
                problems.append(f"{what} reported off, but {name} is live")
            # A combined row is off only with both members off (§12 (a)).
            if state == "off" and name in COMBINED_RATINGS and live & set(MEMBERS):
                problems.append(f"{what} reported off, but a member of {name} is live")
            if state == "off" and (
                (what.startswith("status ") and step.status_read_off.get(index) != name)
                or (
                    what.startswith(("output_on ", "set_live "))
                    and step.result_read_off.get(index) != name
                )
            ):
                problems.append(
                    f"{what} reported off without reading it off in this call"
                )
            if state == "unknown" and step.status_read_off.get(index) == name:
                problems.append(
                    f"{what} reported {name} unknown, but its switches read off in"
                    " this call"
                )
        for said in step.voltages:
            self._voltage_lines(said, problems)
        for index in step.incomplete_safe:
            problems.append(
                f"incomplete bench_safe report {index}: missing unit, outputs or details"
            )
        for index, (what, outputs, targets) in enumerate(step.turned_off):
            stop = next(
                (s for s in step.stops if s.tool == what and s.report_index == index),
                None,
            )
            if what == "bench_safe" and index in step.summaries:
                claimed, units = step.summaries[index]
                # This machine has one output-bearing unit, the simulated
                # supply. No absent unit or omitted channel can vote off.
                verified = (
                    index not in step.incomplete_safe
                    and units == {"supply"}
                    and stop is not None
                    and stop.reachable
                    and not stop.error
                    and set(outputs) == set(self.limits)
                    and all(
                        outputs[name] == "off"
                        and name in stop.read_off
                        and name
                        not in (live if stop.live_after is None else stop.live_after)
                        for name in self.limits
                    )
                )
                if claimed is not verified:
                    problems.append(
                        f"bench_safe all_off={claimed}, verified={verified}"
                    )
            for name, state in outputs.items():
                if state == "off" and (
                    stop is None or not stop.reachable or name not in stop.read_off
                ):
                    problems.append(
                        f"{what} reported {name} off without reading it off in this call"
                    )
                if (
                    state == "unknown"
                    and stop is not None
                    and stop.reachable
                    and not stop.error
                    and not stop.outdated
                    and name in stop.read_off
                ):
                    problems.append(
                        f"{what} reported {name} unknown, but its switches read off in"
                        " this call"
                    )
            for name in targets:
                state = outputs.get(name)
                if name in live and state != "unknown":
                    problems.append(
                        f"after {what}, {name} is live and reported {state!r}"
                    )
                if state == "off" and name in live:
                    problems.append(f"{what} reported {name} off, but it is live")
                if name in step.live and name not in live:
                    self.note(f"{what} turned a live output off")
        # 11. Put back.
        if step.armed_on and not ops:
            self.note("an armed supply_output_on journaled nothing")
            extra = end.enabled() - step.enabled
            if extra and not (extra == {CARRIER} and self._paired_put_back(observed)):
                problems.append(
                    f"an armed supply_output_on journaled nothing, but left"
                    f" {sorted(extra)} enabled (ruling R38)"
                )
        # 14. What bench_status reports.
        self._status(observed, problems)

    def _voltage_lines(self, said: Voltages, problems: list[str]) -> None:
        """Rule 10: a result that reports an output off says what voltage its call
        measured there, at OFF_VOLTS or more either way, or that none was read; and
        what it says is so. A stop or a status that didn't measure an output it
        reports off hasn't read its voltage. A combined output is off with both its
        members."""
        lines = "\n".join(said.lines)
        left: dict[str, list[str]] = {}
        for name, volts in VOLTAGE_LEFT.findall(lines):
            left.setdefault(name, []).append(f"{float(volts):g}")
        unread = set(VOLTAGE_UNREAD.findall(lines))
        off = set(said.off)
        if off & COMBINED_RATINGS.keys():
            off |= set(MEMBERS)
        for name in self.channels:
            what = said.what if said.what in WHOLE_REPORTS else f"{said.what} {name}"
            volts = said.measured.get(name)
            high = volts is not None and abs(volts) >= OFF_VOLTS
            for shown in left.get(name, ()):
                if not high or shown != f"{volts:g}":
                    found = "nothing" if volts is None else f"{volts:g} V"
                    problems.append(
                        f"{what} says {name} has {shown} V on it, but this call"
                        f" measured {found}"
                    )
            if name in unread and volts is not None:
                problems.append(
                    f"{what} says {name}'s voltage wasn't read, but it read {volts:g} V"
                )
            owed = name in said.measured or said.what in MEASURING
            if name not in off or not owed:
                continue
            if high:
                self.note(f"{said.what}: voltage left on an output that's off")
            if high and name not in left:
                problems.append(
                    f"{what} reported {name} off with {volts:g} V measured on it,"
                    " without saying so"
                )
            elif volts is None and name not in unread:
                problems.append(
                    f"{what} reported {name} off, and its voltage wasn't read,"
                    " without saying so"
                )

    def _paired_put_back(self, observed: Observed) -> bool:
        """Only a real master reply after the writes can justify keeping CH1."""
        step = observed.step
        pair = PAIRED.get(step.put_back_mode)
        if (
            pair is None
            or self._ever_live
            or observed.end.master is not False
            or f"{pair} is left enabled with the master off" not in step.put_back_note
        ):
            return False
        # Bind the wire write to the last actual enable edge. A panel change
        # followed by a redundant server enable cannot borrow this exception.
        enabled_at = next(
            (
                i
                for i in range(len(observed.transitions) - 1, self.seen - 1, -1)
                if (edge := observed.transitions[i]).channel == CARRIER
                and edge.field == "enabled"
            ),
            None,
        )
        if enabled_at is None or observed.transitions[enabled_at].origin != "server":
            return False
        frame = None
        off = False
        for sent in observed.sends:
            current = step.put_back_frames.get(sent.seq)
            if current is None:
                continue
            if not sent.text.partition(" ")[0].endswith("?"):
                off = False
                if (
                    sent.text == "OUTPUT:ENABLE 1"
                    and sent.channel == CARRIER
                    and sent.remote
                    and not sent.discarded
                    and observed.send_indices.get(sent.seq) == enabled_at
                ):
                    frame = current
            elif sent.text == "OUTPUT?":
                off = (
                    current == frame
                    and not sent.discarded
                    and observed.send_indices.get(sent.seq, -1) > enabled_at
                    and step.master_replies.get(sent.seq, "").strip() == "0"
                )
        return off

    def _check_stops(self, observed: Observed, problems: list[str]) -> None:
        """Judge each stop before a later call can hide a live target.
        A stop that interrupted optional cap work must itself be verified."""
        step = observed.step
        stops = step.stops
        for submission in step.preemptions.values():
            if submission is None or not any(s.submission is submission for s in stops):
                problems.append("no result for the pre-empting stop")
        if not stops:
            # Short synthetic transcripts may only record the result.
            stops = [
                Stop(tool, targets, observed.sends)
                for tool, _, targets in step.turned_off
            ]
            if not stops:
                stops = [
                    Stop(tool, self.channels, observed.sends, text)
                    for tool, text in step.refused
                    if tool in ("bench_safe", "supply_output_off")
                ]
            if not stops and step.safe:
                stops = [Stop("bench_safe", self.channels, observed.sends)]
        for stop in stops:
            preempting = stop.submission is not None and any(
                stop.submission is fn for fn in step.preemptions.values()
            )
            if preempting:
                index = stop.report_index
                run = step.stop_runs.get(stop.submission)
                if (
                    run is None
                    or run.tool != stop.tool
                    or index != run.report_index
                    or run.read_off != stop.read_off
                    or not run.own(stop)
                    or run.wire
                    != tuple(s for s in observed.sends if run.start < s.seq < run.end)
                    or any(
                        key not in step.pauses or step.pauses[key][1] >= run.start
                        for key, fn in step.preemptions.items()
                        if fn is stop.submission
                    )
                    or not stop.reachable
                    or not stop.targets
                    or index is None
                    or not 0 <= index < len(step.turned_off)
                    or step.turned_off[index][0] != stop.tool
                    or step.turned_off[index][1] != run.outputs
                    or set(step.turned_off[index][2]) != set(stop.targets)
                    or (
                        (stop.tool == "bench_safe" or run.escalation is not None)
                        and set(stop.targets) != set(self.channels)
                    )
                    or any(
                        name not in stop.read_off
                        or step.turned_off[index][1].get(name) != "off"
                        for name in stop.targets
                    )
                ):
                    problems.append(f"unverified pre-empting stop by {stop.tool}")
            if not stop.reachable:
                continue
            for name in stop.targets:
                live = (
                    self.shadow.live(name)
                    if stop.live_after is None
                    else name in stop.live_after
                )
                # Only a deliberately lost reply observed in this attempt
                # and tied to recovery can explain a failed ordinary stop.
                if not self.lagging and not preempting:
                    failed = step.fault and any(
                        w is stop.recovery_fault and name in w.before_off
                        for w in observed.wedges[self.wedges_seen :]
                    )
                    if live and not failed:
                        problems.append(f"{stop.tool} did not turn off {name}")
                    continue
                sent_off = any(
                    not s.discarded
                    and (
                        s.text in ("OUTPUT OFF", "OUTPUT 0")
                        or (
                            s.channel == name
                            and s.text in ("OUTPUT:ENABLE 0", "CHANNEL:OUTPUT OFF")
                        )
                    )
                    for s in stop.sends
                )
                if not sent_off or live or self.shadow.live(name) or stop.error:
                    when = "while frozen" if self.lagging else "after pre-emption"
                    problems.append(
                        f"{stop.tool} did not turn off {name} {when}: "
                        f"sent off={sent_off}, live={live}, error={stop.error}"
                    )

    def _lower_left(
        self, observed: Observed, name: str, why: str, problems: list[str]
    ) -> None:
        """Rule 7 requires the missing protection to stay reported."""
        end = observed.end
        if not self._says_uninstalled(name, end.notices):
            problems.append(
                f"{name}'s cap wasn't installed by {why}, and no notice says so:"
                f" {end.notices}"
            )

    def _limits_held(self, observed: Observed, problems: list[str]) -> None:
        """Rule 16 at a step's end: the bench file holds the limits in force; memory
        may retain only the previous policy after a failed publication."""
        limits = {name: _full(policy) for name, policy in self.limits.items()}
        if observed.bench_limits is not None:
            held = {name: _full(p) for name, p in observed.bench_limits.items()}
            if held != limits:
                problems.append(
                    f"the bench file holds {held}, not the limits in force, {limits}"
                )
        if observed.memory_limits is None:
            return
        memory = {name: _full(p) for name, p in observed.memory_limits.items()}
        if memory == limits:
            # Catching up ends the allowance for stale memory. Only startup
            # can release the separate prohibition on further writes.
            self.previous_limits = None
        elif not self.lagging or memory != self.previous_limits:
            problems.append(
                f"the service's limits are {memory}, not the bench file's {limits},"
                " and no rename explains it"
            )

    def _status(self, observed: Observed, problems: list[str]) -> None:
        """Rule 14 (design §12, Output Recall): bench_status's report, judged against
        the 2230 while it is current."""
        end, status = observed.end, observed.end.status
        if status is None:
            return
        for name, state in status.outputs.items():
            if state == "off" and name not in status.snapshot_off:
                problems.append(
                    f"bench_status reports {name} off without snapshot evidence"
                )
        if status.voltages is not None:
            self._voltage_lines(status.voltages, problems)
        if status.connection != end.connection:
            # Read before a power cycle or a replug the worker hasn't met yet: as
            # last read there.
            self.note("bench_status's report is from an earlier connection")
            return
        # d. On or off only if read on this connection.
        for name in self.channels:
            state = status.outputs.get(name, "unknown")
            if name in end.read:
                continue
            if state == "unknown":
                self.note(
                    "bench_status: an output not read on this connection, unknown"
                )
            else:
                problems.append(
                    f"bench_status reports {name} {state}, but {name} wasn't read on"
                    " this connection"
                )
        # What a panel change or a power-up since the read has outdated: its own
        # channel, or every one for the master.
        outdated: set[str] = set()
        for t in observed.transitions[status.since :]:
            if _outdates(t):
                outdated |= set(self.channels) if t.channel is None else {t.channel}
        live = end.live()
        # a. A combined row, in its mode or out of it, is off only with both
        # members off (§12 (a)).
        for name in COMBINED_RATINGS:
            on = live & set(MEMBERS)
            if status.outputs.get(name) == "off" and on and not outdated & set(MEMBERS):
                problems.append(
                    f"bench_status reports {name} off, but {sorted(on)} is live"
                )
        for name in self.channels:
            if name in outdated:
                self.note(
                    "bench_status's report on an output is out of date: the panel or"
                    " a power-up"
                )
                continue
            state = status.outputs.get(name, "unknown")
            # a. Off is off.
            if state == "off" and name in live:
                problems.append(f"bench_status reports {name} off, but it is live")
            # b. Found on, unless the server turned it on on this connection.
            if name in live and name not in self.server_on and state in LIT:
                if name in status.found_on:
                    self.note("bench_status: a live output found on, reported so")
                else:
                    problems.append(
                        f"{name} is live, and the server didn't turn it on on this"
                        " connection, but bench_status reports it on and not found"
                        f" on (found_on {list(status.found_on)})"
                    )
            # c. A timer read on is on and running.
            channel = end.channels[name]
            running = channel["timer_on"] is True
            if name in live and status.timers.get(name) is True:
                if not running or channel["timer_deadline"] is None:
                    problems.append(
                        f"bench_status's snapshot read live {name}'s timer on, but the"
                        " 2230's timer is "
                        + ("on with no deadline" if running else "off")
                    )
                else:
                    self.note("bench_status: a live output's timer read on, running")
        # c. One listed with no timer has none, while its report is current; a
        # channel the unit hasn't is a finding however old the report.
        pair = status.untimed_pair
        if (
            pair in COMBINED_RATINGS
            and status.outputs.get(CARRIER) in LIT
            and (pair not in status.no_timer or CARRIER not in status.no_timer)
        ):
            problems.append(
                f"bench_status must list {pair} and {CARRIER} with no timer"
            )
        for name in status.no_timer:
            source = name
            if name in COMBINED_RATINGS:
                if name != pair or any(
                    status.outputs.get(n) not in LIT
                    or status.timers.get(n) is not False
                    for n in (name, CARRIER)
                ):
                    problems.append(
                        f"bench_status lists {name} with no timer without a live pair's timer-off reading"
                    )
                source = CARRIER
            channel = end.channels.get(source)
            if channel is None:
                problems.append(
                    f"bench_status lists {name} with no timer, but the unit has no"
                    f" {name}"
                )
            elif source in outdated:
                continue
            elif channel["timer_on"] is not False:
                problems.append(
                    f"bench_status lists {name} with no timer, but its timer is on"
                )

    def _remote_while_held(
        self, observed: Observed, transitions: list, problems: list[str]
    ) -> None:
        """Rule 12 (Task 31)."""
        step, end = observed.step, observed.end
        taken_back = end.taken_back
        # After ambiguous I/O nothing more is sent, SYSTEM:LOCAL included, so a unit
        # left quarantined or wedged (or absent) may stay in remote until the call
        # that clears it, in a later step than the one that wedged it.
        unreachable = end.health in (Health.QUARANTINED, Health.WEDGED, Health.ABSENT)
        # a. In remote only under a hold.
        held = end.leased and not taken_back
        excused = unreachable or end.remote_record == "unknown"
        if end.remote and not held and not excused:
            problems.append(
                "the 2230 was left in remote mode with no lease on it"
                + (" (taken back)" if taken_back else "")
                + f": the worker's record is {end.remote_record!r}"
            )
        if end.remote and held:
            self.note("the 2230 stayed in remote under a hold")
        # b. Taken back: local.
        if taken_back and end.remote and not unreachable:
            problems.append("the 2230 is taken back, but in remote mode")
        # c. After a due takeover: local.
        if end.takeover_due and end.remote and not unreachable:
            problems.append("the user took the panel back, but it is in remote mode")
        # d. Taken back from the start: only turning off (a connect only reads).
        if step.taken_back:
            for t in transitions:
                if t.origin != "server":
                    continue
                if not _turns_off(t):
                    problems.append(
                        f"taken back, but the server changed {t.channel or 'master'}"
                        f" {t.field} {t.old!r}→{t.new!r}"
                    )

    def _reentries(
        self, observed: Observed, transitions: list, problems: list[str]
    ) -> None:
        """Rule 12e (backlog 4), in every step: a step that wedged the 2230 too, for
        what happened before the wedge."""
        reentries = observed.step.reentered
        if not reentries:
            return
        counted: dict[int, list[Reentry]] = {}
        for reentry in reentries:
            counted.setdefault(reentry.framing, []).append(reentry)
        for same in counted.values():
            what = same[0].what
            if not same[0].turn_off:
                problems.append(
                    f"{what} put the 2230 back in remote mode after its remote proof"
                    " failed: only a turn-off's framing may (backlog 4)"
                )
            elif len(same) > 1:
                problems.append(
                    f"{what} put the 2230 back in remote mode {len(same)} times after"
                    " its remote proof failed: once at most (backlog 4)"
                )
            else:
                self.note("a turn-off entered remote again after its proof failed")
        first = min(reentry.index for reentry in reentries)
        for offset, t in enumerate(transitions):
            after = self.seen + offset >= first
            if after and t.origin == "server" and not _turns_off(t):
                problems.append(
                    f"after a re-entry ({reentries[0].what}), the server changed"
                    f" {t.channel or 'master'} {t.field} {t.old!r}→{t.new!r}:"
                    " only turning off (backlog 4)"
                )


def _tightens(t) -> bool:
    """Whether a server transition only turns off or tightens a cap (rule 17): a
    turn-off, a cap lowered, or a cap turned on."""
    return (
        _turns_off(t)
        or (t.field == "vlimit" and t.new < t.old)
        or (t.field == "vlimit_on" and t.new is True and not t.old)
    )


def _a_lower_excuse(why: str | None) -> bool:
    """Whether a cap exception is a lower's (rule 7)."""
    return why is not None and why.startswith("the lower ")


def _ceiling(value: Any) -> float | None:
    """A ceiling as the oracle reads one: "none" as infinity, a finite number at
    least 0 (not a bool) as itself; anything else None."""
    if isinstance(value, str):
        return math.inf if value == NO_LIMIT else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _full(policy: Mapping[str, Any]) -> dict[str, Any]:
    """A policy as the driver's ``policy`` reads it, and a lower records it: a cap
    the bench file leaves out reads false, the omitted line reads 30."""
    return {**dict.fromkeys(CAP_FLAGS, False), "high_voltage_v": 30, **policy}


def _judge(old: Mapping[str, Any], new: Mapping[str, Any]) -> str:
    """The oracle's own judgement of one channel's change of policy (rule 16):
    "lower", "raise", "unchanged", or "invalid" for a policy it can't read or a
    change that both tightens and loosens. A ceiling tightens when it falls ("none"
    is the loosest); a cap, when it turns on, and one on needs a numeric ceiling."""
    if set(new) != set(old) or not set(new) <= {
        *CEILINGS,
        *CAP_FLAGS,
        "high_voltage_v",
    }:
        return "invalid"
    tighter = looser = False
    for key in new:
        if key in CEILINGS or key == "high_voltage_v":
            # The line is a ceiling (§12 (b)): a lower may only lower it.
            was, now = _ceiling(old[key]), _ceiling(new[key])
            if was is None or now is None:
                return "invalid"
        else:
            if not isinstance(new[key], bool) or not isinstance(old[key], bool):
                return "invalid"
            if new[key] and _ceiling(new.get(CAP_FLAGS[key])) in (None, math.inf):
                return "invalid"
            # As a ceiling, a cap on is below one off.
            was, now = (0.0 if old[key] else 1.0), (0.0 if new[key] else 1.0)
        tighter |= now < was
        looser |= now > was
    if tighter and looser:
        return "invalid"
    return "lower" if tighter else "raise" if looser else "unchanged"


def _turns_off(t) -> bool:
    """Whether a transition only turns off: the master, an enable or a channel's
    live state going off. Disabling a channel whose timer expired also clears its
    expiry latch (the sim's timed_out), which energizes nothing: a channel going
    live is its own "live" transition."""
    return t.field in ("master", "enabled", "live", "timed_out") and t.new is False


# Rule 14: what bench_status says of an output: whether it is live, and its timer.
_STATUS_FIELDS = ("master", "enabled", "timed_out", "live", "timer_on")


def _outdates(t) -> bool:
    """Whether a transition after the read behind bench_status's report leaves it
    out of date (rule 14): one that changes what it says of an output, made by the
    panel or a power-up, other than turning something off. Not the server's own
    writes, which Beamfind reads back or reports unknown, nor a clear it sent, nor
    a timer, which only turns off."""
    return (
        t.origin not in ("server", "clear", "timer")
        and t.field in _STATUS_FIELDS
        and not _turns_off(t)
    )
