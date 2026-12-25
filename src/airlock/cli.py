"""The `airlock` command. Every subcommand prints one JSON object."""

import argparse
import json
import sys
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from statistics import median
from typing import Any

from . import ledger, pipeline, repo

Result = tuple[int, dict[str, Any]]  # exit code and what to print


def _state(args: argparse.Namespace) -> Path:
    """Where the ledger and the test cache live: beside the repository's objects, outside any checkout."""
    common = repo.git(Path(args.repo), "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    return Path(args.state) if args.state else Path(common, "airlock")


def _reviewer(model: str) -> pipeline.Reviewer:
    from . import review  # needs the optional `claude` extra
    return review.claude(model)


def _run(args: argparse.Namespace) -> Result:
    record = pipeline.run(
        Path(args.repo), Path(args.task).read_text(), args.agent, key=Path(args.key), state=_state(args),
        base=args.base, agent_id=args.agent_id, network=args.network, secrets=args.secret,
        reviewer=_reviewer(args.model) if args.review else None)
    return int(record["verdict"] != "accepted"), record


def _verify(args: argparse.Namespace) -> Result:
    path = _state(args) / "ledger.jsonl"
    latest = ledger.latest(path) if args.latest is None else args.latest
    records = ledger.verify(path, Path(args.signer), latest)
    result = {"records": len(records), "latest": latest}
    if not args.commit:
        return 0, result
    tree = repo.git(Path(args.repo), "rev-parse", "--verify", f"{args.commit}^{{tree}}").strip()
    task = next((record["task"] for record in records if record.get("tree") == tree and record["verdict"] == "accepted"), None)
    return int(task is None), result | {"accepted": task}


def _stats(args: argparse.Namespace) -> Result:
    records = ledger.read(_state(args) / "ledger.jsonl")
    stopped = Counter(record["stage"] for record in records if record["verdict"] == "rejected")
    tested = [record["tests"] for record in records if "tests" in record]
    seconds = {stage: [record["seconds"][stage] for record in records if stage in record["seconds"]]
               for stage in ("agent", "tests", "review")}
    return 0, {
        "runs": len(records),
        "accepted": len(records) - sum(stopped.values()),
        "stopped_at": dict(sorted(stopped.items())),
        "tests": {"needed": len(tested), "from_cache": sum(tests["cached"] for tests in tested)},
        "median_seconds": {stage: median(values) for stage, values in seconds.items() if values},
    }


def _eval(args: argparse.Namespace) -> Result:
    from . import evals
    report = evals.run(_reviewer(args.model))
    return int(report["passed"] != report["cases"]), report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="airlock", description=__doc__)
    commands = parser.add_subparsers(required=True)

    def command(name: str, handler: Callable[[argparse.Namespace], Result], help: str,
                repository: bool = True) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help, description=help)
        sub.set_defaults(handler=handler)
        if repository:
            sub.add_argument("--repo", default=".", help="the repository; default is the current directory")
            sub.add_argument("--state", help="folder for the ledger and test cache; default is inside the git directory")
        return sub

    sub = command("run", _run, "Run an agent on one task and judge what it changed")
    sub.add_argument("--task", required=True, help="file holding the task; the agent reads it from $AIRLOCK_TASK")
    sub.add_argument("--agent", required=True, help="shell command that makes the change, run in the container at /work")
    sub.add_argument("--key", required=True, help="SSH private key that signs the record")
    sub.add_argument("--base", default="HEAD", help="commit the agent starts from")
    sub.add_argument("--agent-id", default="unnamed", help="who the agent is, for the record: a model and version")
    sub.add_argument("--network", default="none", help="Docker network for the agent; the tests never get one")
    sub.add_argument("--secret", action="append", default=[], metavar="NAME",
                     help="environment variable to pass to the agent; repeatable")
    sub.add_argument("--review", action="store_true", help="have Claude review a change that passes its tests")
    sub.add_argument("--model", default="claude-opus-5-6", help="the reviewing model")

    sub = command("verify", _verify, "Check the ledger, and optionally that a commit's contents were accepted")
    sub.add_argument("--signer", required=True, help="SSH public key the records must be signed with")
    sub.add_argument("--latest", metavar="HASH",
                     help="fail unless this is the newest line's hash, as an earlier verify printed it")
    sub.add_argument("--commit", help="also find the accepted record for this commit's tree")

    command("stats", _stats, "Where runs stopped, how long each stage took, and how often tests were reused")

    sub = command("eval", _eval, "Score the reviewer on planted defects and sound changes", repository=False)
    sub.add_argument("--model", default="claude-opus-5-6")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    handler: Callable[[argparse.Namespace], Result] = args.handler
    try:
        code, result = handler(args)
    except Exception as error:  # git, docker, ssh-keygen and the model client each fail in their own way
        print(json.dumps({"error": str(error)}))
        return 2
    print(json.dumps(result, indent=1))
    return code


if __name__ == "__main__":
    sys.exit(main())
