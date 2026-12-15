"""The calibrated waveform (Design 6): what every family's record becomes.

Every family's preamble reduces to one linear map per sample, so a record is its
codes and five numbers. On the Tek, a sample's value is (code − YOFf) × YMUlt + YZEro
(Prog 2-360) and its time XZEro + n × XINcr, PT_Off being 0 (Prog 2-358); the Rigol
DS1000Z's (code − YORigin − YREFerence) × YINCrement maps the same way (its
programming guide, p. 2-226).

``valid`` marks the samples that mean something as a reading: not at the ADC's rail
codes, where the signal was clipped and the true value lies beyond, and not at a
code the family reserves for "no value" (``validity`` builds it).

numpy is imported inside the functions and methods only, so importing the scope
layer costs nothing until a waveform is used.
"""

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np


def _real(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def signed_rails(width: int) -> tuple[int, int]:
    """The lowest and highest code of a signed ``width``-byte sample (1 or 2): where
    an ADC whose codes fill the type clips."""
    if width not in (1, 2) or isinstance(width, bool):
        raise ValueError(f"a sample is 1 or 2 bytes, not {width!r}")
    top = 1 << (8 * width - 1)
    return -top, top - 1


def validity(
    codes: np.ndarray,
    *,
    rails: tuple[int, int],
    sentinel_codes: frozenset[int] | set[int] | tuple[int, ...] = (),
) -> np.ndarray:
    """A bool array, one per code: False at either rail code (clipped) and at each
    of ``sentinel_codes`` (codes the family uses for no value), True elsewhere."""
    import numpy as np

    low, high = rails
    if not low < high:
        raise ValueError(f"the rails are (lowest, highest), not {rails!r}")
    codes = np.asarray(codes)
    valid = (codes != low) & (codes != high)
    if len(sentinel_codes):
        valid &= ~np.isin(codes, list(sentinel_codes))
    return valid


@dataclass(frozen=True, eq=False)
class Waveform:
    """One channel's record: its ``codes`` (a one-dimensional numpy int8 or int16
    array, in either byte order, kept in the machine's own), the time of the first
    sample ``t0`` and the step ``dt`` in seconds, the vertical map ``y_mult``,
    ``y_off`` and ``y_zero``, ``valid`` (a bool array, one per code) and
    ``provenance`` (how it was taken, JSON-able).

    It keeps read-only copies of the arrays and a copy of the provenance, so
    nothing the family holds can change it."""

    channel: str
    codes: Any
    t0: float
    dt: float
    y_mult: float
    y_off: float
    y_zero: float
    valid: Any
    provenance: dict

    def __post_init__(self) -> None:
        import numpy as np

        if not isinstance(self.channel, str) or not self.channel.strip():
            raise ValueError(f"Waveform.channel must be its name, not {self.channel!r}")
        codes = self.codes
        if not (
            isinstance(codes, np.ndarray)
            and codes.dtype.kind == "i"
            and codes.dtype.itemsize in (1, 2)
        ):
            raise TypeError(
                "Waveform.codes must be a numpy int8 or int16 array (either byte"
                f" order), not {getattr(codes, 'dtype', type(codes).__name__)}"
            )
        if codes.ndim != 1:
            raise ValueError(
                f"Waveform.codes must be one-dimensional, not of shape {codes.shape}"
            )
        valid = self.valid
        if not isinstance(valid, np.ndarray) or valid.dtype != np.bool_:
            raise TypeError("Waveform.valid must be a numpy bool array")
        if valid.shape != codes.shape:
            raise ValueError(
                f"Waveform.valid has shape {valid.shape}, not the codes' {codes.shape}"
            )
        for name in ("t0", "y_mult", "y_off", "y_zero"):
            if not _real(getattr(self, name)):
                raise ValueError(
                    f"Waveform.{name} must be a finite number, not"
                    f" {getattr(self, name)!r}"
                )
        if not (_real(self.dt) and self.dt > 0):
            raise ValueError(f"Waveform.dt must be above 0 seconds, not {self.dt!r}")
        if not isinstance(self.provenance, dict):
            raise TypeError(
                f"Waveform.provenance must be a dict, not {self.provenance!r}"
            )
        # A copy in the machine's own byte order: the Tek sends two-byte codes most
        # significant byte first (RIBinary, Prog 2-127).
        kept_codes = codes.astype(np.dtype(f"i{codes.dtype.itemsize}"), copy=True)
        kept_codes.setflags(write=False)
        kept_valid = valid.copy()
        kept_valid.setflags(write=False)
        object.__setattr__(self, "codes", kept_codes)
        object.__setattr__(self, "valid", kept_valid)
        object.__setattr__(self, "provenance", dict(self.provenance))
        for name in ("t0", "dt", "y_mult", "y_off", "y_zero"):
            object.__setattr__(self, name, float(getattr(self, name)))

    def volts(self) -> np.ndarray:
        """Each sample's value, (code − y_off) × y_mult + y_zero, as float64. Where
        ``valid`` is False the number isn't a reading: a clipped sample's true
        value lies beyond it, and a sentinel's has none."""
        import numpy as np

        return (self.codes.astype(np.float64) - self.y_off) * self.y_mult + self.y_zero

    def times(self) -> np.ndarray:
        """Each sample's time, t0 + n × dt seconds, as float64."""
        import numpy as np

        return self.t0 + self.dt * np.arange(self.codes.shape[0], dtype=np.float64)
