"""The tool registry (Design 7): every tool the server offers, as MCP lists it.

Tools are added while the App is built, and the registry is frozen when it starts,
so the tool list never changes while the service runs.

- **A tool's marks follow from its effect,** never from anything else (Global
  Constraints): ENERGIZE and DESTRUCTIVE tools carry
  ``_meta["anthropic/requiresUserInteraction"]: true``, so Claude Code asks the user
  before every call; ``readOnlyHint`` is false on every tool that isn't PASSIVE,
  and true on PASSIVE tools but one that writes Beamfind's own store (``ToolSpec``);
  no tool sets ``destructiveHint`` (a CONFIGURE tool replaces values, so "only
  additive" would be false) or ``idempotentHint``.
- **Few tools load upfront** (``_meta["anthropic/alwaysLoad"]``): the built-in
  bench_status and command_search (``ALWAYS_LOADED``), and a driver's tool whose own
  name, after its unit's, ``UPFRONT_DRIVER_PARTS`` lists: the scope's capture. Any
  other tool asking to is refused.
- **Built-in tools** (no unit) are named with a reserved prefix: bench_, capture_,
  command_ or job_. A unit's tools are named ``<unit>_<tool>`` (``ToolSpec``).
- **Every tool's input refuses unknown keys,** nested models included, so the
  arguments the user approves in Claude Code's prompt are the ones the server acts
  on (Design 9.2). Drivers' tools are checked when declared (Task 13); built-in
  tools are checked here, with the same check.
- **Two tools with one name** stop the service from starting (Design 6).
"""

from mcp_types import Tool, ToolAnnotations

from beamfind.config import RESERVED_UNIT_NAMES, ConfigError
from beamfind.instruments.base import ToolSpec, _accepts_unknown_keys

REQUIRES_USER_INTERACTION = "anthropic/requiresUserInteraction"
ALWAYS_LOAD = "anthropic/alwaysLoad"
# The tools loaded upfront rather than through tool search (Global Constraints): the
# built-in ones by name, and a driver's by its own name after its unit's (Task 8).
ALWAYS_LOADED = frozenset({"bench_status", "command_search"})
UPFRONT_DRIVER_PARTS = frozenset({"capture"})


class Registry:
    """See the module docstring."""

    def __init__(self) -> None:
        self._specs: dict[str, ToolSpec] = {}
        self._frozen = False
        self._tools: list[Tool] | None = None  # built once frozen

    def add(self, spec: ToolSpec) -> None:
        """Add a tool. Raises ConfigError for a second tool with its name, for any
        tool once frozen, for a built-in tool without a reserved prefix, for
        alwaysLoad on any tool but those the module docstring names, for a model
        whose JSON schema hasn't an object at its root, and for an input that
        accepts unknown keys (its own or a nested model's)."""
        if not isinstance(spec, ToolSpec):
            raise TypeError(f"the registry takes a ToolSpec, not {spec!r}")
        name = spec.name
        if self._frozen:
            raise ConfigError(
                f"{name}: the registry is frozen: tools are added before the service"
                " starts"
            )
        if name in self._specs:
            raise ConfigError(
                f"two tools are named {name}: instrument names or drivers' tools collide"
            )
        if spec.unit is None:
            prefix = name.split("_", 1)[0]
            if prefix not in RESERVED_UNIT_NAMES:
                raise ConfigError(
                    f"the built-in tool {name} must start with a reserved prefix:"
                    f" {', '.join(f'{p}_' for p in sorted(RESERVED_UNIT_NAMES))}"
                )
        if spec.always_load and not _may_load_upfront(spec):
            parts = " or ".join(sorted(UPFRONT_DRIVER_PARTS))
            raise ConfigError(
                f"{name} asks to load upfront (alwaysLoad), which only"
                f" {', '.join(sorted(ALWAYS_LOADED))} and an instrument's {parts} tool do"
            )
        for kind, model in (("input", spec.input_model), ("output", spec.output_model)):
            kind_at_root = model.model_json_schema().get("type")
            if kind_at_root != "object":
                raise ConfigError(
                    f"{name}: its {kind} model {model.__name__} must have an object at"
                    f" its schema's root, not {kind_at_root!r}"
                )
        loose = _accepts_unknown_keys(
            spec.input_model, spec.input_model.model_json_schema()
        )
        if loose:
            raise ConfigError(
                f"{name}: its input accepts unknown keys in {', '.join(loose)}: the"
                " arguments the user approves must be the ones the server acts on, so"
                " tool inputs subclass ToolInput (extra='forbid'), nested models"
                " included"
            )
        self._specs[name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def specs(self) -> list[ToolSpec]:
        """Every tool, sorted by name."""
        return [self._specs[name] for name in sorted(self._specs)]

    def freeze(self) -> None:
        self._frozen = True

    @property
    def frozen(self) -> bool:
        return self._frozen

    def mcp_tools(self) -> list[Tool]:
        """Every tool as MCP lists it, sorted by name. Built once after freezing."""
        if self._tools is not None:
            return list(self._tools)
        tools = [_tool(spec) for spec in self.specs()]
        if self._frozen:
            self._tools = tools
        return list(tools)


def _may_load_upfront(spec: ToolSpec) -> bool:
    """Whether the tool may load upfront: a built-in tool ALWAYS_LOADED names, or a
    driver's whose own name, after its unit's, UPFRONT_DRIVER_PARTS lists."""
    if spec.unit is None:
        return spec.name in ALWAYS_LOADED
    return spec.name.removeprefix(f"{spec.unit}_") in UPFRONT_DRIVER_PARTS


def _tool(spec: ToolSpec) -> Tool:
    meta: dict[str, bool] = {}
    if spec.marked:
        meta[REQUIRES_USER_INTERACTION] = True
    if spec.always_load:
        meta[ALWAYS_LOAD] = True
    return Tool(
        name=spec.name,
        title=spec.title,
        description=spec.description,
        input_schema=spec.input_model.model_json_schema(),
        output_schema=spec.output_model.model_json_schema(),
        annotations=ToolAnnotations(title=spec.title, read_only_hint=spec.read_only),
        meta=meta or None,
    )
