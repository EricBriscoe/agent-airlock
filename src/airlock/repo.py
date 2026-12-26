"""The git commands airlock needs. None of them touches a checkout or a branch."""

import os
import subprocess
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from functools import partial
from pathlib import Path


def git(root: Path, *args: str, env: Mapping[str, str] | None = None, failure: str = "") -> str:
    """What the command prints. If it fails, the error says `failure`, or else what git said."""
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, env=env)
    if done.returncode:
        raise RuntimeError(failure or done.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return done.stdout.decode(errors="surrogateescape")  # not text=True, which would turn \r in a file name into \n


def setting(root: Path, *query: str) -> str:
    """What `git config` answers, or nothing when it is not set."""
    done = subprocess.run(["git", "-C", str(root), "config", *query], capture_output=True, text=True)
    if done.returncode > 1:  # 1 is git's answer for not set
        raise RuntimeError(done.stderr.strip())
    return done.stdout.strip()


@contextmanager
def _isolated(root: Path, directory: Path | None = None) -> Iterator[Callable[..., str]]:
    """Git for the files in `directory`, with this repository's objects but none of its hooks, filters or settings.

    Those can name a script in the repository, which the agent may have rewritten, and git would run it on the host.
    """
    hash_name, objects = git(root, "rev-parse", "--show-object-format", "--path-format=absolute", "--git-path",
                             "objects").splitlines()
    with tempfile.TemporaryDirectory() as scratch:
        env = {"PATH": os.environ["PATH"], "GIT_DIR": scratch, "GIT_WORK_TREE": str(directory or scratch),
               "GIT_OBJECT_DIRECTORY": objects, "GIT_DEFAULT_HASH": hash_name,
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        isolated = partial(git, directory or Path(scratch), env=env)
        isolated("init", "--quiet", "--template=")
        yield isolated


def export(root: Path, tree: str, into: Path) -> None:
    """Write a tree's files into a new directory, with no repository beside them."""
    into.mkdir()
    with _isolated(root, into) as isolated:
        isolated("read-tree", tree)
        isolated("checkout-index", "--all")


def snapshot(root: Path, base: str, directory: Path) -> str:
    """Store a directory's files as a tree and return its hash. Files git ignores are left out, unless `base` has them."""
    with _isolated(root, directory) as isolated:
        isolated("read-tree", base)
        isolated("add", "--all")
        return isolated("write-tree").strip()


def changed(root: Path, base: str, tree: str) -> dict[str, int | None]:
    """The paths that differ and how many lines were added and removed in each. A rename is two paths.

    Git counts no lines for a file it takes to be binary, and leaves its contents out of the diff. Those get None.
    """
    with _isolated(root) as isolated:
        rows = isolated("diff", "--numstat", "--no-renames", "-z", base, tree).split("\0")[:-1]
    return {path: None if added == "-" else int(added) + int(removed)
            for added, removed, path in (row.split("\t", 2) for row in rows)}


def links(root: Path, tree: str) -> list[str]:
    """The paths in a tree that are symbolic links."""
    rows = git(root, "ls-tree", "-r", "-z", tree).split("\0")
    return [row.partition("\t")[2] for row in rows if row.startswith("120000 ")]


def diff(root: Path, base: str, tree: str) -> str:
    with _isolated(root) as isolated:
        return isolated("diff", "--no-renames", base, tree).encode(errors="surrogateescape").decode(errors="replace")


def commit(root: Path, tree: str, parent: str, message: str) -> str:
    """Make a commit of a tree on top of `parent`. No ref names it yet."""
    identity = {"GIT_AUTHOR_NAME": "agent", "GIT_AUTHOR_EMAIL": "agent@airlock.invalid",
                "GIT_COMMITTER_NAME": "airlock", "GIT_COMMITTER_EMAIL": "airlock@airlock.invalid"}
    return git(root, "commit-tree", tree, "-p", parent, "-m", message, env=os.environ | identity).strip()
