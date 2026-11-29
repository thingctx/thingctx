# Copyright 2026 The thingctx Authors
# SPDX-License-Identifier: Apache-2.0
"""The streamable-http serve mode of the MCP bridge (thingctx-mcp --http).

Proves the remote transport is wired: a real MCP initialize handshake over HTTP
returns a session id and the server's capabilities. This is the path a cloud agent
runtime (Azure Foundry, Vertex) or a hosted gateway reaches by URL.

Also proves the caller boundary: when a token guard is configured, every bridged
call is authorized against the caller on the REQUEST (the validated bearer
token), not the server's own identity.
"""

from __future__ import annotations

import contextlib
import json

import pytest

pytest.importorskip("uvicorn")
pytest.importorskip("httpx")

TD = {
    "@context": "https://www.w3.org/2022/wot/td/v1.1",
    "id": "urn:demo:lamp",
    "title": "Lamp",
    "securityDefinitions": {"n": {"scheme": "nosec"}},
    "security": ["n"],
    "actions": {"on": {"forms": [{"href": "local://lamp/on"}]}},
}


async def test_streamable_http_initializes():
    """A POST initialize over the streamable-http endpoint returns 200, a session id,
    and the server capabilities, driven in-process with an ASGI transport (no socket)."""
    import httpx
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.routing import Mount

    from thingctx import ThingClient
    from thingctx.integrations.mcp import build_mcp_server

    server = build_mcp_server(ThingClient(tds=[TD], bindings=[]), name="Lamp")
    manager = StreamableHTTPSessionManager(app=server)

    async def handle(scope, receive, send):
        await manager.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    app = Starlette(routes=[Mount("/", app=handle)], lifespan=lifespan)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            r = await c.post(
                "/",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "t", "version": "0"},
                    },
                },
            )
    assert r.status_code == 200
    assert "mcp-session-id" in r.headers
    assert "capabilities" in r.text


def test_non_loopback_bind_warns_without_inbound_auth(capsys, monkeypatch):
    """The HTTP transport has no inbound auth, so a non-loopback bind must say so
    loudly at startup; a loopback bind stays quiet."""
    from thingctx.integrations.mcp import _check_http_exposure

    monkeypatch.delenv("THINGCTX_REQUIRE_AUTH", raising=False)
    _check_http_exposure("0.0.0.0")
    err = capsys.readouterr().err
    assert "WARNING" in err
    assert "no inbound authentication" in err.lower()
    assert "reverse proxy" in err
    for quiet in ("127.0.0.1", "localhost", "::1"):
        _check_http_exposure(quiet)
        assert capsys.readouterr().err == ""


def test_require_auth_refuses_non_loopback_bind(monkeypatch):
    """THINGCTX_REQUIRE_AUTH=1 turns the exposure warning into a startup error,
    while a loopback bind still starts."""
    from thingctx.integrations.mcp import _check_http_exposure

    monkeypatch.setenv("THINGCTX_REQUIRE_AUTH", "1")
    with pytest.raises(SystemExit) as exc:
        _check_http_exposure("0.0.0.0")
    assert "refusing" in str(exc.value)
    _check_http_exposure("127.0.0.1")  # loopback is never refused


# --------------------------------------------------------------------------- #
# Caller-aware authorization over streamable HTTP (issue #49)
# --------------------------------------------------------------------------- #

TD_PUMP = {
    "@context": "https://www.w3.org/2022/wot/td/v1.1",
    "id": "urn:demo:pump",
    "title": "Pump",
    "securityDefinitions": {"nosec_sc": {"scheme": "nosec"}},
    "security": ["nosec_sc"],
    "actions": {
        "read_speed": {
            "idempotent": True,
            "forms": [{"href": "local://read_speed", "op": ["invokeaction"]}],
        },
        "set_speed": {
            "forms": [{"href": "local://set_speed", "op": ["invokeaction"]}],
        },
    },
}


def _pump_device():
    from thingctx import LocalBinding

    return LocalBinding(
        {"read_speed": lambda: {"rpm": 1200}, "set_speed": lambda rpm=0: {"ok": True, "rpm": rpm}}
    )


def _pump_client(*, roles):
    """A guarded ThingClient whose PDP grants 'operator' ONLY read_speed."""
    from thingctx import ThingClient
    from thingctx.authz import LocalPolicyGrantSource, PolicyDecisionPoint, build_vocabulary

    vocab = build_vocabulary(ThingClient(tds=[TD_PUMP], bindings=[_pump_device()]).things)
    grants = LocalPolicyGrantSource({"operator": {("urn:demo:pump", "read_speed", "invokeaction")}})
    pdp = PolicyDecisionPoint(vocabulary=vocab, grant_source=grants)
    identity = {"sub": "the-mcp-server-session", "roles": roles}
    return ThingClient(
        tds=[TD_PUMP], bindings=[_pump_device()], pdp=pdp, identity=identity, authz_raise=False
    )


def _http_app(server, guard=None):
    """The ASGI app serve_http builds: session manager on /, optional guard wrap."""
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from starlette.applications import Starlette
    from starlette.routing import Mount

    from thingctx.integrations.mcp import _guard_http_app

    manager = StreamableHTTPSessionManager(app=server)

    async def handle(scope, receive, send):
        await manager.handle_request(scope, receive, send)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    app = Starlette(routes=[Mount("/", app=handle)], lifespan=lifespan)
    if guard is not None:
        return _guard_http_app(app, guard, allow_anonymous=True), app
    return app


def _mcp_headers(token=None, session_id=None):
    h = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token:
        h["Authorization"] = f"Bearer {token}"
    if session_id:
        h["Mcp-Session-Id"] = session_id
    return h


async def _mcp_post(client, payload, token=None, session_id=None):
    return await client.post("/", headers=_mcp_headers(token, session_id), json=payload)


def _parse_response(r):
    """Parse either a JSON or SSE-framed MCP response into the JSON-RPC body."""
    ctype = r.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        for line in r.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        raise AssertionError(f"SSE response with no data line: {r.text[:400]}")
    return r.json()


async def _init_session(client, token):
    r = await _mcp_post(
        client,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        },
        token=token,
    )
    assert r.status_code == 200, r.text
    sid = r.headers.get("mcp-session-id")
    assert sid
    # notifications/initialized
    r2 = await _mcp_post(
        client,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        token=token,
        session_id=sid,
    )
    assert r2.status_code in (200, 202), r2.text
    return sid


async def _call_tool(client, sid, token, tool, args, *, call_id=10):
    r = await _mcp_post(
        client,
        {
            "jsonrpc": "2.0",
            "id": call_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": args},
        },
        token=token,
        session_id=sid,
    )
    assert r.status_code == 200, r.text
    body = _parse_response(r)
    result = body.get("result", {})
    content = result.get("content", [])
    return content[0]["text"] if content else json.dumps(result)


async def test_http_guard_authorizes_per_call_against_the_caller(keypair):
    """Two callers on the SAME bridged server get different decisions: the PDP
    grants 'operator' read_speed only, so an operator token reads and is denied
    the write, while a token with no operator role is denied even the read —
    even though the server's own identity is 'guest' (ungranted) throughout.
    Proves the gate runs against the request's caller, not the bridge identity."""
    pytest.importorskip("mcp")
    import httpx
    from conftest import AUDIENCE, TENANT

    from thingctx.identity import EntraGatewayGuard
    from thingctx.integrations.mcp import build_mcp_server

    guard = EntraGatewayGuard(tenant_id=TENANT, audience=AUDIENCE, jwks=keypair.jwks())
    operator = keypair.mint(scp="Things.Invoke", extra={"roles": ["operator"]})
    nobody = keypair.mint(scp="Things.Invoke")  # no roles claim

    server = build_mcp_server(_pump_client(roles=["guest"]), approve=None)
    app, base = _http_app(server, guard)
    transport = httpx.ASGITransport(app=app)
    async with base.router.lifespan_context(base):
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            # Caller 1: operator — read allowed ...
            sid = await _init_session(c, operator)
            out = await _call_tool(c, sid, operator, "pump__read_speed", {})
            assert "1200" in out, out
            # ... write denied (operator is granted read_speed only).
            out = await _call_tool(c, sid, operator, "pump__set_speed", {"rpm": 3000})
            assert "3000" not in out, f"denied write must not reach the device: {out}"

            # Caller 2: no operator role — even the read is denied, on the SAME server.
            sid2 = await _init_session(c, nobody)
            out = await _call_tool(c, sid2, nobody, "pump__read_speed", {})
            assert "1200" not in out, f"ungranted caller must not read: {out}"


async def test_http_guard_rejects_missing_and_forged_tokens(keypair, other_keypair):
    """Fail closed: a request with no bearer token (when anonymous is disallowed)
    or a forged token (wrong signing key) never reaches the MCP session layer."""
    pytest.importorskip("mcp")
    import httpx
    from conftest import AUDIENCE, TENANT

    from thingctx.identity import EntraGatewayGuard
    from thingctx.integrations.mcp import _guard_http_app, build_mcp_server

    guard = EntraGatewayGuard(tenant_id=TENANT, audience=AUDIENCE, jwks=keypair.jwks())
    server = build_mcp_server(_pump_client(roles=["operator"]), approve=None)
    base = _http_app(server, guard=None)
    # Rewrap with anonymous NOT allowed (the non-loopback posture).
    app = _guard_http_app(base, guard, allow_anonymous=False)
    transport = httpx.ASGITransport(app=app)
    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "0"},
        },
    }
    async with base.router.lifespan_context(base):
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            # Missing token -> 401, never initialized.
            r = await c.post("/", headers=_mcp_headers(), json=init_payload)
            assert r.status_code == 401, r.text
            assert "denied" in r.text.lower()
            # Forged token (attacker key) -> 401.
            forged = other_keypair.mint(scp="Things.Invoke", extra={"roles": ["operator"]})
            r = await c.post("/", headers=_mcp_headers(forged), json=init_payload)
            assert r.status_code == 401, r.text


def test_http_guard_from_env_picks_provider(monkeypatch):
    """THINGCTX_TOKEN_GUARD selects the guard provider; the loopback flag tracks
    the bind host; a missing required var forces a startup error."""
    from thingctx.integrations.mcp import _http_guard_from_env

    monkeypatch.delenv("THINGCTX_TOKEN_GUARD", raising=False)
    assert _http_guard_from_env("127.0.0.1") is None

    monkeypatch.setenv("THINGCTX_TOKEN_GUARD", "entra")
    monkeypatch.setenv("THINGCTX_ENTRA_TENANT_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setenv("THINGCTX_ENTRA_AUDIENCE", "api://thingctx-gateway")
    guard, allow_anonymous = _http_guard_from_env("127.0.0.1") or (None, None)
    assert guard is not None and allow_anonymous is True
    from thingctx.identity import EntraGatewayGuard

    assert isinstance(guard, EntraGatewayGuard)

    monkeypatch.setenv("THINGCTX_TOKEN_GUARD", "cloudflare")
    monkeypatch.setenv("THINGCTX_CLOUDFLARE_TEAM", "myteam")
    monkeypatch.setenv("THINGCTX_CLOUDFLARE_AUDIENCE", "aud-tag")
    guard2, allow_anonymous2 = _http_guard_from_env("0.0.0.0") or (None, None)
    assert guard2 is not None and allow_anonymous2 is False
    from thingctx.identity import CloudflareAccessGuard

    assert isinstance(guard2, CloudflareAccessGuard)

    monkeypatch.setenv("THINGCTX_TOKEN_GUARD", "entra")
    monkeypatch.delenv("THINGCTX_ENTRA_TENANT_ID", raising=False)
    with pytest.raises(SystemExit):
        _http_guard_from_env("127.0.0.1")

    monkeypatch.setenv("THINGCTX_TOKEN_GUARD", "unknown")
    with pytest.raises(SystemExit):
        _http_guard_from_env("127.0.0.1")


class _FakeUvicorn:
    """Minimal uvicorn stand-in: records run() calls, never binds a socket."""

    def __init__(self):
        self.calls = []

    def run(self, app, **kwargs):
        self.calls.append((app, kwargs))
        raise SystemExit(0)


class _FakeRegistry:
    def fetch(self):
        return []


def test_http_guard_wraps_serve_http_and_main_wiring(monkeypatch):
    """serve_http with a guard wraps the ASGI app, and main() --http with
    THINGCTX_TOKEN_GUARD plumbs a guard into serve_http."""
    import sys

    import thingctx.integrations.mcp as mcp_mod

    fake = _FakeUvicorn()
    monkeypatch.setitem(sys.modules, "uvicorn", fake)
    monkeypatch.setattr(mcp_mod, "from_args", lambda sources: _FakeRegistry())
    monkeypatch.setattr(sys, "argv", ["thingctx-mcp", "--http", "demo.ai"])
    monkeypatch.setenv("THINGCTX_TOKEN_GUARD", "entra")
    monkeypatch.setenv("THINGCTX_ENTRA_TENANT_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setenv("THINGCTX_ENTRA_AUDIENCE", "api://thingctx-gateway")
    monkeypatch.setenv("THINGCTX_REQUIRE_AUTH", "1")
    with pytest.raises(SystemExit):
        mcp_mod.main()
    assert fake.calls, "uvicorn.run was never called; serve_http did not reach the run step"

    # serve_http with guard + allow_anonymous explicitly True wraps the app.
    with pytest.raises(SystemExit):
        mcp_mod.serve_http(
            _FakeRegistry(), host="127.0.0.1", port=0, guard=object(), allow_anonymous=True
        )
    assert len(fake.calls) == 2, "serve_http with a guard must reach uvicorn.run"


def test_http_exposure_guard_early_return(monkeypatch):
    """THINGCTX_TOKEN_GUARD configured means no exposure warning/refusal on a
    non-loopback bind: inbound token validation is in place."""
    from thingctx.integrations.mcp import _check_http_exposure

    monkeypatch.setenv("THINGCTX_TOKEN_GUARD", "entra")
    monkeypatch.delenv("THINGCTX_REQUIRE_AUTH", raising=False)
    _check_http_exposure("0.0.0.0")  # must not warn or raise


def test_guard_http_app_passthrough_non_post_and_anonymous():
    """The guard wrapper passes through non-POST requests untouched, and lets a
    token-less request through when anonymous access is allowed."""
    import asyncio

    import httpx
    from starlette.responses import JSONResponse

    from thingctx.integrations.mcp import _guard_http_app

    seen = []

    async def base(scope, receive, send):
        seen.append(scope.get("method"))
        response = JSONResponse({"ok": True})
        await response(scope, receive, send)

    # Non-POST (GET) passes through even with a guard present.
    app = _guard_http_app(base, object(), allow_anonymous=False)

    async def run_get():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as c:
            return await c.get("/")

    r = asyncio.run(run_get())
    assert r.status_code == 200 and seen == ["GET"], seen

    # Anonymous allowed: a POST with no bearer token passes through to the app.
    seen.clear()
    app2 = _guard_http_app(base, object(), allow_anonymous=True)

    async def run_post():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app2), base_url="http://t"
        ) as c:
            return await c.post("/")

    r2 = asyncio.run(run_post())
    assert r2.status_code == 200 and seen == ["POST"], seen


# --------------------------------------------------------------------------- #
# What a web page can forge: the Origin, Host, session and WebSocket rules
# --------------------------------------------------------------------------- #

_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "t", "version": "0"},
    },
}
_PAGE = "http://attacker.example:8080"


@contextlib.asynccontextmanager
async def _running(app):
    """Run an ASGI app's lifespan around a block, the way a server does."""
    import asyncio

    inbox = asyncio.Queue()
    signals = {
        "lifespan.startup.complete": asyncio.Event(),
        "lifespan.shutdown.complete": asyncio.Event(),
    }

    async def send(message):
        signals[message["type"]].set()

    scope = {"type": "lifespan", "asgi": {"version": "3.0"}}
    task = asyncio.create_task(app(scope, inbox.get, send))
    await inbox.put({"type": "lifespan.startup"})
    await asyncio.wait_for(signals["lifespan.startup.complete"].wait(), timeout=5)
    try:
        yield
    finally:
        await inbox.put({"type": "lifespan.shutdown"})
        await asyncio.wait_for(signals["lifespan.shutdown.complete"].wait(), timeout=5)
        await task


def _served(monkeypatch, **serve_kwargs):
    """What serve_http hands to uvicorn, captured without binding a socket: the
    app, and the arguments it would run it with."""
    import sys

    import thingctx.integrations.mcp as mcp_mod

    fake = _FakeUvicorn()
    monkeypatch.setitem(sys.modules, "uvicorn", fake)
    monkeypatch.delenv("THINGCTX_REQUIRE_AUTH", raising=False)
    # An explicit value keeps a non loopback serve_http from changing the environment.
    monkeypatch.setenv("THINGCTX_BLOCK_PRIVATE", "0")
    with pytest.raises(SystemExit):
        mcp_mod.serve_http(_FakeRegistry(), port=0, **serve_kwargs)
    ((app, run_kwargs),) = fake.calls
    return app, run_kwargs


async def _request(app, method, headers, path="/"):
    import httpx

    transport = httpx.ASGITransport(app=app)
    async with (
        _running(app),
        httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as c,
    ):
        return await c.request(
            method,
            path,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                **headers,
            },
            json=_INITIALIZE if method == "POST" else None,
        )


@pytest.mark.parametrize(
    ("method", "path", "headers", "status"),
    [
        ("POST", "/", {"Host": "127.0.0.1:8080"}, 200),
        ("POST", "/", {"Host": "localhost"}, 200),
        ("POST", "/", {"Host": "[::1]:9000"}, 200),
        ("POST", "/", {"Host": "LOCALHOST:8080"}, 200),
        ("POST", "/", {"Host": "localhost:8080", "Origin": "http://localhost:6274"}, 200),
        ("POST", "/", {"Host": "attacker.example:8080", "Origin": _PAGE}, 403),
        ("POST", "/mcp", {"Host": "attacker.example:8080", "Origin": _PAGE}, 403),
        ("POST", "/", {"Host": "127.0.0.1:8080", "Origin": _PAGE}, 403),
        ("DELETE", "/", {"Host": "127.0.0.1:8080", "Origin": _PAGE}, 403),
        ("GET", "/", {"Host": "127.0.0.1:8080", "Origin": _PAGE}, 403),
        ("POST", "/", {"Host": "127.0.0.1:8080", "Origin": "null"}, 403),
        ("POST", "/", {"Host": "127.0.0.1:8080", "Origin": "https://localhost:3000"}, 403),
        (
            "POST",
            "/",
            {"Host": "127.0.0.1:8080", "Origin": "http://localhost:3000.attacker.example"},
            403,
        ),
        ("POST", "/", {"Host": "attacker.example:8080"}, 421),
        ("POST", "/mcp", {"Host": "attacker.example:8080"}, 421),
        ("POST", "/", {"Host": "attacker.example:8080", "Origin": "http://localhost:3000"}, 421),
        ("POST", "/", {"Host": "attacker.example:8080", "Mcp-Session-Id": "abc"}, 421),
        ("GET", "/", {"Host": "attacker.example:8080", "Mcp-Session-Id": "abc"}, 421),
        ("POST", "/", {"Host": "localhost.attacker.example:8080"}, 421),
        ("POST", "/", {"Host": "localhost:8080@attacker.example"}, 421),
        ("POST", "/", {"Host": "localhost:*"}, 421),
        ("GET", "/", {"Host": "127.0.0.1:8080"}, 400),
        ("DELETE", "/", {"Host": "127.0.0.1:8080"}, 400),
    ],
)
async def test_loopback_bind_serves_only_this_machine(monkeypatch, method, path, headers, status):
    """A page that reaches a loopback bind, through DNS rebinding or straight
    from another site, carries its own name in Host or Origin, or has no session:
    it is refused and opens none. A client on this machine is served."""
    app, _ = _served(monkeypatch, host="127.0.0.1")
    r = await _request(app, method, headers, path)
    assert r.status_code == status
    assert ("mcp-session-id" in r.headers) is (status == 200)


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Host": "attacker.example:8080", "Origin": _PAGE}, 403),
        ({"Host": "localhost:8080", "Origin": _PAGE}, 403),
        ({"Host": "localhost:8080", "Origin": "http://localhost:3000"}, 403),
        ({"Host": "gateway.internal:8080"}, 200),
    ],
)
async def test_non_loopback_bind_refuses_a_page_without_any_names_listed(
    monkeypatch, headers, status
):
    """A container binds every interface and is often reached through a forwarded
    port on a workstation. Its names are unknown, so any Host is served, but every
    Origin is refused until one is listed: a loopback origin there is a page on
    the caller's machine, not on this one."""
    app, _ = _served(monkeypatch, host="0.0.0.0")
    r = await _request(app, "POST", headers)
    assert r.status_code == status


@pytest.mark.parametrize(
    ("host_header", "status"),
    [("mcp.example.com", 200), ("localhost:8080", 200), ("attacker.example", 421)],
)
async def test_non_loopback_bind_checks_host_once_names_are_listed(
    monkeypatch, host_header, status
):
    """A forwarded port still arrives as localhost, so the loopback names stay
    accepted beside the listed ones."""
    app, _ = _served(monkeypatch, host="0.0.0.0", allowed_hosts=["mcp.example.com"])
    r = await _request(app, "POST", {"Host": host_header})
    assert r.status_code == status


async def test_non_loopback_bind_serves_a_listed_origin(monkeypatch):
    app, _ = _served(monkeypatch, host="0.0.0.0", allowed_origins=["https://app.example.com"])
    r = await _request(app, "POST", {"Origin": "https://app.example.com"})
    assert r.status_code == 200


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Host": "mcp.example.com", "Origin": "https://app.example.com"}, 200),
        ({"Host": "attacker.example:8080"}, 421),
        ({"Host": "mcp.example.com", "Origin": _PAGE}, 403),
    ],
)
async def test_listing_a_name_adds_it_and_switches_nothing_off(monkeypatch, headers, status):
    """A proxy or tunnel in front of a loopback bind presents its public name.
    Listing it, and a calling page's origin, in any case, serves those and still
    refuses the rest."""
    app, _ = _served(
        monkeypatch,
        host="127.0.0.1",
        allowed_hosts=["MCP.Example.com"],
        allowed_origins=["HTTPS://App.Example.com"],
    )
    r = await _request(app, "POST", headers)
    assert r.status_code == status


async def test_a_forged_request_is_refused_before_the_bearer_guard(monkeypatch):
    """With a token guard configured the rules still apply, and apply first: the
    guard never sees a forged request, token or not."""

    class _NeverAsked:
        async def validate(self, token):
            raise AssertionError("the guard was asked about a forged request")

    app, _ = _served(monkeypatch, host="127.0.0.1", guard=_NeverAsked(), allow_anonymous=True)
    r = await _request(app, "POST", {"Origin": _PAGE, "Authorization": "Bearer anything"})
    assert r.status_code == 403


async def _through_guard(headers, *, method="POST", kind="http"):
    """Put one raw ASGI scope through the guard on a loopback bind: the status it
    answered with, every message it sent, and whether the app behind it ran."""
    from thingctx.integrations.mcp import _guard_http_forgery

    ran, sent = [], []

    async def inner(scope, receive, send):
        ran.append(scope["type"])

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    app = _guard_http_forgery(inner, "127.0.0.1", allowed_hosts=(), allowed_origins=())
    scope = {
        "type": kind,
        "method": method,
        "path": "/",
        "headers": [(name.encode(), value.encode()) for name, value in headers],
    }
    await app(scope, receive, send)
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), None)
    return status, sent, bool(ran)


_LOCAL = ("host", "127.0.0.1:8080")


@pytest.mark.parametrize(
    ("method", "headers", "status"),
    [
        ("POST", [_LOCAL, ("origin", _PAGE)], 403),
        ("POST", [_LOCAL, ("origin", _PAGE), ("origin", "http://localhost:3000")], 403),
        ("POST", [_LOCAL, ("origin", "http://localhost:3000"), ("origin", _PAGE)], 403),
        ("POST", [_LOCAL, ("origin", "")], 403),
        ("POST", [], 421),
        ("POST", [_LOCAL, ("host", "attacker.example")], 421),
        ("GET", [_LOCAL], 400),
        ("HEAD", [_LOCAL], 400),
    ],
)
async def test_the_guard_refuses_before_the_app_runs(method, headers, status):
    """A refusal happens ahead of the app, so no session work runs for it. Two
    values for one header, an empty one and a missing Host are refused too."""
    answered, _, ran = await _through_guard(headers, method=method)
    assert answered == status
    assert not ran


@pytest.mark.parametrize(
    ("method", "headers"),
    [("POST", [_LOCAL]), ("GET", [_LOCAL, ("mcp-session-id", "abc")])],
)
async def test_the_guard_passes_a_local_request_to_the_app(method, headers):
    answered, _, ran = await _through_guard(headers, method=method)
    assert answered is None
    assert ran


async def test_a_websocket_handshake_is_refused():
    """The transport has no WebSocket endpoint, and a page may open one to any
    site, so the handshake is closed without reaching the app."""
    _, sent, ran = await _through_guard([_LOCAL], kind="websocket")
    assert sent == [{"type": "websocket.close"}]
    assert not ran


@pytest.mark.parametrize(
    ("serve_kwargs", "says_so"),
    [
        ({"host": "0.0.0.0"}, True),
        ({"host": "0.0.0.0", "allowed_hosts": ["mcp.example.com"]}, False),
        ({"host": "127.0.0.1"}, False),
    ],
)
def test_startup_says_when_host_is_not_checked(monkeypatch, capsys, serve_kwargs, says_so):
    _served(monkeypatch, **serve_kwargs)
    assert ("Host is not checked" in capsys.readouterr().err) is says_so


def test_serve_http_binds_loopback_unless_told_otherwise(monkeypatch):
    _, run_kwargs = _served(monkeypatch)
    assert run_kwargs["host"] == "127.0.0.1"


def _main_passes(monkeypatch):
    """The keyword arguments main() --http hands to serve_http."""
    import sys

    import thingctx.integrations.mcp as mcp_mod

    passed = {}
    monkeypatch.setattr(mcp_mod, "serve_http", lambda registry, **kwargs: passed.update(kwargs))
    monkeypatch.setattr(mcp_mod, "from_args", lambda sources: _FakeRegistry())
    monkeypatch.setattr(sys, "argv", ["thingctx-mcp", "--http", "demo.ai"])
    monkeypatch.delenv("THINGCTX_TOKEN_GUARD", raising=False)
    mcp_mod.main()
    return passed


def test_main_reads_the_listed_names_from_the_environment(monkeypatch):
    """THINGCTX_MCP_ALLOWED_HOSTS and THINGCTX_MCP_ALLOWED_ORIGINS reach
    serve_http as lists, split on commas, and the default bind is loopback."""
    monkeypatch.setenv("THINGCTX_MCP_ALLOWED_HOSTS", "mcp.example.com, proxy.example.com:*")
    monkeypatch.setenv("THINGCTX_MCP_ALLOWED_ORIGINS", "https://app.example.com")
    passed = _main_passes(monkeypatch)
    assert passed["allowed_hosts"] == ["mcp.example.com", "proxy.example.com:*"]
    assert passed["allowed_origins"] == ["https://app.example.com"]
    assert passed["host"] == "127.0.0.1"


def test_main_lists_no_names_when_the_variables_are_unset(monkeypatch):
    monkeypatch.delenv("THINGCTX_MCP_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("THINGCTX_MCP_ALLOWED_ORIGINS", raising=False)
    passed = _main_passes(monkeypatch)
    assert passed["allowed_hosts"] == []
    assert passed["allowed_origins"] == []
