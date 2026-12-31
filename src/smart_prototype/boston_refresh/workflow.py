"""One resumable isolated Boston workflow, with a process lock and visible status."""

import asyncio
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager

from .artifacts import now, read_json, write_json
from .config import RefreshConfig
from .database import freeze_support
from .quality_gate import check_quality
from .recovery import recover_images
from .review import check_database, export_review, load_review
from .runner import prepare, read_sources
from .sources import freeze_cartegraph, freeze_survey, initialize


@contextmanager
def run_lock(config: RefreshConfig) -> Iterator[None]:
    path = config.run_directory / "workflow.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.write(b"0")
        handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def run_all(config: RefreshConfig) -> dict:
    initialize(config)
    state = {"run_id": config.run_id, "pid": os.getpid(), "started_at": now()}
    with run_lock(config):
        (config.run_directory / "stop_requested.json").unlink(missing_ok=True)
        stages = [
            ("support", freeze_support),
            ("survey", freeze_survey),
            ("cartegraph", freeze_cartegraph),
            ("image_recovery", recover_images),
            ("read", lambda c: asyncio.run(read_sources(c))),
            ("prepare", prepare),
            ("review", export_review),
            (
                "quality_gate",
                lambda c: (
                    check_quality(c) if c.quality_gate_required else {"required": False}
                ),
            ),
            ("database_preflight", check_database),
            ("load", load_review),
        ]
        if (config.run_directory / "load_report.json").exists():
            return read_json(config.run_directory / "load_report.json")
        for stage, function in stages:
            state.update(stage=stage, status="running", updated_at=now())
            write_json(
                config.run_directory / "workflow_status.json", state, immutable=False
            )
            print(f"{now()} starting {stage}", flush=True)
            try:
                result = function(config)
                if stage == "read" and not result["complete"]:
                    state.update(
                        status="needs_resume", reading_report=result["contract_id"]
                    )
                    break
            except Exception as exc:
                detail = re.sub(
                    r"(?i)(token|key|signature)=([^&\s]+)", r"\1=[redacted]", str(exc)
                )
                state.update(
                    status="failed", error=type(exc).__name__, detail=detail[:500]
                )
                break
        else:
            state.update(
                status="review_schema_loaded",
                http_api_verified=False,
                frontend_verified=False,
            )
        state["updated_at"] = now()
        write_json(
            config.run_directory / "workflow_status.json", state, immutable=False
        )
    return state


def status(config: RefreshConfig) -> dict:
    result = {}
    for name in (
        "workflow_status",
        "preparation_progress",
        "load_report",
        "database_preflight",
    ):
        path = config.run_directory / f"{name}.json"
        if path.exists():
            result[name] = read_json(path)
    progress = config.run_directory / "cartegraph/progress.json"
    if progress.exists():
        result["capture_progress"] = read_json(progress)
    recovery = config.run_directory / "image_recovery/progress.json"
    if recovery.exists():
        result["image_recovery"] = read_json(recovery)
    gate = config.run_directory / "quality_gate.json"
    if gate.exists():
        result["quality_gate"] = read_json(gate)
    for path in (config.run_directory / "readings").glob("*/progress.json"):
        result.setdefault("reading_progress", {})[path.parent.name] = read_json(path)
    return result
