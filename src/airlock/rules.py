"""The rules a change must meet, read from `airlock.toml` at the base commit."""

import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
from fnmatch import fnmatchcase
from typing import get_origin


@dataclass(frozen=True)
class Config:
    image: str               # container image for the agent and the tests
    agent: str               # command that makes the change
    test: str                # command that must exit 0
    max_changed_lines: int = 400
    timeout: int = 600       # seconds, for the agent and again for the tests
    protected: list[str] = field(default_factory=list)  # shell-style patterns for paths the agent may not change
    binary: list[str] = field(default_factory=list)     # the same for binary files it may, whose contents go unchecked


def load(text: str) -> Config:
    try:
        values = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"airlock.toml: {error}") from None
    kinds = {setting.name: get_origin(setting.type) or setting.type for setting in fields(Config)}
    for name, value in values.items():
        if name not in kinds:
            raise ValueError(f"airlock.toml: there is no setting called {name}")
        if type(value) is not kinds[name]:
            raise ValueError(f"airlock.toml: {name} cannot be {value!r}")
    if not {"image", "agent", "test"} <= values.keys():
        raise ValueError("airlock.toml needs an image, an agent command and a test command")
    return Config(**values)


def violations(config: Config, changed: Mapping[str, int | None]) -> list[str]:
    """What is wrong with a change, given its paths and their changed lines, or None for a binary file."""
    def matches(path: str, patterns: Sequence[str]) -> bool:
        return any(fnmatchcase(path, pattern) for pattern in patterns)

    # An agent may never loosen its own rules, so `airlock.toml` is always protected.
    found = [f"{path} is protected" for path in changed if matches(path, ["airlock.toml", *config.protected])]
    found += [f"{path} is binary" for path, lines in changed.items() if lines is None and not matches(path, config.binary)]
    total = sum(lines or 0 for lines in changed.values())
    if total > config.max_changed_lines:
        found.append(f"{total} changed lines is over the limit of {config.max_changed_lines}")
    return found
