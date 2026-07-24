"""Fixed formal specification and integrity metadata for the case study.

The Rye parser in Reelay 25.0.0 does not reliably turn malformed input into a
Python exception.  Keeping the specification fixed and checksummed prevents an
accidental edit from reaching the native parser in the Agentic-RV process.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

SPECIFICATION_PATH = Path(__file__).with_name("incident_response.rye")
SPECIFICATION_SHA256 = "7df8aba2b1a8a3a51bbaaf5de06851fbba12da98c72dfdf4f203950e85274021"
SPECIFICATION_ID = "incident-response-safety/v1"
REELAY_VERSION = "25.0.0"
REELAY_COMMIT = "76bd1dde8a7062a7212e0cb6d99f57929b4c5810"
REELAY_LICENSE = "MPL-2.0"

VALUATION_FIELDS = frozenset(
    {
        "action",
        "validated_approval",
        "checkpoint",
        "destructive_remediation",
        "external_report",
        "contains_secret",
    }
)


def specification_checksum(specification: str | bytes) -> str:
    """Return the UTF-8 SHA-256 digest used by the runtime integrity check."""

    encoded = specification.encode("utf-8") if isinstance(specification, str) else specification
    return hashlib.sha256(encoded).hexdigest()


def verify_specification_checksum(specification: str | bytes) -> None:
    """Reject any specification text other than the reviewed, fixed artifact."""

    actual = specification_checksum(specification)
    if actual != SPECIFICATION_SHA256:
        raise RuntimeError(
            "the checked-in Reelay specification failed its integrity check: "
            f"expected {SPECIFICATION_SHA256}, got {actual}; run the documented "
            "subprocess preflight after restoring the reviewed specification"
        )


def load_specification(path: Path = SPECIFICATION_PATH) -> str:
    """Read and verify the reviewed Rye artifact before native construction."""

    encoded = path.read_bytes()
    verify_specification_checksum(encoded)
    try:
        return encoded.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError("the checked-in Reelay specification is not UTF-8") from exc
