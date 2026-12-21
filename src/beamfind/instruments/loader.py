"""Finding and loading drivers (Design 6).

Drivers come from three places, all loaded and checked before any is used:
- the package's own modules, ``beamfind.instruments.*``, except ``base``,
  ``loader`` and helpers whose names start with ``_``;
- drop-in files, ``<config_dir>/*.py`` (by default
  ``~/.config/beamfind/instruments/``), except hidden files;
- entry points in the group ``beamfind.instruments``, each naming a Driver
  subclass or a module.

A module's drivers are the Driver subclasses defined in it that set ``model``; a
subclass that sets none is an abstract base, and a driver it imports is another
module's. Every module must define at least one driver.

Loading fails whole, with a ConfigError naming the file or entry point, and returns
nothing:
- when a module can't be loaded (an error in it, or a ``sys.exit()``; an interrupt
  stays an interrupt), or a driver fails ``check_driver``;
- when two drivers share a name, including aliases, so neither can shadow the other;
- when a tool's own name (the suffix after a unit's) is marked in one driver and
  unmarked in another: a unit removed and added again under another driver keeps
  its tool names, so a name the user allowed while it was unmarked can never
  become a marked tool's.

Drop-in files are loaded under private module names (``DROP_IN_PREFIX``, the file's
name and a hash of its path), never their own, and without touching ``sys.path``, so
a drop-in ``json.py`` can't shadow the ``json`` module. They're compiled from source
each time, so nothing is written to the config folder. When loading fails, the
drop-in modules this call loaded are taken out of ``sys.modules`` again.
"""

import hashlib
import importlib
import importlib.util
import inspect
import pkgutil
import sys
from importlib.metadata import entry_points
from pathlib import Path
from types import ModuleType

from beamfind.config import ConfigError
from beamfind.effects import MARKED_EFFECTS
from beamfind.instruments.base import MODEL_NAME, Driver, check_driver, tool_effects

PACKAGE = "beamfind.instruments"
ENTRY_POINT_GROUP = "beamfind.instruments"
DROP_IN_PREFIX = "_beamfind_dropin_"
_NOT_DRIVERS = frozenset({"base", "loader"})
# What a module or driver can raise that is its own failure to load: any error, and
# a sys.exit() in it. KeyboardInterrupt stays an interrupt.
LOAD_FAILURES = (Exception, SystemExit)


def load_drivers(config_dir: Path | None) -> dict[str, type[Driver]]:
    """Every driver by model and alias. Load the package first, then drop-ins
    from ``config_dir`` if it exists, then entry points. See the module docstring."""
    found: dict[str, tuple[type[Driver], str]] = {}  # name -> (driver, source)
    # The drop-in modules this call put in sys.modules, with what each replaced.
    loaded: list[tuple[str, ModuleType | None]] = []
    try:
        for name in _package_modules():
            source = f"{PACKAGE}.{name}"
            _add(found, _drivers_in(_import(source), source), source)
        if config_dir is not None:
            for path in _drop_in_files(config_dir):
                source = str(path)
                _add(found, _drivers_in(_load_file(path, loaded), source), source)
        for point in entry_points(group=ENTRY_POINT_GROUP):
            source = f"entry point {point.name} ({point.value})"
            _add(found, _drivers_from_entry_point(point, source), source)
        _check_markings(found)
    except BaseException:
        for name, previous in reversed(loaded):
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
        raise
    return {name: driver for name, (driver, _) in found.items()}


def _package_modules() -> list[str]:
    package = importlib.import_module(PACKAGE)
    return sorted(
        info.name
        for info in pkgutil.iter_modules(package.__path__)
        if info.name not in _NOT_DRIVERS and not info.name.startswith("_")
    )


def _import(module: str) -> ModuleType:
    try:
        return importlib.import_module(module)
    except LOAD_FAILURES as e:
        raise ConfigError(f"{module}: couldn't load it: {_describe(e)}") from e


def _drop_in_files(config_dir: Path) -> list[Path]:
    if not config_dir.exists():
        return []
    if not config_dir.is_dir():
        raise ConfigError(f"{config_dir}: the drivers' folder isn't a directory")
    paths = sorted(
        path for path in config_dir.glob("*.py") if not path.name.startswith(".")
    )
    for path in paths:
        if not path.is_file():
            raise ConfigError(f"{path}: not a file")
        if not path.stem.isidentifier():
            raise ConfigError(
                f"{path}: a driver file's name must be a Python identifier, such as"
                " my_driver.py"
            )
    return paths


def _load_file(path: Path, loaded: list[tuple[str, ModuleType | None]]) -> ModuleType:
    """Run a drop-in file as a module under its private name."""
    digest = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:12]
    name = f"{DROP_IN_PREFIX}{path.stem}_{digest}"
    try:
        code = compile(path.read_bytes(), str(path), "exec", dont_inherit=True)
    except (OSError, SyntaxError, ValueError) as e:
        raise ConfigError(f"{path}: couldn't load it: {_describe(e)}") from e
    spec = importlib.util.spec_from_loader(name, loader=None, origin=str(path))
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    module.__file__ = str(path)
    # In sys.modules while it runs and after, as an imported module is: pydantic and
    # typing resolve postponed annotations through it.
    loaded.append((name, sys.modules.get(name)))
    sys.modules[name] = module
    try:
        exec(code, module.__dict__)  # noqa: S102 - drivers are trusted code (Design 6)
    except LOAD_FAILURES as e:
        raise ConfigError(f"{path}: couldn't load it: {_describe(e)}") from e
    return module


def _drivers_in(module: ModuleType, source: str) -> list[type[Driver]]:
    drivers: list[type[Driver]] = []
    for value in vars(module).values():
        if (
            inspect.isclass(value)
            and issubclass(value, Driver)
            and value is not Driver
            and value.__module__ == module.__name__
            and hasattr(value, "model")
            and value not in drivers
        ):
            drivers.append(value)
    if not drivers:
        raise ConfigError(
            f"{source} defines no driver: a Driver subclass that sets model"
        )
    return drivers


def _drivers_from_entry_point(point, source: str) -> list[type[Driver]]:
    try:
        target = point.load()
    except LOAD_FAILURES as e:
        raise ConfigError(f"{source}: couldn't load it: {_describe(e)}") from e
    if inspect.ismodule(target):
        return _drivers_in(target, source)
    if inspect.isclass(target) and issubclass(target, Driver) and target is not Driver:
        return [target]
    raise ConfigError(
        f"{source} gives {target!r}: an entry point names a Driver subclass or a module"
    )


def _add(
    found: dict[str, tuple[type[Driver], str]],
    drivers: list[type[Driver]],
    source: str,
) -> None:
    """Register each model and its aliases in the same namespace."""
    for driver in drivers:
        try:
            check_driver(driver)
        except LOAD_FAILURES as e:
            raise ConfigError(f"{source}: {e}") from e
        # A drop-in subclass with its own model doesn't claim its parent's names.
        aliases = vars(driver).get("aliases", Driver.aliases)
        if not isinstance(aliases, tuple) or not all(
            isinstance(alias, str) and MODEL_NAME.fullmatch(alias) for alias in aliases
        ):
            raise ConfigError(
                f"{source}: {driver.__qualname__}.aliases must be a tuple of driver names"
            )
        for name in (driver.model, *aliases):
            first = found.setdefault(name, (driver, source))
            if first[0] is not driver:
                raise ConfigError(
                    f"two drivers for the model {name!r}: {first[0].__qualname__}"
                    f" in {first[1]} and {driver.__qualname__} in {source}; one driver"
                    " can't replace another"
                )


def _check_markings(found: dict[str, tuple[type[Driver], str]]) -> None:
    """Refuse a tool suffix marked in one driver and unmarked in another."""
    seen: dict[str, tuple[bool, type[Driver], str]] = {}
    for driver, source in dict.fromkeys(found.values()):
        for suffix, effect in tool_effects(driver).items():
            marked = effect in MARKED_EFFECTS
            first = seen.setdefault(suffix, (marked, driver, source))
            if first[0] is not marked:
                raise ConfigError(
                    f"the tool {suffix} is {_marking(first[0])} in the"
                    f" {first[1].model} driver ({first[2]}) but {_marking(marked)} in"
                    f" the {driver.model} driver ({source}): a tool name keeps one"
                    " marking in every driver, so name the other tool differently"
                )


def _marking(marked: bool) -> str:
    return "marked" if marked else "unmarked"


def _describe(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"
