"""The rules a change must meet, read from `airlock.toml` at the base commit."""

import tomllib
from dataclasses import dataclass, fields
from fnmatch import fnmatchcase


@dataclass(frozen=True)
class Config:
    image: str                       # container image for the agent and the tests
    test: str                        # command that must exit 0
    agent: str = ""                  # command that makes the change, unless the run names another
    protected: tuple[str, ...] = ()  # shell-style patterns for paths an agent may not change
    binary: tuple[str, ...] = ()     # patterns for paths that may change as binary files, unseen by the size limit and reviewer
    max_changed_lines: int = 400
    timeout: float = 600             # seconds, for the agent and again for the tests


def load(text: str | None) -> Config:
    if text is None:
        raise ValueError("no airlock.toml at the base commit")
    values = tomllib.loads(text)
    if not {"image", "test"} <= values.keys() or values.keys() - {field.name for field in fields(Config)}:
        raise ValueError("airlock.toml needs an image and a test command, and may set agent, protected, "
                         "binary, max_changed_lines and timeout")
    for patterns in ("protected", "binary"):
        values[patterns] = tuple(values.get(patterns, ()))
    return Config(**values)


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def violations(config: Config, paths: list[str], binary: list[str], changed_lines: int) -> list[str]:
    """Why the change breaks the rules, if it does. `airlock.toml` is always protected: an agent may not loosen its own gate."""
    found = [f"{path} is protected" for path in paths if _matches(path, ("airlock.toml", *config.protected))]
    found += [f"{path} is binary" for path in binary if not _matches(path, config.binary)]
    if changed_lines > config.max_changed_lines:
        found.append(f"{changed_lines} changed lines is over the limit of {config.max_changed_lines}")
    return found
