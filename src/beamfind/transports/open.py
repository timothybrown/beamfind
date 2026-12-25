"""The links that lead to an instrument, and the one place that opens them.

A driver says in ``reached_by`` which links lead to its instrument, and with which transport
if its wire isn't the plain one. Which of them leads to one instrument, its entry in the
bench file says, by the fields it gives (``link_of``). ``links_of`` gives them, also for a driver that says it the
older way (``transport_kind`` and its own ``open_transport``). A link makes an unopened
transport from any of three:

- ``to_unit``: the entry in the bench file. It looks for the device each time.
- ``to_node``: a device that setup has found, checked again once its port is open.
- ``over``: a port that somebody brings, as the simulator does.
"""

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from beamfind.config import (
    ENTRY_KINDS,
    NETWORK_FIELDS,
    SERIAL_FIELDS,
    ConfigError,
    Kind,
    UnitConfig,
    entry_kind,
)
from beamfind.transports import discovery
from beamfind.transports.base import Transport, TransportError, checked_open
from beamfind.transports.discovery import DeviceNode, open_usbtmc, usbtmc_transport
from beamfind.transports.serial import LineSettings, SerialTransport, open_serial_port
from beamfind.transports.usbtmc import UsbtmcTransport
from beamfind.transports.vxi11 import ADAPTER, Vxi11Transport

if TYPE_CHECKING:
    from beamfind.instruments.base import Driver


@dataclass(frozen=True)
class Usbtmc:
    """USB, by the driver's USB IDs and the instrument's serial number."""

    transport: type[UsbtmcTransport] = UsbtmcTransport
    kind: ClassVar[Literal["usbtmc"]] = "usbtmc"

    def to_unit(self, cls: type[Driver], unit: UnitConfig) -> Transport:
        if cls.vid is None:
            raise NotImplementedError(
                f"the {cls.model} driver lists no USB IDs: it opens its own transport"
            )
        return self._own(
            open_usbtmc(cls.vid, cls.pids(), unit.usb_serial, cls.stb_mode)
        )

    def to_node(
        self,
        cls: type[Driver],
        node: DeviceNode,
        settings: LineSettings | None,
        check: Callable[[], None],
    ) -> Transport:
        return self._own(usbtmc_transport(node, cls.stb_mode, check))

    def _own(self, found: UsbtmcTransport) -> UsbtmcTransport:
        """The device found, on the family's transport."""
        if self.transport is UsbtmcTransport:
            return found
        return self.transport(
            found._open_port,
            found.stb_mode,
            usb_path=found.usb_path,
            node=found.node,
            device=found.device,
        )

    def over(
        self,
        cls: type[Driver],
        unit: UnitConfig,
        open_port: Callable[[], Any],
        **how: Any,
    ) -> Transport:
        return self.transport(open_port, cls.stb_mode, **how)


@dataclass(frozen=True)
class Serial:
    """A USB-serial cable, by its USB IDs and its serial number or port. ``called`` is what
    the cable is for this family, in errors."""

    transport: type[Transport] = SerialTransport
    called: str = "USB-serial cable"
    kind: ClassVar[Literal["serial"]] = "serial"

    def to_unit(self, cls: type[Driver], unit: UnitConfig) -> Transport:
        """Looked up on every open: one plugged in again gets a new node."""
        assert unit.usb_vid is not None and unit.usb_pid is not None
        node = discovery.find_serial(
            unit.usb_vid, unit.usb_pid, unit.usb_serial, usb_port=unit.usb_port
        )
        if node is None:
            which = f"with serial {unit.usb_serial!r} is plugged in"
            if unit.usb_port is not None:
                which = f"is plugged in at USB port {unit.usb_port}"
            raise TransportError(
                f"no {self.called} {unit.usb_vid}:{unit.usb_pid} {which}"
            )
        return self._at(node, cls.line_settings_for(unit), None)

    def to_node(
        self,
        cls: type[Driver],
        node: DeviceNode,
        settings: LineSettings | None,
        check: Callable[[], None],
    ) -> Transport:
        assert settings is not None
        return self._at(node, settings, check)

    def _at(
        self,
        node: DeviceNode,
        settings: LineSettings,
        check: Callable[[], None] | None,
    ) -> Transport:
        if for_node := getattr(self.transport, "for_node", None):  # it opens its port
            return for_node(node, settings, check)
        return self._made(
            checked_open(lambda: open_serial_port(node, settings), check),
            settings,
            clock=time.monotonic,
            sleep=time.sleep,
            node=str(node.path),
            usb_path=node.usb_path,
        )

    def _made(
        self, open_port: Callable[[], Any], settings: LineSettings, **how: Any
    ) -> Transport:
        """With the family's stream test, if it has one."""
        if settings.framing.stream_line is not None:
            how["stream_line"] = settings.framing.stream_line
        return self.transport(open_port, settings, **how)  # type: ignore[call-arg]

    def over(
        self,
        cls: type[Driver],
        unit: UnitConfig,
        open_port: Callable[[], Any],
        **how: Any,
    ) -> Transport:
        return self._made(open_port, cls.line_settings_for(unit), **how)


@dataclass(frozen=True)
class Vxi11:
    """A network, by the address in the entry. So far that's an adapter which says who it
    is, with the instrument behind it (``behind_adapter``)."""

    behind_adapter: bool = False
    kind: ClassVar[Literal["vxi11"]] = "vxi11"

    def to_unit(self, cls: type[Driver], unit: UnitConfig, **how: Any) -> Transport:
        assert unit.address is not None and unit.link is not None
        answers = cls.first_listen is None
        return Vxi11Transport(
            unit.address, unit.link, adapter=ADAPTER, answers=answers, **how
        )


Link = Usbtmc | Serial | Vxi11


def declares_links(cls: type[Driver]) -> bool:
    """Whether ``reached_by`` holds for ``cls``, its own or an inherited one. It doesn't if
    a class nearer to it names another kind of link in the older way (``transport_kind``),
    or puts the base's own openers back, which once undid a family's. An
    ``open_transport`` of its own may still call the inherited one."""
    from beamfind.instruments.base import Driver  # it imports this module

    if not cls.reached_by:
        return False
    names = ("open_transport", "transport_to")
    plain = {vars(Driver)[name].__func__ for name in names}
    for klass in cls.__mro__:
        own = vars(klass)
        if "reached_by" in own:
            return True
        openers = {getattr(own.get(name), "__func__", None) for name in names}
        if openers & plain or own.get("transport_kind") not in (
            None,
            cls.reached_by[0].kind,
        ):
            return False
    return False


def links_of(cls: type[Driver], *, simulated: bool = False) -> tuple[Link, ...]:
    """The links that lead to ``cls``' instrument, the first the usual one. For a driver of
    the older way they're made from what it says. A ``sim_transport`` nearer to it than the
    links takes the first one's place, for the simulator alone: a real instrument is opened
    by ``open_transport``."""
    own = getattr(cls, "sim_transport", None) if simulated else None
    if declares_links(cls):
        first, *others = cls.reached_by or ()
        return (first if own is None else replace(first, transport=own), *others)
    if cls.transport_kind == "vxi11":
        return (Vxi11(behind_adapter=True),)
    if cls.transport_kind == "serial":
        if not simulated:
            raise NotImplementedError(f"the {cls.model} driver opens its own transport")
        return (Serial() if own is None else Serial(own),)
    return (Usbtmc() if own is None else Usbtmc(own),)


def usb_link(cls: type[Driver]) -> Link | None:
    """The link to ``cls``' instrument by USB, if there is one."""
    if "usbtmc" not in kinds_of(cls):
        return None
    return next(link for link in links_of(cls) if link.kind == "usbtmc")


def kinds_of(cls: type[Driver]) -> tuple[Kind, ...]:
    """The kinds of the links that lead to ``cls``' instrument."""
    if declares_links(cls):
        return tuple(link.kind for link in cls.reached_by or ())
    return (cls.transport_kind,)


def kind_for(cls: type[Driver], given: Iterable[str]) -> Kind:
    """The kind of link that an entry with the fields ``given`` picks. A driver with one
    has no choice, and its own checks then say what's wrong with the fields. ConfigError
    if a driver with several has none of that kind."""
    kinds = kinds_of(cls)
    if len(kinds) == 1:
        return kinds[0]
    if (kind := entry_kind(given)) in kinds:
        return kind
    ways = " or ".join(ENTRY_KINDS[each].how for each in kinds)
    raise ConfigError(
        f"the {cls.model} driver reaches its instrument {ways}, and this entry is for one"
        f" reached {ENTRY_KINDS[kind].how}"
    )


def kind_of(unit: UnitConfig, cls: type[Driver]) -> Kind:
    """``kind_for`` the entry ``unit``."""
    own = {"usb_port", *SERIAL_FIELDS, *NETWORK_FIELDS}
    return kind_for(cls, [name for name in own if getattr(unit, name) is not None])


def link_of(cls: type[Driver], unit: UnitConfig, *, simulated: bool = False) -> Link:
    """The one of ``cls``' links that the entry ``unit`` picks."""
    links = links_of(cls, simulated=simulated)
    kind = kind_of(unit, cls)
    return next(link for link in links if link.kind == kind)
