"""What the drivers of old instruments behind a network adapter share: the status, which
asks the instrument nothing, and the line that says what Beamfind takes on trust."""

from typing import Literal

from pydantic import Field

from beamfind.meter.driver import MeterDriver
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
    on_trust: str = Field(description="What Beamfind can't check")
    last_reading: Reading | None

    def summary(self) -> str:
        parts = [f"{self.model or 'Model unknown'} at {self.address} {self.link}."]
        if self.last_reading is not None:
            parts.append(_last_reading(self.last_reading).strip())
        said = (self.notice, self.on_trust)
        parts += [line for line in said if line and line not in self.notes]
        return self._summary(" ".join(parts))


def on_trust(driver: MeterDriver) -> str:
    return (
        f"Beamfind can only check the adapter. It takes your word that the"
        f" {driver.family_label} is at {driver.unit.link}."
    )


def adapter_status(
    driver: MeterDriver, ctx: SequenceContext, no_unit: str
) -> StatusResult:
    """Check that the adapter is still the one in the bench file, and say what's known.
    ``no_unit`` is the note for a last reading without a unit."""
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
        on_trust=on_trust(driver),
        last_reading=last,
    )
