"""CoreMan external runtime, Python 3.10+ with bundled Go AI drivers."""

import json
from pathlib import Path

__version__ = "1.0.0"
# A release bundle records the commit its sources were built from (see build.py); appending it
# lets the node list tell builds apart. Running from source, or from a bundle built outside a
# Git checkout, reports the plain version.
try:
    _revision = json.loads(
        (Path(__file__).resolve().parents[1] / "SOURCE-MANIFEST.json").read_text()
    )["revision"]
except (OSError, ValueError, KeyError, TypeError):
    _revision = None
if _revision and isinstance(_revision, str):
    __version__ += "+" + _revision
# Node protocol version reported at enroll and heartbeat. 2 adds long polling,
# batched response frames and node concurrency telemetry.
PROTOCOL_VERSION = 2
