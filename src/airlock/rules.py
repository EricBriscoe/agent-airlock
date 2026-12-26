"""The rules a change must meet, read from `airlock.toml` at the base commit."""

import os
import tomllib
from collections.abc import Collection, Mapping, Sequence
from fnmatch import fnmatchcase
from unicodedata import normalize

from pydantic import BaseModel, PositiveInt, ValidationError


class Config(BaseModel, extra="forbid", strict=True):
    image: str                  # container image for the agent and the tests
    agent: str                  # command that makes the change
    test: str                   # command that must exit 0
    max_changed_lines: int = 400
    timeout: PositiveInt = 600  # seconds, for the agent and again for the tests
    protected: list[str] = []   # paths the agent may not touch, from the root; * matches /
    binary: list[str] = []      # what git takes to be binary is refused unless listed here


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

    `links` are the paths that are symbolic links, before or after it.
    """
    def matches(path: str, patterns: Sequence[str]) -> bool:
        # `*` also matches `/`, `[` is an ordinary character, and `tests/`, `/tests` and `./tests` are the same.
        # Case, and how an accent is encoded, are ignored because a Mac puts `Tests/a` and `tests/a` in the same place.
        rooted = [normalize("NFC", os.path.normpath("/" + pattern.lstrip("/")).casefold()) for pattern in patterns]
        plain = [pattern.replace("**/", "*").replace("[", "[[]") for pattern in rooted]
        return any(fnmatchcase(normalize("NFC", f"/{path}".casefold()), pattern) for pattern in plain)

    # `airlock.toml` holds these rules, and `.gitattributes` can change what git writes to disk for a protected file.
    protected = ["airlock.toml", "*.gitattributes", *config.protected]
    protected += [f"{pattern}/*" for pattern in protected]  # a folder is protected with everything in it
    found = [f"{path} is protected" for path in changed if matches(path, protected)]
    found += [f"{path} is or was a link" for path in changed if path in links]  # it could stand in for a protected file
    found += [f"{path} is binary" for path, lines in changed.items() if lines is None and not matches(path, config.binary)]
    total = sum(lines or 0 for lines in changed.values())
    if total > config.max_changed_lines:
        found.append(f"{total} changed lines is over the limit of {config.max_changed_lines}")
    return found
