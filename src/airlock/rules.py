"""The rules a change must meet, read from `airlock.toml` at the base commit."""

import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from fnmatch import fnmatchcase


@dataclass(frozen=True)
class Rules:
    image: str                     # container image for the agent and the tests
    test: str                      # command that must exit 0
    agent: str = ""                # command that makes the change, unless the run names another
    protected: Sequence[str] = ()  # shell-style patterns for paths the agent may not change
    binary: Sequence[str] = ()     # patterns for binary files it may change, unseen by the size limit and the reviewer
    max_changed_lines: int = 400
    timeout: float = 600           # seconds, for the agent and again for the tests


def load(text: str | None) -> Rules:
    if text is None:
        raise ValueError("airlock.toml is not in the base commit: commit it first")
    try:
        values = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"airlock.toml: {error}") from None
    if not {"image", "test"} <= values.keys():
        raise ValueError("airlock.toml needs an image and a test command")
    for name in values.keys() - {field.name for field in fields(Rules)}:
        raise ValueError(f"airlock.toml: there is no setting called {name}")
    for name in ("protected", "binary"):
        if not isinstance(values.get(name, []), list):  # a lone string would match one letter at a time
            raise ValueError(f"airlock.toml: {name} must be a list")
    return Rules(**values)


def broken(rules: Rules, changed: Mapping[str, int | None]) -> list[str]:
    """What is wrong with a change, given its paths and their changed lines, or None for a binary file."""
    def matches(path: str, patterns: Sequence[str]) -> bool:
        return any(fnmatchcase(path, pattern) for pattern in patterns)

    # An agent may never loosen its own rules, so `airlock.toml` is always protected.
    found = [f"{path} is protected" for path in changed if matches(path, ["airlock.toml", *rules.protected])]
    found += [f"{path} is binary" for path, lines in changed.items() if lines is None and not matches(path, rules.binary)]
    total = sum(lines or 0 for lines in changed.values())
    if total > rules.max_changed_lines:
        found.append(f"{total} changed lines is over the limit of {rules.max_changed_lines}")
    return found
