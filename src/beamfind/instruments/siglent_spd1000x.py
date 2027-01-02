"""Siglent's SPD1305X and SPD1168X supplies over USB, from Siglent's user manual UM0501X-E03B
(UM), which the catalog cites, and from what owners have reported. Nobody on the project has
one.

They speak as the SPD3303X does, so ``SiglentSPD`` does nearly all of it: the pauses, the two
status words with the volts and amps between them, and what an old answer or a lost one means.

**The status word has other places** (UM p. 60). Bit 5 is the 4-wire sense, which on an SPD3303X
says that CH2 is on, and no bit is for series or parallel. So each row has its own, and neither
driver takes the other's models.

**One output, and nothing beside it.** No CH3, so a stop sends one OFF.

**The timer goes on by itself.** It waits while the output is off, and with the next ON it takes
up its volts and amps where it was (UM p. 45). So it blocks each setting and each ON.

**With the 4-wire sense on,** the supply measures at its sense terminals, and gives up to 1 V more
at the others, and beyond that it shuts off (UM p. 38). The prompt says so then (``caution``).
"""

import time
from collections.abc import Callable
from decimal import Decimal
from typing import Final

from beamfind.config import UnitConfig
from beamfind.instruments.base import IdentitySequence
from beamfind.instruments.siglent_spd import Bits, SiglentRow, SiglentSPD
from beamfind.sim.siglent_spd import SimSiglentSPD
from beamfind.supply.hooks import Lacking
from beamfind.supply.types import Connected
from beamfind.workers import SequenceContext

SENSE: Final = 0x20  # UM p. 60
# untested: spd1000x-sense
FOUR_WIRES: Final = (
    "4-wire sense is on, so its sense leads have to be at the load. Without them the output can"
    " go up to 1 V too high before the supply shuts it off."
)
# untested: spd1000x-off-caveat
OFF_CAVEAT: Final = (
    'Nobody has compared this supply\'s "off" with a meter yet. After a turn-off, look at the'
    " light of its On/Off key or a meter."
)
# untested: spd1000x-lock
BY_HAND: Final = (
    "Press its On/Off key briefly, and only if its light is on: it toggles, and held for a second"
    " it switches the supply's own timer. If its keys are locked or you aren't sure, use its"
    " power switch."
)

# UM p. 16 has the ratings and the steps. Four owners' supplies gave this name, and UM's example
# has the maker as Siglent alone (p. 54). The USB ID is from the programs of five owners, for both
# models. The one in UM's example is that of a spectrum analyzer of Siglent's.
# untested: spd1000x-usb-id
_ROWS = tuple(
    SiglentRow(
        "Siglent Technologies",
        model,
        pid="1410",
        name_seen=True,
        bench_checked=frozenset(),
        channels=("CH1",),
        profile=model.lower(),
        volts=volts,
        amps=amps,
        step=Decimal("0.001"),
        word={"CH1": Bits(0x01, 0x10, 0x40)},  # UM p. 60
        modes=False,
        from_manual=True,
    )
    for model, volts, amps in (("SPD1305X", 30, 5), ("SPD1168X", 16, 8))
)
_TWIN = "it looks like Siglent's SPD1000X, and nobody has compared the two yet"
REFUSED: Final = {"T3PS30051P": _TWIN, "T3PS16081P": _TWIN}


class SiglentSPD1000X(SiglentSPD):
    watch_takes_panel = False  # its keys go on working
    model = "siglent_spd1000x"
    models = _ROWS
    other_ids = ()
    unread = {}  # noqa: RUF012 - nothing changes it
    refused = REFUSED
    others = ("siglent_spd", ("SPD3303X", "SPD3303X-E"))
    catalog_file = "siglent_spd1000x.json"
    family_label = "Siglent SPD1000X"
    # untested: spd1000x-off-caveat
    # untested: spd1000x-line-feed
    unsure = (
        "whether its output is really off each time it says so, and whether a firmware older"
        " than 2.1.1.9 obeys each OFF"
    )
    off_caveat = OFF_CAVEAT
    bench_sheet = "siglent-spd1000x"
    identity_sequence = IdentitySequence()
    no_class_requests = (
        "no USBTMC clear or status-byte read is sent to an SPD1000X but a stop's last resort,"
        " since nobody has seen what one does there"
    )
    words = SiglentSPD.words._replace(
        # untested: spd1000x-trip-unknown
        stays_off=(
            "It may have given power for a moment. One of its shutoffs may have tripped, which"
            " only its panel can show."
        ),
    )
    # UM p. 57 has commands for both, and its edition of 2020 had none.
    # untested: spd1000x-shutoffs
    unreadable = Lacking(
        ("volts", "amps"),
        "only newer firmware has commands for them, and none says whether one has tripped",
    )
    keys_return = (  # UM p. 47
        "Its keys go on working while Beamfind uses it, unless somebody has locked them. Then"
        " hold Ver/Lock until the lock is gone from the screen."
    )

    @staticmethod
    def simulator(
        unit: UnitConfig,
        state_file: object,
        kill_after: str | None,
        stall_after: str | None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> SimSiglentSPD:
        return SimSiglentSPD("SPD1305X", serial=unit.instrument_serial, clock=clock)

    def connected(self, ctx: SequenceContext) -> Connected:
        """Nothing to ask: a full status has just read the word for the timer."""
        said = self.caution() or "It senses at its own terminals (2-wire)."
        if self._word is None:
            said = "Whether 4-wire sense is on couldn't be read."
        return Connected([said], [])

    def caution(self) -> str | None:
        return FOUR_WIRES if self._word is not None and self._word & SENSE else None

    def panel_stop(self) -> str:
        return BY_HAND
