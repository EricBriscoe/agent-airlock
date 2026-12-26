"""The `airlock` command. It prints JSON, except that `airlock run` prints plain lines to a person at a terminal."""

import argparse
import json
import signal
import sys
import time
from collections import Counter
from pathlib import Path
from statistics import median
from textwrap import indent
from typing import Any

from . import ledger, pipeline, repo

MODEL = "claude-opus-5-6"
Result = tuple[int, dict[str, Any]]  # exit code and what to print


def _root(args: argparse.Namespace) -> Path:
    return Path(repo.git(Path(args.repo), "rev-parse", "--show-toplevel").strip())


def _ledger(root: Path) -> Path:
    return repo.state(root) / "ledger.jsonl"


def _key(root: Path, flag: str) -> Path:
    """The SSH key git signs commits with, or else the usual one."""
    signs_with_ssh = repo.setting(root, "--get", "gpg.format") == ["ssh"]
    configured = repo.setting(root, "--type=path", "--get", "user.signingkey") if signs_with_ssh else []
    path = Path(configured[0]) if configured else Path.home() / ".ssh" / "id_ed25519"
    if not path.is_file():
        raise ValueError(f"no SSH key at {path}: make one with ssh-keygen -t ed25519, or pass {flag}")
    return path


def _reviewer(model: str) -> pipeline.Reviewer:
    from . import review  # slow to import, and most commands do without it
    return review.claude(model)


class _Screen:
    """Shows a person each stage while it runs and then how it ended."""

    stage = ""

    def begin(self, stage: str) -> None:
        self.end("\033[32m✓\033[0m")
        self.stage, self.started = stage, time.monotonic()
        print(f"  {stage}", end="", flush=True)

    def end(self, mark: str) -> None:
        if self.stage:
            print(f"\r{mark} {self.stage:<8}{time.monotonic() - self.started:.1f}s")


def _run(args: argparse.Namespace) -> Result:
    root, screen = _root(args), _Screen()
    # Only this clone's own settings count: a file in the repository, or a global setting, could hand your
    # credentials to the code of any repository you happen to run.
    network = args.network or (repo.setting(root, "--local", "--get", "airlock.network") or ["none"])[0]
    secrets = args.secret or repo.setting(root, "--local", "--get-all", "airlock.secret")
    try:
        record, output = pipeline.run(
            root, Path(args.task).read_text(), args.agent, key=Path(args.key) if args.key else _key(root, "--key"),
            base=args.base, agent_id=args.agent_id, network=network, secrets=secrets,
            reviewer=_reviewer(args.model) if args.review else None,
            begin=(lambda stage: None) if args.json else screen.begin)
    except BaseException:
        screen.end(" ")  # neither a tick nor a cross: the stage gave no verdict
        raise
    accepted = record["verdict"] == "accepted"
    screen.end("\033[32m✓\033[0m" if accepted else "\033[31m✗\033[0m")
    return int(not accepted), record if args.json else record | {"output": output}


def _verify(args: argparse.Namespace) -> Result:
    root = _root(args)
    signer = Path(args.signer) if args.signer else _key(root, "--signer")
    records, latest = ledger.verify(_ledger(root), signer if signer.suffix == ".pub" else Path(f"{signer}.pub"))
    if args.latest not in (None, latest):
        raise ValueError("the newest line is not the expected one")
    result = {"records": len(records), "latest": latest}
    if args.commit is None:
        return 0, result
    tree = repo.resolve(root, args.commit, "tree")
    found = next((record["id"] for record in records if record["verdict"] == "accepted" and record["tree"] == tree), None)
    return int(found is None), result | {"accepted": found}


def _stats(args: argparse.Namespace) -> Result:
    records = ledger.read(_ledger(_root(args)))
    stopped = Counter(record["stage"] for record in records if record["verdict"] == "rejected")
    tested = [record["tests"] for record in records if "tests" in record]
    seconds = {stage: [record["seconds"][stage] for record in records if stage in record["seconds"]]
               for stage in ("agent", "tests", "review")}
    return 0, {
        "runs": len(records),
        "accepted": len(records) - stopped.total(),
        "stopped_at": stopped,
        "tests": {"needed": len(tested), "from_cache": sum(tests["cached"] for tests in tested)},
        "median_seconds": {stage: median(values) for stage, values in seconds.items() if values},
    }


def _eval(args: argparse.Namespace) -> Result:
    from . import evals
    report = evals.run(_reviewer(args.model))
    return int(report["passed"] != report["cases"]), report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="airlock", description="Run coding agents in containers and gate what they change.")
    commands = parser.add_subparsers(required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", default=".", help="the repository; default is the current directory")

    run = commands.add_parser("run", parents=[common], help="run an agent on one task and judge what it changed")
    run.set_defaults(handler=_run)
    run.add_argument("task", help="file holding the task; the agent reads it from $AIRLOCK_TASK")
    run.add_argument("--agent", help="command that makes the change, run in the container at /work; default is `agent` "
                                     "in airlock.toml")
    run.add_argument("--agent-id", default="agent", help="who the agent is, such as a model and version, for the record "
                                                         "and the commit's author")
    run.add_argument("--base", default="HEAD", help="commit the agent starts from")
    run.add_argument("--network", help="Docker network for the agent, never the tests; default is this clone's git setting "
                                       "airlock.network, then none")
    run.add_argument("--secret", action="append", metavar="NAME", help="environment variable to pass to the agent, "
                     "repeatable; default is this clone's git setting airlock.secret")
    run.add_argument("--key", help="SSH private key that signs the record; default is git's SSH signing key, then "
                                   "~/.ssh/id_ed25519")
    run.add_argument("--review", action="store_true", help="have Claude review a change that passes its tests")
    run.add_argument("--model", default=MODEL, help="the reviewing model")
    run.add_argument("--json", action="store_true", help="print the whole record even at a terminal")

    verify = commands.add_parser("verify", parents=[common], help="check that the ledger was not tampered with")
    verify.set_defaults(handler=_verify)
    verify.add_argument("--signer", help="SSH public key the records must be signed with; default is the one `run` signs with")
    verify.add_argument("--latest", metavar="HASH", help="fail unless this is the newest line's hash, as an earlier "
                                                         "verify printed it")
    verify.add_argument("--commit", help="also fail unless exactly this commit's contents were accepted")

    stats = commands.add_parser("stats", parents=[common], help="count where runs stopped and how long each stage took")
    stats.set_defaults(handler=_stats)

    evals = commands.add_parser("eval", help="score the reviewer on planted defects and sound changes")
    evals.set_defaults(handler=_eval)
    evals.add_argument("--model", default=MODEL)
    return parser


def _summary(result: dict[str, Any]) -> str:
    if "error" in result:
        text = f"airlock failed: {result['error']}"
    elif result["verdict"] == "accepted":
        text = f"\nAccepted. To merge it:\n\n  git merge refs/airlock/{result['id']}"
    else:
        text = f"\nRejected: {result['reason']}\n\n{indent(result['output'][-2000:], '  ')}".rstrip()
    # The agent may have chosen these words, so they must not be able to steer the terminal.
    return "".join(char if char.isprintable() or char in "\n\t" else "?" for char in text)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    args.json = getattr(args, "json", True) or not sys.stdout.isatty()
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # clean up as after Ctrl-C
    code, result = 2, {}
    try:
        code, result = args.handler(args)
    except KeyboardInterrupt:
        result = {"error": "interrupted"}
    except OSError as error:
        result = {"error": f"{error.filename}: {error.strerror}" if error.filename else str(error)}
    except Exception as error:  # git, docker, ssh-keygen and the model client each fail in their own way
        result = {"error": str(error)}
    print(json.dumps(result, indent=1) if args.json else _summary(result))
    return code
