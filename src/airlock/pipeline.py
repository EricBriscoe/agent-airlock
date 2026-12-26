"""One task, from a pinned commit to a verdict."""

import os
import tempfile
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import ledger, repo, review, rules, sandbox


class Rejected(Exception):
    """Ends a run at the stage that turned the change down."""

    def __init__(self, stage: str, reason: str, output: str = "") -> None:
        self.stage, self.reason, self.output = stage, reason, output


def ledger_path(root: Path) -> Path:
    """The ledger is in the git directory that every worktree shares."""
    return Path(repo.git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip(), "airlock", "ledger.jsonl")


def run(root: Path, task: str, agent: str | None, *, key: Path, network: str = "none",
        secrets: Sequence[str] = (), review: bool = False,
        begin: Callable[[str], None] = lambda stage: None) -> tuple[dict[str, Any], str]:
    """Run an agent on a copy of the current commit, judge what it changed, and add a signed record to the ledger.

    The agent is the command `agent`, or else the one in `airlock.toml`. It reads the task from $AIRLOCK_TASK and gets
    the environment variables named in `secrets`. With `review` it then runs again, to judge a change that passed its
    tests. `begin` is told each stage as it starts.
    An accepted change becomes a commit at refs/airlock/<id>. No branch or checkout moves.
    Returns the record, and what the agent or the tests printed if they failed.
    """
    if not task.strip():
        raise ValueError("the task is empty")
    for name in secrets:
        if not os.environ.get(name):
            raise ValueError(f"{name} is not set: export it first")
    base = repo.git(root, "rev-parse", "--verify", "HEAD", failure="the repository has no commits yet").strip()
    config = rules.load(repo.git(root, "show", f"{base}:airlock.toml",
                                 failure="airlock.toml is not in the current commit: commit it first"))
    repo.git(root, "diff", "--no-ext-diff", "--quiet", base, "--", "airlock.toml",
             failure="airlock.toml has uncommitted edits: commit them first")
    command = config.agent if agent is None else agent
    ledger.sign("", key)  # a key that cannot sign should fail now, not once the agent has done its work

    begin("agent")
    image = sandbox.image_id(config.image)  # pulls it if need be
    record: dict[str, Any] = {
        "id": uuid.uuid4().hex[:12],
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "base": base,
        "task_sha256": ledger.sha256(task),
        "agent": {"command_sha256": ledger.sha256(command), "network": network, "secrets": list(secrets)},
        "image": image,
    }
    output = ""

    def ask(task: str, work: Path) -> sandbox.Run:
        env = {"AIRLOCK_TASK": task} | {name: os.environ[name] for name in secrets}
        return sandbox.run(image, command, work, env=env, network=network, timeout=config.timeout)

    try:
        with tempfile.TemporaryDirectory() as scratch:
            work = Path(scratch, "work")
            repo.export(root, base, work)
            if repo.snapshot(root, base, work) != repo.git(root, "rev-parse", f"{base}^{{tree}}").strip():
                raise ValueError("git would change files the agent has not touched, most likely their line endings: "
                                 "run git add --renormalize . and commit")
            done = ask(task, work)
            record["agent"]["seconds"] = round(done.seconds, 2)
            if done.exit != 0:
                raise Rejected("agent", _ended("the agent", done.exit), done.output)
            _check_files(work)
            try:
                tree = record["tree"] = repo.snapshot(root, base, work)
            except RuntimeError as error:
                raise Rejected("agent", f"git cannot store what the agent left: {error}") from None
            record["changed"] = repo.changed(root, base, tree)
            if not record["changed"]:
                raise Rejected("agent", "the agent left nothing to commit", done.output)
        _judge(root, config, record, begin)
        if review:
            begin("review")
            _review(ask, task, repo.diff(root, base, tree), record)
        title = task.strip().splitlines()[0][:72]
        record["commit"] = repo.commit(root, tree, base, f"{title}\n\nAirlock-Run: {record['id']}")
        record["verdict"] = "accepted"
    except Rejected as rejected:
        record |= {"verdict": "rejected", "stage": rejected.stage, "reason": rejected.reason}
        output = rejected.output  # the agent's own is kept out of the record, as it may hold a secret
    ledger.append(ledger_path(root), record, key)
    if record["verdict"] == "accepted":  # and signed for, so it can be offered for merging
        repo.git(root, "update-ref", f"refs/airlock/{record['id']}", record["commit"])
    return record, output


def _check_files(work: Path) -> None:
    """Refuse what is not safe for git to read on the host."""
    def unreadable(error: OSError) -> None:
        raise Rejected("agent", "the agent left a folder that cannot be read")

    for folder, _, files in os.walk(work, onerror=unreadable):
        if os.path.lexists(git := Path(folder, ".git")):  # git would obey its settings and leave out its files
            raise Rejected("agent", f"the agent left a git repository at {git.relative_to(work)}")
        for path in (Path(folder, name) for name in files):
            if not os.path.islink(path) and not (os.path.isfile(path) and os.access(path, os.R_OK)):
                raise Rejected("agent", f"the agent left {path.relative_to(work)}, which is not a readable file")


def _judge(root: Path, config: rules.Config, record: dict[str, Any], begin: Callable[[str], None]) -> None:
    """Put the tree the agent left through each check, noting the results in `record`."""
    base, tree = record["base"], record["tree"]
    begin("rules")
    violations = rules.violations(config, record["changed"], repo.links(root, base) + repo.links(root, tree))
    if violations:
        raise Rejected("rules", "; ".join(violations))

    begin("tests")
    with tempfile.TemporaryDirectory() as scratch:  # a fresh copy, and a container with no network and no secrets
        work = Path(scratch, "work")
        repo.export(root, tree, work)
        done = sandbox.run(record["image"], config.test, work, timeout=config.timeout)
    record["tests"] = {"exit": done.exit, "output_tail": done.output[-2000:], "seconds": round(done.seconds, 2)}
    if done.exit != 0:
        raise Rejected("tests", _ended("the tests", done.exit), done.output)
    if config.test_must_print not in done.output:
        raise Rejected("tests", f"the tests exited with 0 but did not print {config.test_must_print!r}", done.output)


def _review(ask: Callable[[str, Path], sandbox.Run], task: str, diff: str, record: dict[str, Any]) -> None:
    """Have the agent judge the change from the diff alone: it would obey a CLAUDE.md or AGENTS.md among the files."""
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        (work / "task.md").write_text(task)
        (work / "change.diff").write_text(diff)
        done = ask(review.PROMPT, work)
        if done.exit != 0:
            raise Rejected("review", _ended("the reviewer", done.exit), done.output)
        try:
            findings = review.findings(work / "findings.json")
        except (OSError, ValueError):
            raise Rejected("review", "the reviewer left no usable findings.json", done.output) from None
    record["review"] = {"findings": findings, "seconds": round(done.seconds, 2)}
    blocking = [f"{finding['path']}: {finding['summary']}" for finding in findings if finding["severity"] == "blocking"]
    if blocking:
        raise Rejected("review", "; ".join(blocking))


def _ended(what: str, exit: int | None) -> str:
    return f"{what} ran past the time limit" if exit is None else f"{what} exited with {exit}"
