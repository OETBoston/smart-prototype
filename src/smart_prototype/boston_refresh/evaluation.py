"""Measure screening, activity recognition, hours and arrows separately."""

import asyncio
import hashlib
from pathlib import Path

from curb_utils.ai_client import init_gemini_client
from sign_reader.evidence import Screening, assess_image

from .artifacts import now, read_json, write_json
from .budget import ModelBudget
from .config import RefreshConfig
from .reconcile import merge_fields
from .sources import ROOT


def compare(result: dict, expected: dict) -> dict:
    fields = []
    for face in (result.get("reading") or {}).get("result", {}).get("signs", []):
        if face["role"] != "main" or face["source_location"] != "same_pole":
            continue
        for regulation in face["regulations"]:
            merged, _ = merge_fields(
                [
                    {
                        "evidence_id": face["face_label"],
                        "whole_face_visible": face["whole_face_visible"],
                        "fields": regulation["fields"],
                    }
                ]
            )
            fields.append({name: field["value"] for name, field in merged.items()})
    expected_activity = {
        r["activity"] for sign in expected["signs"] for r in sign["policy"]["rules"]
    }
    expected_hours = {
        (span.get("time_of_day_start", "00:00"), span.get("time_of_day_end", "00:00"))
        for sign in expected["signs"]
        for span in sign["policy"].get("time_spans", [{}])
    }
    return {
        "screen_false_reject": not Screening.model_validate(
            result["screening"]["result"]
        ).should_read,
        "activity_match": {f.get("activity") for f in fields} == expected_activity,
        "hours_match": {
            (f.get("time_of_day_start"), f.get("time_of_day_end")) for f in fields
        }
        == expected_hours,
        "arrows_match": {f.get("arrow") for f in fields}
        == {s["arrow"] for s in expected["signs"]},
        "reading_error": result.get("reading_error"),
    }


async def evaluate(config: RefreshConfig, labels: Path | None = None) -> dict:
    if config.model_budget_usd is None:
        raise ValueError("Evaluation calls require an approved model budget")
    labels = labels or ROOT / "tests/sign_reader/test_data"
    budget = ModelBudget(
        config.run_directory / "model_budget.sqlite", config.model_budget_usd
    )
    semaphore = asyncio.Semaphore(min(4, config.concurrency))
    rows = []
    with init_gemini_client() as client:

        async def one(path: Path) -> None:
            async with semaphore:
                expected = read_json(path.with_suffix(".json"))
                data = path.read_bytes()
                result = await assess_image(
                    client,
                    data,
                    "image/jpeg",
                    screen_options=config.screen_model,
                    reader_options=config.reader_model,
                    cache_dir=ROOT / "output/boston_image_cache",
                    max_retries=1,
                    evaluate_rejected=True,
                    accounting=budget,
                )
                rows.append(
                    {
                        "image": path.name,
                        "sha256": hashlib.sha256(data).hexdigest(),
                        **compare(result, expected),
                    }
                )

        await asyncio.gather(
            *(
                one(path)
                for path in sorted(labels.glob("*.jpg"))
                if path.with_suffix(".json").exists()
            )
        )
    report = {
        "evaluated_at": now(),
        "label_source": str(labels),
        "images": len(rows),
        "scope": "Photo-level regression labels from the evaluation directory",
        "metrics": {
            key: sum(bool(row[key]) for row in rows)
            for key in (
                "screen_false_reject",
                "activity_match",
                "hours_match",
                "arrows_match",
            )
        },
        "rows": sorted(rows, key=lambda row: row["image"]),
        "budget": budget.summary(),
        "limitation": (
            "Activity and hour sets do not establish per-face assignment "
            "or complete policy accuracy."
        ),
    }
    write_json(config.run_directory / "evaluation.json", report, immutable=False)
    return report
