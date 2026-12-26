"""One command in one throwaway container."""

import os
import signal
import subprocess
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Run:
    exit: int | None  # None when the time limit ended it
    output: str       # the end of its standard output and error
    seconds: float


def argv(name: str, image: str, command: str, workdir: Path, env: Sequence[str], network: str) -> list[str]:
    """The `docker run` line: no capabilities, a read-only root, and `workdir` as the only writable path that lasts."""
    return [
        "docker", "run", "--detach", "--name", name, "--network", network,
        "--log-driver", "local", "--log-opt", "max-size=1m", "--log-opt", "max-file=2",  # older output is dropped
        "--read-only", "--tmpfs", "/tmp:exec", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "512", "--memory", "2g", "--memory-swap", "2g", "--cpus", "2",
        "--user", f"{os.getuid()}:{os.getgid()}", "--env", "HOME=/tmp",
        # Variables are passed by name, so their values never appear in a process listing.
        *(part for variable in env for part in ("--env", variable)),
        "--volume", f"{workdir}:/work", "--workdir", "/work", "--entrypoint", "sh", image, "-c", command,
    ]


def image_id(image: str) -> str:
    """The image's content digest, so a record names exactly what ran. Pulls the image if it is not here."""
    inspect = ["docker", "image", "inspect", "--format", "{{.Id}}", image]
    if subprocess.run(inspect, capture_output=True).returncode:
        pull = subprocess.run(["docker", "pull", "--quiet", image], capture_output=True, text=True)
        if pull.returncode:
            raise RuntimeError(f"image {image}: {pull.stderr.strip()}")
    return subprocess.run(inspect, capture_output=True, text=True, check=True).stdout.strip()


def run(image: str, command: str, workdir: Path, *, timeout: float, env: Mapping[str, str] = {},
        network: str = "none") -> Run:
    """Run `command` with `workdir` mounted at /work. Without a named network the container has none."""
    name = f"airlock-{uuid.uuid4().hex[:12]}"
    started = time.monotonic()
    exit = None
    # Ctrl-C reaches the terminal's whole foreground group. These get their own session, so that it only reaches airlock,
    # which holds it back while the container starts: one that is only half made could not be removed.
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
    try:
        try:
            start = subprocess.run(argv(name, image, command, workdir, list(env), network), capture_output=True,
                                   text=True, env=os.environ | env, start_new_session=True)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        if start.returncode:
            raise RuntimeError(start.stderr.strip())
        try:
            exit = int(subprocess.run(["docker", "wait", name], capture_output=True, check=True, timeout=timeout,
                                      start_new_session=True).stdout)
        except subprocess.TimeoutExpired:
            pass
        seconds = time.monotonic() - started
        logs = subprocess.run(["docker", "logs", name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              errors="replace")
        return Run(exit, logs.stdout, seconds)
    finally:  # Popen, because subprocess.run() would kill this too on a second Ctrl-C, and the container would go on
        subprocess.Popen(["docker", "rm", "--force", "--volumes", name], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True).wait()
