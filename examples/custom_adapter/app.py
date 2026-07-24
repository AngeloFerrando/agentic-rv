"""Run Agentic-RV without depending on a supported agent SDK."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agentic_rv import Deployment

from .adapter import DemoAdapter

CONFIG = Path(__file__).with_name("deployment.yaml")


def run_demo() -> dict[str, Any]:
    """Exercise one permitted and one blocked custom-framework operation."""

    with Deployment.load(CONFIG) as deployment:
        adapter = deployment.get_adapter("demo")
        assert isinstance(adapter, DemoAdapter)

        read_dispatched = adapter.execute("read_database")
        delete_dispatched = adapter.execute("delete_database")
        deployment.runtime.flush_sync()
        stats = dict(deployment.runtime.stats_sync())

    return {
        "read_database_dispatched": read_dispatched,
        "delete_database_dispatched": delete_dispatched,
        "enabled_adapters": list(deployment.enabled_adapters),
        "decision_events": stats["decision_events"],
        "monitor_errors": stats["monitor_errors"],
    }


def main() -> None:
    print(json.dumps(run_demo(), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
