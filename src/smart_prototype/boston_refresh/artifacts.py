"""Immutable evidence and resumable stage outputs."""

import hashlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


def now() -> str:
    return datetime.now(UTC).isoformat()


def read_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value: object, *, immutable: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(value, indent=2, default=str, allow_nan=False) + "\n"
    if immutable:
        if path.exists():
            if path.read_text(encoding="utf-8") != encoded:
                raise ValueError(f"Refusing to replace frozen evidence: {path.name}")
            return
        with path.open("x", encoding="utf-8") as handle:
            handle.write(encoded)
    else:
        temp = path.with_name(f".{uuid4().hex[:12]}.tmp")
        temp.write_text(encoded, encoding="utf-8")
        try:
            for attempt in range(6):
                try:
                    temp.replace(path)
                    break
                except PermissionError:
                    # Windows indexers/readers can briefly hold a status file.
                    # Keep the old complete file until atomic replacement works.
                    if attempt == 5:
                        raise
                    time.sleep(0.02 * 2**attempt)
        finally:
            temp.unlink(missing_ok=True)


def seal(directory: Path, metadata: dict) -> dict:
    manifest = {
        **metadata,
        "sha256": {
            p.relative_to(directory).as_posix(): digest(p)
            for p in sorted(directory.rglob("*"))
            if p.is_file() and p.name != "manifest.json"
        },
    }
    write_json(directory / "manifest.json", manifest)
    return manifest


def verify(directory: Path) -> dict:
    manifest = read_json(directory / "manifest.json")
    for relative, expected in manifest["sha256"].items():
        path = (directory / relative).resolve()
        if not path.is_relative_to(directory.resolve()) or digest(path) != expected:
            raise ValueError(f"Frozen evidence changed: {relative}")
    return manifest
