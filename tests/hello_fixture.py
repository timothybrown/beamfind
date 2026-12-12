"""The bridge's hello and goodbye lines, as the service reads them (Global
Constraints: connection framing). Written out here, not built from the service's
constants, so the tests pin the wire format: the connection layer's tests (Task 21)
send them and the bridge's tests (Task 23) check the bridge sends them."""

import json


def hello_line(token: str, label: str) -> bytes:
    """``{"beamfind_hello": {"session_token": token, "label": label}}`` and a newline."""
    hello = {"beamfind_hello": {"session_token": token, "label": label}}
    return json.dumps(hello).encode() + b"\n"


def bye_line(token: str) -> bytes:
    """``{"beamfind_bye": {"session_token": token}}`` and a newline."""
    return json.dumps({"beamfind_bye": {"session_token": token}}).encode() + b"\n"
