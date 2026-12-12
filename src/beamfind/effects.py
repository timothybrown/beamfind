"""Effect classes (Design 9.1): what a tool or a command form can do to the bench."""

from enum import IntEnum


class Effect(IntEnum):
    """Ordered from mildest to strictest, so the strictest is the largest."""

    PASSIVE = 0
    CONFIGURE = 1
    ENERGIZE = 2
    DESTRUCTIVE = 3
    FORBIDDEN = 4


def strictest(*effects: Effect) -> Effect:
    """The class of something that does several things; FORBIDDEN dominates.

    Raises ValueError when given nothing, rather than guessing a class.
    """
    return max(effects)


# Effects whose tools carry requiresUserInteraction, so the user approves each call.
MARKED_EFFECTS = frozenset({Effect.ENERGIZE, Effect.DESTRUCTIVE})
