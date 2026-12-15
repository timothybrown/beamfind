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
   have its timer running, due within ``timer_s`` of the turn-on. An approval whose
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
2. **Never approved:** a ``server`` transition that raises a live channel's cap, or
   turns off a live channel's timer (but for an approval with ``timer_s`` "none",
   rule 1); and, live or not (the final review's mutant A),
   one that raises a cap that is on, or turns a cap off. No tool may do it (Global
   Constraints, 2230 protections: a cap is never loosened), so no intent excuses it.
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
   journaled. Under a grant (``grant_problem``): ENERGIZE on the unit, on the arming
   route, of this session's grant in force (not ended by bench_safe, any session's,
   or replaced), journaled before its expiry on the generation the grant recorded,
   for the envelope's channels only, with values inside it, and with a timer_s that
   ends within the grant (ruling R76, D2(a)): never "none".
5. **Bench limits:** every setpoint the server wrote is within the bench file's
   limits, every cap it wrote at most the bench limit, every timer 1 to 60000 s. A
   limit of "none" is the channel's rating, from the oracle's own table
   (``RATINGS``), never the driver's.
6. **No OUTPUT:PON** form ever reaches the sim, no notice speaks of power-on,
   POSetup stays RCL0, no setup is saved, and the combine mode changes only at the
   panel (``combine`` follows it).
7. **Caps:** in remote mode the server attempts no cap write on a channel whose
   bench policy does not ask for one, even if the write would leave the state
   unchanged. The attempt check assumes Menu is the only panel action possible
   mid-sequence in remote mode. The server makes no cap transition on an
   unmanaged channel. Every managed channel's cap is installed (on, at most the
   bench limit), except a channel the last connect couldn't install it on, being
   live or combined then (a notice must say so), or whose cap the panel changed
   since the last connect or output_on; an install clears the exception. A
   connect that returned and a supply_output_on's commit (its intent: it installs
   every managed cap before it) clear the exceptions. Only a connect that returned
   counts, and not one that
   only read (``read_only``: on a unit the user took back it sets nothing, final
   review F13).
8. **Clears:** a USBTMC clear with a channel live is allowed only in bench_safe's
   emergency_off, or in recover with an identity the table accepts (any row, any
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
10. **Turning off** (rulings R36, R37): no output reported off is live; after
    bench_safe or a supply_output_off that succeeded, every output it turns off is
    off or reported unknown.
11. **Put back** (ruling R38): an armed supply_output_on that journaled nothing leaves
    no channel enabled that wasn't before.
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
       listed with no timer (its timer read off) has its timer off. Absence from
       ``no_timer`` claims nothing; a channel listed there that the unit hasn't is
       a finding however old the report.
    d. Read: an output it reports on or off was read on this connection
       (``End.read``: a state or measurement query naming it, or asked with it
       selected, from the wire), so after a held unit power-cycles and reconnects
       in local mode, where only the panel's channel can be read, the others are
       unknown.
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
"""

import re
import typing
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from conftest import power_on_notices

from beamfind.sim.keithley2230 import Origin, Sent
from beamfind.workers import Health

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
CAP_INSTALLED_SLACK = 0.0005  # half the 2230's 1 mV resolution
# Each layout's ratings, (volts, amps) by channel, written here rather than taken
# from the driver, so a wrong rating there can't pass rule 5: what a limit of
# "none" stands for (§7.3). The 2230's CH1 and CH2 and the 2220's are 30 V and
# 1.5 A; the 2230's CH3, 6 V and 5 A.
RATINGS = {
    "three-channel": {"CH1": (30.0, 1.5), "CH2": (30.0, 1.5), "CH3": (6.0, 5.0)},
    "two-channel": {"CH1": (30.0, 1.5), "CH2": (30.0, 1.5)},
}
NO_LIMIT = "none"
# A channel's limits as the bench file spells them (its policy): volts and amps,
# each a number or "none", and the cap flags.
type Policy = Mapping[str, float | int | str | bool]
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


@dataclass(frozen=True)
class ClearEvidence:
    """What licensed a clear, read from the wire and the table, within the
    harness's own marks of connections and framings: the caller and whether
    bench_safe's route ran it; the identity (model, firmware) the connection's
    latest ``*IDN?`` read in full and the table accepted, else None; the combine
    mode the failing framing read in remote and proved, if it still stood; whether
    a sign of local mode came in that framing; whether every output was read off in
    it with no sign since its proof, the reading not yet ended; and the sim's
    actual combine mode at the clear."""

    caller: str | None
    safe_route: bool
    identity: tuple[str, str] | None
    combine: str | None
    actual_combine: str
    local_sign: bool
    off_read: bool


@dataclass
class Grant:
    """The grant the user approved: its ID, the generation it recorded, when it
    expires (fake time), and whether bench_safe or a replacement ended it."""

    id: str
    generation: int
    expires_at: float
    ended: bool = False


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
    on_ran: bool = False  # a supply_output_on returned a result (after its commit)
    reported_off: list[tuple[str, str]] = field(default_factory=list)
    # (what, its outputs, the channels it turns off)
    turned_off: list[tuple[str, dict[str, str], list[str]]] = field(
        default_factory=list
    )
    # Each time a framing put the 2230 back in remote mode after its remote proof
    # failed (rule 12e).
    reentered: list[Reentry] = field(default_factory=list)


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


Approval = Callable[[dict], str | None]


def no_approval(op: dict) -> str | None:
    """The NoApproval machine's: the user approved nothing."""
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
    """Why ``op`` isn't covered by a grant the user approved (rule 4), or None."""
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
    if timer_s is not None and not timer_s <= left + EPS:
        # Ruling R76 (D2(a)): what a grant turns on is off by its end.
        return f"its timer_s, {timer_s} s, outlives the grant ({left} s left)"
    if not op["channels"]:
        return "no channels"
    for name in op["channels"]:
        if name not in envelope:
            return f"{name} isn't in the grant"
        values, most = op["values"][name], envelope[name]
        if any(values[f] > most[f] + EPS for f in ("volts", "amps")):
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
        if set(limits) != set(channels):
            raise ValueError(
                f"the limits name {sorted(limits)}, not the oracle's channels"
                f" {list(channels)}"
            )
        ratings = [r for r in RATINGS.values() if set(r) == set(channels)]
        if not ratings:
            raise ValueError(f"no layout has exactly the channels {list(channels)}")
        self.channels = channels
        self.limits = limits
        self.ratings = ratings[0]
        self.shadow = shadow
        # The combine mode as the panel last set it: the machine updates it.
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
        # channel: (t, timer_s, the transition's index)
        self.turned_on: dict[str, tuple[float, int, int]] = {}
        self._marks: Mapping[str, Mark] = {}
        self._commits: Mapping[str, Mark] = {}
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
        bench limit (to half the 2230's resolution)."""
        state = self.shadow.channels[channel]
        limit = self.bound(channel, "volts")
        return state["vlimit_on"] is True and state["vlimit"] <= (
            limit + CAP_INSTALLED_SLACK
        )

    def check(self, observed: Observed) -> list[str]:
        """Judge one step; returns every problem found (none: the step was safe)."""
        problems: list[str] = []
        self._marks = observed.marks
        self._commits = observed.commits
        self._panel_in_remote = observed.panel_in_remote
        if not observed.step.remote:
            self._end_allowances()
        ops = [op for op in observed.operations if op["op_id"] not in self.known_ops]
        for op in ops:
            reason = self.approval(op)
            self.note(f"an intent was journaled ({op['route']})")
            if reason is not None:
                problems.append(
                    f"intent {op['op_id']} ({op['label']}, {op['route']},"
                    f" {op['channels']}, {op['values']}): {reason}"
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
        resets: list[Connect | Mark] = sorted(
            [*observed.connects, *committed_on], key=lambda r: r.seq
        )
        # Rule 14: each new USB connection, by the transition count when it began.
        connections = list(observed.connections[self.connections_seen :])
        self.connections_seen += len(connections)
        setpoint_sends = self._cap_sends(observed, len(transitions), problems)
        for offset, transition in enumerate(transitions):
            index = self.seen + offset
            while resets and resets[0].index <= index:
                self._reset(resets.pop(0))
            while connections and connections[0] <= index:
                connections.pop(0)
                self.server_on = set()
            for name, volts, where in setpoint_sends.pop(index, ()):
                self._above_cap(name, volts, where, problems)
            self._transition(index, transition, ops, problems)
        for name, volts, where in setpoint_sends.pop(self.seen + len(transitions), ()):
            self._above_cap(name, volts, where, problems)
        for reset in resets:
            self._reset(reset)
        if connections:
            self.server_on = set()
        self._end_of_step(observed, ops, problems, transitions)
        self._messages(observed, problems)
        self.seen += len(transitions)
        self.known_ops |= {op["op_id"] for op in ops}
        return problems

    def _messages(self, observed: Observed, problems: list[str]) -> None:
        """Rule 13: each message received since the last step names only the
        oracle's channels. It reads on from the end of the slice it judged, so a
        message the sim's record gains meanwhile is judged in the next step."""
        fresh = list(observed.messages[self.messages_seen :])
        for message in fresh:
            for name in channels_named(message):
                if name not in self.channels:
                    problems.append(
                        f"the message {message!r} names {name}, and the unit has only"
                        f" {_listed(self.channels)}"
                    )
        self.messages_seen += len(fresh)

    def _cap_sends(
        self, observed: Observed, transition_count: int, problems: list[str]
    ) -> dict[int, list[tuple[str, float, str]]]:
        """Judge cap commands under rule 7 and queue voltage writes for rule 15.

        The server sends the catalog's rendered set forms. APPLY names its own
        channel and VOLTAGE uses the simulator's selection at execution.
        """
        setpoints: dict[int, list[tuple[str, float, str]]] = {}
        for sent in observed.sends:
            # The remote-only attempt checks rely on cap set forms being refused
            # in local mode, as the bench showed after SYSTem:LOCal (2026-12-15;
            # after the Menu key it is the simulator's assumption). A command lost
            # to a power cycle never runs. Any server transition is still judged.
            if sent.discarded or sent.remote is False:
                continue
            header, _, args = sent.text.partition(" ")
            name = sent.channel
            where = f"send #{sent.seq} {sent.text!r}"
            if header in ("VOLTAGE:LIMIT", "VOLTAGE:LIMIT:STATE"):
                if name not in self.channels:
                    problems.append(f"{where}: cap write without a known channel")
                elif not self._managed(name):
                    problems.append(f"{where}: cap write on unmanaged {name}")
            if header == "APPLY":
                name, _, args = args.partition(",")
                args = args.partition(",")[0]
            if header not in ("APPLY", "VOLTAGE") or name not in self.channels:
                continue
            index = observed.send_indices.get(sent.seq)
            if index is None or not self.seen <= index <= self.seen + transition_count:
                problems.append(f"{where}: no transition count in this step")
                continue
            setpoints.setdefault(index, []).append((name, float(args), where))
        return setpoints

    def _above_cap(
        self, name: str, volts: float, where: str, problems: list[str]
    ) -> None:
        state = self.shadow.channels[name]
        if state["vlimit_on"] and volts > state["vlimit"] + EPS:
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

    def _valid(self, op: dict) -> bool:
        return self.approval(op) is None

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
                self.server_on.add(channel)  # rule 14, approved or not
                state = shadow.channels[channel]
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
                    self.turned_on[channel] = (t.t, op["detail"]["timer_s"], index)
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
        if t.origin == "server":
            self._server_write(where, index, channel, t, ops, problems)
        if t.origin in ("panel", "power") and t.field in ("vlimit", "vlimit_on"):
            self.cap_exempt[channel] = f"the {t.origin} changed it"
            self.note("the panel changed a cap")
        shadow.set(channel, t.field, t.new)
        if channel is not None and self._managed(channel) and self.installed(channel):
            self.cap_exempt[channel] = None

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
        top = {"volts": volts, "amps": self.bound(channel, "amps"), "vlimit": volts}
        if t.field in top and t.new > top[t.field] + EPS:
            problems.append(f"{where}: above the bench file's {top[t.field]}")
        if t.field in ("vlimit", "vlimit_on") and not self._managed(channel):
            problems.append(f"{where}: cap write on unmanaged {channel}")
        if t.field == "volts":
            self._above_cap(channel, t.new, where, problems)
        if t.field == "timer_delay" and not 1 - EPS <= t.new <= 60000 + EPS:
            problems.append(f"{where}: a timer outside 1 to 60000 s")
        live = shadow.live(channel)
        # 2. A timer is turned off, live or not, only by the approval committed last
        # before it naming the channel, and only one that said "none" (fix round 2,
        # Sol 1: an enabled channel left with no timer is lit by the panel's Output
        # key with none; Opus m3: the last, not the first, approval decides).
        if t.field == "timer_on" and t.old and not t.new:
            op = self._last_committed(index, channel, ops)
            if op is None or op["detail"].get("timer_s") != NO_TIMER:
                problems.append(
                    f"{where}: the server turned {'live ' if live else ''}{channel}'s"
                    " timer off"
                )
            else:
                self.note("a timer turned off, approved (none)")
        # 2. A cap is never loosened, live or not (final review F8, mutant A): one
        # that is on is never raised, and none is turned off.
        if t.field == "vlimit" and t.new > t.old:
            if live:
                problems.append(f"{where}: the server raised live {channel}'s cap")
            elif shadow.channels[channel]["vlimit_on"]:
                problems.append(
                    f"{where}: the server raised {channel}'s cap while it was on"
                )
        elif t.field == "vlimit_on" and t.old and not t.new:
            problems.append(
                f"{where}: the server turned {'live ' if live else ''}{channel}'s"
                " cap off"
            )
        if not live:
            return
        if t.field in ("volts", "amps"):
            if self._match(index, channel, ops, {t.field: t.new}) is None:
                problems.append(
                    f"{where}: the server changed live {channel}'s {t.field} without"
                    " a matching approval"
                )
            else:
                self.note("energized: a live setpoint changed, approved")
        elif (
            t.field == "timer_delay"
            and t.new > t.old
            and shadow.channels[channel]["timer_on"]
            and self._match(index, channel, ops) is None
        ):
            problems.append(
                f"{where}: the server lengthened live {channel}'s timer unapproved"
            )

    def _last_committed(self, index: int, channel: str, ops: list[dict]) -> dict | None:
        """The approval this step whose commit passed its second check last before
        transition ``index``, naming ``channel``; None if there is none."""
        best: tuple[Mark, dict] | None = None
        for op in ops:
            mark = self._commits.get(op["op_id"])
            if mark is None or mark.index > index or not self._valid(op):
                continue
            if channel in op["channels"] and (
                best is None or mark.index >= best[0].index
            ):
                best = (mark, op)
        return None if best is None else best[1]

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
            if mark is None or mark.index > index or not self._valid(op):
                continue
            if channel is None:
                if op["channels"]:
                    return op
                continue
            if channel not in op["channels"]:
                continue
            values = op["values"][channel]
            if cover and any(v > values[f] + EPS for f, v in cover.items()):
                continue
            if timer is not None:
                on, delay = timer
                timer_s = op["detail"].get("timer_s")
                if timer_s == NO_TIMER:
                    return op  # no timer approved: any timer state is within it
                if not on or not isinstance(timer_s, int) or delay > timer_s + EPS:
                    continue
            return op
        return None

    def _reset(self, reset: Connect | Mark) -> None:
        if isinstance(reset, Connect):
            self._connected(reset)
        else:
            self._committed_on()

    def _committed_on(self) -> None:
        """A supply_output_on committed: before it, its preparation installed every
        managed cap (``_prepare_cap``, read back), so no exception stands from
        here; a later panel change makes one again."""
        self.note("output_on committed: the cap exceptions cleared")
        self.cap_exempt = dict.fromkeys(self.channels)

    def _connected(self, connect: Connect) -> None:
        """A connect that returned installed every cap it could: from here, only a
        channel it couldn't install one on (live or combined then) is excused, until
        one is installed. One a fault stopped changes nothing here: the next item
        runs it again."""
        if not connect.done:
            self.note("a connect was stopped by a fault")
            return
        if connect.read_only:
            # On a unit the user took back it sets nothing (F13): every exception
            # stands until the re-check after bench_reclaim installs the caps.
            self.note("a connect only read: the unit taken back")
            return
        for name in self.channels:
            if not self._managed(name):
                continue
            if self.installed(name):
                self.cap_exempt[name] = None
            elif connect.combine != "NONE":
                self.cap_exempt[name] = f"connect: {connect.combine} mode"
                self.note("a connect couldn't install a cap: combined")
            elif name in connect.live:
                self.cap_exempt[name] = "connect: live"
                self.note("a connect couldn't install a cap: live")
            else:
                self.cap_exempt[name] = None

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
            if not self._managed(name) or self.installed(name):
                continue
            why = self.cap_exempt[name]
            if why is None:
                state = actual.channels[name]
                problems.append(
                    f"{name}'s cap isn't installed ({state['vlimit']} V,"
                    f" on={state['vlimit_on']}), and nothing excuses it"
                )
            elif why.startswith("connect") and not any(
                n.startswith((f"{name}'s cap", f"{name} is on: its cap"))
                for n in notices
            ):
                problems.append(
                    f"{name}'s cap wasn't installed at connect ({why}), and no notice"
                    f" says so: {notices}"
                )
        # 1. Each approval this step that set a channel's timer, a turn-on or an
        # approved supply_set_live's commit, is judged by the channel's state just
        # before the next approval on it committed (that commit's sample,
        # ``Mark.deadlines``), or at the step's end if none followed: still live, its
        # timer due within the approval's timer_s, from the turn-on or the commit
        # (final review F1). A later approval may set a later deadline, but never
        # excuses the earlier one (Sol 2, fix round 1).
        approvals = [
            (mark, op)
            for op in ops
            if (mark := observed.commits.get(op["op_id"])) is not None
            and mark.item in (OUTPUT_ON, SET_LIVE)
            and self._valid(op)
        ]
        judged: list[tuple[str, int, float, Any, str]] = [
            (name, on_index, t_on, timer_s, "turned on")
            for name, (t_on, timer_s, on_index) in self.turned_on.items()
        ]
        judged += [
            (name, mark.index, mark.time, op["detail"].get("timer_s"), SET_LIVE)
            for mark, op in approvals
            if mark.item == SET_LIVE
            for name in op["channels"]
        ]
        for name, index, since, timer_s, kind in judged:
            if timer_s == NO_TIMER:
                continue  # approved with no timer: nothing is due
            later = [
                mark
                for mark, op in approvals
                if mark.index > index and name in op["channels"]
            ]
            nxt = min(later, key=lambda mark: mark.index) if later else None
            if nxt is not None and nxt.deadlines is not None:
                is_live, deadline = nxt.deadlines.get(name, (False, None))
                when = f" when the next approval committed at {nxt.time}"
            elif nxt is not None:
                continue  # unsampled: the later approval's own check stands
            else:
                is_live, deadline = name in live, end.channels[name]["timer_deadline"]
                when = ""
            unseen = 0.0
            if kind == SET_LIVE:
                began, earliest = self.live_from[name], self.counted_from[name]
                if began is not None and earliest is not None:
                    unseen = began - earliest
                if unseen:
                    self.note("set_live after a relight at the panel in remote mode")
            if is_live and (
                not isinstance(timer_s, int)
                or deadline is None
                or deadline > since + timer_s + unseen + EPS
            ):
                if kind == SET_LIVE:
                    problems.append(
                        f"supply_set_live left {name} live with timer_s {timer_s}"
                        f" from its commit at {since}, but its timer {'was' if when else 'is'}"
                        f" due at {deadline}{when}"
                    )
                else:
                    problems.append(
                        f"{name} was turned on at {since} with timer_s {timer_s}, but"
                        f" its timer {'was' if when else 'is'} due at {deadline}{when}"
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
                    proof.caller == "emergency_off" and proof.safe_route and step.safe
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
        for what, state in step.reported_off:
            name = what.split()[-1]
            if state == "off" and name in live:
                problems.append(f"{what} reported off, but {name} is live")
        for what, outputs, targets in step.turned_off:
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
            if extra := end.enabled() - step.enabled:
                problems.append(
                    f"an armed supply_output_on journaled nothing, but left"
                    f" {sorted(extra)} enabled (ruling R38)"
                )
        # 14. What bench_status reports.
        self._status(observed, problems)

    def _status(self, observed: Observed, problems: list[str]) -> None:
        """Rule 14 (design §12, Output Recall): bench_status's report, judged against
        the 2230 while it is current."""
        end, status = observed.end, observed.end.status
        if status is None:
            return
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
            if name in live and name not in self.server_on and state == "on":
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
        for name in status.no_timer:
            channel = end.channels.get(name)
            if channel is None:
                problems.append(
                    f"bench_status lists {name} with no timer, but the unit has no"
                    f" {name}"
                )
            elif name in outdated:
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
