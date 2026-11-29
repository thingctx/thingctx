# Copyright 2026 The thingctx Authors
# SPDX-License-Identifier: Apache-2.0
"""RTSP opens over TCP first and over UDP once when the server refuses TCP with 461
Unsupported Transport (RFC 2326, section 11.3.12), which FFmpeg reports as
EPROTONOSUPPORT."""

from __future__ import annotations

import errno

import pytest

from thingctx.bindings.builtin.media.backends import _open_media


class FakeAv:
    """Stands in for PyAV's ``av`` module: records each open and refuses chosen transports."""

    def __init__(self, refuse: set[str] | None = None, error: int = errno.EPROTONOSUPPORT):
        self.calls: list[tuple[str, dict, dict]] = []
        self.refuse = refuse or set()
        self.error = error

    def open(self, url, *, options=None, **kwargs):
        self.calls.append((url, dict(options or {}), kwargs))
        if (options or {}).get("rtsp_transport") in self.refuse:
            raise OSError(self.error, "Protocol not supported")
        return "container"


def _transports(av: FakeAv) -> list[str | None]:
    return [options.get("rtsp_transport") for _, options, _ in av.calls]


def test_rtsp_opens_over_tcp_first():
    av = FakeAv()
    assert _open_media(av, "rtsp://cam/live", {}, timeout=5) == "container"
    assert _transports(av) == ["tcp"]
    assert av.calls[0][2] == {"timeout": 5}


def test_a_server_refusing_tcp_gets_one_open_over_udp():
    av = FakeAv(refuse={"tcp"})
    options = {"stimeout": "5000000"}
    assert _open_media(av, "rtsp://cam/live", options, timeout=5) == "container"
    assert _transports(av) == ["tcp", "udp"]
    assert av.calls[1][1] == {"stimeout": "5000000", "rtsp_transport": "udp"}
    assert av.calls[1][2] == {"timeout": 5}
    assert options == {"stimeout": "5000000"}


def test_another_open_failure_is_not_retried():
    av = FakeAv(refuse={"tcp"}, error=errno.ECONNREFUSED)
    with pytest.raises(OSError, match="Protocol not supported"):
        _open_media(av, "rtsp://cam/live", {})
    assert _transports(av) == ["tcp"]


def test_a_chosen_transport_is_used_as_given():
    av = FakeAv(refuse={"tcp"})
    with pytest.raises(OSError):
        _open_media(av, "rtsp://cam/live", {"rtsp_transport": "tcp"})
    assert _transports(av) == ["tcp"]


def test_rtsps_stays_on_tcp():
    av = FakeAv(refuse={"tcp"})
    with pytest.raises(OSError):
        _open_media(av, "rtsps://cam/live", {})
    assert _transports(av) == ["tcp"]


def test_other_schemes_open_with_the_options_as_given():
    av = FakeAv()
    assert _open_media(av, "https://cdn/clip.mp4", {"headers": "X: 1"}) == "container"
    assert av.calls == [("https://cdn/clip.mp4", {"headers": "X: 1"}, {})]
