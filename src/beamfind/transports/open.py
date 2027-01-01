"""The links that lead to an instrument, and the one place that opens them.

A driver says in ``reached_by`` which links lead to its instrument, and with which transport
if its wire isn't the plain one. Which of them leads to one instrument, its entry in the
bench file says, by the fields it gives (``link_of``). A link makes an unopened transport
from any of three:

- ``to_unit``: the entry in the bench file. It looks for the device each time.
- ``to_node``: a device that setup has found, checked again once its port is open.
- ``over``: a port that somebody brings, as the simulator does.

A link is ``untried`` while nobody has used the driver over it (``link_untried``). A driver
with one leaves that out: whoever confirms the model confirms the link.
"""

import fcntl
import termios
import time
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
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
from beamfind.transports import ar488, discovery
from beamfind.transports.ar488 import Ar488Transport
from beamfind.transports.base import Transport, TransportError, checked_open
from beamfind.transports.discovery import (
    USBGPIB_IDS,
    DeviceNode,
    check_usbgpib,
    open_usbtmc,
    usbtmc_transport,
)
from beamfind.transports.serial import LineSettings, SerialTransport, open_serial_port
from beamfind.transports.usbgpib import UsbGpibTransport
from beamfind.transports.usbtmc import StbMode, UsbtmcTransport
from beamfind.transports.vxi11 import ADAPTER, OWN_PORT, Vxi11Transport

if TYPE_CHECKING:
    from beamfind.instruments.base import Driver


@dataclass(frozen=True)
class Usbtmc:
    """USB, by the driver's USB IDs and the instrument's serial number. ``max_request`` is
    the most bytes to ask for at once, for an instrument whose link breaks at more. The
    read of a longer reply goes on until its end. ``after_reply_s`` and ``after_set_s`` are
    the least time to the next message, for one that loses what comes too soon: from the end
    of a reply, and from a message that gets none (``UsbtmcTransport.pace``)."""

    transport: type[UsbtmcTransport] = UsbtmcTransport
    untried: bool = False
    max_request: int | None = None
    after_reply_s: float = 0.0
    after_set_s: float = 0.0
    kind: ClassVar[Literal["usbtmc"]] = "usbtmc"

    def to_unit(self, cls: type[Driver], unit: UnitConfig) -> Transport:
        if cls.vid is None:
            raise NotImplementedError(
                f"the {cls.model} driver lists no USB IDs to find its instrument by"
            )
        pids = (*cls.pids(), *cls.other_ids)
        return self._own(open_usbtmc(cls.vid, pids, unit.usb_serial, cls.stb_mode))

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
        if self.transport is not UsbtmcTransport:
            found = self.transport(
                found._open_port,
                found.stb_mode,
                usb_path=found.usb_path,
                node=found.node,
                device=found.device,
            )
        return self._suited(found)

    def _suited(self, made: UsbtmcTransport) -> UsbtmcTransport:
        """With what the family says about its link."""
        if self.max_request is not None:
            made.max_request = self.max_request
        if self.after_reply_s or self.after_set_s:
            made.pace(self.after_reply_s, self.after_set_s)
        return made

    def over(
        self,
        cls: type[Driver],
        unit: UnitConfig,
        open_port: Callable[[], Any],
        **how: Any,
    ) -> Transport:
        return self._suited(self.transport(open_port, cls.stb_mode, **how))


def _cable(unit: UnitConfig, called: str) -> DeviceNode:
    """The entry's cable, looked up on every open: one plugged in again gets a new node."""
    assert unit.usb_vid is not None and unit.usb_pid is not None
    node = discovery.find_serial(
        unit.usb_vid, unit.usb_pid, unit.usb_serial, usb_port=unit.usb_port
    )
    if node is None:
        which = f"with serial {unit.usb_serial!r} is plugged in"
        if unit.usb_port is not None:
            which = f"is plugged in at USB port {unit.usb_port}"
        gone = TransportError(f"no {called} {unit.usb_vid}:{unit.usb_pid} {which}")
        gone.nobody = True
        raise gone
    return node


@dataclass(frozen=True)
class Serial:
    """A USB-serial cable, by its USB IDs and its serial number or port. ``called`` is what
    the cable is for this family, in errors."""

    transport: type[Transport] = SerialTransport
    called: str = "USB-serial cable"
    untried: bool = False
    kind: ClassVar[Literal["serial"]] = "serial"

    def to_unit(self, cls: type[Driver], unit: UnitConfig) -> Transport:
        return self._at(_cable(unit, self.called), cls.line_settings_for(unit), None)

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
    """A network, by the address in the entry: the instrument's own port or, with
    ``behind_adapter``, an adapter which says who it is, with the instrument behind it.
    ``late_s`` is how much later than asked it may give a read up, and ``ends_at_lf`` for an
    instrument that marks no message's end but by a line feed (``Vxi11Transport``)."""

    behind_adapter: bool = False
    late_s: float = 0.0
    ends_at_lf: bool = False
    untried: bool = False

    @property
    def kind(self) -> Literal["network", "adapter"]:
        return "adapter" if self.behind_adapter else "network"

    def to_unit(self, cls: type[Driver], unit: UnitConfig, **how: Any) -> Transport:
        assert unit.address is not None
        if not self.behind_adapter:
            return Vxi11Transport(unit.address, OWN_PORT, late_s=self.late_s, **how)
        assert unit.link is not None
        answers = cls.first_listen is None
        return Vxi11Transport(
            unit.address,
            unit.link,
            adapter=ADAPTER,
            answers=answers,
            late_s=self.late_s,
            ends_at_lf=self.ends_at_lf,
            **how,
        )


@dataclass(frozen=True)
class Ar488:
    """An AR488 on USB, by its board's USB IDs and its USB serial number or port, with one
    instrument behind it, at the address in the entry's ``link``. Its line settings are always
    the same. For an instrument that says who it is and has no outputs."""

    untried: bool = False
    kind: ClassVar[Literal["ar488"]] = "ar488"

    def to_unit(self, cls: type[Driver], unit: UnitConfig) -> Transport:
        assert unit.link is not None
        node, number = _cable(unit, "AR488"), unit.gateway_serial
        return self.at(node, unit.link, None, number)

    def at(
        self,
        node: DeviceNode,
        link: str,
        check: Callable[[], None] | None,
        serial: str | None = None,
    ) -> Transport:
        """The transport to the instrument at ``link`` behind the board at ``node``, unopened
        (``Driver.transport_to``)."""

        def open_port() -> Any:
            port: Any = open_serial_port(node, ar488.LINE)
            # Another program's line would be a command, or an answer for this one. The
            # port can keep that after it's closed, and would then refuse this one too.
            fcntl.ioctl(port.fileno(), termios.TIOCEXCL)
            close = port.close

            def give_up() -> None:
                with suppress(OSError):  # it may be unplugged
                    fcntl.ioctl(port.fileno(), termios.TIOCNXCL)
                close()

            port.close = give_up
            return port

        return Ar488Transport(
            checked_open(open_port, check),
            gpib_address(link),
            serial=serial,
            clock=time.monotonic,
            sleep=time.sleep,
            node=str(node.path),
            usb_path=node.usb_path,
        )

    def over(
        self,
        cls: type[Driver],
        unit: UnitConfig,
        open_port: Callable[[], Any],
        **how: Any,
    ) -> Transport:
        assert unit.link is not None
        address = gpib_address(unit.link)
        return Ar488Transport(open_port, address, serial=unit.gateway_serial, **how)


@dataclass(frozen=True)
class UsbGpib:
    """A UsbGpib, a GPIB adapter that's a USBTMC device, by its USB serial number, with one
    instrument behind it. For one that says who it is and has no outputs."""

    untried: bool = False
    kind: ClassVar[Literal["usbgpib"]] = "usbgpib"

    def to_unit(self, cls: type[Driver], unit: UnitConfig) -> Transport:
        assert unit.link is not None
        vid, pid = USBGPIB_IDS
        node = discovery.find_usbtmc(vid, (pid,), unit.usb_serial)
        if node is None:
            hint = ". It's only there while its instrument is on"
            there = discovery.list_usbtmc(Path("/sys"))
            other = any((each.vid, each.pid) == USBGPIB_IDS for each in there)
            if other:
                hint += (
                    ". Another UsbGpib is. If it's the same one, its instrument has another"
                    " address now, or its AutoID is on"
                )
            gone = TransportError(
                f"no UsbGpib with serial {unit.usb_serial!r} is plugged in{hint}"
            )
            gone.nobody, gone.elsewhere = True, other
            raise gone
        return self.at(node, unit.link, lambda: check_usbgpib(node))

    def at(self, node: DeviceNode, link: str, check: Callable[[], None]) -> Transport:
        """The transport to the instrument at ``link`` behind the adapter at ``node``,
        unopened. ``check`` has to see that it's still that one (``check_usbgpib``)."""
        found = usbtmc_transport(node, StbMode.NONE, check, usbgpib=True)
        return UsbGpibTransport(
            found._open_port,
            gpib_address(link),
            usb_path=found.usb_path,
            node=found.node,
            device=node,
        )

    def over(
        self,
        cls: type[Driver],
        unit: UnitConfig,
        open_port: Callable[[], Any],
        **how: Any,
    ) -> Transport:
        assert unit.link is not None
        return UsbGpibTransport(open_port, gpib_address(unit.link), **how)


def gpib_address(link: str) -> int:
    return int(link.partition(",")[2])


Link = Usbtmc | Serial | Vxi11 | Ar488 | UsbGpib


def link_by(cls: type[Driver], kind: Kind) -> Link | None:
    """The link of this kind to ``cls``' instrument, if there is one."""
    return next((link for link in cls.reached_by if link.kind == kind), None)


def link_untried(cls: type[Driver], kind: Kind) -> str:
    """How this link reaches ``cls``' instrument, if nobody has tried it yet, else nothing.
    The standing notice goes by it. No rule does."""
    link = link_by(cls, kind)
    return ENTRY_KINDS[kind].how if link is not None and link.untried else ""


def kinds_of(cls: type[Driver]) -> tuple[Kind, ...]:
    """The kinds of the links that lead to ``cls``' instrument, the usual one first."""
    return tuple(link.kind for link in cls.reached_by)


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
    given = [name for name in own if getattr(unit, name) is not None]
    return kind_for(cls, given + ["usb_serial"] * bool(unit.usb_serial.strip()))


def link_of(cls: type[Driver], unit: UnitConfig) -> Link:
    """The one of ``cls``' links that the entry ``unit`` picks."""
    link = link_by(cls, kind_of(unit, cls))
    assert link is not None
    return link
