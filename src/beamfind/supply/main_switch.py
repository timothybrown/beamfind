"""Supplies whose outputs share one main switch, each with an enable of its own."""

from beamfind.instruments.base import equipment_class
from beamfind.supply.base import SupplyDriver


@equipment_class
class MainSwitchSupply(SupplyDriver):
    """What the switch means here:

    - **On** needs the main switch and the output's enable both on. The supply may still
      have turned the output off itself, as a timer does, so its live state is read.
    - **An ON lights** every enabled output. So a turn-on names them all, or it's refused:
      nothing comes on that the prompt didn't show.
    - **It is sent** once, by the main switch, with every output off before it.
    - **An OFF reaches** the outputs named, by their own switches, or everything by the
      main switch: also when an output named is, or may be, joined to another, or when no
      other is enabled.

    A family has its own sequences so far. The first is ``Keithley2230``."""

    switches = "main"
