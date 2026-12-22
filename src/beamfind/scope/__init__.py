"""The scope equipment class (Design 6): what every oscilloscope family shares.

``driver`` holds ``ScopeDriver``, the class a family subclasses, with its model rows,
capabilities and hooks; ``types`` the settings and records the hooks pass;
``waveform`` the calibrated waveform a record becomes; ``incident`` the recovery from a
hang, which the worker runs. Nothing here imports numpy until a waveform is used.
"""
