"""One task, from a pinned commit to a verdict."""

import hashlib
import json
import os
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import ledger, policy, repo, sandbox

Finding = dict[str, str]                         # severity ("blocking" or "note"), path, summary
Reviewer = Callable[[str, str], list[Finding]]   # the task and the diff in, findings out


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _ended(what: str, done: sandbox.Run) -> str:
    return f"{what} ran past the time limit" if done.exit is None else f"{what} exited with {done.exit}"


def run(root: Path, brief: str, agent: str | None, *, key: Path, state: Path, base: str = "HEAD", agent_id: str = "unnamed",
        network: str = "none", secrets: Sequence[str] = (), reviewer: Reviewer | None = None,
        box: sandbox.Docker | None = None, begin: Callable[[str], None] = lambda stage: None) -> tuple[dict[str, Any], str]:
    """Run the `agent` command on a copy of `base`, judge what it changed, and add the signed record to the ledger.
    Returns that record, and what the agent or the tests printed if they failed.

    The agent reads the task from $AIRLOCK_TASK and gets the environment variables named in `secrets`.
    Without an `agent`, the one in the base's `airlock.toml` runs. `begin` is told the name of each stage as it starts.
    An accepted change becomes a commit under refs/airlock/<task>. No branch or checkout moves.
    """
    box = box or sandbox.Docker()
    unset = [name for name in secrets if name not in os.environ]
    if unset:
        raise ValueError(f"{unset[0]} is not set")
    if not brief.strip():
        raise ValueError("the task is empty")
    commit = repo.resolve(root, f"{base}^{{commit}}")
    config = policy.load(repo.read(root, commit, "airlock.toml"))  # the base's rules, whatever the agent writes
    agent = agent or config.agent
    if not agent:
        raise ValueError("no agent: set one in airlock.toml or pass --agent")
    begin("agent")
    record: dict[str, Any] = {
        "task": uuid.uuid4().hex[:12],
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "base": commit,
        "brief_sha256": _sha(brief),
        "agent": {"id": agent_id, "command_sha256": _sha(agent), "network": network, "secrets": list(secrets)},
        "image": box.image_id(config.image),
        "seconds": {},
    }
    env = {"AIRLOCK_TASK": brief} | {name: os.environ[name] for name in secrets}
    record["stage"], record["reason"], output = _judge(root, config, brief, agent, record, env, reviewer, box, state / "cache",
                                                begin)
    record["verdict"] = "accepted" if record["stage"] == "accepted" else "rejected"
    ledger.append(state / "ledger.jsonl", record, key)
    if "commit" in record:  # only once the record is signed
        repo.git(root, "update-ref", f"refs/airlock/{record['task']}", record["commit"])
    return record, output


def _judge(root: Path, config: policy.Config, brief: str, agent: str, record: dict[str, Any], env: Mapping[str, str],
           reviewer: Reviewer | None, box: sandbox.Docker, cache: Path,
           begin: Callable[[str], None]) -> tuple[str, str, str]:
    """The stage the change stopped at, why, and any output that explains it. Fills in `record` on the way."""
    base, image, seconds = record["base"], record["image"], record["seconds"]
    with tempfile.TemporaryDirectory() as scratch:
        work, clean = Path(scratch, "work"), Path(scratch, "clean")
        repo.export(root, base, work)
        done = box.run(image, agent, work, env=env, network=record["agent"]["network"], timeout=config.timeout)
        seconds["agent"] = round(done.seconds, 2)
        if done.exit != 0:
            return "agent", _ended("the agent", done), done.output  # not in the record: it may hold a secret
        tree = record["tree"] = repo.snapshot(root, base, work)
        record["changed"] = repo.changed(root, base, tree)
        if not record["changed"]:
            return "agent", "the agent changed nothing", done.output

        begin("policy")
        record["changed_lines"] = repo.changed_lines(root, base, tree)
        record["policy"] = policy.violations(config, record["changed"], repo.binary(root, base, tree),
                                             record["changed_lines"])
        if record["policy"]:
            return "policy", record["policy"][0], ""

        begin("tests")
        # The same image, command and tree give the same result, so each combination is tested once.
        saved = cache / f"{_sha(image + config.test + tree)}.json"
        if saved.exists():
            tests = json.loads(saved.read_text()) | {"cached": True}
        else:
            repo.export(root, tree, clean)  # a fresh copy of what would be committed, with no network and no secrets
            done = box.run(image, config.test, clean, timeout=config.timeout)
            seconds["tests"] = round(done.seconds, 2)
            tests = {"command": config.test, "exit": done.exit, "output_sha256": _sha(done.output),
                     "output_tail": done.output[-2000:], "cached": False}
            if done.exit is not None:  # a time limit depends on the machine's load, so it is not a result to keep
                cache.mkdir(parents=True, exist_ok=True)
                saved.write_text(json.dumps(tests))
        record["tests"] = tests
        if tests["exit"] != 0:
            return "tests", _ended("the tests", sandbox.Run(tests["exit"], "", 0)), tests["output_tail"]

    if reviewer:
        begin("review")
        started = time.monotonic()
        record["review"] = reviewer(brief, repo.diff(root, base, tree))
        seconds["review"] = round(time.monotonic() - started, 2)
        blocking = [finding for finding in record["review"] if finding["severity"] == "blocking"]
        if blocking:
            return "review", f"{blocking[0]['path']}: {blocking[0]['summary']}", ""

    message = f"{brief.strip().splitlines()[0][:72]}\n\nAirlock-Task: {record['task']}\nAirlock-Agent: {record['agent']['id']}"
    record["commit"] = repo.commit(root, tree, base, message, record["agent"]["id"])
    return "accepted", "every gate passed", ""
