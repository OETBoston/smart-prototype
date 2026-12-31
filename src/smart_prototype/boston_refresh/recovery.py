"""Traceable primary JPEGs from archived MPOs; frozen originals stay untouched."""

import hashlib
import io
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image, ImageOps
from PIL import __version__ as pillow_version

from .archive import put_photo, read_photo
from .artifacts import digest, now, read_json, seal, verify, write_json
from .config import RefreshConfig

VERSION = "mpo-primary-jpeg-v1"


def primary_jpeg(data: bytes) -> tuple[bytes, dict] | None:
    """Use the MPO primary picture, not auxiliary gain maps or invented pixels."""
    try:
        with Image.open(io.BytesIO(data)) as original:
            if original.format != "MPO":
                return None
            original.seek(0)
            picture = ImageOps.exif_transpose(original).convert("RGB")
            metadata = {
                "source_format": original.format,
                "source_frames": original.n_frames,
                "selected_frame": 0,
                "width": picture.width,
                "height": picture.height,
                "pillow_version": pillow_version,
                "conversion": VERSION,
                "jpeg_quality": 95,
                "jpeg_subsampling": 0,
            }
            buffer = io.BytesIO()
            picture.save(buffer, format="JPEG", quality=95, subsampling=0)
            return buffer.getvalue(), metadata
    except (ValueError, OSError):
        return None


def recovered_inputs(config: RefreshConfig) -> list[dict]:
    if not config.recover_images:
        return []
    folder = config.run_directory / "image_recovery"
    manifest = verify(folder)
    for source, expected in manifest["source_manifests"].items():
        if digest(config.run_directory / source / "manifest.json") != expected:
            raise ValueError("Recovery references a different frozen source")
    return read_json(folder / "attachments.json")


def recover_images(config: RefreshConfig) -> dict:
    if not config.recover_images:
        return {"enabled": False}
    folder = config.run_directory / "image_recovery"
    if (folder / "manifest.json").exists():
        recovered_inputs(config)
        return read_json(folder / "manifest.json")
    originals = []
    source_manifests = {}
    for source in ("cartegraph", "survey"):
        source_folder = config.run_directory / source
        manifest = read_json(source_folder / "manifest.json")
        if (
            digest(source_folder / "attachments.json")
            != manifest["sha256"]["attachments.json"]
        ):
            raise ValueError("Frozen attachment list changed")
        source_manifests[source] = digest(source_folder / "manifest.json")
        originals.extend(
            {**a, "folder": source}
            for a in read_json(source_folder / "attachments.json")
            if a["status"] == "unsupported_image"
        )

    def recover(original: dict) -> dict:
        key = hashlib.sha256(
            (original["observation_id"] + ":" + original["attachment_id"]).encode()
        ).hexdigest()
        checkpoint = folder / "records" / f"{key}.json"
        if checkpoint.exists():
            result = read_json(checkpoint)
            if result["original"]["sha256"] != original["sha256"]:
                raise ValueError("Recovery checkpoint source changed")
            return result
        result = {
            "original": original,
            "status": "excluded",
            "reason": "unsupported_nonimage_document_or_video",
        }
        suffix = Path(original.get("uri", "")).suffix.lower()
        if suffix in {"", ".jpg", ".jpeg", ".heic", ".heif", ".png", ".webp", ".mpo"}:
            data = read_photo(original, config.run_directory / original["folder"])
            converted = primary_jpeg(data)
            result["reason"] = "not_a_decodable_mpo_primary_image"
            if converted is not None:
                jpeg, metadata = converted
                derivative = put_photo(jpeg, folder, config.archive_prefix)
                result.update(
                    status="recovered",
                    reason="verified_primary_image",
                    derivative={
                        **derivative,
                        **metadata,
                        "status": "downloaded",
                        "mime_type": "image/jpeg",
                        "attachment_id": original["attachment_id"] + ":" + VERSION,
                        "observation_id": original["observation_id"],
                        "folder": "image_recovery",
                        "uri": original.get("uri"),
                        "original_sha256": original["sha256"],
                        "original_attachment_id": original["attachment_id"],
                        "original_archive_uri": original.get("archive_uri"),
                        "original_archive_generation": original.get(
                            "archive_generation"
                        ),
                    },
                )
        write_json(checkpoint, result)
        return result

    results = []
    with ThreadPoolExecutor(max_workers=min(config.concurrency, 4)) as pool:
        for offset in range(0, len(originals), 32):
            results.extend(pool.map(recover, originals[offset : offset + 32]))
            write_json(
                folder / "progress.json",
                {
                    "at": now(),
                    "processed": len(results),
                    "selected": len(originals),
                    "statuses": dict(Counter(r["status"] for r in results)),
                },
                immutable=False,
            )
    attachments = [r["derivative"] for r in results if r["status"] == "recovered"]
    write_json(folder / "attachments.json", attachments)
    write_json(folder / "reconciliation.json", results)
    return seal(
        folder,
        {
            "version": VERSION,
            "captured_at": now(),
            "source_manifests": source_manifests,
            "original_exceptions": len(originals),
            "recovered": len(attachments),
            "excluded": len(results) - len(attachments),
        },
    )
