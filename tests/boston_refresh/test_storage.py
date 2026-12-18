from pathlib import Path
from types import SimpleNamespace

import pytest
from curb_utils.ai_client import GeminiOptions

from smart_prototype.boston_refresh.archive import put_photo, read_photo
from smart_prototype.boston_refresh.artifacts import read_json, write_json
from smart_prototype.boston_refresh.budget import BudgetExceeded, ModelBudget


@pytest.mark.asyncio
async def test_budget_reserves_inflight_and_survives_resume(tmp_path: Path) -> None:
    budget = ModelBudget(tmp_path / "ledger.sqlite", 1.2, initial_cost=0)
    model = GeminiOptions(model="gemini-3.8-flash")
    ticket = await budget.reserve(model)
    with pytest.raises(BudgetExceeded):
        await budget.reserve(model)
    resumed = ModelBudget(tmp_path / "ledger.sqlite", 1.2, initial_cost=0)
    assert resumed.summary()["unknown_or_inflight_requests"] == 1
    await resumed.record(
        ticket,
        SimpleNamespace(
            model_dump=lambda **_: {
                "prompt_token_count": 1000,
                "candidates_token_count": 1000,
                "thoughts_token_count": 2000,
            }
        ),
    )
    assert resumed.summary()["accounted_usd"] == pytest.approx(0.012)
    await resumed.reserve(model)
    assert resumed.summary()["accounted_usd"] < 1.2


def test_original_archive_hash_and_separate_destination(tmp_path: Path) -> None:
    record = put_photo(b"original", tmp_path / "source", str(tmp_path / "archive"))
    assert read_photo(record, tmp_path / "source") == b"original"
    Path(record["archive_uri"]).write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        read_photo(record, tmp_path / "source")


def test_unsupported_original_is_retained(tmp_path: Path) -> None:
    from smart_prototype.boston_refresh.sources import UnsupportedImage, save_photo

    with pytest.raises(UnsupportedImage) as caught:
        save_photo(tmp_path, b"not an image")
    assert read_photo(caught.value.original, tmp_path) == b"not an image"


@pytest.mark.parametrize("locked_attempts", [1, 6])
def test_atomic_status_write_preserves_previous_until_replacement(
    tmp_path: Path, monkeypatch, locked_attempts: int
) -> None:
    target = tmp_path / "progress.json"
    write_json(target, {"stage": "previous"})
    original = Path.replace
    attempts = []

    def replace(path: Path, destination: Path) -> Path:
        attempts.append(path)
        assert read_json(target) == {"stage": "previous"}
        if len(attempts) <= locked_attempts:
            raise PermissionError("sharing violation")
        return original(path, destination)

    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(
        "smart_prototype.boston_refresh.artifacts.time.sleep", lambda _: None
    )
    if locked_attempts == 6:
        with pytest.raises(PermissionError):
            write_json(target, {"stage": "next"}, immutable=False)
        assert read_json(target) == {"stage": "previous"}
    else:
        write_json(target, {"stage": "next"}, immutable=False)
        assert read_json(target) == {"stage": "next"}
    assert not list(tmp_path.glob("*.tmp"))
