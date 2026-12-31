"""Block review loading unless tested conversion and complete evidence reconcile."""

from collections import Counter
from pathlib import Path

from .artifacts import digest, now, read_json, verify, write_json
from .config import RefreshConfig
from .reconcile import reconcile_readings
from .sources import ROOT


def implementation_hashes() -> dict:
    paths = list(Path(__file__).parent.glob("*.py"))
    paths += [ROOT / "packages/sign-reader/src/sign_reader/evidence.py"]
    return {
        str(p.relative_to(ROOT)).replace("\\", "/"): digest(p) for p in sorted(paths)
    }


def validate_candidates(
    readings: list[dict], candidates: list[dict], matches: dict
) -> dict:
    expected, _ = reconcile_readings(readings, matches)
    lookup = {c["candidate_id"]: c for c in expected}
    if len({c["candidate_id"] for c in candidates}) != len(candidates) or set(
        lookup
    ) != {c["candidate_id"] for c in candidates}:
        raise ValueError("Candidate identities do not reconcile to image evidence")
    for candidate in candidates:
        reference = lookup[candidate["candidate_id"]]
        # Preparation may withhold a valid interpretation with no known location.
        if candidate["exceptions"] == ["unresolved_source_location"]:
            reference = {
                **reference,
                "status": "partial",
                "policy": None,
                "exceptions": candidate["exceptions"],
            }
        if candidate != reference:
            raise ValueError(
                "Prepared candidate differs from the tested evidence conversion"
            )
        if candidate["status"] != "ready" and not candidate["exceptions"]:
            raise ValueError("Omitted candidate has no explicit reason")
    return {
        "candidates": len(candidates),
        "statuses": dict(Counter(c["status"] for c in candidates)),
        "exception_reasons": dict(
            Counter(e for c in candidates for e in c["exceptions"])
        ),
        "normalization_actions": sum(len(c["normalization_audit"]) for c in candidates),
    }


def check_quality(config: RefreshConfig) -> dict:
    from .runner import inputs

    folder = config.run_directory
    validation = read_json(folder / "update_validation.json")
    implementation = implementation_hashes()
    if (
        not validation.get("passed")
        or validation["implementation_sha256"] != implementation
    ):
        raise ValueError(
            "Current implementation lacks a matching passing validation record"
        )
    prepared = verify(folder / "prepared")
    review = verify(folder / "review")
    prepared_hash = digest(folder / "prepared/manifest.json")
    if review["prepared_manifest_sha256"] != prepared_hash:
        raise ValueError("Review export does not match prepared evidence")
    reading_folder = folder / "readings" / prepared["reading_contract"]
    if not verify(reading_folder).get("complete"):
        raise ValueError("Reading pass is incomplete")
    _, attachments = inputs(config)
    expected_images = {
        (a["observation_id"], a["attachment_id"], a["sha256"])
        for a in attachments
        if a["status"] == "downloaded"
    }
    readings = read_json(folder / "prepared/readings.json")
    actual_images = {
        (a["observation_id"], a["attachment_id"], a["sha256"]) for a in readings
    }
    if actual_images != expected_images or len(actual_images) != len(readings):
        raise ValueError("Prepared readings omit or duplicate selected images")
    candidates = read_json(folder / "prepared/candidates.json")
    match_path = folder / "sign_matches.json"
    summary = validate_candidates(
        readings, candidates, read_json(match_path) if match_path.exists() else {}
    )
    report = {
        "passed": True,
        "checked_at": now(),
        "prepared_manifest_sha256": prepared_hash,
        "review_manifest_sha256": digest(folder / "review/manifest.json"),
        "implementation_sha256": implementation,
        "validation_sha256": digest(folder / "update_validation.json"),
        "images_reconciled": len(readings),
        "reading_exceptions": sum(bool(r.get("reading_error")) for r in readings),
        "recovery_manifest_sha256": digest(folder / "image_recovery/manifest.json")
        if config.recover_images
        else None,
        **summary,
    }
    write_json(folder / "quality_gate.json", report, immutable=False)
    return report


def require_quality(config: RefreshConfig) -> None:
    if not config.quality_gate_required:
        return
    folder = config.run_directory
    report = read_json(folder / "quality_gate.json")
    if (
        not report.get("passed")
        or report["implementation_sha256"] != implementation_hashes()
    ):
        raise ValueError("Missing or stale quality gate")
    for key, relative in (
        ("prepared_manifest_sha256", "prepared/manifest.json"),
        ("review_manifest_sha256", "review/manifest.json"),
        ("validation_sha256", "update_validation.json"),
    ):
        if report[key] != digest(folder / relative):
            raise ValueError("Artifact changed after the quality gate")
    if config.recover_images and report["recovery_manifest_sha256"] != digest(
        folder / "image_recovery/manifest.json"
    ):
        raise ValueError("Recovered images changed after the quality gate")
