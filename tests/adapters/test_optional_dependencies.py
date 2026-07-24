from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path


def test_adapter_imports_do_not_import_optional_sdks() -> None:
    """Every built-in adapter remains importable when all SDK imports fail."""

    code = textwrap.dedent(
        """
        import importlib.abc
        import sys

        OPTIONAL = {"a2a", "langchain", "langchain_core", "langgraph", "mcp"}

        class RejectOptionalSDKs(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname.partition(".")[0] in OPTIONAL:
                    raise AssertionError(f"eager optional import: {fullname}")
                return None

        sys.meta_path.insert(0, RejectOptionalSDKs())
        from agentic_rv.adapters import A2AAdapter, LangGraphAdapter, MCPAdapter
        from agentic_rv.adapters.a2a import A2AClientInterceptor, A2AClientProxy
        from agentic_rv.adapters.langgraph import (
            LangGraphCallbackHandler,
            LangGraphGraphProxy,
        )
        from agentic_rv.adapters.mcp import MCPClientSessionProxy

        assert not OPTIONAL.intersection(
            name.partition(".")[0] for name in sys.modules
        )
        """
    )
    project_root = Path(__file__).resolve().parents[2]
    environment = dict(os.environ)
    existing = environment.get("PYTHONPATH")
    source = str(project_root / "src")
    environment["PYTHONPATH"] = source if not existing else os.pathsep.join((source, existing))
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=project_root,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
