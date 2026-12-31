"""Declare channel limits and compare changes to their configured values."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from operator import gt, lt
from types import MappingProxyType
from typing import Final, Literal

from beamfind.config import LimitValue

NONE: Final = "none"
type PolicyValue = float | str | bool
type ChannelPolicy = Mapping[str, PolicyValue]


class FieldKind(StrEnum):
    CEILING = "ceiling"
    FLOOR = "floor"
    CAP = "cap"
    FIXED = "fixed"


@dataclass(frozen=True)
class LimitField:
    name: str
    kind: FieldKind
    minimum: float | None = None
    needs_numeric: tuple[str, ...] = ()
    words: tuple[str, ...] = ()
    default: LimitValue | None = None
    change_is_raise: bool = False

    def __post_init__(self) -> None:
        try:
            kind = FieldKind(self.kind)
        except ValueError:
            raise LimitsError(
                f"{self.name}: unknown field kind {self.kind!r}"
            ) from None
        for attribute, entries in (
            ("words", self.words),
            ("needs_numeric", self.needs_numeric),
        ):
            if not isinstance(entries, tuple) or any(
                not isinstance(entry, str) or not entry for entry in entries
            ):
                raise LimitsError(
                    f"{self.name}: {attribute} must be a tuple of non-empty strings"
                )
        if self.needs_numeric and kind is not FieldKind.CAP:
            raise LimitsError(f"{self.name}: needs_numeric is only for cap fields")
        if self.words and kind is not FieldKind.FIXED:
            raise LimitsError(f"{self.name}: words are only for fixed fields")
        if not isinstance(self.change_is_raise, bool):
            raise LimitsError(f"{self.name}: change_is_raise must be a boolean")
        if self.change_is_raise and kind is not FieldKind.FIXED:
            raise LimitsError(f"{self.name}: change_is_raise is only for fixed fields")
        if NONE in self.words:
            raise LimitsError(
                f'{self.name}: "none" is reserved for ceilings and floors'
            )
        object.__setattr__(self, "kind", kind)


class LimitsError(ValueError):
    """A limit spelling or change that the instrument's policy refuses."""


@dataclass(frozen=True)
class LimitsModel:
    fields: tuple[LimitField, ...]
    caps: frozenset[str]
    cross_check: Callable[[ChannelPolicy], str | None] | None = None
    uncapped: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        fields: dict[str, LimitField] = {}
        for field in self.fields:
            if field.name in fields:
                raise LimitsError(f"{field.name}: duplicate limit field")
            fields[field.name] = field

        for name in sorted(self.caps):
            if name not in fields or fields[name].kind is not FieldKind.CAP:
                raise LimitsError(f"{name}: caps must name a declared cap field")

        for field in self.fields:
            for dependency in field.needs_numeric:
                if dependency not in fields:
                    raise LimitsError(
                        f"{field.name}: needs_numeric names undeclared field {dependency!r}"
                    )

    def supports(self, channel: str, field: LimitField) -> bool:
        return field.kind is not FieldKind.CAP or (
            channel not in self.uncapped and field.name in self.caps
        )

    def parse(self, channel: str, table: Mapping[str, object]) -> ChannelPolicy:
        """Apply bench file defaults, including false for omitted supported caps."""
        return self._parse_full(channel, table, allow_defaults=True)

    def parse_partial(
        self, channel: str, table: Mapping[str, object]
    ) -> dict[str, PolicyValue]:
        """Validate the fields supplied in a lower before merging them."""
        fields = {field.name: field for field in self.fields}
        partial: dict[str, PolicyValue] = {}
        for name, value in table.items():
            path = f"{channel}.{name}"
            field = fields.get(name)
            if field is None:
                raise LimitsError(f"{path}: unknown limit field")
            if not self.supports(channel, field):
                raise LimitsError(f"{path}: this instrument has no such cap")
            partial[name] = _parse_value(path, field, value)
        return partial

    def parse_complete(
        self, channel: str, table: Mapping[str, object]
    ) -> ChannelPolicy:
        """Read a raise's before or after table, requiring every supported field."""
        return self._parse_full(channel, table, allow_defaults=False)

    def merge(
        self, channel: str, policy: ChannelPolicy, partial: Mapping[str, PolicyValue]
    ) -> ChannelPolicy:
        """Apply changes to a copy and validate the resulting channel policy."""
        return self.parse_complete(channel, {**policy, **partial})

    def _parse_full(
        self, channel: str, table: Mapping[str, object], *, allow_defaults: bool
    ) -> ChannelPolicy:
        values = self.parse_partial(channel, table)
        for field in self.fields:
            if field.name in values:
                continue
            if field.kind is FieldKind.CAP:
                if not self.supports(channel, field):
                    continue
                if allow_defaults:
                    values[field.name] = False
                    continue
            elif allow_defaults and field.default is not None:
                values[field.name] = _parse_value(
                    f"{channel}.{field.name}", field, field.default
                )
                continue
            raise LimitsError(f"{channel}.{field.name}: field required")

        for field in self.fields:
            if field.kind is FieldKind.CAP and values.get(field.name) is True:
                for dependency in field.needs_numeric:
                    if not isinstance(values.get(dependency), float):
                        raise LimitsError(
                            f"{channel}.{field.name}: a cap needs a number for {dependency}"
                        )

        policy = MappingProxyType(values)
        if self.cross_check is not None:
            error = self.cross_check(policy)
            if error is not None:
                raise LimitsError(f"{channel}: {error}")
        return policy

    def direction(
        self, field: str, old: PolicyValue, new: PolicyValue
    ) -> Literal["tighter", "looser", "same", "changed"]:
        """Compare parsed values, treating an unbounded limit as the loosest."""
        declared = next((item for item in self.fields if item.name == field), None)
        if declared is None:
            raise LimitsError(f"{field}: unknown limit field")
        _validate_policy_value(field, declared, old)
        _validate_policy_value(field, declared, new)
        return _compare_values(field, declared.kind, old, new)


def _compare_values(
    path: str, kind: FieldKind, old: PolicyValue, new: PolicyValue
) -> Literal["tighter", "looser", "same", "changed"]:
    if kind is FieldKind.FIXED:
        return "same" if old == new else "changed"
    if kind is FieldKind.CAP:
        if old == new:
            return "same"
        return "tighter" if new is True else "looser"
    if kind is FieldKind.CEILING:
        is_tighter = lt
    elif kind is FieldKind.FLOOR:
        is_tighter = gt
    else:
        raise LimitsError(f"{path}: unknown field kind {kind!r}")

    if old == new:
        return "same"
    if old == NONE:
        return "tighter"
    if new == NONE:
        return "looser"
    return "tighter" if is_tighter(new, old) else "looser"


def _parse_value(path: str, field: LimitField, value: object) -> PolicyValue:
    if (
        field.kind is not FieldKind.CAP
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
    ):
        try:
            number = float(value)
        except OverflowError:
            raise LimitsError(f"{path}: expected a finite number") from None
        if isinstance(value, int) and number != value:
            raise LimitsError(
                f"{path}: expected an integer representable exactly as a float"
            )
        value = number

    parsed = _validate_policy_value(path, field, value)
    if (
        isinstance(parsed, float)
        and field.minimum is not None
        and parsed < field.minimum
    ):
        raise LimitsError(f"{path}: expected a number at least {field.minimum}")
    return parsed


def _validate_policy_value(path: str, field: LimitField, value: object) -> PolicyValue:
    kind = field.kind
    if kind is FieldKind.CAP:
        if isinstance(value, bool):
            return value
        raise LimitsError(f"{path}: expected a boolean")
    if kind is FieldKind.CEILING or kind is FieldKind.FLOOR:
        words = (NONE,)
    elif kind is FieldKind.FIXED:
        words = field.words
    else:
        raise LimitsError(f"{path}: unknown field kind {kind!r}")

    if isinstance(value, float):
        if not isfinite(value):
            raise LimitsError(f"{path}: expected a finite number")
        return value
    if isinstance(value, str) and value in words:
        return value if kind is FieldKind.FIXED else NONE
    expected = "a number" + "".join(f' or "{word}"' for word in words)
    raise LimitsError(f"{path}: expected {expected}")


def lower_to_rating(
    unit: str, channel: str, policy: ChannelPolicy, rating: Mapping[str, float]
) -> str | None:
    """What to do about each limit of ``policy`` that's above ``rating``, or None if all
    fit. Until then nothing of that channel is turned on: such a limit is a mistake, and
    what was meant can be far below the rating."""
    above = {
        name: int(rated) if rated == int(rated) else rated
        for name, rated in rating.items()
        if policy[name] != NONE and policy[name] > rated
    }
    if not above:
        return None
    call = json.dumps({"limits": {channel: above}})
    return (
        f"Ask the user which limit they want. For the rating, call {unit}_limits_lower"
        f" with {call}."
    )


def classify(
    model: LimitsModel,
    before: Mapping[str, ChannelPolicy],
    after: Mapping[str, ChannelPolicy],
) -> Literal["lower", "raise", "unchanged"]:
    """Classify a change to the same channels across their complete policies."""
    if before.keys() != after.keys():
        channels = ", ".join(sorted(before.keys() ^ after.keys()))
        raise LimitsError(f"{channels}: before and after must name the same channels")

    fields = {field.name: field for field in model.fields}
    for channel, policy in before.items():
        new_policy = after[channel]
        if differences := policy.keys() ^ new_policy.keys():
            paths = ", ".join(sorted(f"{channel}.{name}" for name in differences))
            raise LimitsError(f"{paths}: before and after must name the same fields")
        expected = {f.name for f in model.fields if model.supports(channel, f)}
        if differences := policy.keys() ^ expected:
            paths = ", ".join(sorted(f"{channel}.{name}" for name in differences))
            raise LimitsError(f"{paths}: missing or unexpected policy fields")
        for name in policy:
            field = fields[name]
            path = f"{channel}.{name}"
            _validate_policy_value(path, field, policy[name])
            _validate_policy_value(path, field, new_policy[name])

    tighter: list[str] = []
    looser: list[str] = []
    for channel, policy in before.items():
        new_policy = after[channel]
        for name, old in policy.items():
            path = f"{channel}.{name}"
            direction = _compare_values(path, fields[name].kind, old, new_policy[name])
            # Only the tool gate treats an opted-in change as a raise.
            # Hand edits still report a fixed field as changed.
            if direction == "changed" and fields[name].change_is_raise:
                direction = "looser"
            elif direction == "changed":
                raise LimitsError(
                    f"{path}: a fixed field changes only by adding the instrument again or by a hand edit"
                )
            if direction == "tighter":
                tighter.append(path)
            elif direction == "looser":
                looser.append(path)

    if tighter and looser:
        raise LimitsError(
            f"this change tightens {', '.join(tighter)} and loosens {', '.join(looser)}, "
            "so split it into a lower and a raise"
        )
    if tighter:
        return "lower"
    if looser:
        return "raise"
    return "unchanged"
