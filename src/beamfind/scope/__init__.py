"""The scope equipment class (Design 6): what every oscilloscope family shares.

``base`` holds ``ScopeDriver``, what any scope has with the bench; ``kept``
``SetupScope``, one whose setup Beamfind keeps; ``driver`` holds ``DigitalScope``, with
its model rows, capabilities and hooks; ``counting`` the type whose acquisition counter
shows that a record is new, with ``capture`` and ``watch`` for its recordings; ``types``
the settings and records the hooks pass; ``waveform`` the calibrated waveform a record
becomes; ``analog`` ``AnalogScope``, which has no recordings; ``incident`` the recovery
from a hang, which the worker runs. Nothing here imports numpy until a waveform is used.
"""
