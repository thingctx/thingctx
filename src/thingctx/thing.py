# Copyright 2026 The thingctx Authors
# SPDX-License-Identifier: Apache-2.0
"""Parse a WoT Thing Description (JSON) into actions, properties, events,
and their transport bindings. Stdlib only.

Models the W3C WoT Thing Description 1.1 information model
(1.1-12-March-2025): affordances and their forms, the form vocabulary,
per-affordance ``uriVariables``, security scheme variants, Thing-level
bulk-operation forms, and metadata. Unmodeled vendor keys are kept
verbatim on each ``raw`` for extensions to read.
"""

from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Collection
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote, urljoin, urlparse

from thingctx.extensions import VOCAB_URI
from thingctx.validate import assert_valid_td

# The @type of a URI variable that holds the MQTT User Name (MQTT 5.0, section
# 3.1.3.5) of the client's own connection. The client fills it in, so it is never
# a tool parameter.
MQTT_USER_NAME = f"{VOCAB_URI}MqttUserName"


def _text(defn: dict[str, Any], multi_key: str, single_key: str, fallback: str = "") -> str:
    """Resolve a human-readable string, preferring the single-language key
    (``title``/``description``) then a multi-language map (``titles``/
    ``descriptions``), favoring English, then any entry, else ``fallback``."""
    single = defn.get(single_key)
    if single:
        return str(single)
    multi = defn.get(multi_key)
    if isinstance(multi, dict) and multi:
        for lang in ("en", "en-US"):
            if lang in multi:
                return str(multi[lang])
        return str(next(iter(multi.values())))
    return fallback


def _lang_map(defn: dict[str, Any], multi_key: str) -> dict[str, str]:
    """The multi-language map (``titles``/``descriptions``) as a dict."""
    multi = defn.get(multi_key)
    return {str(k): str(v) for k, v in multi.items()} if isinstance(multi, dict) else {}


@dataclass
class WoTLink:
    """A hypermedia link on a Thing (``links``)."""

    href: str
    rel: str | None = None
    type: str | None = None
    anchor: str | None = None
    sizes: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class WoTVersion:
    """Version information (``version``): the TD instance and its model."""

    instance: str | None = None
    model: str | None = None


@dataclass
class WoTForm:
    """A form: the transport binding (href) for an interaction."""

    href: str
    op: tuple[str, ...] = ()
    content_type: str | None = None
    subprotocol: str | None = None  # e.g. longpoll, sse, websub
    content_coding: str | None = None  # e.g. gzip, deflate
    response_type: str | None = None  # expected response contentType
    additional_responses: tuple[dict[str, Any], ...] = ()  # error/extra responses
    security: tuple[str, ...] = ()  # form-level security scheme names (override)
    scopes: tuple[str, ...] = ()  # form-level oauth2 scopes
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def scheme(self) -> str:
        """URI scheme of the href (http, mqtt, ...); local if none."""
        s = urlparse(self.href).scheme
        return s or "local"

    def fill(self, args: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """Substitute {var} placeholders in the href from args, and return
        (href, remaining_args) with the consumed vars removed.

        ``{var}`` percent encodes the value (safe for a path or query segment).
        ``{+var}`` (RFC 6570 reserved expansion) substitutes it verbatim, for
        when the variable *is* a URL; for example a media href that takes any
        source URL as an argument (``"href": "{+url}"``).
        """
        used: set[str] = set()

        def _sub(m: re.Match[str]) -> str:
            key = m.group(1)
            raw = key.startswith("+")
            if raw:
                key = key[1:]
            if key in args:
                used.add(key)
                return str(args[key]) if raw else quote(str(args[key]), safe="")
            return m.group(0)

        href = re.sub(r"\{(\+?[^}]+)\}", _sub, self.href)
        rest = {k: v for k, v in args.items() if k not in used}
        return href, rest


def _filled_form(form: WoTForm, args: dict[str, Any]) -> tuple[WoTForm, dict[str, Any]]:
    """Fill a form's href template from ``args`` and return
    ``(form, remaining_args)``. The form object is replaced only when the href
    actually changed, so a template-free form keeps its identity (no copy per
    call)."""
    href, rest = form.fill(args)
    if href == form.href:
        return form, rest
    return replace(form, href=href), rest


@dataclass
class WoTAction:
    """A callable action on a Thing."""

    name: str
    thing_id: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    idempotent: bool
    forms: tuple[WoTForm, ...]
    safe: bool = False  # no state change (TD ``safe``)
    synchronous: bool | None = None  # None = unspecified
    uri_variables: dict[str, Any] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)
    descriptions: dict[str, str] = field(default_factory=dict)
    # JSON-LD @type annotations (e.g. tc:PromptTemplate). raw keeps the
    # source dict so extensions can read their own fields.
    at_type: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)

    def has_type(self, term: str) -> bool:
        """True if annotated @type term (exact, or local name after a
        prefix:)."""
        return any(
            t == term or t.split(":")[-1] == term.rsplit(":", maxsplit=1)[-1] for t in self.at_type
        )

    def _flag(self, *keys: str) -> bool:
        """True if any of the given keys is truthy in the action's raw def
        (e.g. tc:requiresApproval). Checks the bare key too."""
        for k in keys:
            v = self.raw.get(k)
            if v is None and ":" in k:
                v = self.raw.get(k.split(":")[-1])
            if v:
                return True
        return False

    def _ops(self) -> set[str]:
        ops: set[str] = set()
        for f in self.forms:
            ops.update(f.op)
        return ops

    @property
    def read_only(self) -> bool:
        """Safe to issue without side effects (TD ``safe`` or ``idempotent``)."""
        return self.safe or self.idempotent

    def supports_query(self) -> bool:
        """The TD exposes status query for this (long-running) action
        (``queryaction``)."""
        return "queryaction" in self._ops()

    def supports_cancel(self) -> bool:
        """The TD exposes cancellation for this action (``cancelaction``)."""
        return "cancelaction" in self._ops()

    def requires_approval(self) -> bool:
        """True if the TD gates this action behind human approval
        (tc:requiresApproval, or @type tc:Destructive)."""
        return self._flag("tc:requiresApproval") or self.has_type("tc:Destructive")

    def is_destructive(self) -> bool:
        """True if the action changes/affects the device irreversibly
        (tc:requiresApproval, @type tc:Destructive, or a non-idempotent
        non-safe action). Used for MCP destructiveHint."""
        return self.requires_approval() or not self.read_only

    def primary_form(self, *, prefer: tuple[str, ...] = ()) -> WoTForm | None:
        """Pick a form by preferred transport scheme order; else the
        first."""
        for scheme in prefer:
            for f in self.forms:
                if f.scheme == scheme:
                    return f
        return self.forms[0] if self.forms else None


@dataclass
class WoTProperty:
    """A property: typed Thing state."""

    name: str
    thing_id: str
    description: str
    schema: dict[str, Any]
    readable: bool
    writable: bool
    observable: bool
    forms: tuple[WoTForm, ...]
    uri_variables: dict[str, Any] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)
    descriptions: dict[str, str] = field(default_factory=dict)
    at_type: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)

    def primary_form(self, *, prefer: tuple[str, ...] = ()) -> WoTForm | None:
        for scheme in prefer:
            for f in self.forms:
                if f.scheme == scheme:
                    return f
        return self.forms[0] if self.forms else None


@dataclass
class WoTEvent:
    """An event the Thing emits."""

    name: str
    thing_id: str
    description: str
    data_schema: dict[str, Any] | None
    forms: tuple[WoTForm, ...]
    subscription_schema: dict[str, Any] | None = None  # subscribe-time params
    data_response_schema: dict[str, Any] | None = None  # per-notification response
    cancellation_schema: dict[str, Any] | None = None  # unsubscribe-time params
    uri_variables: dict[str, Any] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)
    descriptions: dict[str, str] = field(default_factory=dict)
    at_type: tuple[str, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict)

    def primary_form(self, *, prefer: tuple[str, ...] = ()) -> WoTForm | None:
        for scheme in prefer:
            for f in self.forms:
                if f.scheme == scheme:
                    return f
        return self.forms[0] if self.forms else None


@dataclass
class WoTSecurityScheme:
    """A declared auth scheme. The secret is supplied at runtime, not in
    the TD."""

    name: str
    scheme: str  # one of: basic, digest, apikey, bearer, psk, oauth2, auto, combo, nosec
    in_: str = "header"  # credential location: header, query, body, cookie, uri, auto
    key_name: str = "Authorization"  # header/query/cookie name (basic/digest/apikey/bearer)
    # bearer / digest specifics
    alg: str = ""  # bearer signing alg (e.g. ES256)
    format_: str = ""  # bearer token format (e.g. jwt, jwk)
    qop: str = ""  # digest quality of protection (auth, auth-int)
    # psk
    identity: str = ""
    # oauth2 (the TD declares the endpoints; the client supplies client creds)
    flow: str = ""  # client_credentials, password, code, ...
    token: str = ""  # token endpoint URL
    authorization: str = ""  # authorization endpoint URL
    refresh: str = ""  # refresh endpoint URL
    scopes: tuple[str, ...] = ()
    proxy: str = ""  # URI of a proxy that secures the resource
    # combo: a composite of other named schemes
    combo_kind: str = ""  # "oneOf" or "allOf"
    combo_of: tuple[str, ...] = ()  # referenced scheme names
    # The full security-definition dict, verbatim. Carries vendor/extension
    # fields (e.g. an AWS region/service, a custom scheme's settings) so that
    # custom auth strategies can read whatever the TD declared.
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class WoTThing:
    """A parsed Thing Description."""

    id: str
    title: str
    description: str
    actions: dict[str, WoTAction]
    properties: dict[str, WoTProperty] = field(default_factory=dict)
    events: dict[str, WoTEvent] = field(default_factory=dict)
    security: tuple[str, ...] = ()  # active scheme names
    security_schemes: dict[str, WoTSecurityScheme] = field(default_factory=dict)
    base: str | None = None
    uri_variables: dict[str, Any] = field(default_factory=dict)
    # Thing-level forms: bulk operations over the whole Thing
    # (readallproperties, writemultipleproperties, subscribeallevents, ...).
    forms: tuple[WoTForm, ...] = ()
    # Metadata
    at_type: tuple[str, ...] = ()
    context: Any = None  # raw @context (str, or list of str/dict)
    context_prefixes: dict[str, str] = field(default_factory=dict)
    version: WoTVersion | None = None
    created: str | None = None
    modified: str | None = None
    support: str | None = None
    links: tuple[WoTLink, ...] = ()
    profile: tuple[str, ...] = ()
    schema_definitions: dict[str, Any] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)
    descriptions: dict[str, str] = field(default_factory=dict)

    def bulk_ops(self) -> set[str]:
        """The Thing-level operations declared by its top-level forms."""
        ops: set[str] = set()
        for f in self.forms:
            ops.update(f.op)
        return ops


def parse_thing(td: dict[str, Any], *, validate: bool = False) -> WoTThing:
    """Parse a TD dict into a WoTThing. Lenient: missing pieces degrade.

    validate=True checks the TD against the W3C TD 1.1 schema first and
    raises TDValidationError (needs the [validate] extra).
    """
    if validate:
        assert_valid_td(td)
    thing_id = td.get("id") or td.get("@id") or td.get("title", "thing")
    title = _text(td, "titles", "title", fallback=str(thing_id))
    base = td.get("base")  # relative form hrefs resolve against this
    thing_uri_vars = td.get("uriVariables") or {}
    actions: dict[str, WoTAction] = {}
    for name, adef in (td.get("actions") or {}).items():
        adef = adef or {}
        forms = _parse_forms(adef, base=base)
        actions[name] = WoTAction(
            name=name,
            thing_id=thing_id,
            description=_text(adef, "descriptions", "description", fallback=name),
            input_schema=adef.get("input") or {"type": "object"},
            output_schema=adef.get("output"),
            idempotent=bool(adef.get("idempotent")),
            forms=forms,
            safe=bool(adef.get("safe")),
            synchronous=adef.get("synchronous"),
            uri_variables=dict(adef.get("uriVariables") or {}),
            titles=_lang_map(adef, "titles"),
            descriptions=_lang_map(adef, "descriptions"),
            at_type=_as_tuple(adef.get("@type")),
            raw=adef,
        )

    properties: dict[str, WoTProperty] = {}
    for name, pdef in (td.get("properties") or {}).items():
        pdef = pdef or {}
        ops = _all_ops(pdef)
        # TD flags are the baseline; when forms declare an explicit op list that
        # omits writeproperty, the write surface is closed even without readOnly.
        writable = not bool(pdef.get("readOnly"))
        if ops and "writeproperty" not in ops:
            writable = False
        readable = not bool(pdef.get("writeOnly"))
        if ops and "readproperty" not in ops and "observeproperty" not in ops:
            readable = False
        properties[name] = WoTProperty(
            name=name,
            thing_id=thing_id,
            description=_text(pdef, "descriptions", "description", fallback=name),
            schema=_value_schema(pdef),
            readable=readable,
            writable=writable,
            observable=bool(pdef.get("observable")) or "observeproperty" in ops,
            forms=_parse_forms(pdef, base=base),
            uri_variables=dict(pdef.get("uriVariables") or {}),
            titles=_lang_map(pdef, "titles"),
            descriptions=_lang_map(pdef, "descriptions"),
            at_type=_as_tuple(pdef.get("@type")),
            raw=pdef,
        )

    events: dict[str, WoTEvent] = {}
    for name, edef in (td.get("events") or {}).items():
        edef = edef or {}
        events[name] = WoTEvent(
            name=name,
            thing_id=thing_id,
            description=_text(edef, "descriptions", "description", fallback=name),
            data_schema=edef.get("data"),
            forms=_parse_forms(edef, base=base),
            subscription_schema=edef.get("subscription"),
            data_response_schema=edef.get("dataResponse"),
            cancellation_schema=edef.get("cancellation"),
            uri_variables=dict(edef.get("uriVariables") or {}),
            titles=_lang_map(edef, "titles"),
            descriptions=_lang_map(edef, "descriptions"),
            at_type=_as_tuple(edef.get("@type")),
            raw=edef,
        )

    schemes: dict[str, WoTSecurityScheme] = {}
    for sname, sdef in (td.get("securityDefinitions") or {}).items():
        schemes[sname] = _parse_security_scheme(sname, sdef or {})
    sec = td.get("security")
    security = tuple(sec) if isinstance(sec, list) else ((sec,) if sec else ())

    version = None
    vraw = td.get("version")
    if isinstance(vraw, dict):
        version = WoTVersion(instance=vraw.get("instance"), model=vraw.get("model"))

    return WoTThing(
        id=thing_id,
        title=title,
        description=_text(td, "descriptions", "description"),
        actions=actions,
        properties=properties,
        events=events,
        security=security,
        security_schemes=schemes,
        base=base,
        uri_variables=thing_uri_vars,
        forms=_parse_forms(td, base=base),
        at_type=_as_tuple(td.get("@type")),
        context=td.get("@context"),
        context_prefixes=_context_prefixes(td.get("@context")),
        version=version,
        created=td.get("created"),
        modified=td.get("modified"),
        support=td.get("support"),
        links=_parse_links(td, base=base),
        profile=_as_tuple(td.get("profile")),
        schema_definitions=dict(td.get("schemaDefinitions") or {}),
        titles=_lang_map(td, "titles"),
        descriptions=_lang_map(td, "descriptions"),
    )


def _parse_forms(
    defn: dict[str, Any],
    *,
    base: str | None = None,
) -> tuple[WoTForm, ...]:
    return tuple(
        WoTForm(
            href=_resolve_href(f.get("href", ""), base),
            op=tuple(
                f["op"] if isinstance(f.get("op"), list) else ([f["op"]] if f.get("op") else [])
            ),
            content_type=f.get("contentType"),
            subprotocol=f.get("subprotocol"),
            content_coding=f.get("contentCoding"),
            response_type=(f.get("response") or {}).get("contentType")
            if isinstance(f.get("response"), dict)
            else None,
            additional_responses=tuple(_as_list(f.get("additionalResponses"))),
            security=_as_tuple(f.get("security")),
            scopes=_as_tuple(f.get("scopes")),
            raw=f,
        )
        for f in (defn.get("forms") or [])
    )


def _parse_links(defn: dict[str, Any], *, base: str | None = None) -> tuple[WoTLink, ...]:
    return tuple(
        WoTLink(
            href=_resolve_href(link.get("href", ""), base),
            rel=link.get("rel"),
            type=link.get("type"),
            anchor=link.get("anchor"),
            sizes=link.get("sizes"),
            raw=link,
        )
        for link in (defn.get("links") or [])
        if isinstance(link, dict)
    )


def _parse_security_scheme(name: str, sdef: dict[str, Any]) -> WoTSecurityScheme:
    combo_kind = ""
    combo_of: tuple[str, ...] = ()
    if "oneOf" in sdef:
        combo_kind, combo_of = "oneOf", _as_tuple(sdef.get("oneOf"))
    elif "allOf" in sdef:
        combo_kind, combo_of = "allOf", _as_tuple(sdef.get("allOf"))
    return WoTSecurityScheme(
        name=name,
        scheme=sdef.get("scheme", "nosec"),
        in_=sdef.get("in", "header"),
        key_name=sdef.get("name", "Authorization"),
        alg=sdef.get("alg", ""),
        format_=sdef.get("format", ""),
        qop=sdef.get("qop", ""),
        identity=sdef.get("identity", ""),
        flow=sdef.get("flow", ""),
        token=sdef.get("token", ""),
        authorization=sdef.get("authorization", ""),
        refresh=sdef.get("refresh", ""),
        scopes=_as_tuple(sdef.get("scopes")),
        proxy=sdef.get("proxy", ""),
        combo_kind=combo_kind,
        combo_of=combo_of,
        raw=dict(sdef),
    )


def _context_prefixes(context: Any) -> dict[str, str]:
    """Collect prefix -> IRI mappings declared in ``@context`` (the object
    entries; bare string contexts contribute none)."""
    entries = context if isinstance(context, list) else [context]
    return {
        k: v
        for entry in entries
        if isinstance(entry, dict)
        for k, v in entry.items()
        if isinstance(v, str) and not k.startswith("@")
    }


def _as_tuple(v: Any) -> tuple[str, ...]:
    """Normalize a string-or-list term to a tuple of strings."""
    if isinstance(v, list):
        return tuple(str(x) for x in v)
    return (str(v),) if v else ()


def _as_list(v: Any) -> list[Any]:
    """Normalize a value-or-list to a list (empty if absent)."""
    if isinstance(v, list):
        return v
    return [v] if v else []


def _resolve_href(href: str, base: str | None) -> str:
    """Resolve a relative href against base; absolute hrefs pass through."""
    if not href or not base:
        return href
    if urlparse(href).scheme:
        return href
    return urljoin(base if base.endswith("/") else base + "/", href.lstrip("/"))


def _all_ops(defn: dict[str, Any]) -> set[str]:
    ops: set[str] = set()
    for f in defn.get("forms") or []:
        op = f.get("op")
        if isinstance(op, list):
            ops.update(op)
        elif op:
            ops.add(op)
    return ops


def _value_schema(pdef: dict[str, Any]) -> dict[str, Any]:
    # The property def minus housekeeping keys is its value schema.
    drop = {
        "forms",
        "observable",
        "writeOnly",
        "readOnly",
        "title",
        "titles",
        "description",
        "descriptions",
        "@type",
        "op",
        "uriVariables",
    }
    schema = {k: v for k, v in pdef.items() if k not in drop}
    return schema or {"type": "string"}


# WoT allows an action ``input`` to be any JSON Schema, including a scalar
# (``{"type": "number"}``). The OpenAI function-calling format requires the
# tool ``parameters`` to be an object schema, so a scalar input projects to a
# tool the provider cannot call. Wrap a non-object input under this single key
# for the model; the runtime unwraps it back to the bare value before invoke.
SCALAR_INPUT_KEY = "value"


def _wrap_input(input_schema: dict[str, Any]) -> dict[str, Any]:
    """``input_schema`` as an object schema: a non-object schema is wrapped under
    ``SCALAR_INPUT_KEY`` so the tool is callable."""
    schema = input_schema or {"type": "object"}
    if schema.get("type") == "object" or "properties" in schema:
        return schema
    return {
        "type": "object",
        "properties": {SCALAR_INPUT_KEY: schema},
        "required": [SCALAR_INPUT_KEY],
    }


def _project_input(input_schema: dict[str, Any]) -> dict[str, Any]:
    """The OpenAI-format ``parameters`` for an action's input schema: the object
    schema from :func:`_wrap_input` without the properties that declare ``const``,
    which :func:`fill_declared` sets at invoke."""
    return _without_const(_wrap_input(input_schema))


def _without_const(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema`` without the properties that declare ``const``, through nested
    objects and array items. A schema that is itself ``const`` has no parameters."""
    if "const" in schema:
        return {"type": "object", "properties": {}}
    out = dict(schema)
    props = out.get("properties")
    if isinstance(props, dict):
        kept = {
            name: _without_const(sub) if isinstance(sub, dict) else sub
            for name, sub in props.items()
            if not (isinstance(sub, dict) and "const" in sub)
        }
        out["properties"] = kept
        if isinstance(out.get("required"), list):
            out["required"] = [name for name in out["required"] if name in kept]
    items = out.get("items")
    if isinstance(items, dict) and "const" not in items:
        out["items"] = _without_const(items)
    return out


def is_mqtt_user_name(schema: Any, prefixes: dict[str, str]) -> bool:
    """True when a URI variable's DataSchema has the @type :data:`MQTT_USER_NAME`,
    written as that IRI or as a compact IRI whose prefix ``prefixes`` (the TD's
    ``@context`` prefixes) binds to the thingctx vocabulary."""
    if not isinstance(schema, dict):
        return False
    return MQTT_USER_NAME in {_expanded(t, prefixes) for t in _as_tuple(schema.get("@type"))}


def _usable_user_name(name: Any) -> bool:
    """True when ``name`` can be the MQTT User Name a guarded request topic ends
    in: one printable topic level with no separator or wildcard (MQTT 5.0, section
    4.7.1.1), no whitespace, no ``?``, which ends an href's path, and not ``reply``,
    the level a gateway answers on."""
    return (
        isinstance(name, str)
        and bool(name)
        and name != "reply"
        and name.isprintable()
        and not any(c in "/+#?" or c.isspace() for c in name)
    )


def _expanded(term: str, prefixes: dict[str, str]) -> str:
    """A compact IRI expanded through ``prefixes``; any other term as it is."""
    prefix, sep, local = term.partition(":")
    return prefixes[prefix] + local if sep and prefix in prefixes else term


def _href_var_names(href: str) -> set[str]:
    """The uriVariable names an href references, e.g. {+broker}/{+topic}."""
    return {m.lstrip("+") for m in re.findall(r"\{(\+?[^}]+)\}", href)}


def _project_action_params(
    action: WoTAction, thing_uri_vars: dict[str, Any], prefixes: dict[str, str]
) -> dict[str, Any]:
    """The tool ``parameters`` for an action, INCLUDING the uriVariables its form
    needs. The bare input schema omits them (they live in ``uriVariables``, not
    ``input``), so a form like ``mqtt://{+broker}/{+topic}`` would leave the model
    unable to supply the broker/topic. Fold in the action level uriVariables plus
    any Thing level ones the href references, as required properties with their
    declared schemas (a string when none is declared). A variable typed
    :data:`MQTT_USER_NAME` is left out: the client fills it in with the User Name
    it connects with.

    A scalar/array input still wraps under SCALAR_INPUT_KEY, and its uriVariables
    sit alongside that key."""
    base = _project_input(action.input_schema)
    # Which uriVariables does this action's form(s) actually reference?
    referenced: set[str] = set()
    for form in action.forms:
        referenced |= _href_var_names(form.href)
    if not referenced:
        return base
    # Merge action-level uriVariables and referenced Thing-level ones.
    var_defs = dict(action.uri_variables or {})
    for name in referenced:
        if name not in var_defs and name in (thing_uri_vars or {}):
            var_defs[name] = thing_uri_vars[name]
    var_defs = {
        n: d for n, d in var_defs.items() if n in referenced and not is_mqtt_user_name(d, prefixes)
    }
    if not var_defs:
        return base
    out = dict(base)
    props = dict(out.get("properties") or {})
    for name, vdef in var_defs.items():
        if name not in props:  # never shadow a real input property
            props[name] = vdef if isinstance(vdef, dict) else {"type": "string"}
    out["properties"] = props
    # A uriVariable the href needs is required to make the call.
    required = list(out.get("required") or [])
    for name in var_defs:
        if name not in required:
            required.append(name)
    out["required"] = required
    return out


def is_wrapped_input(input_schema: dict[str, Any]) -> bool:
    """True when :func:`_project_input` wrapped this schema, so the runtime
    must unwrap the model's ``{"value": x}`` back to ``x`` before invoke."""
    schema = input_schema or {"type": "object"}
    return not (schema.get("type") == "object" or "properties" in schema)


_ABSENT = object()


def fill_declared(input_schema: dict[str, Any], arguments: Any) -> Any:
    """``arguments`` with every ``const`` the input schema declares set and every
    absent ``default`` filled, through nested objects and array items. Works on the
    wrapped shape the model sees, so it runs before a scalar input is unwrapped."""
    return _fill(_wrap_input(input_schema), arguments)


def _fill(schema: Any, value: Any) -> Any:
    if not isinstance(schema, dict):
        return value
    if "const" in schema:
        return copy.deepcopy(schema["const"])
    if value is _ABSENT:
        if "default" not in schema:
            return _ABSENT
        value = copy.deepcopy(schema["default"])
    props = schema.get("properties")
    if isinstance(props, dict) and isinstance(value, dict):
        out = dict(value)
        for name, sub in props.items():
            filled = _fill(sub, out.get(name, _ABSENT))
            if filled is not _ABSENT:
                out[name] = filled
        return out
    items = schema.get("items")
    if isinstance(items, dict) and isinstance(value, list):
        return [_fill(items, item) for item in value]
    return value


def input_errors(input_schema: dict[str, Any], arguments: Any) -> list[str]:
    """Why ``arguments`` do not match the action's input schema, one line per
    mismatch in the order found, or ``[]`` when they match. Checks the TD 1.1
    DataSchema terms ``type``, ``enum``, ``const``, ``pattern``, ``minLength``,
    ``maxLength``, ``minimum``, ``maximum``, ``required`` and ``properties``, through
    nested objects and array ``items``; any other term is not checked. Like
    :func:`fill_declared`, it reads the wrapped shape the model sees. An argument the
    schema does not name, such as a URI variable, is not refused."""
    errors: list[str] = []
    _check(_wrap_input(input_schema), arguments, "", errors)
    return errors


def value_errors(schema: dict[str, Any], value: Any, name: str) -> list[str]:
    """Why ``value`` does not match the property ``name``'s schema, checked as
    :func:`input_errors` checks an action's input."""
    errors: list[str] = []
    _check(schema, value, name, errors)
    return errors


def _is_type(value: Any, name: Any) -> bool:
    """True when ``value`` is of the JSON type ``name``; an unknown name is not
    the caller's to satisfy."""
    # JSON has no NaN or infinity (RFC 8259, section 6), so neither is a number.
    number = (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and (isinstance(value, int) or math.isfinite(value))
    )
    checks = {
        "null": value is None,
        "boolean": isinstance(value, bool),
        "integer": number and (isinstance(value, int) or value.is_integer()),
        "number": number,
        "string": isinstance(value, str),
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
    }
    return checks.get(name, True) if isinstance(name, str) else True


Position = tuple[str | int, ...]


def undeclared_names(schema: Any, value: Any, top: Collection[str] = ()) -> list[Position]:
    """The position in ``value`` of each object member ``schema`` does not
    declare, at any depth. A ``properties`` map names its members, in the schema
    or any of its ``allOf``, ``anyOf`` or ``oneOf`` branches; ``const`` and
    ``enum`` declare everything beneath a matching value; an array's items are
    read by ``prefixItems`` or ``items``. The names in ``top`` (the URI
    variables) are declared at the top."""
    found: list[Position] = []
    _undeclared(schema, value, (), found, frozenset(top))
    return found


def _undeclared(
    schema: Any, value: Any, at: Position, found: list[Position], top: frozenset[str]
) -> None:
    parts = _parts(schema)
    for part in parts:
        if "const" in part and _same(value, part["const"]):
            return
        if isinstance(part.get("enum"), list) and any(_same(value, e) for e in part["enum"]):
            return
    if isinstance(value, dict):
        for name, item in value.items():
            subs = [
                p["properties"][name]
                for p in parts
                if isinstance(p.get("properties"), dict) and name in p["properties"]
            ]
            if not subs:
                subs = _open_members(parts, name)
            if subs:
                _undeclared({"allOf": subs}, item, (*at, name), found, frozenset())
            elif not (not at and name in top):
                found.append((*at, name))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _undeclared(_item_schema(parts, i), item, (*at, i), found, frozenset())


def _open_members(parts: list[dict[str, Any]], name: str) -> list[Any]:
    """The schemas that admit ``name`` without listing it: a matching
    ``patternProperties`` entry, else ``additionalProperties`` given as a schema
    or true, which a TD writes to declare a map of open keys."""
    subs: list[Any] = []
    for part in parts:
        patterns = part.get("patternProperties")
        if isinstance(patterns, dict):
            subs += [sub for pattern, sub in patterns.items() if _searches(pattern, name)]
    if subs:
        return subs
    for part in parts:
        extra = part.get("additionalProperties")
        if extra is True:
            subs.append({})
        elif isinstance(extra, dict):
            subs.append(extra)
    return subs


def _searches(pattern: str, name: str) -> bool:
    try:
        return re.search(pattern, name) is not None
    except re.error:
        return False


def _parts(schema: Any) -> list[dict[str, Any]]:
    """``schema`` and every ``allOf``, ``anyOf`` and ``oneOf`` branch beneath it."""
    if not isinstance(schema, dict):
        return []
    parts = [schema]
    for key in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(key)
        if isinstance(branches, list):
            for branch in branches:
                parts += _parts(branch)
    return parts


def _item_schema(parts: list[dict[str, Any]], i: int) -> dict[str, Any]:
    """The schema of item ``i`` of an array the ``parts`` describe, or ``{}``."""
    for part in parts:
        listed = part.get("prefixItems")
        if isinstance(listed, list) and i < len(listed) and isinstance(listed[i], dict):
            return dict(listed[i])
        items = part.get("items")
        if isinstance(items, dict):
            return dict(items)
    return {}


def names_position(schema: Any, position: Position) -> bool:
    """True when ``schema`` names the member at ``position``: each name on the way
    has a schema of its own from ``properties``, a ``patternProperties`` pattern it
    matches, or ``additionalProperties`` (JSON Schema 2020-12, section 10.3.2), in
    the schema or one of its ``allOf``, ``anyOf`` or ``oneOf`` branches, and each
    index has an item schema."""
    nodes: list[Any] = [schema]
    for step in position:
        found: list[Any] = []
        for part in (p for node in nodes for p in _parts(node)):
            if isinstance(step, int):
                item = _item_schema([part], step)
                if item:
                    found.append(item)
                continue
            props = part.get("properties")
            if isinstance(props, dict) and step in props:
                found.append(props[step])
            patterns = part.get("patternProperties")
            if isinstance(patterns, dict):
                found += [sub for pat, sub in patterns.items() if re.search(pat, step)]
            extra = part.get("additionalProperties")
            if extra is True or isinstance(extra, dict):
                found.append(extra if isinstance(extra, dict) else {})
        if not found:
            return False
        nodes = found
    return True


def _same(a: Any, b: Any) -> bool:
    """JSON equality: ``true`` is not ``1``, and ``1`` is ``1.0``."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b, strict=True))
    if _is_type(a, "number") and _is_type(b, "number"):
        return bool(a == b)
    return type(a) is type(b) and a == b


def _check(schema: Any, value: Any, path: str, errors: list[str]) -> None:
    if not isinstance(schema, dict):
        return
    where = path or "input"
    declared = schema.get("type")
    names = declared if isinstance(declared, list) else [declared] if declared else []
    if names and not any(_is_type(value, n) for n in names):
        errors.append(f"{where}: expected {' or '.join(map(str, names))}, got {_json_type(value)}")
        return
    if "const" in schema and not _same(value, schema["const"]):
        errors.append(f"{where}: must be {json.dumps(schema['const'])}")
    enum = schema.get("enum")
    if isinstance(enum, list) and not any(_same(value, e) for e in enum):
        errors.append(f"{where}: must be one of {json.dumps(enum)}")
    if _is_type(value, "number"):
        low, high = schema.get("minimum"), schema.get("maximum")
        if _is_type(low, "number") and value < low:
            errors.append(f"{where}: {value} is below the minimum {low}")
        if _is_type(high, "number") and value > high:
            errors.append(f"{where}: {value} is above the maximum {high}")
    elif isinstance(value, str):
        _check_string(schema, value, where, errors)
    elif isinstance(value, dict):
        required = schema.get("required")
        errors.extend(
            f"{_at(path, name)}: required, and missing"
            for name in (required if isinstance(required, list) else [])
            if name not in value
        )
        props = schema.get("properties")
        for name, sub in (props if isinstance(props, dict) else {}).items():
            if name in value:
                _check(sub, value[name], _at(path, name), errors)
    elif isinstance(value, list) and isinstance(schema.get("items"), dict):
        for i, item in enumerate(value):
            _check(schema["items"], item, f"{where}[{i}]", errors)


def _check_string(schema: dict[str, Any], value: str, where: str, errors: list[str]) -> None:
    # A string's length counts Unicode code points (TD 1.1, StringSchema), as len does.
    shortest, longest = schema.get("minLength"), schema.get("maxLength")
    if isinstance(shortest, int) and len(value) < shortest:
        errors.append(f"{where}: shorter than {shortest} characters")
    if isinstance(longest, int) and len(value) > longest:
        errors.append(f"{where}: longer than {longest} characters")
    pattern = schema.get("pattern")
    if isinstance(pattern, str):
        # The TD writes an ECMA 262 pattern; one Python cannot compile goes unchecked.
        try:
            matched = re.search(pattern, value) is not None
        except re.error:
            return
        if not matched:
            errors.append(f"{where}: does not match the pattern {pattern}")


def _at(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _json_type(value: Any) -> str:
    """The JSON type name of ``value``."""
    for name in ("null", "boolean", "integer", "number", "string", "object", "array"):
        if _is_type(value, name):
            return name
    return type(value).__name__


# The tool-name namespace separator. A double underscore, NOT a dot.
#
# The tool name namespaces the action under its Thing (``<slug><SEP><action>``) so
# actions of the same name on different Things do not collide. The separator must be
# in the charset EVERY agent runtime accepts. That intersection is ``[A-Za-z0-9_-]``:
# a single dot passes the OpenAI/Anthropic function-name charset but is REJECTED by
# strict MCP clients (Claude Desktop enforces ``^[a-zA-Z0-9_-]{1,64}$``; a ``.`` fails
# it, as do ``:`` and ``/``). ``__`` is legal in all of them. A single ``_`` is left
# free for use INSIDE a slug or action name, so ``__`` reads unambiguously as the
# namespace boundary. Recovery of the (Thing, action) split is by a stored map at the
# call site, never by re-splitting the string (an action name may contain ``_``).
TOOL_SEP = "__"


def thing_slug(thing_id: str) -> str:
    """Short slug for a Thing id: urn:demo:pump:v1 -> pump. A trailing
    version segment (v1, 2, ...) is dropped; the last remaining segment is
    kept and reduced to the universal tool-name charset (letters, digits, ``-``).
    A ``.`` is NOT kept: it is illegal in strict MCP tool names."""
    parts = [p for p in str(thing_id).split(":") if p]
    if len(parts) >= 2 and parts[-1].lower().lstrip("v").isdigit():
        parts = parts[:-1]
    slug = parts[-1] if parts else str(thing_id)
    return "".join(c if (c.isalnum() or c in "_-") else "-" for c in slug)


def _tool_name(thing_id: str, action_name: str) -> str:
    """Short tool name: urn:demo:pump:v1 + set_speed -> pump__set_speed."""
    return f"{thing_slug(thing_id)}{TOOL_SEP}{action_name}"


def _tool_slug(tool_name: str) -> str:
    """Recover the Thing slug from a tool name: pump__set_speed -> pump.

    Splits on the FIRST ``__`` (the namespace boundary), so an action name that
    itself contains ``_`` (or ``__``) is preserved intact on the action side."""
    return tool_name.split(TOOL_SEP, 1)[0]


def actions_to_tools(
    things: list[WoTThing],
    *,
    only_idempotent: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, WoTAction]]:
    """Project actions to OpenAI tool specs and a name->action map.

    Returns (tool_specs, route): tool_specs for the model, route[name]
    the WoTAction to invoke when the model calls name.
    """
    specs: list[dict[str, Any]] = []
    route: dict[str, WoTAction] = {}
    for thing in things:
        for action in thing.actions.values():
            if only_idempotent and not action.read_only:
                continue
            name = _tool_name(thing.id, action.name)
            desc = action.description
            # OpenAI's function format has no output field; fold the
            # output schema into the description.
            if action.output_schema:
                desc = f"{desc}\nReturns: {json.dumps(action.output_schema)}"
            specs.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": desc,
                        "parameters": _project_action_params(
                            action, thing.uri_variables, thing.context_prefixes
                        ),
                    },
                }
            )
            route[name] = action
    return specs, route
