"""One command in one throwaway container."""

import os
import subprocess
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Run:
    exit: int | None  # None when the time limit ended it
    output: str       # standard output and error, in the order they were written
    seconds: float


def argv(name: str, image: str, command: str, workdir: Path, env: Sequence[str], network: str) -> list[str]:
    """The `docker run` line: no capabilities, a read-only root, and `workdir` as the only writable path that lasts."""
    return [
        "docker", "run", "--rm", "--name", name, "--network", network,
        "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "512", "--memory", "2g", "--cpus", "2",
        "--user", f"{os.getuid()}:{os.getgid()}", "--env", "HOME=/tmp",
        # Variables are passed by name, so their values never appear in a process listing.
        *(part for variable in env for part in ("--env", variable)),
        "--volume", f"{workdir}:/work", "--workdir", "/work", image, "sh", "-c", command,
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
    try:
        done = subprocess.run(argv(name, image, command, workdir, list(env), network), stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace", env=os.environ | env,
                              timeout=timeout)
    except subprocess.TimeoutExpired as expired:
        return Run(None, (expired.stdout or b"").decode(errors="replace"), time.monotonic() - started)
    finally:  # ending the client, on a time limit or Ctrl-C, leaves the container running
        subprocess.run(["docker", "kill", name], capture_output=True)
    if done.returncode == 125:  # docker itself failed, which says nothing about the command
        raise RuntimeError(done.stdout.strip())
    return Run(done.returncode, done.stdout, time.monotonic() - started)
