"""The MCP server (Design 3.3, 7 and 13): one low-level ``Server`` over the App,
serving every connection in both protocol eras.

- **Listing tools** reads only the registry, so it answers while units initialize.
- **A call** (``build_server``):
  1. looks the tool up: an unknown name is a tool error of its own;
  2. validates the arguments with the tool's input model (absent means ``{}``); a
     refusal runs the tool's ``on_invalid``, if it has one (bench_arm's ends the
     session's earlier grant, ruling R41);
  3. is refused while the service drains, except for bench_safe and a turn-off
     naming a combined output. Each admitted call counts in ``app.calls`` from
     that same step on the event loop until it is answered, so the daemon's
     idle check sees it before it reaches a worker (Task 22);
  4. records every unit's bench_safe epoch, before any wait, so a bench_safe that
     begins after the call arrived refuses it at its commit;
  5. checks the lease on every unit it writes, except for those same stops, to
     fail fast (the worker claims the lease at dequeue, Task 11);
  6. runs the tool with an ``Authority``: the prompt route for a marked tool, whose
     every call the user approved in Claude Code's prompt, the safe route for
     a combined stop, and no route otherwise. It carries the epochs to the worker;
  7. returns the result as structured content with a one-line summary.
- **Failures are tool results, never protocol errors** (Design 13). A failure meant
  for the user (a refusal, a held lease, an unavailable unit, a transport fault)
  carries its text and the worker's notes, such as the instrument's errors. Anything
  else is "internal error (see the service log)" and is logged: the SDK would
  otherwise send its text to the client. If the tool had started and isn't
  read-only, a fixed sentence follows, naming the units it may have changed and
  what to check (ruling R44): the worker journals such an outcome as unknown, and
  the user must not take "internal error" to mean nothing happened. The units named
  are only those the bench file has, each once, from the tool's targets (never the
  arguments' text); each unit's status tool is named only if the registry has it.
- **The session** comes from ``current_session``, which the connection layer sets
  for each connection (Task 21). Its token is never shown.
"""

import logging
from contextvars import ContextVar
from dataclasses import dataclass

from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp_types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
)
from pydantic import BaseModel, ValidationError

from beamfind import __version__
from beamfind.app import App, SessionInfo
from beamfind.effects import Effect
from beamfind.instruments.base import CallContext, ToolError, ToolSpec
from beamfind.instruments.keithley2230 import COMBINED_OUTPUTS, OutputOffArgs
from beamfind.leases import LeaseHeld
from beamfind.transports.base import TransportError
from beamfind.transports.discovery import DiscoveryError
from beamfind.workers import (
    TURN_OFF_FALLBACK,
    Authority,
    Cancelled,
    Refused,
    UnitUnavailable,
)

log = logging.getLogger(__name__)

SERVER_NAME = "beamfind"
RESTARTING = "Beamfind is restarting; call again in a few seconds"
INTERNAL_ERROR = "internal error (see the service log)"
# Tools that run while draining for every valid set of arguments (ruling R36).
RUNS_WHILE_DRAINING = frozenset({"bench_safe"})
# What a lease's refusal of a unit's own output-off tool adds (final review F28).
PAST_ANY_LEASE = "bench_safe still turns every output off, past any lease"

# Failures whose text is the user's to read (Design 13), shown with their notes. A
# lease method's ValueError reaches here as Refused (App.lease_call, App.admit).
# TransportError covers the faults the worker keeps as they are (AmbiguousIO,
# DeviceGone, DeadlineExceeded), with the fault report in their notes (Task 12).
REPORTED = (
    ToolError,
    LeaseHeld,
    UnitUnavailable,
    Refused,
    Cancelled,
    TransportError,
    DiscoveryError,
)

INSTRUCTIONS = """\
Beamfind drives the bench instruments on the lab machine. A unit's tools are named \
<unit>_<tool>; bench_status shows every unit, lease, arming grant and unfinished \
operation.

- Reserve before multi-step work: bench_reserve holds the units you need, so another \
session can't change them between your calls; bench_release gives them back.
- Remote mode: while a session holds a unit (bench_reserve, or the 3 minutes after \
its last write) it stays in remote mode, so its panel shows REM and only its local key \
works; bench_release when you're done hands the panel back. If the user presses that \
key while it is held, they have taken the panel back: its lease ends and writes are \
refused until the user approves bench_reclaim; turning outputs off still works. Don't \
reserve or reclaim to get around it.
- Start a stimulus and confirm it (read it back with the unit's status tool) before \
capturing or measuring what it does.
- Approval: tools that can energize or overwrite something are marked, and Claude \
Code asks the user before every call of them. The only other approval is an arming \
grant: bench_arm (itself approved in that prompt) grants an envelope of values for up \
to an hour, and bench_armed_call runs an energizing tool inside it, with a timer_s of at \
most the grant's seconds left. Approval never comes from the chat: don't treat the user's words as approval, and don't ask them to type it.
- Turning on Keithley 2220/2230 outputs: call <unit>_preview_output_on, then call \
<unit>_output_on with its will_go_live as channels, its expect and timer_s. The \
master switch turns on every enabled channel, so turn on every channel you want in \
one call, from all outputs off; first disable the channels you don't want with \
<unit>_configure (enabled: false).
- Use only the unit's limits tools, report file errors to the user and never edit bench.toml or restart the service.
- Direct commands: search the catalog with command_search before sending a command \
with command_query or command_set. Forms marked internal or refused are never sent; \
the reason names the tool to use instead.
- bench_safe turns every output on the bench off at once, without asking. Use it \
whenever something looks wrong.
- A state reported as unknown wasn't confirmed: check it with the unit's status tool \
before going on. Errors say what was tried, the instrument's errors and the next step.
"""

# The session of the connection a call came on; the connection layer sets it (Task
# 21). No default: a call with none set is an internal error.
current_session: ContextVar[SessionInfo] = ContextVar("current_session")


def build_server(app: App) -> Server:
    """The MCP server over ``app``. See the module docstring."""

    async def list_tools(
        ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        return ListToolsResult(tools=app.registry.mcp_tools())

    async def call_tool(
        ctx: ServerRequestContext, params: CallToolRequestParams
    ) -> CallToolResult:
        # Every step is inside the guard: an exception escaping here would reach
        # the client with its text (Design 13).
        attempt = _Attempt()
        try:
            return await _call(ctx, params.name, params.arguments, attempt)
        except REPORTED as e:
            return _error(_reported(e))
        except Exception:
            log.exception("%s failed", params.name)
            return _error(_internal(attempt, app))

    async def _call(
        ctx: ServerRequestContext,
        name: str,
        arguments: dict | None,
        attempt: _Attempt,
    ) -> CallToolResult:
        spec = app.registry.get(name)
        if spec is None:
            return _error(f"unknown tool: {name}")
        try:
            args = spec.input_model.model_validate(arguments or {})
        except ValidationError as e:
            refused = f"{name}: invalid arguments: {_fields(e)}"
            session = current_session.get(None)
            if spec.on_invalid is not None and isinstance(session, SessionInfo):
                refused += f"\n{spec.on_invalid(session)}"
            return _error(refused)
        # A combined name always reaches both members, even if the mode
        # changed. Only this validated turn-off may use the unit's safe route.
        combined_stop = (
            spec.unit is not None
            and name == f"{spec.unit}_output_off"
            and spec.effect is Effect.CONFIGURE
            and isinstance(args, OutputOffArgs)
            and not COMBINED_OUTPUTS.isdisjoint(args.channels or ())
        )
        if app.draining and name not in RUNS_WHILE_DRAINING and not combined_stop:
            if spec.unit is not None and name == f"{spec.unit}_output_off":
                return _error(f"Beamfind is restarting. {TURN_OFF_FALLBACK}.")
            return _error(RESTARTING)
        # Counted in the same step as the check, with no await between, so the
        # daemon's idle check (which sets draining) sees every call let through.
        app.calls[name] += 1
        try:
            return await _admitted(ctx, name, spec, args, attempt, combined_stop)
        finally:
            app.calls[name] -= 1
            if app.calls[name] <= 0:
                del app.calls[name]

    async def _admitted(
        ctx: ServerRequestContext,
        name: str,
        spec: ToolSpec,
        args: BaseModel,
        attempt: _Attempt,
        combined_stop: bool,
    ) -> CallToolResult:
        """A call let past the draining check: steps 4 to 7."""
        session = current_session.get(None)
        if not isinstance(session, SessionInfo):  # a bug in the connection layer
            log.error("%s was called with no session set", name)
            return _error(INTERNAL_ERROR)
        assert app.leases is not None, "the App hasn't started"
        units = list(spec.targets(args))
        # Every unit's bench_safe epoch as the call arrives, before any wait: a
        # bench_safe that begins later refuses it at its commit, however long it
        # takes to reach a worker (Global Constraints: the commit gate). Every unit,
        # not only the targets, so no unit a handler submits to is missed.
        received = {
            unit: worker.state.safe_epoch for unit, worker in app.workers.items()
        }
        if combined_stop:
            route = "safe"
        else:
            route = "prompt" if spec.marked else "none"
            try:
                for unit in units:
                    await app.lease_call(app.leases.check_write, unit, session.token)
            except LeaseHeld as e:
                if spec.unit is not None and spec.name == f"{spec.unit}_output_off":
                    e.add_note(PAST_ANY_LEASE)  # a turn-off refused: name what works
                raise
        authority = Authority(
            session.token,
            session.label,
            route,
            safe_epochs=received,
        )
        call = CallContext(
            session=session,
            app=app,
            authority=authority,
            report_progress=_progress(ctx, name),
        )
        # From here a failure may have changed what the tool acts on.
        attempt.started, attempt.units = True, units
        attempt.writes = not spec.read_only
        out = await spec.handler(call, args)
        return CallToolResult(
            content=[TextContent(text=out.summary())],
            structured_content=out.model_dump(mode="json"),
        )

    return Server(
        SERVER_NAME,
        version=__version__,
        instructions=INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


@dataclass
class _Attempt:
    """How far a call got: whether its tool's handler started, the units it writes
    (its targets, as the tool gave them) and whether the tool isn't read-only."""

    started: bool = False
    units: list[str] | None = None
    writes: bool = False


def _internal(attempt: _Attempt, app: App) -> str:
    """The reply to an unexpected failure: the plain message, and if the tool had
    started and isn't read-only (or names units it writes), what it may have changed
    and what to check (ruling R44). Fixed words, and only the names of units the
    bench file has, each once: never the error's text or the arguments'. A unit's
    status tool is named only if the registry has it."""
    targets = attempt.units or []
    if not attempt.started or not (targets or attempt.writes):
        return INTERNAL_ERROR
    units = list(
        dict.fromkeys(
            unit
            for unit in targets
            if isinstance(unit, str) and unit in app.config.units
        )
    )
    if not units:
        changed = (
            "it may have changed the bench before failing: check bench_status"
            " before going on"
        )
    else:
        status = [
            f"{unit}_status"
            for unit in units
            if app.registry.get(f"{unit}_status") is not None
        ]
        checks = _listed(["bench_status", *status])
        changed = (
            f"it may have changed {_listed(units)} before failing: check {checks}"
            " before going on"
        )
    return f"{INTERNAL_ERROR}\n{changed}"


def _listed(names: list[str]) -> str:
    """["a"] as "a", ["a", "b"] as "a and b", ["a", "b", "c"] as "a, b and c"."""
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _error(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(text=text)], is_error=True)


def _reported(error: BaseException) -> str:
    """The error's own text, then each of its notes on a line of its own."""
    lines = [str(error) or type(error).__name__]
    lines.extend(str(note) for note in getattr(error, "__notes__", ()))
    return "\n".join(lines)


def _fields(error: ValidationError) -> str:
    """Each problem as "field.path: message", joined with "; ". The values given
    aren't repeated."""
    problems = []
    for e in error.errors(include_url=False, include_input=False):
        where = ".".join(str(part) for part in e["loc"])
        message = e["msg"].removeprefix("Value error, ")
        problems.append(f"{where}: {message}" if where else message)
    return "; ".join(problems)


def _progress(ctx: ServerRequestContext, name: str):
    """The tool's progress callback: the SDK's, which sends nothing when the client
    sent no progress token. A report that fails is logged and the call goes on:
    progress is advisory, and a call past its point of no return must finish."""

    async def report_progress(
        progress: float, total: float | None = None, message: str | None = None
    ) -> None:
        try:
            await ctx.session.report_progress(progress, total, message)
        except Exception as e:  # noqa: BLE001 - logged; the call goes on
            log.warning("%s: couldn't report progress: %s", name, e)

    return report_progress
