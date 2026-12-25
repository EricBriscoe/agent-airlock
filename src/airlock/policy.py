"""The rules a change must meet, read from `airlock.toml` at the base commit."""

import tomllib
from dataclasses import dataclass, fields
from fnmatch import fnmatchcase


@dataclass(frozen=True)
class Config:
    image: str                       # container image for the agent and the tests
    test: str                        # command that must exit 0
    protected: tuple[str, ...] = ()  # shell-style patterns for paths an agent may not change
    max_changed_lines: int = 400
    timeout: float = 600             # seconds, for the agent and again for the tests


def load(text: str | None) -> Config:
    if text is None:
        raise ValueError("no airlock.toml at the base commit")
    values = tomllib.loads(text)
    if not {"image", "test"} <= values.keys() or values.keys() - {field.name for field in fields(Config)}:
        raise ValueError("airlock.toml needs an image and a test command, and may set protected, "
                         "max_changed_lines and timeout")
    values["protected"] = tuple(values.get("protected", ()))
    return Config(**values)


def violations(config: Config, paths: list[str], changed_lines: int) -> list[str]:
    """Why the change breaks the rules, if it does. `airlock.toml` is always protected: an agent may not loosen its own gate."""
    found = [f"{path} is protected" for path in paths
             if any(fnmatchcase(path, pattern) for pattern in ("airlock.toml", *config.protected))]
    if changed_lines > config.max_changed_lines:
        found.append(f"{changed_lines} changed lines is over the limit of {config.max_changed_lines}")
    return found
