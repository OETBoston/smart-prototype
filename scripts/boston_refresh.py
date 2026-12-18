"""Run one explicit stage of the isolated Boston citywide refresh."""

import argparse
import asyncio
import json
from pathlib import Path

from dotenv import load_dotenv

from smart_prototype.boston_refresh.config import load_config
from smart_prototype.boston_refresh.database import audit_support, freeze_support
from smart_prototype.boston_refresh.runner import prepare, read_sources
from smart_prototype.boston_refresh.sources import freeze_cartegraph, freeze_survey


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "stage",
        choices=[
            "audit",
            "support",
            "survey",
            "cartegraph",
            "read",
            "prepare",
            "review",
            "load",
            "check-database",
            "all",
            "status",
            "evaluate",
            "recover-images",
            "check-quality",
            "stop",
        ],
    )
    parser.add_argument(
        "--config", type=Path, default=Path("configs/boston/refresh.yaml")
    )
    parser.add_argument("--limit", type=int)
    parser.add_argument("--evaluate-rejected", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    config = load_config(args.config)
    functions = {
        "audit": audit_support,
        "support": freeze_support,
        "survey": freeze_survey,
        "cartegraph": freeze_cartegraph,
        "prepare": prepare,
    }
    if args.stage == "stop":
        from smart_prototype.boston_refresh.artifacts import now, write_json

        result = {
            "requested_at": now(),
            "action": "finish in-flight readings and checkpoint",
        }
        write_json(
            config.run_directory / "stop_requested.json", result, immutable=False
        )
    elif args.stage == "recover-images":
        from smart_prototype.boston_refresh.recovery import recover_images

        result = recover_images(config)
    elif args.stage == "check-quality":
        from smart_prototype.boston_refresh.quality_gate import check_quality

        result = check_quality(config)
    elif args.stage == "evaluate":
        from smart_prototype.boston_refresh.evaluation import evaluate

        result = asyncio.run(evaluate(config))
    elif args.stage in {"all", "status"}:
        from smart_prototype.boston_refresh.workflow import run_all, status

        result = run_all(config) if args.stage == "all" else status(config)
    elif args.stage == "check-database":
        from smart_prototype.boston_refresh.review import check_database

        result = check_database(config)
    elif args.stage == "read":
        result = asyncio.run(
            read_sources(config, args.limit, evaluate_rejected=args.evaluate_rejected)
        )
    elif args.stage in {"review", "load"}:
        from smart_prototype.boston_refresh.review import export_review, load_review

        result = (
            export_review(config)
            if args.stage == "review"
            else load_review(config, dry_run=args.dry_run)
        )
    else:
        result = functions[args.stage](config)
    print(
        json.dumps(
            {k: v for k, v in result.items() if k != "sha256"}, indent=2, default=str
        )
    )


if __name__ == "__main__":
    main()
