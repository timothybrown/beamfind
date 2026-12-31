"""What a turn-on changed of an instrument's own settings for one run, such as its shutoffs,
and what goes back once the output reads off.

``PutBack`` is one instrument's book. A change is what was there before and what the turn-on
sets. Both are in the turn-on's journaled intent, on disk before anything goes out, so the
book outlasts a crash. The worker asks for the putting back behind each item
(``Driver.put_changes_back``). What's still due after it goes to the journal, so a restart
puts nothing back twice (``SequenceContext.record_put_back``)."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any, NamedTuple

# Whether the instrument still holds what was set, by the setting's name.
type Same = Callable[[str, Any, Any], bool]


class Change(NamedTuple):
    before: Any
    set: Any


class PutBack:
    """What's due to go back. A setting that was changed since by somebody else is theirs."""

    def __init__(self) -> None:
        self.due: dict[str, Change] = {}
        self.run: str | None = None  # the last run's intent, which a note on disk names

    def begin(self, changes: Mapping[str, Sequence[Any]]) -> None:
        """A turn-on's. Its "before" is the last one's where that's still ours."""
        self.due = {name: Change(*change) for name, change in changes.items()}

    def still_ours(self, held: Mapping[str, Any], same: Same) -> dict[str, Any]:
        """What was there before, for each setting that nobody has changed since."""
        return {
            name: change.before
            for name, change in self.due.items()
            if held[name] is not None and same(name, change.set, held[name])
        }
