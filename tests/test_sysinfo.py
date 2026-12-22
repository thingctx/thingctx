# Copyright 2026 The thingctx Authors
# SPDX-License-Identifier: Apache-2.0
"""The bundled sysinfo Thing: a TD that projects tools and runs offline against
the in-process handler, plus the handler's own contract. No network, no device."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from thingctx.contrib.sysinfo import SysinfoHandler, make_sysinfo_handler

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def _td() -> dict:
    return json.loads((EXAMPLES / "registry" / "sysinfo.td.json").read_text())


async def test_sysinfo_td_projects_and_invokes_offline():
    from thingctx import LocalBinding, ThingClient

    client = ThingClient(tds=[_td()], bindings=[LocalBinding(make_sysinfo_handler())])
    tools, invoke = client.as_tools()

    names = [t["function"]["name"] for t in tools]
    assert "sysinfo__getHostInfo" in names
    assert "sysinfo__getDiskUsage" in names

    host = await invoke("sysinfo__getHostInfo", {})
    assert host["platform"]
    assert host["system"]
    assert isinstance(host["cpu_count"], int)
    assert host["cpu_count"] >= 0

    disk = await invoke("sysinfo__getDiskUsage", {})
    assert disk["total_bytes"] > 0
    assert 0 <= disk["free_bytes"] <= disk["total_bytes"]
    assert disk["used_bytes"] == disk["total_bytes"] - disk["free_bytes"]


def test_sysinfo_td_is_schema_valid():
    pytest.importorskip("jsonschema")
    from thingctx import validate_td

    assert validate_td(_td()) == []


def test_get_disk_usage_reports_the_directory_it_was_given(tmp_path):
    usage = SysinfoHandler().getDiskUsage(str(tmp_path))

    assert usage["path"] == str(tmp_path)
    assert usage["total_bytes"] > 0


def test_get_disk_usage_refuses_a_path_that_is_not_a_directory(tmp_path):
    missing = tmp_path / "absent"

    with pytest.raises(NotADirectoryError, match="not a directory"):
        SysinfoHandler().getDiskUsage(str(missing))

    a_file = tmp_path / "note.txt"
    a_file.write_text("x", encoding="utf-8")
    with pytest.raises(NotADirectoryError, match="not a directory"):
        SysinfoHandler().getDiskUsage(str(a_file))


def test_get_host_info_only_reports_facts_and_never_reads_configuration():
    info = SysinfoHandler().getHostInfo()

    assert set(info) == {"platform", "system", "release", "machine", "cpu_count"}
    assert all(isinstance(value, str) for key, value in info.items() if key != "cpu_count")
