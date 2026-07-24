from __future__ import annotations

import importlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import agentic_rv.deployment as deployment_module
from agentic_rv.config import DEPLOYMENT_SCHEMA
from agentic_rv.deployment import Deployment
from agentic_rv.errors import ConfigurationError


def test_later_monitor_factory_failure_closes_earlier_monitor_once(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
close_calls = []

class Monitor:
    def evaluate(self, request):
        return "permit"

    def close(self):
        close_calls.append("first")

def first():
    return Monitor()

def second():
    raise RuntimeError("later factory failed")
"""
    )
    deployment = Deployment.from_spec(
        _monitor_deployment(
            f"{module_name}:first",
            f"{module_name}:second",
        )
    )

    with pytest.raises(
        ConfigurationError,
        match=r"monitors\[1\]\.implementation\.factory: factory .* "
        r"raised RuntimeError: later factory failed",
    ) as caught:
        _ = deployment.runtime

    assert isinstance(caught.value.__cause__, RuntimeError)
    module = importlib.import_module(module_name)
    assert module.close_calls == ["first"]
    assert deployment._runtime is None
    deployment.close()
    assert module.close_calls == ["first"]


def test_invalid_later_monitor_result_closes_it_and_prior_monitors_in_reverse(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
close_calls = []

class Valid:
    def evaluate(self, request):
        return "permit"

    def close(self):
        close_calls.append("valid")

class Invalid:
    def close(self):
        close_calls.append("invalid")

def valid():
    return Valid()

def invalid():
    return Invalid()
"""
    )
    deployment = Deployment.from_spec(
        _monitor_deployment(
            f"{module_name}:valid",
            f"{module_name}:invalid",
        )
    )

    with pytest.raises(
        ConfigurationError,
        match=r"monitors\[1\]\.implementation\.factory: factory returned Invalid",
    ):
        _ = deployment.runtime

    module = importlib.import_module(module_name)
    assert module.close_calls == ["invalid", "valid"]
    deployment.close()
    assert module.close_calls == ["invalid", "valid"]


def test_same_monitor_object_is_closed_once_when_runtime_rejects_duplicates(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
close_calls = 0

class Monitor:
    def evaluate(self, request):
        return "permit"

    def close(self):
        global close_calls
        close_calls += 1

singleton = Monitor()

def shared():
    return singleton
"""
    )
    deployment = Deployment.from_spec(
        _monitor_deployment(
            f"{module_name}:shared",
            f"{module_name}:shared",
        )
    )

    with pytest.raises(
        ValueError,
        match="same stateful monitor object",
    ):
        _ = deployment.runtime

    module = importlib.import_module(module_name)
    assert module.close_calls == 1
    deployment.close()
    assert module.close_calls == 1


def test_monitor_is_closed_when_later_registration_setup_fails(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
close_calls = 0

class Monitor:
    def evaluate(self, request):
        return "permit"

    def close(self):
        global close_calls
        close_calls += 1

def create():
    return Monitor()
"""
    )
    spec = _monitor_deployment(f"{module_name}:create")
    spec["monitors"][0]["abstraction"] = "_agentic_rv_missing_abstraction:convert"
    deployment = Deployment.from_spec(spec)

    with pytest.raises(
        ConfigurationError,
        match=r"monitors\[0\]\.abstraction: cannot resolve .* module "
        r"'_agentic_rv_missing_abstraction' is not installed or importable",
    ):
        _ = deployment.runtime

    module = importlib.import_module(module_name)
    assert module.close_calls == 1


def test_trace_open_failure_closes_all_created_monitors_and_keeps_cause(
    tmp_path: Path,
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
close_calls = []

class Monitor:
    def __init__(self, name):
        self.name = name

    def evaluate(self, request):
        return "permit"

    def close(self):
        close_calls.append(self.name)

def create(*, name):
    return Monitor(name)
"""
    )
    trace_path = tmp_path / "existing.jsonl"
    trace_path.write_text("occupied", encoding="utf-8")
    deployment = Deployment.from_spec(
        _monitor_deployment(
            f"{module_name}:create",
            f"{module_name}:create",
            monitor_kwargs=({"name": "first"}, {"name": "second"}),
            runtime={
                "trace": {
                    "enabled": True,
                    "path": str(trace_path),
                }
            },
        )
    )

    with pytest.raises(
        ConfigurationError,
        match=r"runtime\.trace\.path: cannot open",
    ) as caught:
        _ = deployment.runtime

    assert isinstance(caught.value.__cause__, FileExistsError)
    module = importlib.import_module(module_name)
    assert module.close_calls == ["second", "first"]
    assert deployment._runtime is None
    assert trace_path.read_text(encoding="utf-8") == "occupied"


def test_runtime_constructor_failure_closes_trace_and_monitors_without_wrapping(
    tmp_path: Path,
    temp_module: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module_name = temp_module(
        """
close_calls = 0

class Monitor:
    def evaluate(self, request):
        return "permit"

    def close(self):
        global close_calls
        close_calls += 1

def create():
    return Monitor()
"""
    )
    writer_close_calls: list[str] = []

    class RecordingWriter:
        def __init__(self, path: Path, *, flush_each_record: bool) -> None:
            self.path = path
            self.flush_each_record = flush_each_record

        def close(self) -> None:
            writer_close_calls.append("trace")

    failure = RuntimeError("runtime constructor failed")

    def fail_runtime(*args: Any, **kwargs: Any) -> None:
        raise failure

    monkeypatch.setattr(deployment_module, "JSONLTraceWriter", RecordingWriter)
    monkeypatch.setattr(deployment_module, "Runtime", fail_runtime)
    deployment = Deployment.from_spec(
        _monitor_deployment(
            f"{module_name}:create",
            runtime={
                "trace": {
                    "enabled": True,
                    "path": str(tmp_path / "trace.jsonl"),
                }
            },
        )
    )

    with pytest.raises(RuntimeError) as caught:
        _ = deployment.runtime

    assert caught.value is failure
    module = importlib.import_module(module_name)
    assert module.close_calls == 1
    assert writer_close_calls == ["trace"]
    assert deployment._runtime is None


def test_cleanup_errors_do_not_mask_factory_failure_and_other_monitors_close(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
close_calls = []

class Monitor:
    def __init__(self, name, fail_close=False):
        self.name = name
        self.fail_close = fail_close

    def evaluate(self, request):
        return "permit"

    def close(self):
        close_calls.append(self.name)
        if self.fail_close:
            raise RuntimeError("cleanup failed")

def create(*, name, fail_close=False):
    return Monitor(name, fail_close)

def fail():
    raise LookupError("primary failure")
"""
    )
    deployment = Deployment.from_spec(
        _monitor_deployment(
            f"{module_name}:create",
            f"{module_name}:create",
            f"{module_name}:fail",
            monitor_kwargs=(
                {"name": "first"},
                {"name": "second", "fail_close": True},
                {},
            ),
        )
    )

    with pytest.raises(ConfigurationError) as caught:
        _ = deployment.runtime

    assert isinstance(caught.value.__cause__, LookupError)
    assert "primary failure" in str(caught.value)
    module = importlib.import_module(module_name)
    assert module.close_calls == ["second", "first"]


@pytest.mark.asyncio
async def test_async_monitor_cleanup_finishes_inside_running_event_loop(
    temp_module: Callable[[str], str],
) -> None:
    module_name = temp_module(
        """
close_calls = 0

class Monitor:
    def evaluate(self, request):
        return "permit"

    async def close(self):
        global close_calls
        close_calls += 1

def create():
    return Monitor()

def fail():
    raise RuntimeError("construction failed")
"""
    )
    deployment = Deployment.from_spec(
        _monitor_deployment(
            f"{module_name}:create",
            f"{module_name}:fail",
        )
    )

    with pytest.raises(ConfigurationError, match="construction failed"):
        _ = deployment.runtime

    module = importlib.import_module(module_name)
    assert module.close_calls == 1


def _monitor_deployment(
    *factories: str,
    monitor_kwargs: tuple[dict[str, Any], ...] | None = None,
    runtime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    kwargs = monitor_kwargs or tuple({} for _ in factories)
    assert len(kwargs) == len(factories)
    return {
        "schema_version": DEPLOYMENT_SCHEMA,
        "runtime": runtime or {},
        "monitors": [
            {
                "id": f"monitor-{index}",
                "implementation": {
                    "type": "python",
                    "factory": factory,
                    "kwargs": factory_kwargs,
                },
                "subscriptions": ["test.*"],
            }
            for index, (factory, factory_kwargs) in enumerate(zip(factories, kwargs, strict=True))
        ],
    }
