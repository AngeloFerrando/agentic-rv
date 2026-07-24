"""Safe loading, import resolution, and explicit environment-value handling."""

from __future__ import annotations

import importlib
import importlib.util
import json
import tomllib
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from agentic_rv.config import DeploymentSpec, EnvironmentValue
from agentic_rv.errors import ConfigurationError

_FORMATS = {
    ".json": "json",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
}

_ADAPTER_DEPENDENCIES = {
    "langgraph": ("langgraph", "langchain_core"),
    "mcp": ("mcp",),
    "a2a": ("a2a",),
}


def load_spec(path: str | Path) -> DeploymentSpec:
    """Read and validate one YAML, JSON, or TOML deployment document."""

    source = Path(path).expanduser()
    try:
        source = source.resolve(strict=True)
    except FileNotFoundError as exc:
        raise ConfigurationError(f"{source}: configuration file does not exist") from exc
    except OSError as exc:
        raise ConfigurationError(f"{source}: cannot resolve configuration file: {exc}") from exc
    if not source.is_file():
        raise ConfigurationError(f"{source}: configuration path is not a regular file")

    suffix = source.suffix.lower()
    format_name = _FORMATS.get(suffix)
    if format_name is None:
        supported = ", ".join(sorted(_FORMATS))
        raise ConfigurationError(
            f"{source}: unsupported configuration extension {suffix!r}; expected one of: {supported}"
        )
    try:
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConfigurationError(f"{source}: cannot read UTF-8 configuration: {exc}") from exc
    data = loads_document(text, format=format_name, source=str(source))
    return DeploymentSpec.from_mapping(data, source_path=str(source))


def loads_spec(
    text: str,
    *,
    format: str,
    source: str = "<configuration>",
) -> DeploymentSpec:
    """Validate a deployment document already held in memory."""

    return DeploymentSpec.from_mapping(
        loads_document(text, format=format, source=source),
        source_path=None if source == "<configuration>" else source,
    )


def loads_document(
    text: str,
    *,
    format: str,
    source: str = "<configuration>",
) -> Mapping[str, Any]:
    """Parse one supported serialization without applying schema coercions."""

    normalized = format.lower().removeprefix(".")
    if normalized in {"yml", "yaml"}:
        value = _load_yaml(text, source)
    elif normalized == "json":
        value = _load_json(text, source)
    elif normalized == "toml":
        value = _load_toml(text, source)
    else:
        raise ConfigurationError(f"{source}: unknown format {format!r}; expected json, toml, or yaml")
    if not isinstance(value, Mapping):
        raise ConfigurationError(f"{source}: document root must be an object, got {type(value).__name__}")
    return value


def resolve_import(target: str, *, path: str) -> Any:
    """Resolve a strict ``module:attribute`` target with actionable errors."""

    if not isinstance(target, str) or not target.strip():
        raise ConfigurationError(f"{path}: import target must be a non-empty string")
    if target.count(":") != 1:
        raise ConfigurationError(
            f"{path}: invalid import target {target!r}; expected 'package.module:attribute'"
        )
    module_name, attribute_path = target.split(":", 1)
    if not module_name or not attribute_path:
        raise ConfigurationError(
            f"{path}: invalid import target {target!r}; expected 'package.module:attribute'"
        )
    if any(not part.isidentifier() for part in module_name.split(".")):
        raise ConfigurationError(f"{path}: invalid module name in import target {target!r}")
    if any(not part.isidentifier() for part in attribute_path.split(".")):
        raise ConfigurationError(f"{path}: invalid attribute path in import target {target!r}")

    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        missing = exc.name or module_name
        if missing == module_name or module_name.startswith(f"{missing}."):
            detail = f"module {module_name!r} is not installed or importable"
        else:
            detail = f"module {module_name!r} requires missing dependency {missing!r}"
        raise ConfigurationError(f"{path}: cannot resolve {target!r}: {detail}") from exc
    except ImportError as exc:
        raise ConfigurationError(f"{path}: importing {module_name!r} failed: {exc}") from exc
    except Exception as exc:
        raise ConfigurationError(
            f"{path}: importing {module_name!r} raised {type(exc).__name__}: {exc}"
        ) from exc

    value: Any = module
    traversed = module_name
    for attribute in attribute_path.split("."):
        traversed = f"{traversed}.{attribute}"
        try:
            value = getattr(value, attribute)
        except AttributeError as exc:
            raise ConfigurationError(
                f"{path}: {target!r} does not define attribute {attribute!r} at {traversed!r}"
            ) from exc
    return value


def require_callable(target: str, *, path: str) -> Any:
    """Resolve an import target and require a callable result."""

    value = resolve_import(target, path=path)
    if not callable(value):
        raise ConfigurationError(f"{path}: {target!r} resolved to {type(value).__name__}, not a callable")
    return value


def resolve_config_value(
    value: Any,
    environ: Mapping[str, str],
    *,
    path: str,
) -> Any:
    """Resolve explicit environment references and thaw configuration containers."""

    if isinstance(value, EnvironmentValue):
        return value.resolve(environ, path=path)
    if isinstance(value, Mapping):
        return {
            str(key): resolve_config_value(item, environ, path=f"{path}.{key}") for key, item in value.items()
        }
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [
            resolve_config_value(item, environ, path=f"{path}[{index}]") for index, item in enumerate(value)
        ]
    return value


def check_adapter_dependencies(adapter_name: str) -> None:
    """Require the optional SDKs belonging to one enabled built-in adapter."""

    dependencies = _ADAPTER_DEPENDENCIES.get(adapter_name)
    if dependencies is None:
        raise ConfigurationError(f"adapters.{adapter_name}: unknown built-in adapter")
    missing: list[str] = []
    for module_name in dependencies:
        try:
            present = importlib.util.find_spec(module_name) is not None
        except (ImportError, ModuleNotFoundError, ValueError):
            present = False
        if not present:
            missing.append(module_name)
    if missing:
        packages = ", ".join(repr(item) for item in missing)
        raise ConfigurationError(
            f"adapters.{adapter_name}: enabled adapter requires missing module(s) "
            f"{packages}; install with: pip install 'agentic-rv[{adapter_name}]'"
        )


def _load_json(text: str, source: str) -> Any:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ConfigurationError(f"{source}: duplicate JSON object key {key!r}")
            result[key] = value
        return result

    try:
        return json.loads(text, object_pairs_hook=unique_object)
    except ConfigurationError:
        raise
    except json.JSONDecodeError as exc:
        raise ConfigurationError(f"{source}:{exc.lineno}:{exc.colno}: invalid JSON: {exc.msg}") from exc


def _load_toml(text: str, source: str) -> Any:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigurationError(f"{source}: invalid TOML: {exc}") from exc


def _load_yaml(text: str, source: str) -> Any:
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError as exc:
        raise ConfigurationError(
            f"{source}: YAML support requires PyYAML; install with: pip install PyYAML"
        ) from exc

    unique_key_loader: Any = type(
        "UniqueKeyLoader",
        (yaml.SafeLoader,),
        {},
    )

    def construct_mapping(
        loader: Any,
        node: Any,
        deep: bool = False,
    ) -> dict[Any, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"expected a mapping node, got {node.id}",
                node.start_mark,
            )
        loader.flatten_mapping(node)
        result: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            try:
                duplicate = key in result
            except TypeError as exc:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found an unhashable mapping key",
                    key_node.start_mark,
                ) from exc
            if duplicate:
                raise yaml.constructor.ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            result[key] = loader.construct_object(value_node, deep=deep)
        return result

    unique_key_loader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
        construct_mapping,
    )
    try:
        return yaml.load(text, Loader=unique_key_loader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        problem = getattr(exc, "problem", None) or str(exc)
        if mark is not None:
            raise ConfigurationError(
                f"{source}:{mark.line + 1}:{mark.column + 1}: invalid YAML: {problem}"
            ) from exc
        raise ConfigurationError(f"{source}: invalid YAML: {problem}") from exc


__all__ = [
    "check_adapter_dependencies",
    "load_spec",
    "loads_document",
    "loads_spec",
    "require_callable",
    "resolve_config_value",
    "resolve_import",
]
