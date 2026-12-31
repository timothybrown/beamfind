"""What the drivers of old instruments behind a network adapter share: the status, which
asks the instrument nothing."""

from typing import Literal

from pydantic import Field

from beamfind.instruments.base import ToolError
from beamfind.meter.driver import MeterDriver
from beamfind.meter.readings import ConfigurationChanged
from beamfind.meter.types import MeterResult, Reading, _last_reading
from beamfind.workers import IDN_ENTRY, SequenceContext


class StatusResult(MeterResult):
    """What Beamfind knows without asking the instrument anything."""

    model: str | None
    adapter_serial: str | None
    address: str
    link: str
    lock: Literal["taken", "none", "unknown"] = Field(
        description="Whether the last call could keep other programs off the instrument"
    )
    notice: str | None
    last_reading: Reading | None

    def summary(self) -> str:
        parts = [f"{self.model or 'Model unknown'} at {self.address} {self.link}."]
        if self.last_reading is not None:
            parts.append(_last_reading(self.last_reading).strip())
        if self.notice and self.notice not in self.notes:
            parts.append(self.notice)
        return self._summary(" ".join(parts))


class Refusals:
    """How a meter that can be asked for its settings refuses, beside ``Multimeter``."""

    def _error(self, ctx: SequenceContext, what: str, step: str) -> ToolError:
        nothing = "" if ctx.wrote else " No setting was sent."
        return ToolError(f"{what}{nothing}", unit=self.unit.name, next_step=step)

    def _throw_away(
        self, ctx: SequenceContext, index: int, what: str, step: str
    ) -> None:
        """Give no reading ``index`` of a call, and none at all if it's the first."""
        if index > 1:  # those before it stand
            raise ConfigurationChanged(
                f"{what} So that reading isn't given. Next, {step}."
            )
        raise self._error(ctx, f"{what} So no reading is given.", step)


def adapter_status(
    driver: MeterDriver, ctx: SequenceContext, no_unit: str, *, asks: bool = True
) -> StatusResult:
    """Check that the adapter is still the one in the bench file, and say what's known.
    ``no_unit`` is the note for a last reading without a unit. Without ``asks`` nothing goes
    out, for a driver whose own questions show that the adapter is there."""
    if asks:
        ctx.query(IDN_ENTRY)  # on a connection from before, the adapter may be gone
    unit, identity = driver.unit, ctx.unit.identity
    assert unit.address is not None and unit.link is not None
    locked = getattr(ctx.transport, "locked", None)
    if locked is False:
        ctx.note(
            "The last call got no lock from the adapter, so other programs could use the"
            f" {driver.instrument_label} meanwhile."
        )
    last = driver.last_sample[0] if driver.last_sample else None
    if last is not None and last.value is not None and last.unit is None:
        ctx.note(no_unit)
    return StatusResult(
        model=identity.row.idn_model if identity else None,
        adapter_serial=identity.serial if identity else None,
        address=unit.address,
        link=unit.link,
        lock="unknown" if locked is None else "taken" if locked else "none",
        notice=driver.untested(identity) if identity else None,
        last_reading=last,
    )
