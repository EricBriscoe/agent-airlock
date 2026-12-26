"""The rules a change must meet, read from `airlock.toml` at the base commit."""

import os
import tomllib
from collections.abc import Collection, Iterable, Mapping, Sequence
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

from pydantic import BaseModel, PositiveInt, ValidationError


class Config(BaseModel, extra="forbid", strict=True):
    image: str                  # container image for the agent and the tests
    agent: str                  # command that makes the change
    test: str                   # command that must exit 0
    max_changed_lines: int = 400
    timeout: PositiveInt = 600  # seconds, for the agent and again for the tests
    protected: list[str] = []   # files and folders the agent may not add or change; * and ? are wildcards
    binary: list[str] = []      # binary files it may add or change unchecked; any other is refused


def load(text: str) -> Config:
    try:
        return Config(**tomllib.loads(text))
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"airlock.toml: {error}") from None
    except ValidationError as error:
        mistakes = "; ".join(f"{mistake['loc'][0]}: {mistake['msg']}" for mistake in error.errors())
        raise ValueError(f"airlock.toml: {mistakes}") from None


def violations(config: Config, changed: Mapping[str, int | None], links: Collection[str] = ()) -> list[str]:
    """What is wrong with a change, given its paths and their changed lines, or None for a binary file.

    `links` are the paths that are symbolic links.
    """
    def rooted(patterns: Sequence[str]) -> list[str]:
        # `*` also matches `/`, `[` is an ordinary character, and `tests/`, `/tests` and `./tests` all name the folder
        # and everything in it. Case is ignored, because a Mac puts `Tests/a` and `tests/a` in the same place.
        plain = [os.path.normpath("/" + pattern.lstrip("/")).casefold() for pattern in patterns]
        return [pattern.replace("**/", "*").replace("[", "[[]") for pattern in plain]

    def matches(path: str, patterns: Iterable[str]) -> bool:
        return any(fnmatchcase(f"/{path}".casefold(), form)
                   for pattern in patterns for form in (pattern, os.path.join(pattern, "*")))

    # `airlock.toml` holds these rules, and `.gitattributes` can change what git writes to disk for a protected file.
    protected = rooted(["airlock.toml", "*.gitattributes", *config.protected])
    found = [f"{path} is protected" for path in changed if matches(path, protected)]
    # Through a link in place of its folder, a protected file could be added under another name.
    folders = [str(folder) for pattern in protected for folder in PurePosixPath(pattern).parents if folder.name]
    found += [f"{path} is a link where a protected folder belongs" for path in changed
              if path in links and any(fnmatchcase(f"/{path}".casefold(), folder) for folder in folders)]
    binary = rooted(config.binary)
    found += [f"{path} is binary" for path, lines in changed.items() if lines is None and not matches(path, binary)]
    total = sum(lines or 0 for lines in changed.values())
    if total > config.max_changed_lines:
        found.append(f"{total} changed lines is over the limit of {config.max_changed_lines}")
    return found
