"""benchtop's settings, from ``~/.config/benchtop/benchtop.toml``. All are optional."""

import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

FILE = Path("~/.config/benchtop/benchtop.toml")


class SettingsError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    listen: str = "127.0.0.1"
    port: int = 8137
    names: list[str] = field(default_factory=list)
    address: str = ""
    looks: dict[str, str] = field(default_factory=dict)


def load(path: Path) -> Settings:
    try:
        given = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return Settings()
    except (OSError, ValueError) as e:
        raise SettingsError(f"{path}: {e}") from e
    kinds = {f.name: type(getattr(Settings(), f.name)) for f in fields(Settings)}
    for key, value in given.items():
        if key not in kinds:
            raise SettingsError(f"{path}: there's no setting {key!r}")
        inside = (
            value.values()
            if isinstance(value, dict)
            else value
            if isinstance(value, list)
            else ()
        )
        if type(value) is not kinds[key] or not all(isinstance(v, str) for v in inside):
            raise SettingsError(f"{path}: {key} isn't of the right kind")
    return Settings(**given)
