# Copyright 2026 The thingctx Authors
# SPDX-License-Identifier: Apache-2.0
"""In-process host-facts handler for the registry ``sysinfo`` Thing.

Bound via the ``thingctx.local_handlers`` / ``sysinfo`` entry point. Pure
functions over the standard library; no connector, no credentials. Method names
match the TD forms: ``getHostInfo``, ``getDiskUsage``.
"""

from __future__ import annotations

import os
import platform
import shutil
from pathlib import Path

# The path getDiskUsage reports on when the caller omits one.
_DEFAULT_PATH = "."


class SysinfoHandler:
    """In-process handler for ``urn:thingctx:sysinfo``."""

    def getHostInfo(self) -> dict:  # noqa: N802 - matches TD action name
        return {
            "platform": platform.platform(),
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "cpu_count": _cpu_count(),
        }

    def getDiskUsage(self, path: str = _DEFAULT_PATH) -> dict:  # noqa: N802
        # Aggregate sizes only: the caller learns how much room is left, never
        # what is on the volume. Directory listing is the filesystem Thing's job,
        # which confines every path to THINGCTX_FS_ROOT.
        target = Path(path or _DEFAULT_PATH)
        if not target.is_dir():
            raise NotADirectoryError(f"not a directory: {path!r}")
        usage = shutil.disk_usage(target)
        return {
            "path": str(target),
            "total_bytes": usage.total,
            "free_bytes": usage.free,
            "used_bytes": usage.used,
        }


def _cpu_count() -> int:
    # os.cpu_count() is annotated Optional, and a container can report None.
    return os.cpu_count() or 0


def make_sysinfo_handler() -> SysinfoHandler:
    """Entry-point factory for ``thingctx.local_handlers``."""
    return SysinfoHandler()
