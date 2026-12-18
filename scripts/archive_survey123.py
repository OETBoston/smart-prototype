"""Capture all Boston Survey123 records and attachments and verify their GCS copy."""

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv

from smart_prototype.survey_archive import (
    DESTINATION,
    SERVICE_URL,
    Publisher,
    Source,
    capture,
    inventory,
    local_lock,
    source_signature,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service-url", default=SERVICE_URL)
    parser.add_argument("--destination", default=DESTINATION)
    parser.add_argument(
        "--local-dir", type=Path, default=Path("output/survey123_archive")
    )
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--capture-only", action="store_true")
    parser.add_argument("--publish-captured", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.workers <= 32:
        parser.error("--workers must be between 1 and 32")
    if args.capture_only and args.publish_captured:
        parser.error("--capture-only and --publish-captured are mutually exclusive")
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    source = Source(args.service_url)
    destination = args.destination.rstrip("/")
    args.local_dir.mkdir(parents=True, exist_ok=True)
    with local_lock(args.local_dir / ".archive.lock"):
        if args.publish_captured:
            manifest = json.loads(
                (args.local_dir / "capture_manifest.json").read_text(encoding="utf-8")
            )
            if (
                manifest["service_url"] != source.service_url
                or source_signature(inventory(source)) != manifest["source_signature"]
            ):
                raise RuntimeError("Source changed since capture; run a fresh capture")
        else:
            manifest = capture(source, args.local_dir, destination, args.workers)
        if not args.capture_only:
            manifest = Publisher(destination).publish(
                args.local_dir, manifest, args.workers
            )
        print(
            json.dumps(
                {
                    key: manifest[key]
                    for key in (
                        "status",
                        "destination",
                        "layers",
                        "attachment_count",
                        "attachment_bytes",
                        "exception_counts",
                    )
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
