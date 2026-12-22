"""The conformance suite itself (``tests/scope/conformance.py``): it runs every
check past a staged skip; the checks with a broken family here fail it, each at
its own assertion; and the valid families and fixtures here pass. The broken
families are the Tek family with one hook broken on purpose, each driving the
simulated MSO2024B. ``identity``, ``arm_single_then_running_turns_false``,
``poll_hooks_send_one_query`` and ``outputs_inventory`` have no broken family
here yet."""

import contextlib
import dataclasses

import numpy as np
import pytest
from scope.conformance import CHECKS, _a_record, run_conformance, scope_rig

from beamfind.instruments import tek_mso2000
from beamfind.instruments.base import ToolError
from beamfind.instruments.tek_mso2000 import TekMSO2000Family
from beamfind.scope import captures
from beamfind.scope.captures import digital_time
from beamfind.scope.waveform import signed_rails, validity
from beamfind.sim.tek_mso2000 import Signal, SimMSO2000

pytestmark = pytest.mark.anyio


def make_sim(*, clock, serial, **options):
    """The simulated MSO2024B, as a new one starts: on_connect turns headers off."""
    sim = SimMSO2000(
        model="MSO2024B",
        firmware="v1.56",
        serial=serial,
        channels=4,
        clock=clock,
        **options,
    )
    return sim


# The Tek family's error read (collect_errors), after every call's hook.
ERROR_READ = ("*ESR?", "ALLEv?")


def channel_off(sim, ch: str) -> None:
    """Turn ``ch`` off at the simulated scope's front panel."""
    sim.turn(f"SELect:{ch}", "OFF")


def add_to_learn_string(text: str, unit: str) -> str:
    """``text``, a learn string, with ``unit`` as one more message unit after it."""
    return f"{text};{unit}"


async def test_a_staged_skip_ends_only_its_own_check(tmp_path, monkeypatch):
    # Run without only=, a check that skips (a staged hook) mustn't keep the
    # checks after it from running; the skip is reported once all have run.
    ran = []

    def stand_in(name):
        async def check(family, make_sim, tmp_path, **_):
            ran.append(name)
            if name == "setups":
                pytest.skip("staged")

        return check

    for name in list(CHECKS):
        monkeypatch.setitem(CHECKS, name, stand_in(name))
    with pytest.raises(pytest.skip.Exception, match="setups: staged"):
        await run_conformance(
            TekMSO2000Family,
            make_sim,
            tmp_path=tmp_path,
            channel_off=channel_off,
            error_read=ERROR_READ,
            learn_add=add_to_learn_string,
        )
    assert ran == list(CHECKS)


# --- Families each broken in one way, and the check that must fail them ------------


class ExtraSetterWrite(TekMSO2000Family):
    """Rewrites the coupling, unasked, with its own value, so the settings end up
    as asked; the write is still one the change didn't give."""

    def channel_set(self, ctx, ch, change):
        if change.volts_per_div is not None:
            n = self._channel(ctx, ch)
            coupling = ctx.query("channel.coupling", {"x": n}).strip()
            ctx.send("channel.coupling", {"x": n, "coupling": coupling})
        return super().channel_set(ctx, ch, change)


class NoSelectRecheck(TekMSO2000Family):
    """Checks the channel once, at the start, and never again."""

    def _still_on(self, ctx, ch, n, before):
        pass


class SwappedBytes(TekMSO2000Family):
    """Decodes 2-byte codes least significant byte first."""

    def to_waveform(self, raw):
        wf = super().to_waveform(raw)
        if raw.width != 2:
            return wf
        return dataclasses.replace(wf, codes=np.frombuffer(raw.codes, dtype="<i2"))


class WaitingPoll(TekMSO2000Family):
    """Waits a little and asks again when the trigger state reads as unknown."""

    def trigger_state(self, ctx):
        state = super().trigger_state(ctx)
        if state == "unknown":
            self.sleep(0.25)
            state = super().trigger_state(ctx)
        return state


class SleepingPoll(TekMSO2000Family):
    """Waits after an unknown run state, without asking again."""

    def running(self, ctx):
        value = super().running(ctx)
        if value is None:
            self.sleep(0.25)
        return value


class NoRunStop(TekMSO2000Family):
    """Run and Stop send nothing."""

    def run(self, ctx):
        pass

    def stop(self, ctx):
        pass


class NoRun(TekMSO2000Family):
    """Run sends nothing."""

    def run(self, ctx):
        pass


class NoStop(TekMSO2000Family):
    """Stop sends nothing."""

    def stop(self, ctx):
        pass


class AbsentHookAsks(TekMSO2000Family):
    """An absent optional hook that queries the scope before raising Unsupported."""

    def record_triggered(self, ctx):
        ctx.query("acquire.state")
        return super().record_triggered(ctx)


class WritesBeforeSaving(TekMSO2000Family):
    """Sets the stop-after mode inside a framing, which the class's save
    (``before_write``) never sees, before its own writes: the user's setup is
    changed before it is kept."""

    def run(self, ctx):
        with ctx.framing():
            ctx.send("acquire.stopafter", {"mode": "RUNSTop"})
        super().run(ctx)


class NeverSaves(TekMSO2000Family):
    """Stops inside a framing, so the class's save never comes."""

    def stop(self, ctx):
        with ctx.framing():
            ctx.send("acquire.state", {"state": "STOP"})


class TakesLimits(TekMSO2000Family):
    """Takes any unit, limits and all."""

    def validate_unit(self, unit):
        pass


class _EveryHeader(frozenset):
    """A header list that holds every header."""

    def __contains__(self, header):
        return True

    def __or__(self, other):
        return self


class TakesAnyHeader(TekMSO2000Family):
    """Checks a setup's form, but not its headers against those a SET? reply
    holds."""

    def learn_check(self, text):
        return tek_mso2000._learn_check(text, _EveryHeader())


class TakesQueries(TekMSO2000Family):
    """Checks a setup without the units that ask a question, then sends them
    too."""

    def learn_check(self, text):
        units = text.split(";")
        asks = [unit for unit in units if "?" in unit]
        check = super().learn_check(";".join(u for u in units if "?" not in u))
        if not check.ok or not asks:
            return check
        return dataclasses.replace(check, body=";".join([check.body, *asks]))


class VagueLearnRefusal(TekMSO2000Family):
    """Refuses what it should, without saying what."""

    def learn_check(self, text):
        check = super().learn_check(text)
        if check.ok:
            return check
        return dataclasses.replace(check, problem="the setup can't be restored")


class IgnoresAnUnreadProbe(TekMSO2000Family):
    """Takes a probe ratio whatever the probe type read."""

    def require_probe_ratio(self, ctx, ch):
        pass


class ScalesBeforeTheProbeCheck(TekMSO2000Family):
    """Writes the scale before it checks the probe, then refuses the ratio."""

    def channel_set(self, ctx, ch, change):
        if change.probe_ratio is not None and change.volts_per_div is not None:
            ctx.send(
                "channel.scale",
                {"x": self._channel(ctx, ch), "volts_per_div": change.volts_per_div},
            )
        return super().channel_set(ctx, ch, change)


class AsksBeforeTheOnCheck(TekMSO2000Family):
    """Reads the acquisition mode before it checks that the channel is on."""

    def waveform_read(self, ctx, ch, *, width):
        ctx.query("acquire.mode")
        return super().waveform_read(ctx, ch, width=width)


class ChannelGetAsksFirst(TekMSO2000Family):
    """Reads the run state before it checks the channel is the model's."""

    def channel_get(self, ctx, ch):
        ctx.query("acquire.state")
        return super().channel_get(ctx, ch)


class LooseDirectChannels(TekMSO2000Family):
    """Lets a direct command name any channel the catalog does."""

    def _direct_channels(self, ctx, parsed):
        pass


class KeepsTheFirstStop(TekMSO2000Family):
    """Transfers no more points than its first record had: a longer record
    comes as a slice of it, whose preamble agrees with the slice."""

    def waveform_read(self, ctx, ch, *, width):
        raw = super().waveform_read(ctx, ch, width=width)
        points = len(raw.codes) // width
        first = getattr(self, "first_points", None)
        if first is None:
            self.first_points = points
        elif points > first:
            return dataclasses.replace(
                raw,
                codes=raw.codes[: first * width],
                preamble=raw.preamble | {"NR_PT": str(first)},
            )
        return raw


class _Busy:
    """A hook's context with its busy marker replaced by ``busy``."""

    def __init__(self, ctx, busy):
        self._ctx = ctx
        self.busy = busy

    def __getattr__(self, name):
        return getattr(self._ctx, name)


class TransfersUnmarked(TekMSO2000Family):
    """Never marks the unit busy."""

    def waveform_read(self, ctx, ch, *, width):
        unmarked = _Busy(ctx, lambda seconds, reason: contextlib.nullcontext())
        return super().waveform_read(unmarked, ch, width=width)


class ClearsBeforeTheTransfer(TekMSO2000Family):
    """Marks the unit busy and clears the marker at once, before the transfer."""

    def waveform_read(self, ctx, ch, *, width):
        @contextlib.contextmanager
        def busy(seconds, reason):
            with ctx.busy(seconds, reason):
                pass
            yield

        return super().waveform_read(_Busy(ctx, busy), ch, width=width)


class MarksTooBriefly(TekMSO2000Family):
    """Marks the unit busy for a millisecond, whatever the transfer needs."""

    def waveform_read(self, ctx, ch, *, width):
        brief = _Busy(ctx, lambda seconds, reason: ctx.busy(0.001, reason))
        return super().waveform_read(brief, ch, width=width)


class SwapsThePods(TekMSO2000Family):
    """Stores each digital word high byte first."""

    def to_digital(self, raw):
        samples = super().to_digital(raw)
        words = np.frombuffer(samples.data, dtype="<u2")
        return dataclasses.replace(samples, data=words.astype(">u2").tobytes())


class LinesStuckLow(TekMSO2000Family):
    """Loses the two lines the checks drive."""

    def to_digital(self, raw):
        samples = super().to_digital(raw)
        words = np.frombuffer(samples.data, dtype="<u2") & ~np.uint16(1 << 1 | 1 << 10)
        return dataclasses.replace(samples, data=words.astype("<u2").tobytes())


class NoLineRecheck(TekMSO2000Family):
    """Checks the digital lines once, at the start, and never again."""

    def _lines_still_on(self, ctx, lines, before):
        if before == "the transfer was set up":
            super()._lines_still_on(ctx, lines, before)


class SendsTheLinesUnmarked(TekMSO2000Family):
    """Clears the busy marker before the digital transfer."""

    def digital_read(self, ctx, lines):
        @contextlib.contextmanager
        def busy(seconds, reason):
            with ctx.busy(seconds, reason):
                pass
            yield

        return super().digital_read(_Busy(ctx, busy), lines)


@pytest.mark.parametrize(
    ("family", "check", "message"),
    [
        (
            TakesLimits,
            "refuses_limits_in_the_bench_file",
            "TakesLimits took limits in a scope's bench file entry",
        ),
        (
            TakesAnyHeader,
            "learn_check_refuses_unknown_headers_and_queries",
            "learn_check took the family's setup with ':BEAMFIND:NOTAHEADER 1' added",
        ),
        (
            TakesQueries,
            "learn_check_refuses_unknown_headers_and_queries",
            "learn_check took the family's setup with 'SELect:CH1?' added",
        ),
        (
            VagueLearnRefusal,
            "learn_check_refuses_unknown_headers_and_queries",
            "its refusal doesn't name ':BEAMFIND:NOTAHEADER'",
        ),
        (
            IgnoresAnUnreadProbe,
            "probe_ratio_refused_when_not_settable",
            "require_probe_ratio took a probe ratio with the probe type unread",
        ),
        (
            ScalesBeforeTheProbeCheck,
            "probe_ratio_refused_when_not_settable",
            "channel_set wrote ['CH1:SCAle 1.000000E+00'] before refusing",
        ),
        (
            AsksBeforeTheOnCheck,
            "waveform_read_preconditions",
            "alone, but it sent ['ACQuire:MODe?', 'SELect:CH1?']",
        ),
        (
            ChannelGetAsksFirst,
            "waveform_read_preconditions",
            "channel_get sent ['ACQuire:STATE?'] for CH5",
        ),
        (
            LooseDirectChannels,
            "waveform_read_preconditions",
            "took CH3, which the model lacks",
        ),
        (
            KeepsTheFirstStop,
            "waveform_read_and_to_waveform",
            "carried 125000 bytes, not the whole record's 1250000 points",
        ),
        (
            TransfersUnmarked,
            "waveform_read_is_marked_busy",
            "width 1: the read set and cleared the busy marker as [], not once",
        ),
        (
            ClearsBeforeTheTransfer,
            "waveform_read_is_marked_busy",
            "width 1: the transfer 'WAVFrm?' wasn't inside the busy marker",
        ),
        (
            MarksTooBriefly,
            "waveform_read_is_marked_busy",
            "width 1: the busy marker ran out",
        ),
        (
            WritesBeforeSaving,
            "writing_hooks_save_first",
            "run wrote 'ACQuire:STOPAfter RUNSTOP' before keeping the setup",
        ),
        (
            NeverSaves,
            "writing_hooks_save_first",
            "stop wrote 'ACQuire:STATE STOP' before keeping the setup",
        ),
        (
            ExtraSetterWrite,
            "setters_return_the_readback",
            "the setter wrote ['CH1:COUPling DC', 'CH1:SCAle",
        ),
        (
            NoSelectRecheck,
            "waveform_read_preconditions",
            "CH1 went off after 'DATa:SOUrce CH1'; the read ended in AmbiguousIO",
        ),
        (SwappedBytes, "waveform_read_and_to_waveform", "width 2: codes sent as"),
        (
            WaitingPoll,
            "readbacks_never_invent_values",
            "('trigger_state', ['TRIGger:STATE?', 'TRIGger:STATE?'])",
        ),
        (
            SleepingPoll,
            "readbacks_never_invent_values",
            "running waited [0.25] on an unknown reply",
        ),
        (NoRunStop, "run_and_stop_take_effect", "run, but reads as stopped"),
        (NoRun, "run_and_stop_take_effect", "run, but reads as stopped"),
        (NoStop, "run_and_stop_take_effect", "stopped, but reads as running"),
        (
            AbsentHookAsks,
            "optional_hooks_follow_their_flags",
            "record_triggered is absent, but sent ['ACQuire:STATE?'] first",
        ),
        (
            SwapsThePods,
            "digital_capture_returns_the_lines",
            "is 0x0200, not 0x0002 as driven",
        ),
        (
            LinesStuckLow,
            "digital_capture_returns_the_lines",
            "sample 62500 is 0x0000, not 0x0002 as driven",
        ),
        (
            LinesStuckLow,
            "change_list_matches_the_samples",
            "the samples change at [(0, 0, 0)]",
        ),
        (
            SendsTheLinesUnmarked,
            "digital_capture_returns_the_lines",
            "the digital lines: the transfer 'WAVFrm?' wasn't inside the busy marker",
        ),
        (
            NoLineRecheck,
            "off_line_is_never_transferred",
            "D10 off after 'DATa:SOUrce DIGITAL': the read was taken",
        ),
    ],
    ids=lambda value: value.__name__ if isinstance(value, type) else "",
)
async def test_the_check_fails_a_family_that_breaks_it(
    tmp_path, family, check, message
):
    # Each fails at the assertion meant for it, not somewhere on the way.
    with pytest.raises(AssertionError) as failure:
        await run_conformance(
            family,
            make_sim,
            tmp_path=tmp_path,
            only=check,
            channel_off=channel_off,
            error_read=ERROR_READ,
            learn_add=add_to_learn_string,
        )
    assert message in str(failure.value)


# --- Valid families and fixtures the checks must pass, and narrower breakages ------


async def check(tmp_path, name, *, family=TekMSO2000Family, sim=make_sim):
    await run_conformance(
        family,
        sim,
        tmp_path=tmp_path,
        only=name,
        channel_off=channel_off,
        error_read=ERROR_READ,
        learn_add=add_to_learn_string,
    )


def one_sample_late(t0_s, dt_s):
    return digital_time(t0_s + dt_s, dt_s)


@pytest.mark.parametrize(
    ("where", "name", "broken", "message"),
    [
        (
            captures.DigitalLines,
            "mask",
            property(lambda lines: 0xFFFF),
            "the change list holds",
        ),
        (captures, "digital_time", one_sample_late, "the change list gives the times"),
    ],
    ids=["every_line", "late_times"],
)
async def test_the_change_list_check_fails_a_wrong_list(
    tmp_path, monkeypatch, where, name, broken, message
):
    monkeypatch.setattr(where, name, broken)
    with pytest.raises(AssertionError, match=message):
        await check(tmp_path, "change_list_matches_the_samples")


def wide_sine_sim(**options):
    """CH1 carries a sine that spans more than half the 8-bit codes, unclipped."""
    return make_sim(**options, signals={"CH1": Signal("sine", 2.0, 1e3)})


async def test_the_byte_order_check_passes_a_wide_unclipped_record(tmp_path):
    async with scope_rig(TekMSO2000Family, wide_sine_sim, tmp_path) as r:
        await _a_record(r, "CH1")
        one = r.driver.to_waveform(await r.call("waveform_read", "CH1", width=1))
        assert one.valid.all()
        assert np.ptp(one.codes.astype(np.int64)) >= 128
    await check(tmp_path, "waveform_read_and_to_waveform", sim=wide_sine_sim)


class OneLevelSim(SimMSO2000):
    """A record whose codes alternate between 0 and 1: one level apart."""

    def _make_codes(self, record, ch):
        return (b"\x00\x01" * (record.length // 2 + 1))[: record.length]


def one_level_sim(*, clock, serial, **options):
    sim = OneLevelSim(
        model="MSO2024B",
        firmware="v1.56",
        serial=serial,
        channels=4,
        clock=clock,
        **options,
    )
    return sim


async def test_the_byte_order_check_doesnt_depend_on_the_record(tmp_path):
    # A swap moves a one-level record by at most one level, so only a check that
    # doesn't rely on the signal can catch it there.
    name = "waveform_read_and_to_waveform"
    await check(tmp_path, name, sim=one_level_sim)
    with pytest.raises(AssertionError):
        await check(tmp_path, name, family=SwappedBytes, sim=one_level_sim)


class LeavesTheDefaultRails(TekMSO2000Family):
    """States no rails where they are the signed type's own: the summary's
    default."""

    def to_waveform(self, raw):
        wf = super().to_waveform(raw)
        if tuple(wf.provenance["rails"]) != signed_rails(raw.width):
            return wf
        provenance = dict(wf.provenance)
        del provenance["rails"]
        return dataclasses.replace(wf, provenance=provenance)


class ReservesACodeByTheRail(TekMSO2000Family):
    """Keeps the code just above the low rail as a sentinel, and says so: the next
    code the record's format can carry (its low bits zero where it has fewer bits
    than its width)."""

    def to_waveform(self, raw):
        wf = super().to_waveform(raw)
        rails = tuple(wf.provenance["rails"])
        reserved = [rails[0] + (1 << (8 * raw.width - wf.provenance["bits"]))]
        valid = wf.valid & validity(wf.codes, rails=rails, sentinel_codes=reserved)
        return dataclasses.replace(
            wf, valid=valid, provenance=dict(wf.provenance, sentinel_codes=reserved)
        )


class IgnoresItsSentinel(ReservesACodeByTheRail):
    """Declares a sentinel code, but marks it valid."""

    def to_waveform(self, raw):
        wf = super().to_waveform(raw)
        valid = wf.valid | np.isin(wf.codes, wf.provenance["sentinel_codes"])
        return dataclasses.replace(wf, valid=valid)


class IgnoresItsRails(TekMSO2000Family):
    """States its rails, but marks every code valid."""

    def to_waveform(self, raw):
        wf = super().to_waveform(raw)
        return dataclasses.replace(wf, valid=np.ones_like(wf.valid))


@pytest.mark.parametrize("family", [LeavesTheDefaultRails, ReservesACodeByTheRail])
async def test_the_rails_check_takes_the_rails_and_sentinels_a_family_states(
    tmp_path, family
):
    await check(
        tmp_path, "to_waveform_marks_rails_and_sentinels_invalid", family=family
    )


@pytest.mark.parametrize("family", [IgnoresItsSentinel, IgnoresItsRails])
async def test_the_rails_check_fails_a_family_that_ignores_them(tmp_path, family):
    with pytest.raises(AssertionError):
        await check(
            tmp_path, "to_waveform_marks_rails_and_sentinels_invalid", family=family
        )


class PutsTheSourceBack(TekMSO2000Family):
    """Restores the transfer source after the transfer: cleanup with no query
    about the record."""

    def waveform_read(self, ctx, ch, *, width):
        self._channel(ctx, ch)
        if width not in (1, 2):
            return super().waveform_read(ctx, ch, width=width)
        if not self.channel_on(ctx, ch):  # its on-check alone, as the Tek's
            raise ToolError(f"{ch} is off; nothing was transferred", unit="scope")
        previous = ctx.query("data.source").strip().upper()
        raw = super().waveform_read(ctx, ch, width=width)
        ctx.send("data.source", {"source": previous})
        return raw


async def test_the_select_sweep_allows_cleanup_after_the_transfer(tmp_path):
    await check(tmp_path, "waveform_read_preconditions", family=PutsTheSourceBack)


@pytest.mark.parametrize(
    "missing",
    ["its record length was read", "its filter frequency was read", "the transfer"],
)
async def test_the_select_sweep_catches_each_missing_recheck(tmp_path, missing):
    class MissesOneRecheck(TekMSO2000Family):
        def _still_on(self, ctx, ch, n, before):
            if before != missing:
                super()._still_on(ctx, ch, n, before)

    with pytest.raises(AssertionError, match="CH1 went off"):
        await check(tmp_path, "waveform_read_preconditions", family=MissesOneRecheck)


def video_sim(**options):
    """The scope as its owner left it: on a video trigger."""
    sim = make_sim(**options)
    sim.turn("TRIGger:A:TYPe", "VIDeo")
    return sim


async def test_the_setter_check_passes_a_scope_left_on_video(tmp_path):
    await check(tmp_path, "setters_return_the_readback", sim=video_sim)


# --- The suite reads the family's own transfer format and fields -------------------


def sim_of(sim_type, *, clock, serial, **options):
    sim = sim_type(
        model="MSO2024B",
        firmware="v1.56",
        serial=serial,
        channels=4,
        clock=clock,
        **options,
    )
    return sim


class LittleEndianSim(SimMSO2000):
    """A scope that sends 2-byte codes least significant byte first, and says so
    in its preamble (BYT_Or LSB)."""

    def _preamble_fields(self, ch):
        return super()._preamble_fields(ch) | {"BYT_OR": "LSB"}

    def _codes(self, ch):
        codes = super()._codes(ch)
        if self.data_width != 2:
            return codes
        return np.frombuffer(codes, dtype=">i2").astype("<i2").tobytes()


class LittleEndianFamily(TekMSO2000Family):
    """Decodes the little-endian scope correctly."""

    def to_waveform(self, raw):
        if raw.width == 2:
            assert raw.preamble["BYT_OR"] == "LSB"
            raw = dataclasses.replace(
                raw,
                preamble=raw.preamble | {"BYT_OR": "MSB"},
                codes=np.frombuffer(raw.codes, dtype="<i2").astype(">i2").tobytes(),
            )
        return super().to_waveform(raw)


def little_endian_sim(**options):
    return sim_of(LittleEndianSim, **options)


async def test_the_byte_order_check_follows_the_transfers_byte_order(tmp_path):
    async with scope_rig(LittleEndianFamily, little_endian_sim, tmp_path) as r:
        await _a_record(r, "CH1")
        one = r.driver.to_waveform(await r.call("waveform_read", "CH1", width=1))
        two = r.driver.to_waveform(await r.call("waveform_read", "CH1", width=2))
        assert (two.codes == one.codes.astype(np.int16) * 256).all()
    await check(
        tmp_path,
        "waveform_read_and_to_waveform",
        family=LittleEndianFamily,
        sim=little_endian_sim,
    )
    await check(
        tmp_path,
        "to_waveform_marks_rails_and_sentinels_invalid",
        family=LittleEndianFamily,
        sim=little_endian_sim,
    )


class ChecksSamplePadding(TekMSO2000Family):
    """Refuses 2-byte Sample data whose low bytes aren't zero, as 8-bit data
    padded to 2 bytes always has them (Prog 2-59)."""

    def to_waveform(self, raw):
        padded = raw.width == 2 and raw.preamble["COMPOSITION"] == "COMPOSITE_YT"
        if padded and any(raw.codes[1::2]):
            raise ToolError("8-bit Sample data has zero low bytes", unit="scope")
        return super().to_waveform(raw)


async def test_the_probes_keep_the_transfers_padding(tmp_path):
    for name in (
        "waveform_read_and_to_waveform",
        "to_waveform_marks_rails_and_sentinels_invalid",
    ):
        await check(tmp_path, name, family=ChecksSamplePadding)


class DropsTheLastUsableAverageCode(TekMSO2000Family):
    """Marks the code one below its top rail (0x7EFF, a reading) invalid in
    Average at 2 bytes."""

    def to_waveform(self, raw):
        wf = super().to_waveform(raw)
        if raw.width == 2 and raw.preamble["COMPOSITION"] == "SINGULAR_YT":
            _, high = wf.provenance["rails"]
            return dataclasses.replace(wf, valid=wf.valid & (wf.codes < high - 1))
        return wf


async def test_the_rails_check_fails_a_mask_one_code_too_wide(tmp_path):
    with pytest.raises(AssertionError, match="just inside"):
        await check(
            tmp_path,
            "to_waveform_marks_rails_and_sentinels_invalid",
            family=DropsTheLastUsableAverageCode,
        )


class NeedsTheChannelOnUntilTheReplyStarts(SimMSO2000):
    """A scope that drops a queued waveform reply if its source goes off before
    the reply's first byte is read."""

    def turn(self, setting, value):
        super().turn(setting, value)
        if (
            setting == f"SELect:{self.data_source}"
            and value == "OFF"
            and self._replies
            and b";#" in self._replies[0].data[:300]
        ):
            self._replies.clear()


def needs_on_sim(**options):
    return sim_of(NeedsTheChannelOnUntilTheReplyStarts, **options)


async def test_the_select_sweep_turns_the_channel_off_only_between_exchanges(
    tmp_path,
):
    # The Tek checks SELect just before WAVFrm?; the sweep mustn't turn the
    # channel off after WAVFrm? is sent and before its reply has started.
    async with scope_rig(TekMSO2000Family, needs_on_sim, tmp_path) as r:
        await _a_record(r, "CH1")
        await r.call("waveform_read", "CH1", width=1)
        assert r.sent[-2:] == ["SELect:CH1?", "WAVFrm?"]
        assert r.traffic == ["HEADer OFF", *r.sent, "*ESR?", "ALLEv?"]
    await check(tmp_path, "waveform_read_preconditions", sim=needs_on_sim)


class EdgeOnlyHoldoffSim(SimMSO2000):
    """A scope whose holdoff reads only under an edge trigger."""

    def _holdoff(self, call):
        if self.trigger_type == "VID":
            call.none()
            return "N/A"
        return super()._holdoff(call)


def video_edge_only_holdoff_sim(**options):
    sim = sim_of(EdgeOnlyHoldoffSim, **options)
    sim.turn("TRIGger:A:TYPe", "VIDeo")
    return sim


async def test_the_setter_check_lets_an_unrequested_field_become_readable(tmp_path):
    async with scope_rig(TekMSO2000Family, video_edge_only_holdoff_sim, tmp_path) as r:
        before = await r.call("trigger_get")
        assert (before.type, before.holdoff_s) == ("video", None)
    await check(
        tmp_path, "setters_return_the_readback", sim=video_edge_only_holdoff_sim
    )


WORD_SENTINEL = -32767  # a 2-byte code, with its low byte set


class SharesAWordSentinel(TekMSO2000Family):
    """States one sentinel list for every 2-byte record, padded Sample and native
    Average alike, though only Average can carry its code."""

    def to_waveform(self, raw):
        wf = super().to_waveform(raw)
        if raw.width == 1:
            return wf
        rails = tuple(wf.provenance["rails"])
        marked = validity(wf.codes, rails=rails, sentinel_codes=(WORD_SENTINEL,))
        return dataclasses.replace(
            wf,
            valid=wf.valid & marked,
            provenance=dict(
                wf.provenance, settings={"sentinel_codes": [WORD_SENTINEL]}
            ),
        )


async def test_the_rails_check_skips_a_sentinel_the_format_cant_carry(tmp_path):
    await check(
        tmp_path,
        "to_waveform_marks_rails_and_sentinels_invalid",
        family=SharesAWordSentinel,
    )


class TakesWidthThree(TekMSO2000Family):
    """Takes width 3 as width 1, refusing it only through the off-channel check."""

    def waveform_read(self, ctx, ch, *, width):
        return super().waveform_read(ctx, ch, width=1 if width == 3 else width)


async def test_the_width_check_reads_an_on_channel(tmp_path):
    # Width 3 is refused for itself, not because the channel happened to be off.
    with pytest.raises(AssertionError, match="width 3"):
        await check(tmp_path, "waveform_read_preconditions", family=TakesWidthThree)


class ExtraErrorQuery(TekMSO2000Family):
    """Sends one query more after its error read: traffic no call asked for."""

    def collect_errors(self, ctx):
        found = super().collect_errors(ctx)
        ctx.query("common.idn")
        return found


async def test_the_traffic_checks_catch_an_extra_query_after_the_error_read(tmp_path):
    # The family declares its error read (*ESR?, ALLEv?), and the whole call is
    # checked against it, not against what another call happened to send.
    with pytest.raises(AssertionError, match="error read"):
        await check(tmp_path, "waveform_read_preconditions", family=ExtraErrorQuery)
