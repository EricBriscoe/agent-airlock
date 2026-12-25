"""An append-only record of every run. Each line names the line before it and is signed with the runner's SSH key."""

import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

NAMESPACE = "airlock"  # an SSH signature is only valid for the purpose it was made for


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _digest(line: str) -> str:
    return hashlib.sha256(line.encode()).hexdigest()


def append(path: Path, record: dict[str, Any], key: Path) -> dict[str, Any]:
    """Sign `record` with the private key at `key` and add it to the end of the ledger."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = path.read_text().splitlines() if path.exists() else []
    entry = {"prev": _digest(lines[-1]) if lines else "", "record": record}
    signed = subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", NAMESPACE], input=_canonical(entry),
                            capture_output=True, text=True)
    if signed.returncode:
        raise RuntimeError(f"could not sign with {key}: {signed.stderr.strip()}")
    with path.open("a") as file:
        file.write(_canonical(entry | {"signature": signed.stdout}) + "\n")
    return record


def read(path: Path) -> list[dict[str, Any]]:
    """Every record as written, with nothing checked: for summaries, not for trust."""
    return [json.loads(line)["record"] for line in path.read_text().splitlines()]


def verify(path: Path, signer: Path) -> list[dict[str, Any]]:
    """Every record, once each line is shown to follow the one before it and to be signed by the public key at `signer`."""
    records, prev = [], ""
    with tempfile.TemporaryDirectory() as scratch:
        allowed, signature = Path(scratch, "allowed"), Path(scratch, "signature")
        allowed.write_text(f"runner {signer.read_text()}")
        for number, line in enumerate(path.read_text().splitlines(), 1):
            try:
                entry = json.loads(line)
                signature.write_text(entry.pop("signature"))
                follows = entry["prev"] == prev
            except (ValueError, KeyError, TypeError, AttributeError):
                raise ValueError(f"line {number}: not a ledger entry") from None
            if not follows:
                raise ValueError(f"line {number}: does not follow the line before it")
            check = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", "runner", "-n", NAMESPACE,
                                    "-s", str(signature)], input=_canonical(entry), capture_output=True, text=True)
            if check.returncode:
                raise ValueError(f"line {number}: the signature does not match")
            records.append(entry["record"])
            prev = _digest(line)
    return records
