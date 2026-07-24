"""Quantitative benchmark and reporting harness.

The package intentionally depends only on the Python standard library for its
runner and reports.  Matplotlib is detected at report time and is optional.
"""

from __future__ import annotations

__all__ = ["HARNESS_SCHEMA"]

HARNESS_SCHEMA = "agentic-rv.evaluation/v1"
