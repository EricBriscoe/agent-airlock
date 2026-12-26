"""A signed record of every verdict. Each line names the line before it and is signed with the runner's SSH key."""

import fcntl
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

NAMESPACE = "airlock"  # an SSH signature is only valid for the purpose it was made for


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _lines(path: Path) -> list[str]:
    lines = path.read_text().splitlines() if path.exists() else []
    if not lines:
        raise ValueError("no runs recorded yet")
    return lines


def sign(text: str, key: Path) -> str:
    done = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", NAMESPACE], input=text,
                          capture_output=True, text=True, start_new_session=True)  # so it cannot ask at the terminal
    if done.returncode:
        raise RuntimeError(f"could not sign with {key}. If it has a passphrase, run ssh-add {key} first. "
                           f"ssh-keygen said: {done.stderr.strip()}")
    return done.stdout


def append(path: Path, record: dict[str, Any], key: Path) -> None:
    """Sign `record` with the private key at `key` and add it to the end of the ledger."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)  # another run may be ending too
        lines = path.read_text().splitlines()
        entry = {"prev": sha256(lines[-1]) if lines else "", "record": record}
        file.write(_canonical(entry | {"signature": sign(_canonical(entry), key)}) + "\n")


def read(path: Path) -> list[dict[str, Any]]:
    """Every record as written, with nothing checked: for summaries, not for trust."""
    return [json.loads(line)["record"] for line in _lines(path)]


def verify(path: Path, signer: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Every record, once each line is shown to follow the one before it and to be signed by a public key in the file `signer`.

    Also returns the hash of each line, which covers every line before it. A ledger whose newest lines were removed is
    still valid, so only a hash kept from before, and now missing, shows that they are gone.
    """
    records, hashes = [], [""]
    with tempfile.TemporaryDirectory() as scratch:
        allowed, signature = Path(scratch, "allowed"), Path(scratch, "signature")
        allowed.write_text("".join(f"runner {key}\n" for key in signer.read_text().splitlines()))
        for number, line in enumerate(_lines(path), 1):
            try:
                entry = json.loads(line)
                if _canonical(entry) != line:
                    raise ValueError
                signature.write_text(entry.pop("signature"))
                follows = entry["prev"] == hashes[-1]
            except (ValueError, KeyError, TypeError, AttributeError):
                raise ValueError(f"line {number}: not a ledger entry") from None
            if not follows:
                raise ValueError(f"line {number}: does not follow the line before it")
            check = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", "runner", "-n", NAMESPACE,
                                    "-s", str(signature)], input=_canonical(entry), capture_output=True, text=True)
            if check.returncode:
                raise ValueError(f"line {number}: changed, or signed with a key that is not in {signer}. "
                             "After changing keys, give --signer a file of all your public keys")
            records.append(entry["record"])
            hashes.append(sha256(line))
    return records, hashes[1:]
