import os
import re

__version__ = "1.0.0"
# Daily patch releases (v1.0.1, v1.0.2, ...) are tags on main, not commits that bump this file:
# the release workflow passes the tag's version so images built from it report that version.
_release = os.environ.get("COREMAN_BUILD_VERSION", "")
if re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", _release):
    __version__ = _release
_revision = os.environ.get("COREMAN_BUILD_REVISION", "")
if re.fullmatch(r"[0-9a-f]{7,40}(?:-dirty)?", _revision):
    __version__ += (
        "+"
        + _revision.removesuffix("-dirty")[:12]
        + ("-dirty" if _revision.endswith("-dirty") else "")
    )
