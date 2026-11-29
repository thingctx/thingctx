# Copyright 2026 The thingctx Authors
# SPDX-License-Identifier: Apache-2.0
"""An SSE event stream that drops is opened again, as HTML's EventSource does: after
the server's retry wait, with the last event id it sent, until a 204 ends it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest

from thingctx import HttpBinding, ThingClient
from thingctx.reliability import TransportError

Reply = Callable[[asyncio.StreamWriter], None]


def _events(*lines: str) -> Reply:
    def reply(writer: asyncio.StreamWriter) -> None:
        body = "".join(f"{line}\n" for line in lines).encode()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n")
        writer.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)

    return reply


def _status(code: int) -> Reply:
    def reply(writer: asyncio.StreamWriter) -> None:
        writer.write(f"HTTP/1.1 {code} X\r\nContent-Length: 0\r\n\r\n".encode())

    return reply


def _cut(writer: asyncio.StreamWriter) -> None:
    """Close before answering, as a dropped tunnel does."""


class _Server:
    """Answers the nth request with the nth reply, and keeps each request's
    Last-Event-ID header."""

    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.last_ids: list[str | None] = []
        self.port = 0

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        found = [
            line.split(":", 1)[1].strip()
            for line in head.split("\r\n")
            if line.lower().startswith("last-event-id:")
        ]
        self.last_ids.append(found[0] if found else None)
        self.replies.pop(0)(writer)
        await writer.drain()
        writer.close()

    async def __aenter__(self) -> _Server:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()


def _td(port: int) -> dict[str, Any]:
    return {
        "@context": "https://www.w3.org/2022/wot/td/v1.1",
        "id": "urn:demo:feed",
        "title": "feed",
        "securityDefinitions": {"nosec": {"scheme": "nosec"}},
        "security": ["nosec"],
        "events": {
            "message": {
                "forms": [
                    {
                        "href": f"http://127.0.0.1:{port}/events",
                        "op": "subscribeevent",
                        "subprotocol": "sse",
                    }
                ]
            }
        },
    }


async def _read(stream: AsyncIterator[Any]) -> list[Any]:
    return [event async for event in stream]


async def test_a_dropped_stream_resumes_after_the_last_event_id() -> None:
    server = _Server(
        _events("retry: 10", "id: 1", 'data: {"n": 1}', ""),
        _cut,
        _events("id: 2", "data: 2", ""),
        _status(204),
    )
    async with server, HttpBinding() as binding:
        client = ThingClient(tds=[_td(server.port)], bindings=[binding])
        stream = await client.subscribe("feed__message")
        events = await asyncio.wait_for(_read(stream), 5)

    assert events == [{"n": 1}, 2]
    assert server.last_ids == [None, "1", "1", "2"]


async def test_an_error_on_reopening_ends_the_stream_with_it() -> None:
    server = _Server(_events("retry: 10", "data: 1", ""), _status(503))
    async with server, HttpBinding() as binding:
        client = ThingClient(tds=[_td(server.port)], bindings=[binding])
        stream = await client.subscribe("feed__message")
        assert await anext(stream) == 1
        with pytest.raises(TransportError):
            await anext(stream)
