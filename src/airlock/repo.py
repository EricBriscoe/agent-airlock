"""Git plumbing. Copies of trees go out, trees and commits come back, and no checkout or branch is touched."""

import os
import subprocess
import tempfile
from collections.abc import Mapping
from pathlib import Path


def git(root: Path, *args: str, env: Mapping[str, str] = {}) -> str:
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, errors="replace",
                          env=os.environ | env)
    if done.returncode:
        raise RuntimeError(done.stderr.strip() or f"git {args[0]} failed")
    return done.stdout


def read(root: Path, commit: str, path: str) -> str | None:
    """A file's text at a commit, or None when the commit has no such file."""
    try:
        return git(root, "show", f"{commit}:{path}")
    except RuntimeError:
        return None


def resolve(root: Path, name: str) -> str:
    """The hash of the commit or tree with this name."""
    try:
        return git(root, "rev-parse", "--verify", "--quiet", name).strip()
    except RuntimeError:
        raise ValueError(f"no such commit: {name.partition('^')[0]}") from None


def setting(root: Path, name: str, *options: str) -> list[str]:
    """Every value git's configuration has for a name."""
    try:
        return git(root, "config", *options, "--get-all", name).splitlines()
    except RuntimeError:
        return []


def export(root: Path, tree: str, into: Path) -> None:
    """Write a tree's files into a new directory, with no repository beside them."""
    with tempfile.TemporaryDirectory() as scratch:
        index = {"GIT_INDEX_FILE": f"{scratch}/index"}
        git(root, "read-tree", tree, env=index)
        git(root, "checkout-index", "--all", f"--prefix={into}/", env=index)


def snapshot(root: Path, base: str, directory: Path) -> str:
    """Store a directory's files as a tree and return its hash. Files git ignores are left out, unless `base` has them."""
    with tempfile.TemporaryDirectory() as scratch:
        index = {"GIT_INDEX_FILE": f"{scratch}/index"}
        git(root, "read-tree", base, env=index)
        git(root, f"--work-tree={directory}", "add", "--all", env=index)
        return git(root, "write-tree", env=index).strip()


def changed(root: Path, base: str, tree: str) -> list[str]:
    """Paths that differ. A rename counts as both its old and its new path."""
    return git(root, "diff", "--name-only", "--no-renames", "-z", base, tree).split("\0")[:-1]


def changed_lines(root: Path, base: str, tree: str) -> int:
    """Lines added plus lines removed. A binary file counts as none."""
    rows = git(root, "diff", "--numstat", "--no-renames", base, tree).splitlines()
    return sum(int(count) for row in rows for count in row.split("\t")[:2] if count != "-")


def binary(root: Path, base: str, tree: str) -> list[str]:
    """Changed paths git treats as binary. Their lines are not counted and their contents are not in the diff."""
    rows = git(root, "diff", "--numstat", "--no-renames", "-z", base, tree).split("\0")[:-1]
    return [path for added, _, path in (row.split("\t", 2) for row in rows) if added == "-"]


def diff(root: Path, base: str, tree: str) -> str:
    return git(root, "diff", "--no-renames", "--no-ext-diff", "--no-textconv", base, tree)


def commit(root: Path, tree: str, parent: str, message: str, author: str) -> str:
    """Make a commit of a tree on top of `parent`. No ref names it yet."""
    identity = {"GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": "agent@airlock.invalid",
                "GIT_COMMITTER_NAME": "airlock", "GIT_COMMITTER_EMAIL": "airlock@airlock.invalid"}
    return git(root, "commit-tree", tree, "-p", parent, "-m", message, env=identity).strip()
