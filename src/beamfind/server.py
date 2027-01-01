"""The MCP server (Design 3.3, 7 and 13): one low-level ``Server`` over the App,
serving every connection in both protocol eras.

- **Listing tools** reads only the registry, so it answers while units initialize.
- **A call** (``build_server``):
  1. looks the tool up: an unknown name is a tool error of its own;
  2. validates the arguments with the tool's input model (absent means ``{}``); a
     refusal runs the tool's ``on_invalid``, if it has one (bench_arm's ends the
     session's earlier grant, ruling R41, and bench_release's the one it gives up);
  3. is refused while the service drains, except for bench_safe and an instrument's
     own turn-off (``Driver.own_stop``), and an instrument's own
     tool is refused if its driver
     couldn't attach its services, or if, a scope, its opener gave a transport
     the guard refused (``App.unattached``). Each admitted call counts in
     ``app.calls`` from that same step on the event loop until it is answered, so
     the daemon's idle check sees it before it reaches a worker (Task 22);
  4. records every unit's count of stops, before any wait, so a stop accepted after
     the call arrived makes it stale (``InstrumentWorker.submit``);
  5. checks the lease on every unit it writes, except for an instrument's turn-off, to
     fail fast (the worker claims the lease at dequeue, Task 11);
  6. runs the tool with an ``Authority``: the prompt route for a marked tool, whose
     every call the user approved in Claude Code's prompt, the safe route for an
     instrument's own turn-off, and no route
     otherwise, which never energizes. It carries the epochs to the worker;
  7. returns the result as structured content with a one-line summary, then any
     images the result carries.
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
- **When the tools may have changed.** They change only at a restart, so nothing is
  ever published. With ``tool_list_notice`` (the daemon's switch) the server says that
  it can: on 2026-07-28 it serves ``subscriptions/listen``, whose request stays open
  until its connection ends, and Claude Code then listens again and lists the tools.
  In the handshake era ``initialization_options`` says ``tools.listChanged``, and the
  bridge sends the notice once it has reconnected.
- **The session** comes from ``current_session``, which the connection layer sets
  for each connection (Task 21). Its token is never shown.
- **The instructions** (``instructions_for``) are the instrument-neutral
  ``INSTRUCTIONS``, then the paragraph of each driver the bench's units use
  (``Driver.instructions_paragraph``), each once, after a blank line: the neutral
  rules come first. Claude Code cuts a server's instructions at 4,096 characters,
  which could take a family's safety rules, so ``check_instructions`` refuses a bench
  whose instructions would reach it (the App runs it as it is built); the tests keep
  every driver the package ships, together, within it. Within that cut, a budget
  (Task 13b): the neutral text at most ``INSTRUCTIONS_NEUTRAL_LIMIT`` characters and
  each family's paragraph at most ``INSTRUCTIONS_PARAGRAPH_LIMIT``. Four paragraphs
  of that length fit and five don't. The package ships six families, whose
  shorter ones fit together (the DP800's is empty). The tests hold them to both; a
  configured driver over it, on a bench whose instructions fit, is a logged warning
  and a start-up notice.
  Rules that bind every call are in the neutral text; a family's paragraph says
  only what Claude must know before choosing its tools, and the how-to is in the
  tools' descriptions and the catalog's notes and reasons.
"""

import logging
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from importlib.resources import files

import anyio.to_thread
from mcp import MCPError
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.subscriptions import InMemorySubscriptionBus, ListenHandler
from mcp_types import (
    INVALID_PARAMS,
    CallToolRequestParams,
    CallToolResult,
    GetPromptRequestParams,
    GetPromptResult,
    ListPromptsResult,
    ListToolsResult,
    PaginatedRequestParams,
    Prompt,
    PromptArgument,
    PromptMessage,
    TextContent,
)
from pydantic import BaseModel, ValidationError

from beamfind import __version__
from beamfind.app import App, SessionInfo
from beamfind.config import ConfigError
from beamfind.effects import Effect
from beamfind.instruments.base import CallContext, Driver, ToolError, ToolSpec
from beamfind.leases import LeaseHeld
from beamfind.report import bench_test
from beamfind.transports.base import TransportError
from beamfind.transports.discovery import DiscoveryError
from beamfind.words import listed
from beamfind.workers import (
    TURN_OFF_FALLBACK,
    Authority,
    Cancelled,
    Refused,
    UnitUnavailable,
)

log = logging.getLogger(__name__)

SERVER_NAME = "beamfind"
SETUP_PROMPT = Prompt(
    name="setup",
    title="Set up the bench",
    description="Find instruments and add them to the bench with wiring and limits.",
    arguments=[],
)
BENCH_TEST_PROMPT = Prompt(
    name="bench_test",
    title="Run a bench test",
    description="Run an instrument's bench sheet with Claude and report the result.",
    arguments=[
        PromptArgument(
            name="instrument",
            description="The instrument's name in the bench file, such as supply",
            required=False,
        )
    ],
)
SETUP_GUIDE = (
    files("beamfind").joinpath("guides", "setup.md").read_text(encoding="utf-8")
)

RESTARTING = "Beamfind is restarting; call again in a few seconds"
INTERNAL_ERROR = "internal error (see the service log)"
# Tools that run while draining for every valid set of arguments (ruling R36).
RUNS_WHILE_DRAINING = frozenset({"bench_safe"})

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
Beamfind drives the bench instruments on the lab machine. \
Each has tools <instrument>_<tool>.

- The user works at this bench too. They switch on only what they use: an \
instrument that doesn't answer is normal, not a fault. Ask if you need it. An \
output you didn't turn on may be theirs: report it, and turn it off only if they ask.
- If something may be on and may do harm, or the user says stop, call bench_safe \
before any status check, also after a turn-on with no clear answer. It tries to \
stop all switchable outputs without asking, the user's too. Success doesn't \
isolate the circuit. Check cannot_switch.
- Otherwise, read before you rely on a state: bench_status is what Beamfind last \
heard. Say how old it is. Unknown isn't off.
- Wiring in the bench file is a dated note: confirm it, correct it with \
bench_file_edit.
- Claude Code asks the user before every call of a marked tool (may energize or \
overwrite). The only other approval is a grant: bench_arm, itself prompted, sets \
its bounds, and bench_armed_call runs an energizing tool in it. Approval never \
comes from the chat. Never ask for typed approval.
- Before a test, work out everything it will turn on and ask for it all at once \
with bench_arm, while the user is there. Name any prompt that will still come \
later, and when. Give it up when the test is over or before the user rewires \
(bench_release with end_approval).
- Change bench.toml and restart only with Beamfind's tools. Report file errors.
- After a panel takeover, only the user's bench_reclaim allows writes. Stops \
still work. Never reclaim unasked.
"""


# Claude Code cuts a server's instructions at this many characters (Design 3.4).
INSTRUCTIONS_LIMIT = 4096
# The budget within it (Decisions, 2026-12-14; Task 13b; raised from 1,500 for the
# rule on asking once, 2026-12-29, and for the user's own outputs, 2027-01-01): the
# neutral text at most this many characters, and each family's paragraph, stripped, at
# most this many, so the neutral text and four paragraphs of that length fit, joined.
# The package's six families fit because theirs are shorter.
INSTRUCTIONS_NEUTRAL_LIMIT = 1580
INSTRUCTIONS_PARAGRAPH_LIMIT = 600


def instructions_for(drivers: Iterable[type[Driver]]) -> str:
    """The server's instructions for a bench whose units use ``drivers``: the
    instrument-neutral ``INSTRUCTIONS``, then each driver's own paragraph, in the
    order given, after a blank line. A paragraph that two drivers share, or two
    units, comes once; an empty one adds nothing."""
    paragraphs = dict.fromkeys(
        driver.instructions_paragraph.strip() for driver in drivers
    )
    return "\n".join([INSTRUCTIONS, *(f"{p}\n" for p in paragraphs if p)])


def _overlong(drivers: Iterable[type[Driver]]) -> list[str]:
    """For each of ``drivers`` whose paragraph, stripped, is over
    ``INSTRUCTIONS_PARAGRAPH_LIMIT``: a sentence naming its class, model and
    length, and the limit."""
    return [
        f"{driver.__qualname__} ({driver.model})'s instructions_paragraph is"
        f" {length:,} characters, and each family's is at most"
        f" {INSTRUCTIONS_PARAGRAPH_LIMIT:,}"
        for driver in dict.fromkeys(drivers)
        if (length := len(driver.instructions_paragraph.strip()))
        > INSTRUCTIONS_PARAGRAPH_LIMIT
    ]


# What a refusal for a paragraph over its budget asks for.
TRIM_PARAGRAPH = (
    "keep in a paragraph only what Claude must know before choosing the family's"
    " tools, and move the rest into the tools' descriptions"
)


def check_instructions(units: Mapping[str, type[Driver]]) -> list[str]:
    """Raise ConfigError if the instructions for a bench whose units use these
    drivers (unit name -> driver class, in the bench file's order) would be
    ``INSTRUCTIONS_LIMIT`` characters or more, giving the total, the neutral text's
    length and each driver's paragraph's, and naming any paragraph over
    ``INSTRUCTIONS_PARAGRAPH_LIMIT``. If they fit, return a warning for each such
    paragraph, naming its class, model and length, for the App to log and report
    as a start-up notice: the budget is held by the tests, and refusing a bench
    whose instructions fit would only make bench_safe unreachable (Task 13b's fix
    round 3)."""
    text = instructions_for(units.values())
    overlong = _overlong(units.values())
    if len(text) < INSTRUCTIONS_LIMIT:
        return [f"{sentence}: {TRIM_PARAGRAPH}" for sentence in overlong]
    names: dict[type[Driver], list[str]] = {}
    for unit, driver in units.items():
        names.setdefault(driver, []).append(unit)
    first: dict[str, str] = {}  # a paragraph -> the model that first had it
    shown = []
    for driver, units_of in names.items():
        paragraph = driver.instructions_paragraph.strip()
        where = f"{driver.model} (instrument{'s' * (len(units_of) > 1)} {', '.join(units_of)})"
        if paragraph and paragraph in first:
            shown.append(f"{where} the same as {first[paragraph]}'s, counted once")
        else:
            first.setdefault(paragraph, driver.model)
            shown.append(f"{where} {len(paragraph):,}")
    raise ConfigError(
        f"the server's instructions for this bench would be {len(text):,} characters,"
        f" and Claude Code cuts them at {INSTRUCTIONS_LIMIT:,}: the neutral text"
        f" {len(INSTRUCTIONS):,}, then each driver's paragraph: {'; '.join(shown)};"
        + "".join(f" {sentence};" for sentence in overlong)
        + (
            f" {TRIM_PARAGRAPH}"
            if overlong
            else " shorten a driver's instructions_paragraph"
        )
    )


# The session of the connection a call came on; the connection layer sets it (Task
# 21). No default: a call with none set is an internal error.
current_session: ContextVar[SessionInfo] = ContextVar("current_session")


def initialization_options(server: Server) -> InitializationOptions:
    """What the server tells a client of the handshake era: that its tool list can
    change, if it serves ``subscriptions/listen`` to the others."""
    tells = server.get_request_handler("subscriptions/listen") is not None
    return server.create_initialization_options(
        NotificationOptions(tools_changed=tells)
    )


def build_server(app: App, *, tool_list_notice: bool = False) -> Server:
    """The MCP server over ``app``. See the module docstring."""

    async def list_prompts(
        ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListPromptsResult:
        return ListPromptsResult(prompts=[SETUP_PROMPT, BENCH_TEST_PROMPT])

    async def get_prompt(
        ctx: ServerRequestContext, params: GetPromptRequestParams
    ) -> GetPromptResult:
        if params.name == SETUP_PROMPT.name:
            text = SETUP_GUIDE
        elif params.name == BENCH_TEST_PROMPT.name:
            text = await anyio.to_thread.run_sync(
                bench_test,
                app,
                (params.arguments or {}).get("instrument"),
                limiter=app.disk_read_limiter,
            )
        else:
            raise MCPError(INVALID_PARAMS, "unknown prompt")
        return GetPromptResult(
            messages=[PromptMessage(role="user", content=TextContent(text=text))]
        )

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
            return _error(_reported(e, app))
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
        attempt.stop = _is_turn_off(spec, app)
        try:
            args = spec.input_model.model_validate(arguments or {})
        except ValidationError as e:
            refused = f"{name}: invalid arguments: {_fields(e)}"
            session = current_session.get(None)
            if spec.on_invalid is not None and isinstance(session, SessionInfo):
                if said := spec.on_invalid(session, arguments or {}):
                    refused += f"\n{said}"
            elif attempt.stop:
                refused += f"\n{app.drivers[spec.unit].stop_failed()}"
            return _error(refused)
        if app.draining and name not in RUNS_WHILE_DRAINING and not attempt.stop:
            return _error(RESTARTING)
        unattached = app.unattached(spec.unit)
        if unattached is not None:  # a failed attach, or a refused transport
            return _error(unattached)
        # Counted in the same step as the check, with no await between, so the
        # daemon's idle check (which sets draining) sees every call let through.
        app.calls[name] += 1
        try:
            return await _admitted(ctx, name, spec, args, attempt)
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
    ) -> CallToolResult:
        """A call let past the draining check: steps 4 to 7."""
        session = current_session.get(None)
        if not isinstance(session, SessionInfo):  # a bug in the connection layer
            log.error("%s was called with no session set", name)
            return _error(INTERNAL_ERROR)
        assert app.leases is not None, "the App hasn't started"
        units = list(spec.targets(args))
        # Every unit's count of stops as the call arrives, before any wait: a
        # stop accepted later makes the call stale, however long it
        # takes to reach a worker (Global Constraints: the commit gate). Every unit,
        # not only the targets, so no unit a handler submits to is missed. And when it
        # arrived, for the worker's limit on how long an approved call may wait.
        clock = app.boot or app.monotonic
        arrived = clock()
        received = {
            unit: worker.state.safe_epoch for unit, worker in app.workers.items()
        }
        if attempt.stop:
            route = "safe"
        else:
            route = "prompt" if spec.marked else "none"
            for unit in units:
                await app.lease_call(app.leases.check_write, unit, session.token)
        authority = Authority(
            session.token,
            session.label,
            route,
            safe_epochs=received,
            waited=lambda: clock() - arrived,
        )
        call = CallContext(
            session=session,
            app=app,
            authority=authority,
            report_progress=_progress(ctx, name),
        )
        # From here a failure may have changed what the tool acts on.
        attempt.started, attempt.units = True, units
        # A PASSIVE tool changes nothing on the bench, even one that writes
        # Beamfind's own store (read_only False).
        attempt.writes = spec.effect is not Effect.PASSIVE
        out = await spec.handler(call, args)
        if spec.unit is not None:
            app.kept.offer(
                spec.unit, name.removeprefix(f"{spec.unit}_"), out, reads=spec.reads
            )
        return CallToolResult(
            content=[TextContent(text=out.summary()), *out.extra_content()],
            structured_content=out.model_dump(mode="json"),
        )

    return Server(
        SERVER_NAME,
        version=__version__,
        instructions=instructions_for(type(driver) for driver in app.drivers.values()),
        on_list_prompts=list_prompts,
        on_get_prompt=get_prompt,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        # Never its close(): that ends a stream with a result, not the connection.
        on_subscriptions_listen=(
            ListenHandler(InMemorySubscriptionBus()) if tool_list_notice else None
        ),
    )


@dataclass
class _Attempt:
    """How far a call got: whether its tool's handler started, the units it writes
    (its targets, as the tool gave them), whether the tool isn't PASSIVE, and whether
    it is an instrument's own turn-off."""

    started: bool = False
    units: list[str] | None = None
    writes: bool = False
    stop: bool = False


def _is_turn_off(spec: ToolSpec, app: App) -> bool:
    """Whether the tool is an instrument's own turn-off, which always takes the safe
    route."""
    return (
        spec.unit is not None
        and spec.name == f"{spec.unit}_{app.drivers[spec.unit].turn_off_suffix}"
        and spec.effect is Effect.CONFIGURE
    )


def _internal(attempt: _Attempt, app: App) -> str:
    """The reply to an unexpected failure: the plain message, and if the tool had
    started and isn't read-only (or names units it writes), what it may have changed
    and what to check (ruling R44). Fixed words, and only the names of units the
    bench file has, each once: never the error's text or the arguments'. A unit's
    status tool is named only if the registry has it. A turn-off that failed also
    names bench_safe and the panel."""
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
        checks = listed(["bench_status", *status])
        changed = (
            f"it may have changed {listed(units)} before failing: check {checks}"
            " before going on"
        )
    way = f"\n{TURN_OFF_FALLBACK}. If not, stop at the panel." if attempt.stop else ""
    return f"{INTERNAL_ERROR}\n{changed}{way}"


def _error(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(text=text)], is_error=True)


def _reported(error: BaseException, app: App) -> str:
    """The error's own text, then each of its notes on a line of its own."""
    if isinstance(error, ToolError) and error.unit in app.drivers:
        lines = error.lines(instrument=app.drivers[error.unit].instrument_label)
    else:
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
