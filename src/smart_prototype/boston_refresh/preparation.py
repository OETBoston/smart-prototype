"""Progress and provenance for resumable local preparation (no model calls)."""

from pathlib import Path

from .artifacts import digest, now, read_json, write_json
from .config import RefreshConfig
from .sources import ROOT


def progress(config: RefreshConfig, stage: str, **details: object) -> None:
    report = {"stage": stage, "updated_at": now(), **details}
    write_json(
        config.run_directory / "preparation_progress.json", report, immutable=False
    )
    print(f"{report['updated_at']} preparation: {stage}", flush=True)


def fingerprint(config: RefreshConfig) -> dict:
    """Bind the expensive candidate build to its inputs and producing code.

    Validation is deliberately separate: a corrected gate can recheck the same
    sealed candidate without repeating segmentation or policy propagation.
    """
    folder = config.run_directory
    paths = [folder / "boundary.geojson", folder / "selected_reading.json"]
    paths += [
        folder / name / "manifest.json" for name in ("support", "survey", "cartegraph")
    ]
    if config.recover_images:
        paths.append(folder / "image_recovery/manifest.json")
    selected = read_json(folder / "selected_reading.json")
    paths.append(folder / "readings" / selected["contract_id"] / "manifest.json")
    matches = folder / "sign_matches.json"
    if matches.exists():
        paths.append(matches)
    code = {
        path
        for pattern in (
            "src/smart_prototype/boston_refresh/*.py",
            "packages/sign-reader/src/sign_reader/evidence.py",
            "packages/curb-utils/src/curb_utils/policy_composition.py",
            "packages/curb-utils/src/curb_utils/curb_cuts.py",
            "packages/curb-segmenter/src/curb_segmenter/*.py",
            "packages/curb-segmenter/src/curb_segmenter/config.yaml",
            "packages/policy-applier/src/policy_applier/**/*.py",
        )
        for path in ROOT.glob(pattern)
        if path != Path(__file__).with_name("validation.py")
    }
    return {
        "config": config.model_dump(mode="json"),
        "inputs": {p.relative_to(folder).as_posix(): digest(p) for p in paths},
        "implementation": {
            p.relative_to(ROOT).as_posix(): digest(p) for p in sorted(code)
        },
    }
