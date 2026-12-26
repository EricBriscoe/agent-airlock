"""The rules a change must meet, read from `airlock.toml` at the base commit."""

import tomllib
from collections.abc import Sequence
from dataclasses import dataclass, fields
from fnmatch import fnmatchcase


@dataclass(frozen=True)
class Config:
    image: str                       # container image for the agent and the tests
    test: str                        # command that must exit 0
    agent: str = ""                  # command that makes the change, unless the run names another
    protected: Sequence[str] = ()    # shell-style patterns for paths an agent may not change
    binary: Sequence[str] = ()       # patterns for paths that may change as binary files, unseen by the size limit and reviewer
    max_changed_lines: int = 400
    timeout: float = 600             # seconds, for the agent and again for the tests


def load(text: str | None) -> Config:
    if text is None:
        raise ValueError("airlock.toml is not in the base commit: commit it first")
    try:
        values = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"airlock.toml: {error}") from None
    if not {"image", "test"} <= values.keys():
        raise ValueError("airlock.toml needs an image and a test command")
    for name in values.keys() - {field.name for field in fields(Config)}:
        raise ValueError(f"airlock.toml: there is no setting called {name}")
    for name in ("protected", "binary"):
        if not isinstance(values.get(name, []), list):  # a lone string would match one letter at a time
            raise ValueError(f"airlock.toml: {name} must be a list")
    return Config(**values)


def _matches(path: str, patterns: Sequence[str]) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in patterns)


def violations(config: Config, paths: list[str], binary: list[str], changed_lines: int) -> list[str]:
    """Why the change breaks the rules, if it does. `airlock.toml` is always protected: an agent may not loosen its own gate."""
    found = [f"{path} is protected" for path in paths if _matches(path, ("airlock.toml", *config.protected))]
    found += [f"{path} is binary" for path in binary if not _matches(path, config.binary)]
    if changed_lines > config.max_changed_lines:
        found.append(f"{changed_lines} changed lines is over the limit of {config.max_changed_lines}")
    return found
