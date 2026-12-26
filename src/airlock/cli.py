"""The `airlock` command. Every subcommand prints one JSON object, except `run`, which talks to a person at a terminal."""

import argparse
import json
import signal
import sys
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from statistics import median
from textwrap import indent
from typing import Any

from . import ledger, pipeline, repo

Result = tuple[int, dict[str, Any]]  # exit code and what to print


def _root(args: argparse.Namespace) -> Path:
    return Path(repo.git(Path(args.repo), "rev-parse", "--show-toplevel").strip())


def _state(root: Path) -> Path:
    """Where the ledger and the test cache live: beside the repository's objects, outside any checkout."""
    return Path(repo.git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip(), "airlock")


def _ledger(root: Path) -> Path:
    path = _state(root) / "ledger.jsonl"
    if not path.exists():
        raise ValueError("no runs recorded yet")
    return path


def _key(root: Path, flag: str) -> Path:
    """The SSH key git signs commits with, or else the usual one."""
    signing = repo.setting(root, "user.signingkey", "--type=path") if repo.setting(root, "gpg.format")[-1:] == ["ssh"] else []
    path = Path(signing[-1]) if signing else Path.home() / ".ssh" / "id_ed25519"
    if not path.is_file():
        raise ValueError(f"no SSH key at {path}: make one with ssh-keygen -t ed25519, or pass {flag}")
    return path


class _Screen:
    """Shows a person each stage while it runs and then how it ended."""

    stage = ""

    def begin(self, stage: str) -> None:
        self.end(True)
        self.stage, self.started = stage, time.monotonic()
        print(f"  {stage}", end="", flush=True)

    def end(self, passed: bool) -> None:
        if self.stage:
            mark = "\033[32m✓\033[0m" if passed else "\033[31m✗\033[0m"
            print(f"\r{mark} {self.stage:<8}{time.monotonic() - self.started:.1f}s")


def _summary(record: dict[str, Any]) -> str:
    if "error" in record:
        text = f"airlock failed: {record['error']}"
    elif record["verdict"] == "accepted":
        text = f"\nAccepted. To merge it:\n\n  git merge refs/airlock/{record['task']}"
    else:
        text = f"\nRejected: {record['reason']}\n\n{indent(record['output'][-2000:], '  ')}".rstrip()
    # The agent chose these words, so it must not be able to steer the terminal with them.
    return "".join(char if char.isprintable() or char in "\n\t" else "?" for char in text)


def _reviewer(model: str) -> pipeline.Reviewer:
    from . import review  # needs the optional `claude` extra
    return review.claude(model)


def _run(args: argparse.Namespace) -> Result:
    root, screen = _root(args), _Screen()
    # Only this clone's own settings count: a file in the repository, or a global setting, could hand your
    # credentials to the code of any repository you happen to run.
    network = args.network or (repo.setting(root, "airlock.network", "--local") or ["none"])[-1]
    secrets = args.secret or repo.setting(root, "airlock.secret", "--local")
    try:
        record, output = pipeline.run(
            root, Path(args.task).read_text(), args.agent, key=Path(args.key) if args.key else _key(root, "--key"),
            state=_state(root), base=args.base, agent_id=args.agent_id, network=network, secrets=secrets,
            reviewer=_reviewer(args.model) if args.review else None, begin=(lambda stage: None) if args.json else screen.begin)
    except BaseException:
        if screen.stage:
            print()  # neither a tick nor a cross: this was not the stage's verdict
        raise
    accepted = record["verdict"] == "accepted"
    screen.end(accepted)
    return int(not accepted), record if args.json else record | {"output": output}


def _verify(args: argparse.Namespace) -> Result:
    root = _root(args)
    path = _ledger(root)
    latest = ledger.latest(path) if args.latest is None else args.latest
    key = Path(args.signer) if args.signer else _key(root, "--signer")
    records = ledger.verify(path, key if key.suffix == ".pub" else Path(f"{key}.pub"), latest)
    result = {"records": len(records), "latest": latest}
    if args.commit is None:
        return 0, result
    tree = repo.resolve(root, f"{args.commit}^{{tree}}")
    task = next((record["task"] for record in records if record.get("tree") == tree and record["verdict"] == "accepted"), None)
    return int(task is None), result | {"accepted": task}


def _stats(args: argparse.Namespace) -> Result:
    records = ledger.read(_ledger(_root(args)))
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
        sub.set_defaults(handler=handler, json=True)
        if repository:
            sub.add_argument("--repo", default=".", help="the repository; default is the current directory")
        return sub

    sub = command("run", _run, "Run an agent on one task and judge what it changed")
    sub.add_argument("task", help="file holding the task; the agent reads it from $AIRLOCK_TASK")
    sub.add_argument("--agent", help="shell command that makes the change, run in the container at /work; "
                                     "default is `agent` in airlock.toml")
    sub.add_argument("--key", help="SSH private key that signs the record; default is git's SSH signing key, "
                                   "then ~/.ssh/id_ed25519")
    sub.add_argument("--json", action="store_true", default=False, help="print the whole record even at a terminal")
    sub.add_argument("--base", default="HEAD", help="commit the agent starts from")
    sub.add_argument("--agent-id", default="unnamed", help="who the agent is, for the record: a model and version")
    sub.add_argument("--network", help="Docker network for the agent, never the tests; default is this clone's git setting "
                                       "airlock.network, then none")
    sub.add_argument("--secret", action="append", default=[], metavar="NAME",
                     help="environment variable to pass to the agent; repeatable; default is this clone's git setting "
                          "airlock.secret")
    sub.add_argument("--review", action="store_true", help="have Claude review a change that passes its tests")
    sub.add_argument("--model", default="claude-opus-5-6", help="the reviewing model")

    sub = command("verify", _verify, "Check the ledger, and optionally that a commit's contents were accepted")
    sub.add_argument("--signer", help="SSH public key the records must be signed with; default is the one `run` signs with")
    sub.add_argument("--latest", metavar="HASH",
                     help="fail unless this is the newest line's hash, as an earlier verify printed it")
    sub.add_argument("--commit", help="also find the accepted record for this commit's tree")

    command("stats", _stats, "Where runs stopped, how long each stage took, and how often tests were reused")

    sub = command("eval", _eval, "Score the reviewer on planted defects and sound changes", repository=False)
    sub.add_argument("--model", default="claude-opus-5-6")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    args.json = args.json or not sys.stdout.isatty()
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # clean up as after Ctrl-C
    handler: Callable[[argparse.Namespace], Result] = args.handler
    try:
        code, result = handler(args)
    except KeyboardInterrupt:
        code, result = 2, {"error": "interrupted"}
    except OSError as error:
        code, result = 2, {"error": f"{error.filename}: {error.strerror}"}
    except Exception as error:  # git, docker, ssh-keygen and the model client each fail in their own way
        code, result = 2, {"error": str(error)}
    print(json.dumps(result, indent=1) if args.json else _summary(result))
    return code


if __name__ == "__main__":
    sys.exit(main())
