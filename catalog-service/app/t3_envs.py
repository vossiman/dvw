"""Whether a workspace's T3 is switched on, read from the host.

aicoding's `t3-start` writes `<root>/<workspace id>/aicoding/enabled` and
`t3-stop` removes it. Only existence is read, never content: workspace
containers can write below the root.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path

# A single path component. The workspace id charset alone admits "." and "..".
_COMPONENT = re.compile(r"(?!\.{1,2}\Z)[A-Za-z0-9._-]+")


def t3_enabled(root: Path | None, ws_id: str) -> tuple[bool | None, str | None]:
    """(enabled, reason when unknown). None is unknown and must block a stop."""
    if root is None:
        return False, None
    if not _COMPONENT.fullmatch(ws_id):
        return None, "t3 enabled file: unsafe workspace id"
    try:
        # lstat: a symlink would resolve on the host, not in the container.
        mode = os.lstat(root / ws_id / "aicoding" / "enabled").st_mode
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        return None, f"t3 enabled file: {type(exc).__name__}"
    if not stat.S_ISREG(mode):
        return None, "t3 enabled file: not a regular file"
    return True, None
