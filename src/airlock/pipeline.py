"""One task, from a pinned commit to a verdict."""

import json
import os
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import ledger, repo, rules, sandbox

# Takes the task and the diff. Returns findings, each with a severity ("blocking" or "note"), a path and a summary.
Reviewer = Callable[[str, str], list[dict[str, str]]]


class Rejected(Exception):
    """Ends a run at the stage that turned the change down."""

    def __init__(self, stage: str, reason: str, output: str = "") -> None:
        self.stage, self.reason, self.output = stage, reason, output


def run(root: Path, task: str, agent: str | None, *, key: Path, base: str = "HEAD", agent_id: str = "agent",
        network: str = "none", secrets: Sequence[str] = (), reviewer: Reviewer | None = None,
        begin: Callable[[str], None] = lambda stage: None) -> tuple[dict[str, Any], str]:
    """Run an agent on a copy of `base`, judge what it changed, and add a signed record to the ledger.

    The agent is the command `agent`, or else the one in `airlock.toml`. It reads the task from $AIRLOCK_TASK and gets
    the environment variables named in `secrets`. `begin` is told each stage as it starts.
    An accepted change becomes a commit at refs/airlock/<id>. No branch or checkout moves.
    Returns the record, and what the agent or the tests printed if they failed.
    """
    if not task.strip():
        raise ValueError("the task is empty")
    for name in secrets:
        if name not in os.environ:
            raise ValueError(f"{name} is not set")
    commit = repo.resolve(root, base, "commit")
    config = rules.load(repo.read(root, commit, "airlock.toml"))
    command = agent or config.agent
    if not command:
        raise ValueError("no agent: set one in airlock.toml or pass --agent")

    begin("agent")
    record: dict[str, Any] = {
        "id": uuid.uuid4().hex[:12],
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "base": commit,
        "task_sha256": ledger.sha256(task),
        "agent": {"id": agent_id, "command_sha256": ledger.sha256(command), "network": network, "secrets": list(secrets)},
        "image": sandbox.image_id(config.image),
        "seconds": {},
    }
    output = ""
    try:
        with tempfile.TemporaryDirectory() as scratch:
            work = Path(scratch, "work")
            repo.export(root, commit, work)
            env = {"AIRLOCK_TASK": task} | {name: os.environ[name] for name in secrets}
            done = sandbox.run(record["image"], command, work, env=env, network=network, timeout=config.timeout)
            record["seconds"]["agent"] = round(done.seconds, 2)
            if done.exit != 0:
                raise Rejected("agent", _ended("the agent", done.exit), done.output)
            for folder, _, _ in os.walk(work):
                if os.path.lexists(Path(folder, ".git")):  # git would obey its settings and leave out its files
                    raise Rejected("agent", f"the agent left a git repository in {os.path.relpath(folder, work)}")
            tree = record["tree"] = repo.snapshot(root, commit, work)
            record["changed"] = repo.changed(root, commit, tree)
            if not record["changed"]:
                raise Rejected("agent", "the agent changed nothing", done.output)
        _judge(root, task, config, record, reviewer, begin)
        title = task.strip().splitlines()[0][:72]
        record["commit"] = repo.commit(root, tree, commit, f"{title}\n\nAirlock-Run: {record['id']}", agent_id)
        record["verdict"] = "accepted"
    except Rejected as rejected:
        record |= {"verdict": "rejected", "stage": rejected.stage, "reason": rejected.reason}
        output = rejected.output  # kept out of the record, because an agent's output may hold a secret
    ledger.append(repo.state(root) / "ledger.jsonl", record, key)
    if record["verdict"] == "accepted":  # and signed for, so it can be offered for merging
        repo.git(root, "update-ref", f"refs/airlock/{record['id']}", record["commit"])
    return record, output


def _judge(root: Path, task: str, config: rules.Rules, record: dict[str, Any], reviewer: Reviewer | None,
           begin: Callable[[str], None]) -> None:
    """Put the tree the agent left through each check, noting the results in `record`."""
    base, tree = record["base"], record["tree"]
    begin("rules")
    broken = rules.broken(config, record["changed"])
    if broken:
        raise Rejected("rules", "; ".join(broken))

    begin("tests")
    record["tests"] = _test(root, config, record)
    if record["tests"]["exit"] != 0:
        raise Rejected("tests", _ended("the tests", record["tests"]["exit"]), record["tests"]["output_tail"])

    if reviewer:
        begin("review")
        started = time.monotonic()
        record["review"] = reviewer(task, repo.diff(root, base, tree))
        record["seconds"]["review"] = round(time.monotonic() - started, 2)
        for finding in record["review"]:
            if finding["severity"] == "blocking":
                raise Rejected("review", f"{finding['path']}: {finding['summary']}")


def _test(root: Path, config: rules.Rules, record: dict[str, Any]) -> dict[str, Any]:
    """The result of the tests on a fresh copy of the tree, with no network and no secrets.

    The same image, command and tree should give the same result, so each combination is tested once.
    """
    saved = repo.state(root) / "cache" / f"{ledger.sha256(record['image'] + config.test + record['tree'])}.json"
    if saved.exists():
        return {**json.loads(saved.read_text()), "cached": True}
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch, "work")
        repo.export(root, record["tree"], work)
        done = sandbox.run(record["image"], config.test, work, timeout=config.timeout)
    record["seconds"]["tests"] = round(done.seconds, 2)
    result = {"exit": done.exit, "output_tail": done.output[-2000:]}
    if done.exit is not None:  # a time limit depends on the machine's load, so it is not a result to keep
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text(json.dumps(result))
    return result | {"cached": False}


def _ended(what: str, exit: int | None) -> str:
    return f"{what} ran past the time limit" if exit is None else f"{what} exited with {exit}"
