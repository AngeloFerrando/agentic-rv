from __future__ import annotations

import importlib
import itertools
import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from agentic_rv.config import DEPLOYMENT_SCHEMA


@pytest.fixture
def minimal_spec() -> dict[str, object]:
    return {"schema_version": DEPLOYMENT_SCHEMA}


@pytest.fixture
def write_json(tmp_path: Path) -> Callable[[object, str], Path]:
    def write(value: object, name: str = "deployment.json") -> Path:
        path = tmp_path / name
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    return write


@pytest.fixture
def temp_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[str], str]:
    monkeypatch.syspath_prepend(str(tmp_path))
    counter = itertools.count()
    created: list[str] = []

    def create(source: str) -> str:
        module_name = f"_agentic_rv_config_test_{next(counter)}"
        (tmp_path / f"{module_name}.py").write_text(source, encoding="utf-8")
        importlib.invalidate_caches()
        created.append(module_name)
        return module_name

    yield create

    for module_name in created:
        sys.modules.pop(module_name, None)
