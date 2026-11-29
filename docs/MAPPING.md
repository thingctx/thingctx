# Mapping a Thing Description to agent tools

## Scope

This document specifies the mapping between a
[W3C Thing Description](https://www.w3.org/TR/wot-thing-description11/) and the
tools consumed by a large language model agent. The Thing Description format, the
transport bindings, and discovery are defined by W3C Recommendations; this mapping
is defined one layer above them and is not otherwise standardized.

The mapping is deterministic. A given Thing Description yields an identical set of
tools under any conforming implementation, so a description authored once behaves
uniformly across consumers. thingctx is one such implementation.

The mapping is defined in two directions. A Thing Description is projected to a set
of tool specifications presented to the agent. A tool invocation by the agent is
resolved to a request against the described system.

## Terminology

**Affordance.** A named interaction exposed by a Thing. Three kinds are defined: an
*action* (an operation to perform), a *property* (state to read or write), and an
*event* (a source to subscribe to).

**Form.** The transport binding of an affordance, comprising a target (`href`) and,
for HTTP, a method. An affordance may declare multiple forms, one per transport.

**Form invocation.** Execution of the interaction a form names against the
described system. For an HTTP form, the corresponding HTTP request to its `href`.
The described system's own endpoints serve the request; no intermediate server is
introduced.

**Tool specification.** The declaration of a callable function presented to the
agent, comprising a name, a description, and a JSON Schema for its parameters. This
document adopts the OpenAI function format for tool specifications.

## Projection of actions to tools

Each action is projected to exactly one tool.

**Name.** The tool name is `<thing>__<action>` (a double-underscore separator),
where `<thing>` is the final significant segment of the Thing's `id` with a trailing
version token (for example `v1` or `2`) removed and reduced to the name-safe charset.
Thus action `setSpeed` on `urn:demo:pump:v1` projects to `pump__setSpeed`, and action
`createIssue` on `urn:svc:github` projects to `github__createIssue`. Namespacing by
Thing prevents collisions across a fleet.

The name uses only `[A-Za-z0-9_-]` and is at most 64 characters. This is the charset
every agent runtime accepts, and it is deliberately the intersection, not a superset.
A single `.` is accepted by the OpenAI/Anthropic function-name charset but is REJECTED
by strict MCP clients (which enforce `^[a-zA-Z0-9_-]{1,64}$`; `.`, `:`, and `/` all
fail it). A single `_` is left free for use inside a slug or an action name, so `__`
reads unambiguously as the namespace boundary. The recovery of the `(Thing, action)`
split is not by re-splitting the string (an action name may itself contain `_`); a
consumer that needs the mapping keeps it from projection. Where a slug and action
would collide into an existing name, or the joined name would exceed 64 characters, an
implementation appends a short deterministic suffix to keep the name unique and legal.

**Parameters.** The tool's parameters are the action's `input` JSON Schema, without
the properties that declare `const`; the runtime supplies those (see Resolution
below). Each template variable the action's form `href` names, declared in the
action's `uriVariables` or the Thing's (the action's wins, TD 1.1 section 5.3.1.2),
is a required parameter with its declared schema; an input property of the same name
keeps its own schema. A variable whose schema has the `@type`
`https://thingctx.com/vocab#MqttUserName` (`tc:MqttUserName` where the `@context`
binds `tc` to `https://thingctx.com/vocab#`) is not a parameter; the client supplies
it (see Resolution below). An action without an `input` schema accepts only its
template variables.

**Description.** The tool's description is the action's `description`. The OpenAI
function format defines no output field; an action's `output` schema is therefore
appended to the description in the form `Returns: <schema>`. An MCP tool also carries
the `output` schema as its `outputSchema` when that schema describes an object, the
action answers synchronously, and no approval can hold it: MCP's structured content
is an object, and a held call answers with an approval envelope instead.

The following action on `urn:svc:github`:

```json
"createIssue": {
  "input": { "type": "object", "properties": {
    "owner": {"type": "string"}, "repo": {"type": "string"},
    "title": {"type": "string"}, "body": {"type": "string"} } },
  "forms": [{ "href": "https://api.github.com/repos/{owner}/{repo}/issues",
              "htv:methodName": "POST" }]
}
```

projects to the tool specification:

```json
{ "type": "function", "function": {
  "name": "github__createIssue",
  "description": "createIssue",
  "parameters": { "type": "object", "properties": {
    "owner": {"type": "string"}, "repo": {"type": "string"},
    "title": {"type": "string"}, "body": {"type": "string"} } } } }
```

## Resolution of a tool invocation to a form invocation

An invocation is resolved to the form of the corresponding action, and its
arguments are bound according to that form's transport binding.

**Declared values are filled first.** Each property whose schema declares `const` is
set to that value, and each property the invocation omits whose schema declares
`default` is set to its default, through nested objects and array items (TD 1.1
DataSchema `const` and `default`). The approval gate sees the filled arguments. An
action whose `input` is

```json
{ "type": "object", "properties": {
    "group": {"const": "arm"}, "timeout": {"type": "number", "default": 1},
    "x": {"type": "number"} } }
```

projects the parameters `timeout` and `x`, and an invocation with `x` equal to `0.4`
is sent as `{"group": "arm", "timeout": 1, "x": 0.4}`.

**The filled arguments are checked against the input schema.** Before the call is
authorized, approved or sent, the arguments are checked against the TD 1.1
DataSchema terms `type`, `enum`, `const`, `pattern`, `minLength`, `maxLength`,
`minimum`, `maximum`, `required` and `properties`, through nested objects and array
`items`; a value written to a property is checked against the property's schema the
same way. Other terms, such as `format` and `oneOf`, are not checked, and neither are
arguments the schema does not name, such as URI variables. A mismatch is not sent:
the call returns `{"error": "invalid input", "tool": ..., "reason": ...}`, the
reason naming the first mismatch, and is recorded as refused. With `x` declared
`{"type": "number"}`, an invocation with `x` equal to `"0.4"` returns the reason
`x: expected number, got string`.

**Path variables are bound next.** Each `{name}` template variable in the form's
`href` is replaced by the argument of the same name, which is then removed from the
remaining arguments. An invocation of `github__createIssue` with `owner` equal to
`my-org` and `repo` equal to `api` therefore yields the URL
`https://api.github.com/repos/my-org/api/issues`.

**A variable typed `tc:MqttUserName` is bound to the client's own MQTT User Name**,
never to an argument: the User Name the client connects to the broker with (MQTT
5.0, section 3.1.3.5), inserted verbatim whatever the variable's expansion, so the
topic names the client that sent it. The request is not sent when the connection has
no User Name, when that name cannot be one topic level (empty, `reply`, not
printable, or containing whitespace, `/`, `+`, `#` or `?`), or when an argument took
the variable's place. A guarded thingctx MQTT gateway declares such a variable once,
at Thing level:

```json
"uriVariables": {"mqttUserName": {"@type": "https://thingctx.com/vocab#MqttUserName",
                                  "type": "string", "minLength": 1}},
"actions": {"stop": {"output": {"type": "object"},
  "forms": [{"href": "mqtt://bus:1883/tc/pump/actions/stop/{+mqttUserName}"}]}}
```

This projects `pump__stop` with no parameters, and a client connected as `alice`
publishes the call to `tc/pump/actions/stop/alice`. The reserved expansion
`{+mqttUserName}` (RFC 6570, section 3.2.3) spells out that a name such as
`carol@corp.example` stays as it is.

**Remaining arguments are bound by the transport binding.** For HTTP, in accordance
with the [WoT HTTP binding](https://www.w3.org/TR/wot-binding-templates/):

- The method is the form's `htv:methodName`, where declared.
- Where no method is declared, the method is selected by safety: an action declared
  `idempotent` is issued as `GET`, with the remaining arguments bound as query
  parameters; any other action is issued as `POST`, with the remaining arguments
  bound as a request body.
- The body encoding follows the form's `contentType`: a JSON object by default,
  otherwise `application/x-www-form-urlencoded`, `multipart/form-data`, or a raw
  body as the type directs. Static headers declared on the form (`htv:headers`) are
  sent with the request.

The example invocation is consequently issued as
`POST https://api.github.com/repos/my-org/api/issues` with the body `{"title": ...,
"body": ...}`, corresponding to the GitHub REST API.

## Properties and events

A property is projected to read and write operations rather than to a single tool.
A read is issued as `GET` against the property's form. A write transmits the value,
by default as an HTTP `PUT`.

An event, and an observable property, is projected to a subscription over the
form's streaming binding: Server-Sent Events for HTTP, the named topic for MQTT. A
`tc:MqttUserName` variable in that topic is bound as in Resolution above.

## Constant projection for a fleet

The projection above yields one tool per affordance. The count therefore grows
with the fleet, and a large tool list degrades an agent's tool selection. A second
projection is defined for scale: a fixed set of six verbs, independent of how many
Things or affordances the registry holds.

```
search_things(query[, limit])          -> Things matching a keyword
describe(thing_id[, affordance])       -> a Thing's affordances, or one schema
invoke_action(thing_id, action, arguments)
read_property(thing_id, property)
write_property(thing_id, property, value)
subscribe_event(thing_id, event)
```

The two projections are equivalent in reach; they differ only in surface. Under the
first projection the agent selects a named tool for each affordance directly. Under
the constant projection the agent first names the Thing and the affordance as arguments
(discovering them through `search_things` and `describe`), and the verb routes to
the same form invocation. `thing_id` is the Thing's slug, the `<thing>` segment
defined above; `action`, `property`, and `event` are affordance names, unique
within a Thing by TD 1.1. Six tools describe ten Things or ten thousand.

## Security

A Thing Description declares the security scheme each interaction requires in its
`securityDefinitions`. The credential is never contained in the description; it is
supplied to the client at run time, keyed by the scheme name, so that a description
may be committed and shared without exposing secrets. Each scheme determines a
modification of the request:

- `bearer`: the header `Authorization: Bearer <secret>`.
- `basic`: the header `Authorization: Basic <base64(secret)>`.
- `apikey` with `in` equal to `header`: the header `<name>: <secret>`.
- `apikey` with `in` equal to `query`: the query parameter `<name>=<secret>`.
- `oauth2` with `flow` equal to `code`: the header `Authorization: Bearer <token>`,
  where the token is obtained by the authorization-code grant against the scheme's
  `authorization` and `token` endpoints. The user authorizes once; the resulting
  refresh token is held by the client, keyed by the Thing, and a fresh access
  token is minted on each use. The token is never contained in the description
  and is never surfaced to the agent.
- `nosec`: no modification.

## Transports

The scheme of a form's `href` selects its binding: `http://` and `https://` are
bound over HTTP, `mqtt://` over MQTT, and an `href` with no scheme is handled
locally. A single Thing may combine transports, for example reading a property over
HTTP while subscribing to an event over MQTT within one description. Binding is
determined per form. thingctx also ships a subprocess transport (`exec://`) and a media
plane, the latter behind the `media` extra; a new transport is registered without changing
this mapping.

## Limitations

The following describe the mapping as currently implemented, not its intended final
state.

- Tool specifications use the OpenAI function format; other agent runtimes use other
  formats.
- Events and observable properties are projected to subscriptions over a streaming
  binding. An agent restricted to request and reply invocations has no channel for a
  push, and obtains such data by reading on demand rather than by subscription.
- A given agent runtime may surface only a subset of the projected operations. One
  that exposes callable tools and readable resources, for example, carries actions
  and property reads but not property writes or subscriptions.
- Template variables are bound by name from the argument object, except one typed
  `tc:MqttUserName`; their individual schemas are not separately enforced at this
  layer.
- The HTTP, MQTT, local, exec, and media bindings are mapped. Other bindings,
  including CoAP and WebSocket, are not yet implemented.

## Status

This mapping is a convention rather than a wire protocol. Over time its intended
home is a W3C Web of Things note on the consumption of Thing Descriptions as agent
tools, to which this document is a contribution.
