"""Contract tests ensuring the generated OpenAPI matches the canonical spec."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from src.api.app import app
from src.api.paths import API_PREFIX

HTTP_METHODS = {"get", "put", "post", "delete", "patch", "options", "head", "trace"}


def _find_contract() -> Path:
    # Searched for rather than reached by a fixed number of parents: the spec sits
    # two levels above the service in the repository, but at the filesystem root
    # in the dev container, where the service directory is mounted over /app.
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "openapi.yaml"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("openapi.yaml not found in any parent of the test file")


def _load_contract() -> dict[str, Any]:
    with _find_contract().open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def _collect_operations(spec: dict[str, Any], prefix: str = "") -> set[tuple[str, str]]:
    operations = set()
    for relative_path, definition in spec.get("paths", {}).items():
        path = f"{prefix}{relative_path}"
        for method, operation in definition.items():
            if method.lower() not in HTTP_METHODS:
                continue
            operations.add((path, method.lower()))
            responses = operation.get("responses", {})
            for status_code in responses:
                operations.add((f"{path}::{method.lower()}::response", str(status_code)))
    return operations


@pytest.mark.asyncio
async def test_generated_openapi_covers_contract_operations() -> None:
    contract = _load_contract()
    generated = app.openapi()

    # The contract's paths are relative to its same-origin server, which is where
    # the app mounts its routers.
    assert contract["servers"][0]["url"] == API_PREFIX
    contract_ops = _collect_operations(contract, prefix=API_PREFIX)
    generated_ops = _collect_operations(generated)

    missing = contract_ops - generated_ops
    assert not missing, f"Missing OpenAPI operations: {sorted(missing)}"


def test_contract_requires_the_release_flag_that_is_always_sent() -> None:
    release = _load_contract()["components"]["schemas"]["Release"]

    assert "keep_existing_files" in release["required"]
