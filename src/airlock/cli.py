"""The `airlock` command. It prints JSON, except that `airlock run` at a terminal prints plain lines."""

import argparse
import json
import signal
import sys
import time
from collections import Counter
from pathlib import Path
from statistics import median
from textwrap import indent, shorten
from typing import Any

from . import evals, ledger, pipeline, repo

Result = tuple[int, dict[str, Any]]  # exit code and what to print


def _root() -> Path:
    return Path(repo.git(Path(), "rev-parse", "--show-toplevel").strip())


def _key(root: Path) -> Path:
    """The key file git signs commits with, or else ~/.ssh/id_ed25519. The private half may be only in ssh-agent."""
    key = repo.setting(root, "--type=path", "--get", "user.signingkey")
    if repo.setting(root, "--get", "gpg.format") != "ssh" or not key or key.startswith(("ssh-", "key::")):
        key = str(Path.home() / ".ssh" / "id_ed25519")  # not set, or set to the key itself
    path = root / key.removesuffix(".pub")
    if not Path(f"{path}.pub").is_file():
        raise ValueError(f"no SSH key at {path}.pub: make a pair with ssh-keygen -t ed25519 -f {path}, "
                         f"or this half of an existing one with ssh-keygen -y -f {path} > {path}.pub")
    return path


def _reviewer() -> pipeline.Reviewer:
    from . import review  # slow to import, and most commands do without it
    return review.claude()


class _Screen:
    """Shows a person each stage while it runs and then how it ended."""

    stage = ""

    def begin(self, stage: str) -> None:
        self.end("\033[32m✓\033[0m")
        self.stage, self.started = stage, time.monotonic()
        print(f"  {stage}", end="", flush=True)

    def end(self, mark: str) -> None:
        if self.stage:  # nothing has begun when the result is printed as JSON
            print(f"\r{mark} {self.stage:<8}{time.monotonic() - self.started:.1f}s")


def _run(args: argparse.Namespace) -> Result:
    root, screen = _root(), _Screen()
    # Only this clone's own settings count: a file in the repository, or a global setting, could hand your
    # credentials to the code of any repository you happen to run.
    network = repo.setting(root, "--local", "--get", "airlock.network") or "none"
    secrets = repo.setting(root, "--local", "--get-all", "airlock.secret").splitlines()
    try:
        record, output = pipeline.run(
            root, Path(args.task).read_text(), args.agent, key=_key(root), network=network, secrets=secrets,
            reviewer=_reviewer() if args.review else None,
            begin=screen.begin if args.terminal else lambda stage: None)
    except BaseException:
        screen.end(" ")  # neither a tick nor a cross: the stage gave no verdict
        raise
    accepted = record["verdict"] == "accepted"
    screen.end("\033[32m✓\033[0m" if accepted else "\033[31m✗\033[0m")
    return int(not accepted), record | {"output": output} if args.terminal else record


def _verify(args: argparse.Namespace) -> Result:
    root = _root()
    signer = Path(f"{_key(root)}.pub" if args.signer is None else args.signer)
    records, hashes = ledger.verify(pipeline.ledger_path(root), signer)
    if args.latest is not None and args.latest not in hashes:
        raise ValueError("no line has that hash")
    result = {"records": len(records), "latest": hashes[-1]}
    if args.commit is None:
        return 0, result
    tree = repo.git(root, "rev-parse", "--verify", f"{args.commit}^{{tree}}", failure=f"no such commit: {args.commit}").strip()
    found = next((record["id"] for record in records if record["verdict"] == "accepted" and record["tree"] == tree), None)
    return int(found is None), result | {"accepted": found}


def _stats(args: argparse.Namespace) -> Result:
    records = ledger.read(pipeline.ledger_path(_root()))
    stopped = Counter(record["stage"] for record in records if record["verdict"] == "rejected")
    seconds = {stage: [record[stage]["seconds"] for record in records if stage in record]
               for stage in ("agent", "tests", "review")}
    return 0, {
        "runs": len(records),
        "accepted": len(records) - stopped.total(),
        "stopped_at": stopped,
        "median_seconds": {stage: round(median(values), 2) for stage, values in seconds.items() if values},
    }


def _eval(args: argparse.Namespace) -> Result:
    report = evals.run(_reviewer())
    return int(report["passed"] != report["cases"]), report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="airlock", description="Run coding agents in containers and gate what they change.")
    parser.set_defaults(terminal=False)
    commands = parser.add_subparsers(required=True)

    run = commands.add_parser("run", help="run an agent on one task and judge what it changed")
    run.set_defaults(handler=_run, terminal=sys.stdout.isatty())
    run.add_argument("task", help="file holding the task; the agent reads it from $AIRLOCK_TASK")
    run.add_argument("--agent", help="command that makes the change, instead of `agent` in airlock.toml")
    run.add_argument("--review", action="store_true", help="have Claude review a change that passes its tests")

    verify = commands.add_parser("verify", help="check that the ledger's lines are signed and in order")
    verify.set_defaults(handler=_verify)
    verify.add_argument("--signer", help="file of SSH public keys the records may be signed with; default is yours")
    verify.add_argument("--latest", metavar="HASH", help="fail unless the line with this hash, `latest` in an earlier check, is still there")
    verify.add_argument("--commit", help="also fail unless exactly this commit's contents were accepted")

    stats = commands.add_parser("stats", help="count where runs stopped and how long each stage took")
    stats.set_defaults(handler=_stats)

    evaluate = commands.add_parser("eval", help="score the reviewer on planted defects and sound changes")
    evaluate.set_defaults(handler=_eval)
    return parser


def _summary(result: dict[str, Any]) -> str:
    def line(text: str) -> str:  # one line, so that the name of a file cannot add its own verdict
        return shorten(text, 20_000, placeholder=" [cut]")

    if "error" in result:
        text = f"airlock failed: {result['error']}"
    else:
        text = "".join(f"\nNote: {line(finding['path'] + ': ' + finding['summary'])}\n"
                       for finding in result.get("review", {}).get("findings", []) if finding["severity"] == "note")
        if result["verdict"] == "accepted":
            text += f"\nAccepted. To merge it:\n\n  git merge refs/airlock/{result['id']}"
        else:
            text += f"\nRejected: {line(result['reason'])}\n\n{indent(result['output'][-2000:], '  ')}".rstrip()
    # The agent may have chosen these words, so they must not be able to steer the terminal.
    return "".join(char if char.isprintable() or char in "\n\t" else "?" for char in text)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    for stop in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(stop) is signal.SIG_DFL:  # nohup ignores one of them
            signal.signal(stop, signal.default_int_handler)  # clean up as after Ctrl-C
    code = 2
    try:
        code, result = args.handler(args)
    except KeyboardInterrupt:
        result = {"error": "interrupted"}
    except OSError as error:
        result = {"error": f"{error.filename}: {error.strerror}" if error.filename else str(error)}
    except Exception as error:  # git, docker, ssh-keygen and the model client each fail in their own way
        result = {"error": str(error)}
    print(_summary(result) if args.terminal else json.dumps(result, indent=1))
    return code
