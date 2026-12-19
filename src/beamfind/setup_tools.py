"""Setup tools for the bench file."""

from typing import TYPE_CHECKING

import anyio.to_thread

from beamfind.bench_tools import NoArgs
from beamfind.benchfile import NO_BENCH_FILE, unit_tables
from beamfind.effects import Effect
from beamfind.instruments.base import CallContext, ToolError, ToolResult, ToolSpec

if TYPE_CHECKING:
    from beamfind.app import App


class BenchFileView(ToolResult):
    path: str
    changed_on_disk: bool
    waiting_for_restart: list[str]
    units: dict[str, dict]


def _read_file(app: App) -> BenchFileView:
    file = app.bench_file
    if file is None:
        raise ToolError(NO_BENCH_FILE)
    # A writer may publish while unchanged() waits for the file lock. Pair
    # its answer with the configuration that held throughout the check.
    while True:
        config = app.file_config
        changed = not file.unchanged()
        if config is app.file_config:
            break
    return BenchFileView(
        path=str(file.path),
        changed_on_disk=changed,
        waiting_for_restart=[],
        units=unit_tables(config),
    )


async def _bench_file_read(call: CallContext, args: NoArgs) -> BenchFileView:
    return await anyio.to_thread.run_sync(
        _read_file, call.app, limiter=call.app.setup_limiter
    )


def setup_tool_specs(app: App) -> list[ToolSpec]:
    """The setup tools for the bench's registry."""
    return [
        ToolSpec(
            name="bench_file_read",
            title="Read the bench file",
            description=(
                "Show the unit tables Beamfind last loaded or wrote, the bench file's"
                " path and whether it has changed on disk. Hand edits appear only"
                " after a restart. Sends nothing to any instrument."
            ),
            input_model=NoArgs,
            output_model=BenchFileView,
            effect=Effect.PASSIVE,
            read_only=True,
            always_load=False,
            handler=_bench_file_read,
            unit=None,
            targets=lambda args: [],
        )
    ]
