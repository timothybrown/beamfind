"""The DP800's catalog. Rigol's DP800 Programming Guide (June 2021) is the only source of
its commands, so each one that can be sent names its page there."""

import itertools
import re
from pathlib import Path

import pytest
from conftest import FakeClock

from beamfind.catalog.index import load_index
from beamfind.catalog.model import load_catalog, match_pattern
from beamfind.catalog.scpi import CommandRefused, parse, render
from beamfind.command_tools import _prepared, check_form
from beamfind.effects import Effect
from beamfind.instruments.base import ToolError
from beamfind.sim.kernel import SimKernelPort
from beamfind.sim.rigol_dp800 import SimRigolDP800
from beamfind.transports.base import ReplyKind

CATALOGS = Path(__file__).resolve().parents[2] / "catalogs"

# The channels of each profile. The A models share theirs.
CHANNELS = {"dp832": (1, 2, 3), "dp822": (1, 2), "dp821": (1, 2)}
ON_OFF = "ON|OFF"
VOLTS = r"\d+\.\d{2,3}"
AMPS = r"\d+\.\d{2,4}"
# Each query with its page and its reply. {n} is one of the model's channels, and {d} a
# trigger input.
QUERIES = {
    "*IDN?": ("2-24", r"RIGOL TECHNOLOGIES,DP8\d\dA?,[^,]+,[^,]+"),
    "*OPT?": ("2-25", r"(0|DP8-[A-Z0-9]+)(,(0|DP8-[A-Z0-9]+)){5}"),
    ":OUTPut? CH{n}": ("2-63", ON_OFF),
    ":SOURce{n}:VOLTage?": ("2-90", VOLTS),
    ":SOURce{n}:CURRent?": ("2-83", AMPS),
    ":MEASure:ALL? CH{n}": ("2-34", r"\d+\.\d{4},\d+\.\d{4},\d+\.\d{3}"),
    ":OUTPut:CVCC? CH{n}": ("2-53", "CV|CC|UR"),
    ":OUTPut:OVP:VALue? CH{n}": ("2-61", VOLTS),
    ":OUTPut:OVP? CH{n}": ("2-60", ON_OFF),
    ":OUTPut:OVP:QUES? CH{n}": ("2-58", "YES|NO"),
    ":OUTPut:OCP:VALue? CH{n}": ("2-57", AMPS),
    ":OUTPut:OCP? CH{n}": ("2-56", ON_OFF),
    ":OUTPut:OCP:QUES? CH{n}": ("2-54", "YES|NO"),
    ":TIMEr?": ("2-133", ON_OFF),
    ":DELAY?": ("2-16", ON_OFF),
    ":TRIGger:IN? {d}": ("2-145", "D[0-3],(ON|OFF)"),
    ":TRIGger:OUT? {d}": ("2-153", "D[0-3],(ON|OFF)"),
    ":INSTrument:NSELect?": ("2-32", "[123]"),
    ":SYSTem:POWEron?": ("2-123", "DEFAULT|LAST"),
    ":SYSTem:ERRor?": ("2-118", r'-?\d+,".+"'),
}
# Only CH1 and CH2 of a DP832 can track each other (p. 2-66).
PAIR_QUERIES = {
    ":OUTPut:TRACk? CH1": ("2-66", ON_OFF),
    ":OUTPut:TRACk? CH2": ("2-66", ON_OFF),
    ":SYSTem:ONOFFSync?": ("2-122", ON_OFF),
    ":SYSTem:TRACKMode?": ("2-126", "SYNC|INDE"),
}
# What only the driver sends: the page, arguments that every channel takes, and the
# effect.
SETS = {
    ":SOURce{n}:VOLTage": ("2-90", "1.5", "CONFIGURE"),
    ":SOURce{n}:CURRent": ("2-83", "0.5", "CONFIGURE"),
    ":OUTPut": ("2-63", "CH{n},ON", "ENERGIZE"),
    ":OUTPut:OVP:VALue": ("2-61", "CH{n},5", "ENERGIZE"),
    ":OUTPut:OVP": ("2-60", "CH{n},OFF", "ENERGIZE"),
    ":OUTPut:OVP:CLEAR": ("2-59", "CH{n}", "ENERGIZE"),
    ":OUTPut:OCP:VALue": ("2-57", "CH{n},1", "ENERGIZE"),
    ":OUTPut:OCP": ("2-56", "CH{n},OFF", "ENERGIZE"),
    ":OUTPut:OCP:CLEAR": ("2-55", "CH{n}", "ENERGIZE"),
    ":INSTrument:NSELect": ("2-32", "{n}", "CONFIGURE"),
    ":SYSTem:LOCal": ("2-121", "", "CONFIGURE"),
}
# The widest that a channel of these models takes (pp. 2-8 and 2-52), and the channels
# that can be selected.
LIMITS = {
    ":INSTrument:NSELect": (1, 3),
    ":SOURce{n}:VOLTage": (0, 63),
    ":SOURce{n}:CURRent": (0, 16.4),
    ":OUTPut:OVP:VALue": (0.001, 66),
    ":OUTPut:OCP:VALue": (0.0001, 16.8),
}
# The option that a trigger input needs on a model without the A (p. 2-142).
FITTED = ("DP8-TRIGGER",)
# Each can move an output by itself, change much at once or lock somebody out.
REFUSED = (
    *(":DELAY ON", ":DELAY:STAT ON", ":DELAY:CYCLE I", ":DELAY:ENDS ON"),
    *(":DELAY:GROUP 2", ":DELAY:PARA 1,ON,2", ":DELAY:STAT:GEN 01P"),
    *(":DELAY:STOP NONE", ":DELAY:TIME:GEN FIX,1"),
    *(":TIME ON", ":TIME:STAT ON", ":TIME:CYCLE I", ":TIME:ENDS LAST"),
    *(":TIME:GROUP 2", ":TIME:PARA 1,5,1,2", ":TIME:TEMP:CONST"),
    *(":OUTP:TIME P30V,1,5,1,2", ":OUTP:TIME:STAT P30V,ON"),
    *("*TRG", ":INIT", ":INIT:IMM", ":TRIG:IN:IMME", ":TRIG:IN D0,ON"),
    *(":TRIG:IN:CHTY IMM", ":TRIG:IN:RESP D0,ON", ":TRIG:IN:SENS D0,LOW"),
    *(":TRIG:IN:SOUR D0,CH1", ":TRIG:IN:TYPE D0,HIGH", ":TRIG:IN:VOLT CH1,5"),
    *(":TRIG:IN:CURR CH1,1", ":TRIG:DEL 0", ":TRIG:SOUR IMM", ":INST:COUP ALL"),
    *(":TRIG:OUT D0,ON",),
    *(":VOLT:TRIG 5", ":SOUR1:VOLT:TRIG 5", ":CURR:TRIG 1", ":SOUR2:CURR:TRIG 1"),
    *("*RST", "*RCL 1", ":MEM:LOAD RSF,1", ":MMEM:LOAD A.RSF"),
    *(":RECA:LOC 1", ":RECA:EXTE A", ":PRES", ":PRES:APPL", ":PRES:KEY USER1"),
    *(":APPL CH1,5,1", ":APPL? CH1", ":INST CH1", ":INST:SELE CH1", ":INST:SEL CH1"),
    *(":SYST:KLOC ALL,ON", ":SYST:KLOC:STAT ON", ":SYST:LOCK ON", ":SYST:RWL"),
    *(":OUTP:TRAC CH1,ON", ":SYST:ONOFFS ON", ":SYST:TRACKM SYNC"),
)
# The licence and the interfaces' own settings.
FORBIDDEN = (
    *(":LIC:SET X", ":SYST:COMM:GPIB:ADDR 2", ":SYST:COMM:LAN:APPL"),
    *(":SYST:COMM:LAN:AUTO ON", ":SYST:COMM:LAN:DHCP ON", ":SYST:COMM:LAN:DNS X"),
    *(":SYST:COMM:LAN:GATE X", ":SYST:COMM:LAN:IPAD X", ":SYST:COMM:LAN:MAN ON"),
    *(":SYST:COMM:LAN:SMASK X", ":SYST:COMM:RS232:BAUD 9600"),
    *(":SYST:COMM:RS232:DATAB 8", ":SYST:COMM:RS232:FLOWC ON"),
    *(":SYST:COMM:RS232:PARI ODD", ":SYST:COMM:RS232:STOPB 1"),
)


@pytest.fixture(scope="module")
def catalog():
    return load_catalog(CATALOGS / "rigol_dp800.json")


def filled(text: str, profile: str) -> list[str]:
    """``text`` for each of the model's channels and each trigger input."""
    lines = range(4) if "{d}" in text else [0]
    channels = CHANNELS[profile] if "{n}" in text else [1]
    return [text.format(n=n, d=f"D{d}") for n in channels for d in lines]


def queries(profile: str) -> dict[str, tuple[str, str]]:
    """Every query that goes out to the profile, with its page and its reply."""
    pair = PAIR_QUERIES if profile == "dp832" else {}
    return {
        text: row for query, row in QUERIES.items() for text in filled(query, profile)
    } | pair


def forms(catalog):
    return [
        (entry, kind, form)
        for entry in catalog.entries
        for kind in ("set", "query")
        if (form := getattr(entry, kind)) is not None
    ]


def test_each_command_is_cited_for_just_the_models_that_have_it(catalog):
    index = {e.header: e for e in load_index(CATALOGS / "rigol_dp800.index.json")}
    cited = {profile: {} for profile in CHANNELS}
    for entry, _, form in forms(catalog):
        printed = index[entry.header]
        assert (entry.page, entry.group) == (printed.page, printed.group)
        assert not form.verified_on_bench and not form.verified_by_profile
        sent = not (entry.refused or form.refused)
        assert bool(form.manual_by_profile) is sent, form.wire
        for profile, pages in form.manual_by_profile.items():
            cited[profile] |= pages
            assert set(pages.values()) == {f"DP800 PG p. {entry.page}"}, form.wire
    for profile in CHANNELS:
        assert cited[profile] == {
            text: f"DP800 PG p. {page}"
            for text, page in (
                *((text, page) for text, (page, _) in queries(profile).items()),
                *(
                    (text, page)
                    for wire, (page, *_) in SETS.items()
                    for text in filled(wire, profile)
                ),
            )
        }
    assert {
        form.wire: (arg.min, arg.max)
        for _, _, form in forms(catalog)
        for arg in form.args
        if arg.max is not None
    } == LIMITS
    assert all(arg.safety for _, _, f in forms(catalog) for arg in f.args if arg.unit)


@pytest.mark.parametrize("a", ["", "A"])
@pytest.mark.parametrize("profile", CHANNELS)
def test_the_simulated_supply_takes_every_command(catalog, profile, a):
    clock = FakeClock()
    sim = SimRigolDP800(profile.upper() + a, options=FITTED, clock=clock.monotonic)
    port = SimKernelPort(sim, clock.monotonic, clock.sleep)

    def send(text):
        parsed = parse(catalog, text)
        assert render(parsed.form, parsed.args) == text
        assert catalog.unverified(parsed.form, text, profile, manual=True) is None
        port.write(text.encode("ascii") + b"\n")
        return parsed.form

    for wire, (_, arguments, _) in SETS.items():
        for text in filled(f"{wire} {arguments}".rstrip(), profile):
            send(text)
            assert not sim.errors, text
    for text, (_, reply) in queries(profile).items():
        form = send(text)
        assert form.reply is ReplyKind.LINE and form.deadline_s > sim.reply_delay_s
        answer = port.read(form.max_bytes).decode("ascii")
        assert re.fullmatch(f"({reply})\n", answer), (text, answer)


def test_the_clear_that_turns_the_output_on_is_refused_in_every_spelling(catalog):
    """With and without the channel's number (pp. 2-86 and 2-93)."""
    numbered = ["sour1:", "SOURce2:", "SOUR3:", "SOUR01:", "SOUR9:"]
    for colon, source, what, protection, clear, end in itertools.product(
        ("", ":"),
        ("", "SOUR:", "SOURCE:", *numbered),
        ("VOLT", "VOLTage", "CURR", "current"),
        ("PROT", "PROTection"),
        ("CLE", "CLEar", "clear"),
        ("", " ", "?", " CH1", " ON"),
    ):
        text = f"{colon}{source}{what}:{protection}:{clear}{end}"
        with pytest.raises(CommandRefused, match="turns the output on") as refused:
            parse(catalog, text)
        assert refused.value.catalog, text
    # The clear that doesn't is spelled in capitals, so it has no short form.
    for which in ("OVP", "OCP"):
        assert parse(catalog, f":OUTP:{which}:clear CH1").form.internal
        with pytest.raises(CommandRefused, match="not catalogued"):
            parse(catalog, f":OUTP:{which}:CLE CH1")


def test_no_direct_command_changes_the_supply(catalog):
    typed = []
    for text in REFUSED + FORBIDDEN:
        why = "cut the link|An option" if text in FORBIDDEN else "never sent because"
        with pytest.raises(CommandRefused, match=why) as refused:
            parse(catalog, text)
        assert refused.value.catalog, text
        typed.append(re.split("[ ?]", text.removeprefix(":"))[0].split(":"))
    # Those are all of them, with the ones that the catalog only lists. The clears have a
    # test of their own.
    for entry in catalog.entries:
        if entry.refused and "turns the output on" not in entry.refused:
            matched = [match_pattern(entry.pattern, words) for words in typed]
            assert matched.count(None) < len(typed), entry.pattern
    internal = set()
    for entry, kind, form in forms(catalog):
        if entry.refused or form.refused:
            continue
        if kind == "query":  # reading an error takes it off the queue
            takes = form.wire == ":SYSTem:ERRor?"
            assert form.effect is (Effect.CONFIGURE if takes else Effect.PASSIVE)
            assert bool(form.internal) is takes
            continue
        internal.add(form.wire)
        _, arguments, effect = SETS[form.wire]
        assert form.effect is Effect[effect], form.wire
        text = f"{form.wire} {arguments}".format(n=1).rstrip()
        for tool in ("command_set", "command_live"):
            with pytest.raises(ToolError) as why:
                check_form(tool, catalog, parse(catalog, text), "psu")
            assert re.search("psu_|bench_release", str(why.value))  # what does it
    assert internal == SETS.keys()
    # Whoever sends the switch may want it off, so the ways to do that come first,
    # however it was written. The guide has the first, for the selected channel (p. 2-63).
    for text in ("OUTP OFF", "OUTP 0", ":OUTP ALL,OFF", ":OUTP CH1,OFF"):
        with pytest.raises(ToolError) as why:
            _prepared("command_set", catalog, "psu", text, None)
        assert re.search("psu_output_off.*bench_safe.*psu_output_on", str(why.value))


def test_a_channel_is_always_named_and_is_the_models_own(catalog):
    every = {text for profile in CHANNELS for text in queries(profile)} | {
        f"{wire} {arguments}".format(n=n).rstrip()
        for wire, (_, arguments, _) in SETS.items()
        for n in (1, 2, 3)
    }
    for text in every:
        header, _, arguments = text.partition(" ")
        if not re.search(r"CH\d|D\d|SOURce\d", text):
            continue
        without = [re.sub(r"SOURce\d", "SOURce", text), text.replace(":SOURce1", "")]
        without += [f"{header} {re.sub(r'^(CH|D)\d,?', '', arguments)}".rstrip()]
        wrong = [re.sub(r"(CH|D|SOURce)\d", rf"\g<1>{n}", text) for n in (0, 3, 4)]
        for bad in {*without, *wrong} - {text} - every:
            with pytest.raises(CommandRefused):
                parse(catalog, bad)
    for profile, channels in CHANNELS.items():
        known = queries(profile).keys()
        for text in every:
            parsed = parse(catalog, text)
            if parsed.kind == "query":
                has_it = text in known
            else:  # a set names its channel here only in its header
                number = parsed.args.get("n")
                has_it = number is None or number in channels
            why = catalog.unverified(parsed.form, text, profile, manual=True)
            assert (why is None) is has_it, (profile, text)
            assert has_it or why.startswith(f"{text} has no manual page"), text
