"""Instrument drivers (Design 6): one module per instrument model.

``base`` holds the driver base class and the tool decorator, ``loader`` finds the
drivers. Every other public module here is a driver module and must define at least
one driver; a helper module's name starts with an underscore.
"""
