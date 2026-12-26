"""The rules a change must meet, read from `airlock.toml` at the base commit."""

import os
import tomllib
from collections.abc import Collection, Mapping, Sequence
from fnmatch import fnmatchcase
from unicodedata import normalize

from pydantic import BaseModel, PositiveInt, ValidationError

# Tests, and the files that decide what a test command runs. The first pattern covers conftest.py and vitest.config.ts too.
PROTECTED = [
    "*test*", "*.spec.*", "*_spec.rb", "spec", "*package.json", "*jest.config.*", "*vite.config.*", "*.mocharc.*",
    "*pyproject.toml", "*setup.cfg", "*tox.ini", "*noxfile.py", "*Makefile", "*CMakeLists.txt", "*Cargo.toml", "*pom.xml",
    "*mvnw", "*build.gradle*", "*gradlew", "*Rakefile", "*.rspec", "*composer.json", "*phpunit.xml*",
    ".github", ".gitlab-ci.yml", ".circleci"]


class Config(BaseModel, extra="forbid", strict=True):
    image: str                  # container image for the agent and the tests
    agent: str                  # command that makes the change
    test: str                   # command that must exit 0
    test_must_print: str = ""   # and print this, since some exit 0 when they find no tests
    max_changed_lines: int = 400
    timeout: PositiveInt = 600  # seconds, for each container
    protected: list[str] = PROTECTED  # paths the agent may not touch, from the root; * matches /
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

    def protected(patterns: Sequence[str]) -> list[str]:  # a folder is protected with everything in it
        return [path for path in changed if matches(path, [*patterns, *(f"{pattern}/*" for pattern in patterns)])]

    # `airlock.toml` holds these rules, and `.gitattributes` can change what git writes to disk for a protected file.
    found = [f"{path} is protected" for path in protected(["airlock.toml", "*.gitattributes", *config.protected])]
    if "protected" not in config.model_fields_set and protected(config.protected):
        found.append("to choose what is protected, set `protected` in airlock.toml, which replaces the whole default list")
    found += [f"{path} is or was a link" for path in changed if path in links]  # it could stand in for a protected file
    found += [f"{path} is binary" for path, lines in changed.items() if lines is None and not matches(path, config.binary)]
    total = sum(lines or 0 for lines in changed.values())
    if total > config.max_changed_lines:
        found.append(f"{total} changed lines is over the limit of {config.max_changed_lines}")
    return found
