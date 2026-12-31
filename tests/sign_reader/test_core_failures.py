"""Operational failures must never masquerade as reviewed unusable evidence."""

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from google.genai import errors
from sign_reader import core, reader
from sign_reader.models import Image


@pytest.fixture
def image_dependencies(monkeypatch) -> SimpleNamespace:
    dependencies = SimpleNamespace(
        fetch=Mock(return_value=b"frozen image"),
        precheck=AsyncMock(return_value=(True, "")),
        interpret=AsyncMock(return_value=Image(signs=[])),
        write=Mock(),
        progress=Mock(),
    )
    monkeypatch.setattr(core, "get_image", dependencies.fetch)
    monkeypatch.setattr(core, "pre_test_image", dependencies.precheck)
    monkeypatch.setattr(core, "get_image_policy", dependencies.interpret)
    monkeypatch.setattr(core, "write_image", dependencies.write)
    return dependencies


def process_arguments(dependencies) -> dict:
    return {
        "client": Mock(),
        "sem": asyncio.Semaphore(1),
        "pre_system_instruction": "check evidence",
        "system_instruction": "interpret signs",
        "user_prompt": "read image",
        "image_uri": "frozen-photo.jpg",
        "sign_id": uuid.uuid4(),
        "db_schema": "test_schema",
        "job_id": uuid.uuid4(),
        "debug_mode": False,
        "output_dir": Path("unused"),
        "records_policies": [],
        "batch_size": 10,
        "progress": dependencies.progress,
        "loop_task": 1,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("phase", "failure"),
    [
        ("fetch", httpx.ConnectError("connection blocked")),
        ("precheck", errors.ClientError(403, {"error": {"message": "access denied"}})),
        ("interpret", httpx.ReadTimeout("provider timed out")),
        (
            "interpret",
            errors.ClientError(429, {"error": {"message": "quota exhausted"}}),
        ),
        ("interpret", errors.ServerError(503, {"error": {"message": "unavailable"}})),
    ],
)
async def test_operational_failure_propagates_without_unusable_record(
    image_dependencies, phase, failure
) -> None:
    getattr(image_dependencies, phase).side_effect = failure
    arguments = process_arguments(image_dependencies)

    with pytest.raises(type(failure)) as raised:
        await core.process_image(**arguments)

    assert raised.value is failure
    image_dependencies.write.assert_not_called()
    assert arguments["records_policies"] == []
    if phase == "fetch":
        image_dependencies.precheck.assert_not_awaited()
    if phase != "interpret":
        image_dependencies.interpret.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_failed_image_check_remains_unusable(image_dependencies) -> None:
    image_dependencies.precheck.return_value = (False, "Image contains no signs")

    await core.process_image(**process_arguments(image_dependencies))

    image_dependencies.interpret.assert_not_awaited()
    image_dependencies.write.assert_called_once()
    assert image_dependencies.write.call_args.kwargs["parsed_image"] is None


@pytest.mark.asyncio
async def test_empty_sign_detection_remains_unusable(image_dependencies) -> None:
    await core.process_image(**process_arguments(image_dependencies))

    image_dependencies.write.assert_called_once()
    assert image_dependencies.write.call_args.kwargs["parsed_image"] is None


@pytest.mark.asyncio
async def test_exhausted_structured_output_validation_remains_unusable(
    monkeypatch, image_dependencies
) -> None:
    provider_call = AsyncMock(return_value=SimpleNamespace(parsed=None))
    monkeypatch.setattr(reader, "call_gemini_client_aio", provider_call)
    monkeypatch.setattr(core, "get_image_policy", reader.get_image_policy)
    arguments = process_arguments(image_dependencies)
    arguments["max_retries"] = 0

    await core.process_image(**arguments)

    provider_call.assert_awaited_once()
    image_dependencies.write.assert_called_once()
    assert image_dependencies.write.call_args.kwargs["parsed_image"] is None
