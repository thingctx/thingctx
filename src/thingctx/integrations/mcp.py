# Copyright 2026 The thingctx Authors
# SPDX-License-Identifier: Apache-2.0
"""A generic MCP server over a registry of WoT Things.

A registry is anything that yields TDs: a folder, a URL, or a W3C Thing
Description Directory (see thingctx.registry). Every Thing's actions
become MCP tools (namespaced by Thing, so no collisions), readable
properties become MCP resources, and tc:PromptTemplate actions become MCP
prompts. Any MCP client (Claude CLI, Copilot CLI, ...) drives the whole
fleet. You write no MCP server per device: each TD already describes its
actions and their transports, and thingctx routes each call over the
transport the TD names.

    thingctx-mcp ./registry/                 # a folder of *.td.json
    thingctx-mcp tdd:https://hub.local     # a TD Directory
    thingctx-mcp https://device/.well-known/wot   # a single TD URL

In an MCP client config (e.g. Claude CLI .mcp.json):

    { "mcpServers": { "things": {
        "command": "thingctx-mcp", "args": ["tdd:https://hub.local"] } } }

A Thing whose forms are ``local://`` is implemented by a live in-process
object, which a TD alone cannot supply. An installed package provides that
object through the ``thingctx.local_handlers`` entry point group, where each
entry point is named for a Thing slug and resolves to a zero-argument callable
returning the handler (an object whose methods are the actions, or a mapping
of action name to callable):

    [project.entry-points."thingctx.local_handlers"]
    pump = "my_pkg:make_pump"   # -> the object backing urn:...:pump

The binary imports only the handlers whose slug matches a Thing in the served
registry; no flag or TD edit is needed, and the TD names no implementation.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import contextlib
import importlib.util
import logging
import os
import secrets
import sys
import time
from typing import TYPE_CHECKING, Any, cast

from thingctx.bindings import LocalBinding, discover_local_handlers
from thingctx.extensions.prompts import get_prompt, list_prompts
from thingctx.gateway import GATEWAY_TOOL_NAMES, GATEWAY_TOOLS
from thingctx.integrations.connect import (
    CONNECT_TOOL,
    connect_status,
    connect_tool,
    ensure_connected,
)
from thingctx.registry import from_args
from thingctx.runtime import ThingClient, to_text
from thingctx.thing import TOOL_SEP, _tool_name, _tool_slug, parse_thing, thing_slug
from thingctx.trust import _action_reason

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    from mcp import types
    from mcp.server.lowlevel import Server

    from thingctx.trust import ApprovePolicy

logger = logging.getLogger("thingctx.mcp")

# Upper bound on frames a single snapshot tool call will decode and return, so a
# client cannot request an arbitrarily large in-memory image batch.
_MAX_SNAPSHOT_FRAMES = 32

# How long a parked approval stays redeemable. Bounds the window in which a
# leaked token could release a parked destructive call; a confirm that arrives
# later than this re-runs the action and parks it afresh.
_APPROVAL_TTL_S = 300.0


def _thingctx_version() -> str:
    """thingctx's own version, read from installed metadata.

    Read here rather than imported from the package root, which this module
    never imports, so the bridge cannot introduce an import cycle. An editable
    checkout with no metadata still has to start, so fall back rather than raise.
    """
    from importlib.metadata import PackageNotFoundError, version  # noqa: PLC0415

    try:
        return version("thingctx")
    except PackageNotFoundError:
        return "unknown"


def _credentials_from_env() -> dict[str, str]:
    """Collect per-Thing secrets from the environment.

    ``THINGCTX_TOKEN_<SLUG>=<secret>`` binds a secret to the Thing whose slug
    is ``<SLUG>`` (lowercased, with ``_`` mapped to ``-`` so
    ``THINGCTX_TOKEN_GOOGLE_MAPS`` -> ``google-maps``). The slug is the same
    one used in tool names. The secret is applied per the Thing's declared
    scheme (bearer/basic/apikey). Secrets live only in the process
    environment, never in a TD or on disk here.
    """
    prefix = "THINGCTX_TOKEN_"
    creds: dict[str, str] = {}
    for key, val in os.environ.items():
        if key.startswith(prefix) and val:
            slug = key[len(prefix) :].lower().replace("_", "-")
            if slug:
                creds[slug] = val
    return creds


class _NeedsManualApproval(Exception):  # noqa: N818 (a control-flow signal, not an error)
    """Raised by the approver when the connected client cannot show an
    elicitation dialog. The bridge catches it and returns a pending-approval
    envelope with a token; the user then approves by calling the ``approve``
    tool (a chat-native human-in-the-loop that works on ANY client, not only
    elicitation-capable ones). Without this, a gated call on a non-eliciting
    client (e.g. Claude Desktop) would hang or silently deny."""


def _client_can_elicit(session: Any) -> bool:
    """True if the connected client declared the elicitation capability at
    initialize. A client that did not cannot answer session.elicit(), so asking
    would hang; the bridge routes to the approve-tool path instead."""
    # optional dep, kept local so the core imports without the extra
    from mcp import types  # noqa: PLC0415

    check = getattr(session, "check_client_capability", None)
    if check is None:
        return False
    try:
        return bool(check(types.ClientCapabilities(elicitation=types.ElicitationCapability())))
    except Exception:
        return False


def _scoped_client(client: ThingClient, server: Any) -> ThingClient:
    """Return the client this request must run as: the REQUEST's caller, when the
    transport carried one.

    Over streamable-http the Starlette app in :func:`serve_http` validates the
    request's bearer token (when a guard is configured) and stashes the verified
    claims at ``scope["thingctx.identity"]``; the MCP SDK then carries the HTTP
    request through to ``server.request_context.request.scope`` per call, so the
    bridge re-guards its client with those claims and the PDP decides against the
    CALLER, not the bridge's own server-level identity. Over stdio / the
    in-memory test transport there is no request to read, and over HTTP with no
    guard configured the loopback default carries none either: the base client is
    returned and behavior is exactly as before. Missing caller context falls
    back, never fails open to a broader identity.
    """
    try:
        request = server.request_context.request
    except LookupError:
        return client
    scope = getattr(request, "scope", None)
    identity = scope.get("thingctx.identity") if isinstance(scope, dict) else None
    pdp = getattr(client, "_pdp", None)
    if identity is None or pdp is None:
        return client
    return client.guarded(pdp, identity=identity, authz_raise=client._authz_raise)


def _elicit_approver(server: Any) -> Callable[[Any], Awaitable[bool]]:
    """An approver that asks the connected MCP client to confirm a gated call.

    If the client supports MCP elicitation, ask via a dialog and honor the
    answer. If it does NOT (many GUI clients today), raise _NeedsManualApproval
    so the bridge falls back to the approve-tool flow, rather than hanging on an
    elicit nobody answers or silently denying. Denies only when there is no live
    session at all (a gate with nobody to open stays shut)."""

    async def approve(req: Any) -> bool:
        try:
            session = server.request_context.session
        except Exception:
            return False
        if not _client_can_elicit(session):
            # No dialog channel: hand off to the approve tool via the bridge.
            raise _NeedsManualApproval()
        # Show the argument names, not their values: an argument can carry a
        # secret or PII, and the elicitation message is shown to the user and may
        # be logged by the client.
        arg_names = ", ".join(sorted((req.arguments or {}).keys()))
        message = f"Approve {req.tool_name}({arg_names})?  Reason: {req.reason}." + (
            f"  {req.description}" if req.description else ""
        )
        try:
            # An empty object schema asks for a plain accept / decline / cancel.
            result = await session.elicit(
                message=message, requestedSchema={"type": "object", "properties": {}}
            )
        except Exception:
            raise _NeedsManualApproval() from None
        return getattr(result, "action", None) == "accept"

    return approve


def build_mcp_server(
    client: ThingClient,
    *,
    name: str = "thingctx",
    approve: Any = "elicit",
    approve_when: ApprovePolicy | None = None,
    event_history: int = 16,
    tool_mode: str | None = None,
) -> Server:
    """Build an mcp Server that bridges `client` to MCP. Needs the `mcp`
    package.

    The trust gate (thingctx.trust) is enforced on the same ``client.invoke``
    path used here, so risky tools are gated for MCP clients too. ``approve``:
    ``"elicit"`` (default) asks the connected client to confirm a gated call,
    but only installs elicitation when the client has no approver yet, so an
    approver the caller already configured is never clobbered; a callable uses
    your own approver; ``None`` leaves the client's gate as-is. ``approve_when``
    overrides the client's policy (declared/destructive/all/never).

    ``event_history`` is the per-event ring size: how many recent payloads are
    buffered between a client's reads so a burst is delivered whole rather than
    collapsed to the latest (see the event resource read).
    """

    # optional dep, kept local so the core imports without the extra
    from mcp import types  # noqa: PLC0415
    from mcp.server.lowlevel import Server  # noqa: PLC0415
    from pydantic import AnyUrl  # noqa: PLC0415

    # Tool projection mode. The flat surface (one tool per action) grows with the
    # fleet: both the tool count and the context they cost every turn. The gateway
    # surface is a constant set of generic verbs (search_things / describe /
    # invoke_action / read_property / write_property) that reach the fleet through
    # arguments, so the count never grows. Events are read only through the
    # start/read/stop background trio (a tool cannot hold a live stream), which
    # forwards a parameterized event's uriVariables (e.g. mqtt broker/topic).
    #
    # DEFAULT IS "auto": flat while the flat surface stays at or under flat_max
    # tools, gateway once it would exceed it. Flat's per-Thing names (mqtt__publish)
    # match user intent, so they win tool selection against a client's own code
    # sandbox; the gateway's generic invoke_action does not, so it is bypass-prone
    # in an open agent. A large surface, though, sprawls under flat, so it flips to
    # the constant gateway surface. Force either with THINGCTX_TOOL_MODE.
    flat_max = 60
    tool_mode = (tool_mode or os.environ.get("THINGCTX_TOOL_MODE") or "auto").strip().lower()
    if tool_mode not in ("gateway", "flat", "auto"):
        tool_mode = "auto"
    if tool_mode == "auto":
        # The flat surface size is the tool-spec count (one per action, plus the
        # property setters/cancels the flat route adds); compare to flat_max.
        _flat_n = len(client.tool_specs)
        tool_mode = "flat" if _flat_n <= flat_max else "gateway"
        # Best effort: a broken stderr must not sink the server startup.
        with contextlib.suppress(Exception):
            print(  # noqa: T201  # CLI output
                f"thingctx-mcp: tool mode = {tool_mode} (auto: {_flat_n} actions "
                f"{'<=' if tool_mode == 'flat' else '>'} {flat_max})",
                file=sys.stderr,
            )

    # Instructions the client puts in the model's system context at initialize.
    # This is the strongest steer thingctx has against the agent bypassing a Thing
    # to write raw code/shell for the same service: the tools are the sanctioned
    # path (the agent never holds credentials; each operation is policy-gated), so
    # reaching the service any other way loses that guarantee. Selection is still
    # the client's call — thingctx cannot force it — but this moves the default.
    _how_to = (
        "use search_things to find one, describe to read its schema, then "
        "invoke_action / read_property / write_property"
        if tool_mode == "gateway"
        else "call the matching tool directly"
    )
    _instructions = (
        "These tools drive real devices and services described as W3C Web of Things "
        "Things (an MQTT broker, a camera, a filesystem, an API, and so on). When a "
        "request maps to one of these Things, USE THESE TOOLS to do it — "
        f"{_how_to}. Do NOT write code, shell commands, or use a separate client "
        "(e.g. mosquitto_pub, curl, a paho script) to reach the same service directly. "
        "The tools are the sanctioned path: the agent never handles the credentials, "
        "and every operation is checked against the configured policy, so a gated or "
        "risky action is refused or asks for your approval. Reaching the service by "
        "raw code bypasses that protection. If a tool reports needs_approval, ask the "
        "user, and only on an explicit yes call approve with the token."
    )
    # Report thingctx's version, not the SDK's. A host shows serverInfo in its
    # logs and its UI, so without this a bug report names the MCP SDK release.
    server: Server = Server(name, version=_thingctx_version(), instructions=_instructions)
    gateway = client.gateway() if tool_mode == "gateway" else None
    # The gateway's own ``subscribe_event`` returns a live stream, which a direct
    # Python caller can iterate but MCP cannot carry. So over MCP there is ONE
    # event-read model: the background-subscription trio (start/read/stop). It
    # covers both the persistent case and the quick "listen a moment" case (start,
    # read after a beat, stop), so a separate collect verb would be redundant
    # surface. subscribe_event is therefore dropped from the MCP gateway surface.
    # Background-subscription verbs: receive an event's messages BETWEEN prompts,
    # not only during a call. Available in both tool modes.
    _bg_sub_tools: list[dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "start_subscription",
                "description": (
                    "Start a background subscription to an event: its messages buffer as "
                    "they arrive, even between your turns. Returns a subscription_id. Call "
                    "read_subscription later to drain what accumulated, stop_subscription to "
                    "end it. For a parameterized event (e.g. mqtt) pass broker/topic in arguments."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "thing_id": {"type": "string"},
                        "event": {"type": "string"},
                        "arguments": {
                            "type": "object",
                            "description": "the event's uriVariables (e.g. broker, topic)",
                        },
                    },
                    "required": ["thing_id", "event"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_subscription",
                "description": (
                    "Drain the messages a background subscription has buffered since your last "
                    "read. Returns messages, a dropped count (how many were shed if the buffer "
                    "overflowed), and ended (whether the source has closed)."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {"subscription_id": {"type": "string"}},
                    "required": ["subscription_id"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "stop_subscription",
                "description": "End a background subscription started with start_subscription.",
                "parameters": {
                    "type": "object",
                    "properties": {"subscription_id": {"type": "string"}},
                    "required": ["subscription_id"],
                },
            },
        },
    ]
    _bg_sub_names = {t["function"]["name"] for t in _bg_sub_tools}
    # A media (RTSP/video) affordance is not a discrete-message event; it is
    # captured as an image. In gateway mode it gets its own verb so the surface
    # stays consistent (one shape for every affordance), instead of a per-Thing
    # <slug>__snapshot tool the model must cross over to.
    _snapshot_verb: dict[str, Any] = {
        "type": "function",
        "function": {
            "name": "snapshot",
            "description": (
                "Capture a still image (or a short clip) from a Thing's media stream "
                "(a video/RTSP affordance, shown as media in describe). Pass the media "
                "affordance's uriVariables in arguments (e.g. host, path). frames > 1 "
                "returns a short clip sampled over time."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "thing_id": {"type": "string"},
                    "affordance": {
                        "type": "string",
                        "description": "the media affordance (from describe)",
                    },
                    "arguments": {
                        "type": "object",
                        "description": "its uriVariables (e.g. host, path)",
                    },
                    "seconds": {"type": "number"},
                    "frames": {"type": "integer", "minimum": 1},
                    "every": {"type": "number"},
                },
                "required": ["thing_id", "affordance"],
            },
        },
    }
    _has_media = bool(client.list_media())
    # The approve tool: the chat-native half of the human-in-the-loop. When a gated
    # action can't be confirmed by an elicitation dialog, the bridge parks it and
    # returns a token; the user says "yes" and the agent calls approve(token) to
    # run it. Present unless the approval gate is off (approve_when="never").
    _approve_tool: dict[str, Any] = {
        "type": "function",
        "function": {
            "name": "approve",
            "description": (
                "Approve and run an action that was parked awaiting your confirmation. "
                "Pass the approval_token from the needs_approval result. Only call this "
                "after the user has explicitly confirmed they want the action to proceed."
            ),
            "parameters": {
                "type": "object",
                "properties": {"approval_token": {"type": "string"}},
                "required": ["approval_token"],
            },
        },
    }
    # The effective approval policy: the explicit param wins, else whatever the
    # client was built with (the env-driven THINGCTX_APPROVE_WHEN flows onto the
    # client, not this param). "never" means no gate, so no approve tool.
    _effective_approve_when = (
        approve_when if approve_when is not None else getattr(client, "_approve_when", "declared")
    )
    _approvals_on = (_effective_approve_when or "").strip().lower() != "never"
    _gateway_specs = (
        # Drop the projection's streaming subscribe_event (MCP can't carry a stream);
        # the trio below is the single event-read model over MCP.
        [t for t in GATEWAY_TOOLS if t["function"]["name"] != "subscribe_event"]
        + _bg_sub_tools
        + ([_snapshot_verb] if _has_media else [])
        + ([_approve_tool] if _approvals_on else [])
    )
    _gateway_names = (
        (GATEWAY_TOOL_NAMES - {"subscribe_event"})
        | _bg_sub_names
        | ({"snapshot"} if _has_media else set())
        | ({"approve"} if _approvals_on else set())
    )
    if callable(approve):
        client.set_approval(approve, approve_when=approve_when)
    elif approve == "elicit" and client._approve is None:
        client.set_approval(_elicit_approver(server), approve_when=approve_when)
    elif approve_when is not None:
        client.set_approval(client._approve, approve_when=approve_when)

    # Map each media affordance (``<slug>.<name>``) to a ``<slug>.snapshot`` MCP
    # tool name, disambiguating the rare Thing with several media streams.
    media_tools: dict[str, str] = {}  # mcp tool name -> media affordance name
    for media_name in client.list_media():
        slug = _tool_slug(media_name)
        tool_name = f"{slug}{TOOL_SEP}snapshot"
        if tool_name in media_tools:
            tool_name = f"{media_name}{TOOL_SEP}snapshot"
        media_tools[tool_name] = media_name

    # Events and observable properties are push streams. MCP carries push via
    # resources/subscribe -> resources/updated: each becomes a subscribable
    # resource; the notification names the URI and the client re-reads.
    #
    # An observable property has a current value, so its read is a live read. An
    # event has no on-demand value and each occurrence matters, so a bounded ring
    # of recent payloads is buffered per event and drained on read: the client
    # gets every occurrence since its last read (up to the ring size), a monotonic
    # ``seq`` to order them, and a ``dropped`` count so a gap (more unread events
    # than the ring holds) is detectable rather than silent.
    event_names = list(client.list_events())
    observable_props = [
        n
        for n in client.list_properties()
        if (p := client.property_for(n)) is not None and p.observable
    ]

    # Safe, read-only actions with a single uriVariable become parameterized
    # resource reads (MCP resource templates), e.g. thing://<tool>/{id}, in
    # addition to staying callable as tools.
    template_reads: dict[str, str] = {}  # tool name -> uriVariable name
    for spec in client.list_actions():
        nm = spec["function"]["name"]
        act = client.action_for(nm)
        uvars = list(getattr(act, "uri_variables", None) or {}) if act is not None else []
        if act is not None and act.read_only and len(uvars) == 1:
            template_reads[nm] = uvars[0]

    def _prop_uri(name: str) -> str:
        return f"thing://{name}"

    def _event_uri(name: str) -> str:
        return f"event://{name}"

    subscribable: dict[str, str] = {  # subscribable uri -> bare affordance name
        **{_prop_uri(n): n for n in observable_props},
        **{_event_uri(n): n for n in event_names},
    }
    history = max(1, event_history)
    event_log: dict[str, collections.deque] = {}  # event uri -> deque[(seq, value)]
    event_dropped: dict[str, int] = {}  # event uri -> unread values shed since last read
    event_seq: dict[str, int] = {}  # event uri -> next sequence number
    pumps: dict[str, asyncio.Task] = {}  # uri -> background push task

    # The whole tool surface comes from client.tool_surface() (the same source
    # the LLM host uses), so the two stay in step: actions, an <action>.cancel
    # for each long-running action, and a <property>.set for each writable
    # property. Reads stay MCP resources, so property.get entries are skipped.
    # An action carries MCP annotations derived from the TD's semantics; a
    # `tc:mcp` block on the action passes any annotation through (and overrides).
    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        out = []
        valid = set(types.ToolAnnotations.model_fields)
        if gateway is not None:
            # Gateway mode: a constant verb surface, not one tool per action.
            read_only = {"search_things", "describe", "read_property", "read_subscription"}
            for spec in _gateway_specs:
                fn = spec["function"]
                nm = fn["name"]
                out.append(
                    types.Tool(
                        name=nm,
                        description=fn["description"],
                        inputSchema=fn["parameters"],
                        annotations=types.ToolAnnotations(
                            readOnlyHint=nm in read_only,
                            destructiveHint=False,
                            idempotentHint=nm in read_only,
                        ),
                    )
                )
            # In gateway mode media is the `snapshot` VERB (added to _gateway_specs
            # above), not per-Thing <slug>__snapshot tools, so the surface keeps one
            # shape for every affordance. Nothing more to append here.
            return out
        for entry in client.tool_surface():
            if entry["kind"] == "property.get":
                continue
            name = entry["name"]
            ann = None
            output_schema = None
            if entry["kind"] == "action":
                action = client.action_for(name)
                if action is not None:
                    hints: dict = {
                        "destructiveHint": action.is_destructive(),
                        "idempotentHint": bool(action.read_only),
                        "readOnlyHint": bool(action.read_only) and not action.is_destructive(),
                    }
                    explicit = action.raw.get("tc:mcp") or action.raw.get("mcp") or {}
                    hints.update({k: v for k, v in explicit.items() if k in valid})
                    ann = types.ToolAnnotations(**hints)
                    # A long-running action returns a status envelope, not its
                    # raw output, so only advertise outputSchema for a
                    # synchronous action (whose structuredContent matches it).
                    # MCP's outputSchema describes structuredContent, which is an
                    # object, so a schema of any other type is not advertised; nor is
                    # one for a call the approval gate can hold, which answers with an
                    # approval envelope instead of the output.
                    schema = entry.get("output_schema")
                    gated = _action_reason(action, client._approve_when) is not None
                    if not client._is_async(action) and not gated and isinstance(schema, dict):
                        output_schema = schema if schema.get("type") == "object" else None
            elif entry["kind"] in ("property.set", "action.cancel"):
                ann = types.ToolAnnotations(
                    readOnlyHint=False, idempotentHint=True, destructiveHint=False
                )
            out.append(
                types.Tool(
                    name=name,
                    description=entry["description"],
                    inputSchema=entry["input_schema"],
                    outputSchema=output_schema,
                    annotations=ann,
                )
            )
        # Media affordances are continuous streams; MCP can't carry a stream
        # (and has no video content type), but it can carry images. Each becomes
        # a read only ``<slug>.snapshot`` tool that returns one still by default,
        # or a short burst of frames (``frames`` > 1) the model reads as a clip.
        for tool_name, media_name in media_tools.items():
            out.append(
                types.Tool(
                    name=tool_name,
                    description=(
                        f"Capture frames from the {media_name} media stream and "
                        "return them as images: one still by default, or a short "
                        "clip (set frames > 1) sampled over time."
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "seconds": {
                                "type": "number",
                                "description": "Seconds to seek before the first frame.",
                            },
                            "frames": {
                                "type": "integer",
                                "description": "How many frames to return (1 = a single still).",
                                "minimum": 1,
                            },
                            "every": {
                                "type": "number",
                                "description": "Seconds between sampled frames when frames > 1.",
                            },
                        },
                    },
                    annotations=types.ToolAnnotations(
                        readOnlyHint=True, idempotentHint=True, destructiveHint=False
                    ),
                )
            )
        # Expose a single ``connect`` tool when the registry has a user-authorized
        # Thing, so the agent can offer to sign you in and see what still needs it.
        # The consent still confirms with you before any browser opens.
        if connect_status(client):
            out.append(
                types.Tool(
                    name=CONNECT_TOOL,
                    description=(
                        "Sign in to a service this agent can reach that needs your "
                        "consent (e.g. a calendar). Call with no argument to list "
                        "what needs connecting, or with a service name to connect it. "
                        "Opens a browser for you to approve; no password or token is "
                        "shared with the agent."
                    ),
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "thing": {
                                "type": "string",
                                "description": "The service to connect. Omit to list what needs it.",  # noqa: E501
                            }
                        },
                    },
                    annotations=types.ToolAnnotations(
                        readOnlyHint=False, idempotentHint=True, destructiveHint=False
                    ),
                )
            )
        # Background-subscription verbs (flat mode): only when the registry has an
        # event to subscribe to, so a registry with no events shows no noise.
        if event_names:
            bg_read_only = {"read_subscription"}
            for spec in _bg_sub_tools:
                fn = spec["function"]
                nm = fn["name"]
                out.append(
                    types.Tool(
                        name=nm,
                        description=fn["description"],
                        inputSchema=fn["parameters"],
                        annotations=types.ToolAnnotations(
                            readOnlyHint=nm in bg_read_only,
                            destructiveHint=False,
                            idempotentHint=nm in bg_read_only,
                        ),
                    )
                )
        # The approve tool (flat mode): the chat-native confirmation for a gated
        # action when the client can't show an elicitation dialog.
        if _approvals_on:
            fn = _approve_tool["function"]
            out.append(
                types.Tool(
                    name=fn["name"],
                    description=fn["description"],
                    inputSchema=fn["parameters"],
                    annotations=types.ToolAnnotations(
                        readOnlyHint=False, idempotentHint=False, destructiveHint=False
                    ),
                )
            )
        return out

    async def _snapshot(name: str, args: dict) -> Any:
        """Grab one frame (or a short burst) from a media affordance and return
        them as MCP image content."""

        # pulls the av extra, kept local so the core imports without it
        from thingctx.bindings.builtin.media.encode import frame_to_jpeg  # noqa: PLC0415
        from thingctx.bindings.builtin.media.sample import sample_frames  # noqa: PLC0415

        form = client.media_form(name)
        hint = (getattr(form, "raw", {}) or {}).get("x-thingctx-media") or {}
        default_at = hint.get("snapshot_at", 0) if isinstance(hint, dict) else 0
        seconds = float(args.get("seconds", default_at) or 0)
        # Cap the frame count: each frame is decoded, JPEG encoded, and base64
        # expanded in memory, so an unbounded request could exhaust it.
        count = min(_MAX_SNAPSHOT_FRAMES, max(1, int(args.get("frames", 1) or 1)))
        every = float(args.get("every", 1.0) or 1.0)

        if count == 1:
            frame = None
            async for fr in await client.frames(name, args, track="video"):
                # ``seconds`` is best-effort: a source whose frames carry no pts
                # (some live streams) would otherwise loop forever waiting for a
                # timestamp that never arrives, so the first frame ends it.
                if frame is None and fr.pts is None:
                    frame = fr
                    break
                frame = fr
                if not seconds or (fr.pts is not None and fr.pts >= seconds):
                    break
            picked = [frame] if frame is not None else []
        else:
            # Skip ahead to ``seconds`` first, then sample ``count`` frames.
            async def _from(start: float) -> AsyncIterator[Any]:
                async for fr in await client.frames(name, args, track="video"):
                    if not start or (fr.pts is not None and fr.pts >= start):
                        yield fr

            picked = await sample_frames(_from(seconds), count=count, every=every)

        if not picked:
            return types.CallToolResult(
                content=[types.TextContent(type="text", text=f"no frame from {name}")],
                isError=True,
            )
        return [
            types.ImageContent(
                type="image",
                data=base64.b64encode(frame_to_jpeg(fr)).decode("ascii"),
                mimeType="image/jpeg",
            )
            for fr in picked
        ]

    # Background subscriptions: a start/read/stop trio so an event's messages
    # accumulate BETWEEN tool calls (a plain collect would only capture during its own
    # in-flight window). A start spawns a background task that fills the event's
    # form (broker/topic) once, subscribes, and buffers into a bounded ring as
    # messages arrive; read drains what accumulated since the last read; stop
    # cancels. Bounded ring so a firehose can't exhaust memory; a dropped counter
    # makes a fallen-behind reader visible rather than silently lossy. In-session
    # only (the ring lives in this process); durable cross-restart buffering is a
    # store's job, not the client's.
    _subs: dict[str, dict] = {}
    _sub_counter = [0]
    _sub_ring = 200

    # Pending approvals: when a gated call can't be confirmed by an elicitation
    # dialog (the client has none), it is parked here under a token, and the user
    # completes it by calling the approve tool. This makes the human-in-the-loop
    # work on any client, not only elicitation-capable ones. The token is a
    # random secret (never a guessable sequence: on a shared HTTP transport a
    # predictable token would let one caller release another's parked call) and
    # each entry expires after _APPROVAL_TTL_S.
    _pending: dict[str, dict] = {}

    async def _sub_pump(sub_id: str, tool: str, sub_args: dict) -> None:
        state = _subs[sub_id]
        try:
            stream = await client.subscribe(tool, sub_args)
            state["stream"] = stream
            async for value in stream:
                ring: collections.deque = state["ring"]
                if len(ring) == ring.maxlen:
                    state["dropped"] += 1  # this append evicts an unread message
                state["seq"] += 1
                ring.append((state["seq"], value))
        except asyncio.CancelledError:
            raise
        except Exception:
            state["ended"] = True
            logger.warning("background subscription %s stopped", sub_id, exc_info=True)

    async def _start_subscription(args: dict) -> Any:
        thing_id = str(args.get("thing_id") or "")
        event = str(args.get("event") or "")
        sub_args = dict(args.get("arguments") or {})
        thing = next((t for t in client.things if thing_slug(t.id) == thing_id), None)
        if thing is None:
            return {"error": f"no Thing {thing_id!r}"}
        if event not in thing.events:
            return {"error": f"no event {event!r} on {thing_id!r}", "events": sorted(thing.events)}
        _sub_counter[0] += 1
        sub_id = f"{thing_id}:{event}:{_sub_counter[0]}"
        _subs[sub_id] = {
            "ring": collections.deque(maxlen=_sub_ring),
            "dropped": 0,
            "seq": 0,
            "ended": False,
            "stream": None,
            "thing_id": thing_id,
            "event": event,
        }
        tool = _tool_name(thing.id, event)
        _subs[sub_id]["task"] = asyncio.create_task(_sub_pump(sub_id, tool, sub_args))
        return {
            "subscription_id": sub_id,
            "thing_id": thing_id,
            "event": event,
            "note": (
                "buffering in the background; call read_subscription to drain, "
                "stop_subscription to end"
            ),
        }

    async def _read_subscription(args: dict) -> Any:
        sub_id = str(args.get("subscription_id") or "")
        state = _subs.get(sub_id)
        if state is None:
            return {"error": f"no subscription {sub_id!r}", "active": sorted(_subs)}
        ring: collections.deque = state["ring"]
        batch = list(ring)
        ring.clear()
        dropped = state["dropped"]
        state["dropped"] = 0
        return {
            "subscription_id": sub_id,
            "messages": [v for _, v in batch],
            "count": len(batch),
            "dropped": dropped,  # messages shed since last read (ring overflow)
            "seq": batch[-1][0] if batch else state["seq"],
            "ended": state["ended"],  # the source stream closed; no more will arrive
        }

    async def _stop_subscription(args: dict) -> Any:
        sub_id = str(args.get("subscription_id") or "")
        state = _subs.pop(sub_id, None)
        if state is None:
            return {"error": f"no subscription {sub_id!r}"}
        task = state.get("task")
        if task is not None:
            task.cancel()
        stream = state.get("stream")
        aclose = getattr(stream, "aclose", None) if stream is not None else None
        if aclose is not None:
            # Teardown: a stream that errors while closing is already being torn
            # down, so the failure has nowhere useful to go.
            with contextlib.suppress(Exception):
                await aclose()
        return {"subscription_id": sub_id, "stopped": True, "remaining": len(state["ring"])}

    def _gateway_connect_target(verb: str, args: dict) -> str | None:
        """The flat tool name a gateway verb ultimately drives, for the on-demand
        connect check. ``invoke_action``/``read_property``/``write_property`` name
        their target Thing and affordance in the arguments; map them to the same
        ``<slug>__<name>`` the flat route would use so a Thing needing sign in is
        recognized. Returns None when the target can't be resolved (the verb then
        runs and the projection returns a clear not-found error)."""
        thing_id = str(args.get("thing_id") or "")
        affordance = str(args.get("action") or args.get("property") or args.get("event") or "")
        if not thing_id or not affordance:
            return None
        for t in client.things:
            if thing_slug(t.id) == thing_id:
                return _tool_name(t.id, affordance)
        return None

    def _tool_result(payload: Any) -> types.CallToolResult:
        """Wrap a runtime result as an MCP tool result: text for any client,
        structured content for those that use it, and ``isError`` when the
        runtime reports a failure (so a model is not told a failed call
        succeeded)."""
        is_error = isinstance(payload, dict) and "error" in payload
        structured = payload if isinstance(payload, dict) else {"result": payload}
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=to_text(payload))],
            structuredContent=structured,
            isError=is_error,
        )

    async def _run_gated_call(
        tool: str, args: dict, *, bypass_approval: bool = False, call_client: Any = None
    ) -> types.CallToolResult:
        """Run a tool through the gateway or the flat client, catching the
        can't-elicit approval signal. On that signal the call is parked under a
        token and a needs_approval envelope is returned, so the user can confirm
        via the approve tool (works on clients with no elicitation dialog).

        ``bypass_approval`` runs the call with the approval gate satisfied for
        THIS call only, used to replay a call the user already approved via the
        approve tool. The policy/authorization gate is NOT bypassed; only the
        human confirm is. The bypass is scoped to a per-call client clone, never
        the shared client, so a concurrent unrelated gated call on the same
        transport still faces the real approver. ``call_client`` is the per-call
        (caller-scoped) client; defaults to the server-level base client."""
        call_client = call_client if call_client is not None else client
        call_gateway = gateway
        if bypass_approval:
            # Route this one call through a clone whose approver auto-confirms;
            # the shared client's gate is untouched. The PDP (policy) still runs.
            async def _yes(_req: Any) -> bool:
                return True

            call_client = client.approving(_yes)
            if gateway is not None:
                call_gateway = call_client.gateway()
        try:
            if call_gateway is not None and tool in _gateway_names:
                return _tool_result(await call_gateway.call_tool(tool, args))
            return _tool_result(await call_client.call_tool(tool, args))
        except _NeedsManualApproval:
            if not _approvals_on:
                # Shouldn't happen (gate off => no approver raises), but fail safe.
                return _tool_result({"error": "approval required but the gate is off"})
            token = secrets.token_urlsafe(32)
            _pending[token] = {"tool": tool, "args": args, "created": time.monotonic()}
            summary = tool
            if isinstance(args, dict) and args.get("thing_id") and args.get("action"):
                summary = f"{args['action']} on {args['thing_id']}"
            return _tool_result(
                {
                    "needs_approval": True,
                    "approval_token": token,
                    "action": summary,
                    "message": (
                        "This action changes external state and needs your confirmation. "
                        "If the user approves, call approve with this approval_token; "
                        "otherwise do not."
                    ),
                }
            )

    @server.call_tool()
    async def call_tool(tool: str, args: dict) -> Any:
        args = args or {}
        try:
            session = server.request_context.session
        except Exception:
            session = None
        # Re-scope to the request's caller when the transport carried one (HTTP
        # bearer, validated by the serve_http guard): the PDP then decides against
        # the caller, never implicitly against the bridge's server-level identity.
        # Nonlocal: the closure's setup reads the base client; rebinding a local
        # would shadow it.
        request_client = _scoped_client(client, server)
        # The explicit connect tool: the agent (or the user) drives a sign in.
        if tool == CONNECT_TOOL:
            return _tool_result(await connect_tool(client, args, session))
        # Connect a user-authorized Thing on demand: if this tool needs a sign in
        # the store does not have yet, confirm and run the one-time browser consent
        # locally, so the agent never handles the token. In gateway mode the verb
        # is generic (invoke_action/read_property/write_property) and the target
        # Thing lives in the arguments, so resolve the underlying flat tool name
        # first, else the connect check cannot find the Thing that needs auth.
        connect_target = tool
        if gateway is not None and tool in _gateway_names and tool not in _bg_sub_names:
            connect_target = _gateway_connect_target(tool, args) or tool
        connect_err = await ensure_connected(client, connect_target, session)
        if connect_err is not None:
            return _tool_result({"error": connect_err})
        if tool in media_tools:
            return await _snapshot(media_tools[tool], args)
        # Gateway snapshot verb: resolve thing_id + affordance to the media name,
        # then reuse the same _snapshot path the per-Thing tool uses.
        if tool == "snapshot" and gateway is not None:
            thing_id = str(args.get("thing_id") or "")
            affordance = str(args.get("affordance") or "")
            thing = next((t for t in client.things if thing_slug(t.id) == thing_id), None)
            if thing is None:
                return _tool_result({"error": f"no Thing {thing_id!r}"})
            media_name = _tool_name(thing.id, affordance)
            if media_name not in set(client.list_media()):
                return _tool_result(
                    {
                        "error": f"{affordance!r} on {thing_id!r} is not a media stream",
                        "media": [m for m in client.list_media() if m.startswith(thing_id + "__")],
                    }
                )
            # _snapshot reads uriVariables from its args dict; pass arguments merged
            # with the frame controls (seconds/frames/every).
            snap_args = dict(args.get("arguments") or {})
            for k in ("seconds", "frames", "every"):
                if k in args:
                    snap_args[k] = args[k]
            return await _snapshot(media_name, snap_args)
        # Background-subscription verbs, available in both modes: buffer an event's
        # messages between calls, drain on demand.
        if tool == "start_subscription":
            return _tool_result(await _start_subscription(args))
        if tool == "read_subscription":
            return _tool_result(await _read_subscription(args))
        if tool == "stop_subscription":
            return _tool_result(await _stop_subscription(args))
        # The approve tool: run a call the user just confirmed, with the gate
        # bypassed for THIS call only (the human already said yes).
        if tool == "approve" and _approvals_on:
            # Expire stale entries first, so an abandoned approval cannot sit
            # redeemable forever and an aged token is refused, not run.
            now = time.monotonic()
            for stale in [k for k, v in _pending.items() if now - v["created"] > _APPROVAL_TTL_S]:
                _pending.pop(stale, None)
            token = str(args.get("approval_token") or "")
            parked = _pending.pop(token, None)
            if parked is None:
                return _tool_result(
                    {"error": f"no pending approval {token!r} (it may have expired or already run)"}
                )
            return await _run_gated_call(
                parked["tool"], parked["args"], bypass_approval=True, call_client=request_client
            )
        # Every other tool runs through the gated dispatcher, which turns a
        # can't-elicit approval into a pending-approval envelope + token.
        return await _run_gated_call(tool, args, call_client=request_client)

    # Properties -> readable resources; events -> resources draining the recent
    # pushed payloads. Observable properties and events are also subscribable.
    @server.list_resources()
    async def list_resources() -> list[types.Resource]:
        def _prop_resource(prop_name: str) -> types.Resource:
            prop = client.property_for(prop_name)
            tag = " (observable)" if prop is not None and prop.observable else ""
            return types.Resource(
                uri=AnyUrl(_prop_uri(prop_name)),
                name=prop_name,
                description=f"Property {prop_name}{tag}",
            )

        out = [_prop_resource(prop_name) for prop_name in client.list_properties()]
        out.extend(
            types.Resource(uri=AnyUrl(_event_uri(ev)), name=ev, description=f"Event {ev}")
            for ev in event_names
        )
        return out

    @server.list_resource_templates()
    async def list_resource_templates() -> list[types.ResourceTemplate]:
        # Parameterized reads: a safe action with one uriVariable is exposed as
        # a templated resource the client fills (e.g. thing://<tool>/{id}).
        return [
            types.ResourceTemplate(
                uriTemplate=f"thing://{nm}/{{{var}}}",
                name=nm,
                description=f"Read {nm} by {var}.",
            )
            for nm, var in template_reads.items()
        ]

    @server.read_resource()
    async def read_resource(uri: Any) -> str:
        # Same per-call caller rule as call_tool: a resource read is a device
        # read, so it authorizes against the request's caller when one rides in.
        request_client = _scoped_client(client, server)
        u = str(uri)
        if u.startswith("event://"):
            name = u.removeprefix("event://")
            buf = event_log.get(u)
            if not buf:
                return to_text({"event": name, "pending": True})
            batch = list(buf)
            buf.clear()
            # Drain: every occurrence since the last read, in order. ``seq`` is
            # the last delivered sequence number; ``dropped`` counts occurrences
            # shed before this read (a burst deeper than the ring), so a gap is
            # visible to the client rather than silent.
            return to_text(
                {
                    "event": name,
                    "values": [v for _, v in batch],
                    "count": len(batch),
                    "seq": batch[-1][0],
                    "dropped": event_dropped.pop(u, 0),
                }
            )
        if u.startswith("thing://"):
            rest = u.removeprefix("thing://")
            if "/" in rest:
                # a templated read: thing://<tool>/<value> -> invoke read action
                tool, value = rest.split("/", 1)
                if tool in template_reads:
                    return to_text(await request_client.invoke(tool, {template_reads[tool]: value}))
                return to_text({"error": f"unknown resource: {u}"})
            return to_text(await request_client.read_property(rest))
        return to_text({"error": f"unknown resource: {u}"})

    async def _pump(uri: str, name: str, session: Any) -> None:
        """Relay a subscription onto MCP and notify the client that the resource
        changed (it then re-reads). Event payloads are buffered in a bounded ring
        so a burst is delivered whole on the next read; observable properties
        carry no buffer (their read is live). Always deregisters on exit, so a
        stream that ends (or a dropped connection) leaves the resource
        subscribable again."""
        is_event = uri.startswith("event://")
        try:
            stream = await client.subscribe(name)
            async for value in stream:
                if is_event:
                    buf = event_log.setdefault(uri, collections.deque(maxlen=history))
                    if len(buf) == history:
                        # The append below evicts an unread payload: a real gap.
                        event_dropped[uri] = event_dropped.get(uri, 0) + 1
                    event_seq[uri] = event_seq.get(uri, 0) + 1
                    buf.append((event_seq[uri], value))
                await session.send_resource_updated(uri)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("subscription relay for %s stopped", uri, exc_info=True)
        finally:
            pumps.pop(uri, None)

    @server.subscribe_resource()
    async def subscribe_resource(uri: Any) -> None:
        u = str(uri)
        name = subscribable.get(u)
        if name is None or u in pumps:
            return  # not subscribable, or already relaying
        try:
            session = server.request_context.session
        except Exception:
            return
        pumps[u] = asyncio.create_task(_pump(u, name, session))

    @server.unsubscribe_resource()
    async def unsubscribe_resource(uri: Any) -> None:
        task = pumps.pop(str(uri), None)
        if task is not None:
            task.cancel()

    # tc:PromptTemplate actions -> prompts
    @server.list_prompts()
    async def list_prompts_handler() -> list[types.Prompt]:
        return [
            types.Prompt(
                name=p["name"],
                description=p.get("description", ""),
                arguments=[
                    types.PromptArgument(
                        name=a["name"],
                        description=a.get("description", ""),
                        required=a.get("required", False),
                    )
                    for a in p.get("arguments", [])
                ],
            )
            for p in list_prompts(client)
        ]

    @server.get_prompt()
    async def get_prompt_handler(name: str, arguments: dict | None) -> types.GetPromptResult:
        # Prompt templates resolve through ThingClient.invoke: same per-call
        # caller rule as call_tool.
        request_client = _scoped_client(client, server)
        messages = await get_prompt(request_client, name, arguments or {})
        return types.GetPromptResult(
            messages=[
                types.PromptMessage(
                    role=m.get("role", "user"),
                    content=types.TextContent(type="text", text=str(m.get("content", ""))),
                )
                for m in messages
            ]
        )

    return server


def client_from_registry(
    registry: Any,
    credentials: dict | None = None,
    approve_when: ApprovePolicy = "declared",
    verbose: bool = False,
) -> ThingClient:
    """Build one ThingClient over all the TDs a registry yields, with the
    bindings whose deps are installed (local always; http/mqtt if
    importable). `registry` is anything with a fetch() -> list[dict].
    ``approve_when`` sets the trust policy (the MCP server wires the approver).

    ``verbose`` prints a startup line naming any bound local handlers; it is off
    by default so a piped ``thingctx list``/``invoke`` emits only its result. The
    MCP server (a long-running process, not a pipe) sets it.

    A Thing whose forms are ``local://`` needs a live in-process object; the
    binary binds one per Thing from the ``thingctx.local_handlers`` entry point
    group, keyed by Thing slug. Only handlers for Things present in this
    registry are imported. A single handler is bound directly (so its events
    push as usual); several are bound per slug so colliding action names stay
    distinct."""
    tds = registry.fetch()
    present = {thing_slug(td["id"]): td for td in tds if isinstance(td, dict) and td.get("id")}
    handlers = discover_local_handlers(set(present))
    if len(handlers) == 1 and len(present) == 1:
        local = LocalBinding(next(iter(handlers.values())))
    else:
        local = LocalBinding()
        for slug, handler in handlers.items():
            local.register_thing(slug, handler)
    if handlers and verbose:
        print(  # noqa: T201  # CLI output
            f"thingctx-mcp: bound local handler(s) for {', '.join(sorted(handlers))}",
            file=sys.stderr,
        )
    bindings: list[Any] = [local]
    # THINGCTX_BLOCK_PRIVATE=1 refuses outbound requests to private, loopback,
    # and link-local hosts (cloud metadata included). Off by default: a laptop
    # operator legitimately drives LAN devices; a server/gateway operator sets
    # it to close SSRF from untrusted TDs or arguments.
    block_private = (os.environ.get("THINGCTX_BLOCK_PRIVATE") or "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    # Register a transport only when its optional dependency is importable, so a
    # call on a missing-dep transport gets a clean no-binding result rather than
    # a raw ImportError at call time. The heavy deps import lazily inside the
    # bindings, so importing the binding class alone cannot reveal a missing dep;
    # probe the dependency module directly instead.
    if importlib.util.find_spec("httpx") is not None:
        from thingctx.bindings import HttpBinding  # noqa: PLC0415

        bindings.append(HttpBinding(credentials=credentials or {}, block_private=block_private))
    if importlib.util.find_spec("paho") is not None:
        from thingctx.bindings import MqttBinding  # noqa: PLC0415

        bindings.append(MqttBinding())
    if importlib.util.find_spec("av") is not None:
        from thingctx.bindings.builtin.media import MediaBinding  # noqa: PLC0415

        bindings.append(MediaBinding(credentials=credentials or {}, block_private=block_private))
    # THINGCTX_POLICY picks a coarse per-operation posture: read-only or
    # full. THINGCTX_IDENTITY (optional) gives the agent a named principal so the
    # decision, the audit, and any AuthZEN subject carry WHO acted, not just WHAT was
    # allowed. When either is set, wire a PDP so a denied op is refused before the
    # service is touched; unset means no PDP (previous behavior, unchanged). Build the
    # PDP's closed vocabulary from these TDs up front (the client does not rebuild it at
    # construction).
    pdp = None
    identity = None
    policy = os.environ.get("THINGCTX_POLICY")
    agent_identity = os.environ.get("THINGCTX_IDENTITY")
    if policy or agent_identity:
        # authz.pep imports runtime, which this server imports, so importing the
        # authz package at load would cycle; the kernel is reached on use instead.
        from thingctx.authz.pdp import (  # noqa: PLC0415
            GrantSource,
            LocalPolicyGrantSource,
            PolicyDecisionPoint,
            StaticGrantSource,
        )
        from thingctx.authz.vocabulary import build_vocabulary  # noqa: PLC0415

        things = [parse_thing(td) for td in tds if isinstance(td, dict)]
        # An identity-free posture (policy only) grants the preset wildcard; an
        # identity binds the SAME preset grant to a named role, so the principal
        # appears in the decision and the audit. Default an identity-only run to
        # read-only (a named agent with no stated posture reads, never writes).
        preset = policy or "read-only"
        # Build the preset grant ONCE (safe-action aware for read-only) via
        # StaticGrantSource, then either serve it directly (no identity) or bind it to a
        # named role (identity). Passing ``things`` lets read-only permit safe actions.
        static = StaticGrantSource(preset, things=things)
        grants: GrantSource
        if agent_identity:
            # The identity is a claims dict: its name is the subject and its role,
            # so a role -> grant map keys the fine grant off the coarse preset.
            identity = {"sub": agent_identity, "roles": [agent_identity]}
            grants = LocalPolicyGrantSource({agent_identity: static.grants})
        else:
            grants = static
        pdp = PolicyDecisionPoint(build_vocabulary(things), grants)
        if verbose:
            print(f"thingctx-mcp: operation policy = {preset}", file=sys.stderr)  # noqa: T201  # CLI output
            if agent_identity:
                print(f"thingctx-mcp: agent identity = {agent_identity}", file=sys.stderr)  # noqa: T201  # CLI output
    return ThingClient(
        tds=tds, bindings=bindings, approve_when=approve_when, pdp=pdp, identity=identity
    )


def _build_server(registry: Any) -> Server:
    """Build the MCP server over a registry of TDs, shared by every transport.

    Per-Thing secrets are read from the environment (THINGCTX_TOKEN_<SLUG>)
    and bound to each Thing's declared security scheme, so authenticated
    surfaces are drivable without baking secrets into any TD.
    """
    creds = _credentials_from_env()
    # Trust policy from the environment; default "declared" honors exactly what
    # each TD marks risky. An unrecognized value clamps to the safe default rather
    # than degrading silently downstream. The server wires an elicitation approver,
    # so a gated tool prompts the client user to confirm before it runs.
    raw_when = os.environ.get("THINGCTX_APPROVE_WHEN", "declared")
    # The membership test IS the validation; mypy does not narrow `in` over a
    # Literal, hence the cast.
    approve_when = cast(
        "ApprovePolicy",
        raw_when if raw_when in ("declared", "destructive", "all", "never") else "declared",
    )
    client = client_from_registry(
        registry, credentials=creds, approve_when=approve_when, verbose=True
    )
    if creds:
        print(  # noqa: T201  # CLI output
            f"thingctx-mcp: loaded {len(creds)} credential(s) for {', '.join(sorted(creds))}",
            file=sys.stderr,
        )
    print(f"thingctx-mcp: approval policy = {approve_when}", file=sys.stderr)  # noqa: T201  # CLI output
    # build_mcp_server resolves and prints the effective tool mode (auto -> flat/gateway
    # by fleet size), so no mode line here to avoid a stale/duplicate report.
    n = len(client.things)
    name = client.things[0].title if n == 1 else f"things ({n})"
    return build_mcp_server(client, name=name or "things")


async def serve(registry: Any) -> None:
    """Run the MCP server over stdio (the local, one-per-session transport)."""
    # optional dep, kept local so the core imports without the extra
    from mcp.server.stdio import stdio_server  # noqa: PLC0415

    server = _build_server(registry)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def _is_loopback_host(host: str) -> bool:
    return (host or "").strip().lower() in ("127.0.0.1", "localhost", "::1")


# The Host values a client on this machine sends to a loopback bind, bare or with
# any port. The loopback origins are these behind http://.
_LOOPBACK_HOSTS = ("127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*")


def _listed(value: str, allowed: Sequence[str]) -> bool:
    """Whether a Host or Origin value is on an allowlist of lower case entries.

    An entry that ends in ``:*`` matches its name with any numeric port. Any
    other entry matches the whole value.
    """
    value = value.lower()
    for entry in allowed:
        if entry.endswith(":*"):
            port = value.removeprefix(entry[:-1])
            if port != value and port.isascii() and port.isdecimal():
                return True
        elif value == entry:
            return True
    return False


def _guard_http_forgery(
    app: Any, host: str, *, allowed_hosts: Sequence[str], allowed_origins: Sequence[str]
) -> Any:
    """Wrap the ASGI app so a request a web page can forge is refused first.

    A page in the user's browser can reach this server, directly or by DNS
    rebinding. These checks run before the bearer guard and any MCP session:

    - ``Origin`` not accepted: 403. A loopback bind accepts the loopback
      origins; ``allowed_origins`` adds more on any bind. A request with no
      ``Origin`` passes: a client that is not a browser sends none, and neither
      does a browser on a plain GET.
    - ``Host`` not exactly one known name: 421, which stops a rebinding page's
      GET. The known names are the loopback names on a loopback bind, plus
      ``allowed_hosts`` on any bind once it lists some. A bind off loopback with
      no ``allowed_hosts`` does not check ``Host``.
    - No ``Mcp-Session-Id`` on anything but a POST: 400, so a page's GET opens
      no session.
    - A WebSocket handshake: refused. The transport has no such endpoint, and
      any page can open one.
    """
    # optional dep, kept local so the core imports without the extra
    from starlette.responses import PlainTextResponse  # noqa: PLC0415

    loopback = _is_loopback_host(host)
    origins = [
        *((f"http://{name}" for name in _LOOPBACK_HOSTS) if loopback else ()),
        *(origin.lower() for origin in allowed_origins),
    ]
    hosts = (
        [*_LOOPBACK_HOSTS, *(name.lower() for name in allowed_hosts)]
        if loopback or allowed_hosts
        else None
    )

    async def wrapped(scope: Any, receive: Any, send: Any) -> None:
        kind = scope.get("type")
        if kind == "websocket":
            await send({"type": "websocket.close"})
            return
        if kind != "http":
            await app(scope, receive, send)
            return

        def sent(name: bytes) -> list[str]:
            return [v.decode("latin-1") for k, v in scope.get("headers") or [] if k.lower() == name]

        origin, named = sent(b"origin"), sent(b"host")
        if not all(_listed(value, origins) for value in origin):
            logger.warning("refused a request with Origin %.200r", origin)
            refusal = PlainTextResponse("Invalid Origin header", status_code=403)
        elif hosts is not None and not (len(named) == 1 and _listed(named[0], hosts)):
            logger.warning("refused a request with Host %.200r", named)
            refusal = PlainTextResponse("Invalid Host header", status_code=421)
        elif scope.get("method") != "POST" and not sent(b"mcp-session-id"):
            refusal = PlainTextResponse("Bad Request: Missing session ID", status_code=400)
        else:
            await app(scope, receive, send)
            return
        await refusal(scope, receive, send)

    return wrapped


def _csv_env(name: str) -> list[str]:
    return [item.strip() for item in (os.environ.get(name) or "").split(",") if item.strip()]


def _default_block_private_when_exposed(host: str) -> None:
    """On a non-loopback bind, default outbound private-address blocking on.

    A hosted or exposed server drives untrusted TDs and arguments over this
    process's network position, which is where SSRF bites. The laptop default
    leaves ``THINGCTX_BLOCK_PRIVATE`` off so LAN devices stay reachable; that
    default is wrong once the bind is public. Turn it on unless the operator
    made an explicit choice either way (a trusted-LAN gateway can still set
    ``THINGCTX_BLOCK_PRIVATE=0`` to override)."""
    if _is_loopback_host(host):
        return
    if (os.environ.get("THINGCTX_BLOCK_PRIVATE") or "").strip() != "":
        return  # operator chose explicitly; do not override
    os.environ["THINGCTX_BLOCK_PRIVATE"] = "1"
    print(  # noqa: T201  # CLI output
        "thingctx-mcp: non-loopback bind; defaulting THINGCTX_BLOCK_PRIVATE=1 to "
        "refuse outbound requests to private and metadata addresses. Set it to 0 "
        "explicitly for a trusted-LAN gateway that must reach private hosts.",
        file=sys.stderr,
    )


def _check_http_exposure(host: str) -> None:
    """Warn (or refuse) when the HTTP transport binds a non-loopback host.

    The streamable-http endpoint authenticates only when a token guard is
    configured (``THINGCTX_TOKEN_GUARD``; loopback stays open by default), so
    binding beyond loopback without one hands the whole tool surface, driven
    with this process's credentials, to anyone who can reach the port. A warning
    (not a refusal) keeps a deploy behind an authenticating reverse proxy
    working; setting ``THINGCTX_REQUIRE_AUTH=1`` turns the same condition into a
    startup error for operators who want the hard stop."""
    if _is_loopback_host(host):
        return
    if (os.environ.get("THINGCTX_TOKEN_GUARD") or "").strip():
        return  # inbound token validation is configured
    if (os.environ.get("THINGCTX_REQUIRE_AUTH") or "").strip().lower() in ("1", "true", "yes"):
        raise SystemExit(
            "thingctx-mcp: refusing to serve HTTP on a non-loopback host: "
            "THINGCTX_REQUIRE_AUTH=1 is set and no inbound token guard is "
            "configured (THINGCTX_TOKEN_GUARD). Bind 127.0.0.1, configure a "
            "guard, or put an authenticating reverse proxy in front and unset "
            "THINGCTX_REQUIRE_AUTH."
        )
    print(  # noqa: T201  # CLI output
        "thingctx-mcp: WARNING: serving HTTP on a non-loopback host with NO inbound "
        "authentication. Anyone who can reach this port can drive every exposed tool "
        "with this process's credentials. Do not expose it to an untrusted network; "
        "set THINGCTX_TOKEN_GUARD=entra (or cloudflare) or put an authenticating "
        "reverse proxy or gateway guard in front. Set THINGCTX_REQUIRE_AUTH=1 to "
        "make this condition fatal.",
        file=sys.stderr,
    )


def _http_guard_from_env(host: str) -> tuple[Any, bool] | None:
    """Build the inbound token guard for the HTTP transport from the environment.

    ``THINGCTX_TOKEN_GUARD`` selects the provider: ``entra`` (EntraGatewayGuard;
    needs ``THINGCTX_ENTRA_TENANT_ID`` + ``THINGCTX_ENTRA_AUDIENCE``) or
    ``cloudflare`` (CloudflareAccessGuard; needs ``THINGCTX_CLOUDFLARE_TEAM`` +
    ``THINGCTX_CLOUDFLARE_AUDIENCE``). Returns ``(guard, allow_anonymous)``;
    anonymous requests stay open on a loopback bind and are refused on a
    non-loopback bind (fail closed where the exposure is real). Returns None
    when no guard is configured (the default: behavior exactly as before).
    """
    provider = (os.environ.get("THINGCTX_TOKEN_GUARD") or "").strip().lower()
    if not provider:
        return None
    from thingctx import identity  # noqa: PLC0415 (optional path, imported on use)

    if provider == "entra":
        guard: Any = identity.EntraGatewayGuard(
            tenant_id=_require_env("THINGCTX_ENTRA_TENANT_ID", provider),
            audience=_require_env("THINGCTX_ENTRA_AUDIENCE", provider),
        )
    elif provider == "cloudflare":
        guard = identity.CloudflareAccessGuard(
            team_domain=_require_env("THINGCTX_CLOUDFLARE_TEAM", provider),
            audience=_require_env("THINGCTX_CLOUDFLARE_AUDIENCE", provider),
        )
    else:
        raise SystemExit(
            f"thingctx-mcp: THINGCTX_TOKEN_GUARD={provider!r} is not a known guard "
            "provider (want 'entra' or 'cloudflare')."
        )
    return guard, _is_loopback_host(host)


def _require_env(name: str, provider: str) -> str:
    value = (os.environ.get(name) or "").strip()
    if not value:
        raise SystemExit(f"thingctx-mcp: THINGCTX_TOKEN_GUARD={provider!r} needs {name} set.")
    return value


def _guard_http_app(app: Any, guard: Any, *, allow_anonymous: bool) -> Any:
    """Wrap the Starlette app with inbound bearer validation (fail closed).

    Every POST carrying an MCP message is checked: a valid token's verified
    claims (from the guard, never a header parsed by hand) are stashed at
    ``scope["thingctx.identity"]`` for :func:`_scoped_client` to re-guard the
    bridged client with; a missing, malformed, or rejected token is refused
    before any MCP session work runs. When anonymous requests are allowed
    (loopback default) an absent header passes through with no identity, which
    falls back to the server-level identity, exactly as before."""
    from starlette.responses import JSONResponse  # noqa: PLC0415

    from thingctx.identity.jwt_guard import AuthorizationError  # noqa: PLC0415

    async def wrapped(scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await app(scope, receive, send)
            return
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        raw = headers.get(b"authorization", b"").decode("latin-1").strip()
        token = raw.removeprefix("Bearer ").strip() if raw.lower().startswith("bearer ") else ""
        if not token:
            if allow_anonymous:
                await app(scope, receive, send)
                return
            await _deny(scope, receive, send, "missing bearer token")
            return
        try:
            claims = await guard.validate(token)
        except AuthorizationError as exc:
            await _deny(scope, receive, send, str(exc))
            return
        scope["thingctx.identity"] = claims
        await app(scope, receive, send)

    async def _deny(scope: Any, receive: Any, send: Any, reason: str) -> None:
        response = JSONResponse({"error": f"authorization denied: {reason}"}, status_code=401)
        await response(scope, receive, send)

    return wrapped


def serve_http(
    registry: Any,
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
    guard: Any = None,
    allow_anonymous: bool | None = None,
    allowed_hosts: Sequence[str] = (),
    allowed_origins: Sequence[str] = (),
) -> None:
    """Run the MCP server over streamable HTTP (the remote transport).

    A long lived server that many callers reach by URL, for a hosted gateway or a
    cloud agent runtime that only accepts a remote MCP endpoint. streamable-http is
    the go forward remote transport; legacy SSE is not served. Bind 0.0.0.0 in a
    container; keep 127.0.0.1 as the default so a bare run is not exposed by accident.
    Pass ``guard`` (a thingctx.identity guard, e.g. EntraGatewayGuard) to validate
    each request's bearer token and authorize every bridged call against THAT
    caller; without one the endpoint performs no inbound authentication and a
    non-loopback bind warns at startup, refusing when ``THINGCTX_REQUIRE_AUTH=1``.

    What a web page can forge is refused before the guard and before any
    session, by the rules in :func:`_guard_http_forgery`. ``allowed_origins``
    and ``allowed_hosts`` add to what it accepts: list the names a proxy or
    tunnel in front presents, and the origin of a page that calls this server.
    An entry is an exact value, or ends in ``:*`` for any port.
    """
    # optional dep, kept local so the core imports without the extra
    import uvicorn  # noqa: PLC0415
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager  # noqa: PLC0415
    from starlette.applications import Starlette  # noqa: PLC0415
    from starlette.routing import Mount  # noqa: PLC0415

    _check_http_exposure(host)
    # Set the block_private default from the bind posture before _build_server,
    # which constructs the bindings that read THINGCTX_BLOCK_PRIVATE.
    _default_block_private_when_exposed(host)
    server = _build_server(registry)
    manager = StreamableHTTPSessionManager(app=server)

    @contextlib.asynccontextmanager
    async def lifespan(app: Any) -> AsyncIterator[None]:
        async with manager.run():
            yield

    async def handle(scope: Any, receive: Any, send: Any) -> None:
        # The session manager wants the raw ASGI at the mount root; Mount at / (not
        # /mcp) so the client posts to the base URL with no trailing-slash redirect.
        await manager.handle_request(scope, receive, send)

    app = Starlette(routes=[Mount("/", app=handle)], lifespan=lifespan)
    if guard is not None:
        app_allow_anonymous = (
            _is_loopback_host(host) if allow_anonymous is None else allow_anonymous
        )
        app = _guard_http_app(
            app,
            guard,
            allow_anonymous=app_allow_anonymous,
        )
    app = _guard_http_forgery(
        app, host, allowed_hosts=allowed_hosts, allowed_origins=allowed_origins
    )
    if not (_is_loopback_host(host) or allowed_hosts):
        print(  # noqa: T201  # CLI output
            "thingctx-mcp: Host is not checked on this bind. Set "
            "THINGCTX_MCP_ALLOWED_HOSTS to the names clients reach this server under "
            "to check it.",
            file=sys.stderr,
        )
    print(f"thingctx-mcp: serving streamable-http on http://{host}:{port}/", file=sys.stderr)  # noqa: T201  # CLI output
    uvicorn.run(app, host=host, port=port, log_level="warning")


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="thingctx-mcp",
        description="Serve a fleet of W3C WoT Things to an MCP client.",
    )
    parser.add_argument(
        "sources",
        nargs="+",
        metavar="SOURCE",
        help="a TD dir, file, URL, or tdd:url; one or more.",
    )
    parser.add_argument(
        "--http",
        action="store_true",
        help="serve over streamable HTTP instead of stdio (for a hosted gateway or a "
        "cloud agent runtime that takes a remote MCP URL).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (default 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8080, help="HTTP port (default 8080).")
    args = parser.parse_args()

    registry = from_args(args.sources)
    if args.http:
        guard_pair = _http_guard_from_env(args.host)
        guard, allow_anonymous = guard_pair if guard_pair is not None else (None, None)
        serve_http(
            registry,
            host=args.host,
            port=args.port,
            guard=guard,
            allow_anonymous=allow_anonymous,
            allowed_hosts=_csv_env("THINGCTX_MCP_ALLOWED_HOSTS"),
            allowed_origins=_csv_env("THINGCTX_MCP_ALLOWED_ORIGINS"),
        )
    else:
        asyncio.run(serve(registry))


if __name__ == "__main__":
    main()
