"""The rules a change must meet, read from `airlock.toml` at the base commit."""

import os
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields
from fnmatch import fnmatchcase
from typing import Any


@dataclass(frozen=True)
class Config:
    image: str               # container image for the agent and the tests
    agent: str               # command that makes the change
    test: str                # command that must exit 0
    max_changed_lines: int = 400
    timeout: int = 600       # seconds, for the agent and again for the tests
    protected: list[str] = field(default_factory=list)  # files and folders the agent may not change; * and ? are wildcards
    binary: list[str] = field(default_factory=list)     # the same for binary files it may, whose contents go unchecked


def load(text: str) -> Config:
    try:
        values = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"airlock.toml: {error}") from None
    kinds: dict[str, Any] = {setting.name: setting.type for setting in fields(Config)}
    for name, value in values.items():
        if name not in kinds:
            raise ValueError(f"airlock.toml: there is no setting called {name}")
        strings = type(value) is list and all(type(item) is str for item in value)
        if not (strings if kinds[name] == list[str] else type(value) is kinds[name]):
            expected = {str: "a string", int: "a whole number"}.get(kinds[name], "a list of strings")
            raise ValueError(f"airlock.toml: {name} must be {expected}, not {value!r}")
    if not {"image", "agent", "test"} <= values.keys():
        raise ValueError("airlock.toml needs an image, an agent command and a test command")
    return Config(**values)


def violations(config: Config, changed: Mapping[str, int | None]) -> list[str]:
    """What is wrong with a change, given its paths and their changed lines, or None for a binary file."""
    def matches(path: str, patterns: Sequence[str]) -> bool:
        # `*` also matches `/`, `[` is an ordinary character, and `tests/`, `/tests` and `./tests` all name the folder
        # and everything in it.
        rooted = [os.path.normpath("/" + pattern.lstrip("/")) for pattern in patterns]
        plain = [pattern.replace("**/", "*").replace("[", "[[]") for pattern in rooted]
        return any(fnmatchcase(f"/{path}", form) for pattern in plain for form in (pattern, os.path.join(pattern, "*")))

    # An agent may never loosen its own rules, so `airlock.toml` is always protected.
    found = [f"{path} is protected" for path in changed if matches(path, ["airlock.toml", *config.protected])]
    found += [f"{path} is binary" for path, lines in changed.items() if lines is None and not matches(path, config.binary)]
    total = sum(lines or 0 for lines in changed.values())
    if total > config.max_changed_lines:
        found.append(f"{total} changed lines is over the limit of {config.max_changed_lines}")
    return found
