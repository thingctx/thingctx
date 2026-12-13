# Changelog

## 0.3.3 - Unreleased

### Security

- A long running HTTP action's status resource is polled and cancelled only on the origin of the action's form, and a relative one is resolved against that form; a status that names no resource is refused. Before, the URL in the device's reply was polled (GET) and cancelled (DELETE) with the Thing's credentials on whatever host it named.
- A SOSA record's `as_jsonld()` publishes an object or array result as a JSON literal (`"@type": "@json"`) and declares JSON-LD 1.1. Before, such a result was written as a node, so keys such as `@id` or `prov:wasAssociatedWith` in a call's arguments or a device's reply became statements in the published graph.
- A grant built with `limited()` refuses an argument name the Thing Description does not declare at its position unless the limit's own schema names it there. Before, neither check refused such a name and it reached the device, so a caller limited to `{"rpm": 500}` at most could send `{"RPM": 2000}` to a device that reads keys without regard to case. An AuthZEN decision point receives those names as `context.undeclared`.
- The exec binding refuses a call argument that fills a command token and starts with `-`, since the program would read it as an option; with `ssh`, `-oProxyCommand=...` runs a local command. A bare `-`, a negative number the action's input schema types as `number` or `integer`, and any value after a literal `--` in the command still pass. Before, only an allowlisted interpreter refused such a value.
- The MQTT gateway ignores a request the broker delivers as retained, and logs it. A request published with the retain flag stayed on the broker and was served again at every gateway start and every reconnect, running the action with no new request.

## 0.3.2 - 2026-11-29

### Fixed

- A gateway answers a call that raises with `{"error": ..., "failed": true}` and logs the failure. Before, any failure other than a denial left the request unanswered, and the caller waited out its timeout.
- An MCP tool advertises its action's output schema as `outputSchema` only when that schema describes an object and no approval can hold the call. Strict clients, Claude Code among them, refused the whole tool list when one action's output was an array, a string or a number.
- An HTTP event stream over Server-Sent Events that drops after it opened, or whose server cannot be reached again, is opened again rather than ending, as HTML's EventSource does: after the server's `retry` wait (3 seconds until it sets one, doubling to 60 while attempts fail), with `Last-Event-ID` set to the last `id` it sent, and with credentials read afresh. A 204 ends the stream and an error response raises `TransportError`, as on the first request.
- The MQTT client frees each connection's paho client as soon as the call that used it ends. A callback held the client in a reference cycle, so it lived until the next full garbage collection, and with it the socket pair paho keeps for its network thread; a process making many calls ran out of file descriptors and every new connection failed.
- An RTSP source or target that refuses TCP interleaving with 461 Unsupported Transport is opened once more over UDP instead of failing with "Protocol not supported". A transport set in `av_options` is used as given, and `rtsps://` stays on TCP.

## 0.3.1 - 2026-11-29

### Fixed

- The streamable HTTP server (`thingctx-mcp --http`, `serve_http`) refuses what a web page can forge. It answered any `Origin` and `Host` before, so a page open in a browser on the same machine could reach it, through DNS rebinding or a forwarded container port, and call its tools with the credentials the server holds. Now, before the token guard and before any session: an `Origin` the server does not accept gets a 403; on a loopback bind a `Host` other than `127.0.0.1`, `localhost` or `[::1]` gets a 421; a request other than a POST with no `Mcp-Session-Id` gets a 400; and a WebSocket handshake is refused. A loopback bind accepts the loopback origins and a non loopback bind accepts none. `THINGCTX_MCP_ALLOWED_ORIGINS` and `THINGCTX_MCP_ALLOWED_HOSTS` list more, and listing hosts turns the `Host` check on for a non loopback bind. A proxy or tunnel that forwards its public name to a loopback bind needs that name listed. `serve_http` takes the same lists as `allowed_origins` and `allowed_hosts`.
- A media stream's reader thread no longer raises when it posts its last item to an event loop the consumer has closed. Before, the thread died on `RuntimeError: Event loop is closed`, and Python printed the traceback.

## 0.3.0 - 2026-10-25

### Added

- MQTT over TLS: `MqttBinding` connects over TLS for an `mqtts://` href, on port 8883 unless one is named, and `MqttGatewayBinding` for an `mqtts://host[:port]` broker; either takes `tls=MqttTls(ca_certs, certfile, keyfile)` to use TLS with a given CA file or client certificate. The broker's certificate and hostname are always verified, against the system's CA store by default. A gateway on TLS writes `mqtts://` in the forms it projects. A plain `mqtt://` href or `host:port` broker stays plain. A client certificate credential's key password now reaches TLS; before, paho asked for it at the terminal.
- `thingctx.authz.limited(thing, affordance, op, schema)` builds a grant that bounds its arguments: an action's input (with the TD's `const` and `default` values filled) or a written value must satisfy the JSON Schema, or the client refuses the call before the device is touched, directly or through a gateway. `AuthZenPDP` sends the arguments as the action's `properties.arguments`. `acl_file` compiles a limited grant like an unlimited one. A limited grant denies when `jsonschema` is not installed, when its schema cannot be applied, and when an argument is NaN or an infinity; `limited` refuses a numeric bound without a numeric `type`, which a string such as `"99"` would pass, and a `$ref` or `$dynamicRef`, which could hide one.
- The MQTT client sends the caller's bearer token as an MQTT 5 User Property with every request when the Thing Description's bearer scheme names its parameter; a scheme that names none keeps the token as the connection password.
- `thingctx.gateways.mosquitto.acl_file` writes Mosquitto rules for a guarded gateway bus: only gateway users read requests, so no other client sees the tokens they carry, and each caller publishes requests only under its own User Name and reads only its own replies and streams. Given a caller's grants, the rules allow exactly those operations, so the broker refuses any other request before the gateway sees it. Given the Things a gateway serves, they limit its login to those Things; with more than one gateway, `serves` must name each. The rules name each user. A name that cannot be one topic level is refused, as is a Thing whose slug is `_instances`, a level thingctx reserves.
- The MQTT client fills a URI variable typed `tc:MqttUserName` with the User Name it connects with, and the tool projection leaves it out. `thingctx.thing.MQTT_USER_NAME` and `is_mqtt_user_name` name and recognize the term.
- A gateway driver declares its security schemes through `thingctx.gateways.DeclaresSecurity` and, once for every Thing, its URI variables through `DeclaresUriVariables`; the conformance kit reports and checks both.
- A guarded MQTT gateway serves `observeproperty`: an authorized request on `<prefix>/<thing>/props/<property>/observe/<user>` streams the property's changes to `<request>/stream`, as a subscribe request streams an event, and `acl_file` compiles an observe grant to that request and stream. A client observing a property uses the form that declares `observeproperty`.

### Changed

- A call whose arguments the Thing Description does not allow is now refused. An action's input, with its `const` and `default` values filled, and a written property value are checked against the TD's schema (`type`, `enum`, `const`, `pattern`, `minLength`, `maxLength`, `minimum`, `maximum`, `required` and `properties`, through nested objects and array items) before the call is authorized, approved or sent. A mismatch returns `{"error": "invalid input", "tool": ..., "reason": ...}` naming the first mismatch and is recorded as refused. Before, anything else reached the device as given.
- A guarded MQTT gateway ends every request topic in the sender's MQTT User Name (`<prefix>/<thing>/actions/<action>/<user>`, `.../props/<property>/read/<user>`, `.../props/<property>/write/<user>`, `.../events/<event>/subscribe/<user>`), declares that level in its projected Thing Descriptions as a Thing level URI variable typed `tc:MqttUserName`, and runs a request only when the token's `sub` is that User Name. A property's read and write have a topic each, so the topic names the whole operation. Replies and streams go under the same level, so each caller reads only its own; a guarded event's form names the caller's stream; guarded forms no longer carry `mqv:retain`. A guarded gateway is refused at construction without a basic scheme in `bus_security`, because a client takes the User Name from that scheme's credential. Clients written for the earlier topics no longer reach a guarded gateway; restart each gateway so it republishes its descriptions.

### Fixed

- The MQTT gateway writes `mqv:qos` as the string the WoT MQTT binding's schema allows (`"0"`, `"1"` or `"2"`), not an integer, so a projected Thing Description passes that schema.
- An MQTT gateway built with `default_retain=True` publishes each mirrored event retained, as its form declares, and its property forms declare `mqv:retain` false, because a property topic carries requests, never a value. Before, both forms declared `mqv:retain` true and nothing was retained, so a client reading a property by its retained value waited for a value that never came.
- Closing an MQTT connection no longer blocks the event loop: the binding and the gateway send DISCONNECT first, so paho's network thread ends, and join it off the loop. Before, a close stopped the thread first, on the loop, which could stall every other task until the broker gave up.
- Closing a client disconnects every MQTT subscription it opened, including one whose stream was never read and used to keep its connection.
- A secret that is not a token, such as a (user, password) pair keyed by a Thing's id for its basic scheme, is no longer sent as the bearer token too; a Thing with both schemes used to carry `Bearer ('user', 'password')` on every request.
- An MQTT gateway subscribes and retains its descriptions again on each new connection, so it keeps serving after a broker restart or a network drop; before, it reconnected and served nothing.
- An MQTT gateway returns from `start` only once the broker has accepted its connection and acknowledged every subscription, so a request sent right after start finds its topic served, and a retained description means its topics are served. A refused connection or subscription, or no answer within the new `connect_timeout`, raises `ConnectionError` instead of leaving a gateway that serves nothing.
- The vocabulary namespace (`thingctx.extensions.VOCAB_URI`, the `tc` prefix the prompt templates use) and the record schema's id move from thingctx.dev, a domain the project does not use, to thingctx.com. Terms matched by local name, such as `tc:PromptTemplate`, `tc:Destructive` and `tc:requiresApproval`, still match in a description that binds `tc` to the old address.
- Two in process Things bound with `register_thing` whose events share a name no longer share subscribers.
- A guarded MQTT gateway given a second subscribe request for the same event and stream topic replaces the running stream instead of adding one, so each event reaches the stream once.
- A guarded MQTT gateway streams an event only to `<request topic>/stream`; a subscribe request can no longer name the topic the gateway publishes to.
- An MQTT request the broker refuses (PUBACK reason 0x80 or more) fails at once instead of after the timeout, and a call that carries the caller's token awaits the answer even when the action declares no output, so a refusal is never reported as sent.
- A guarded MQTT gateway's projected Thing Descriptions declare its bearer scheme and any broker scheme given as `bus_security`, instead of nosec, so a client knows how to authenticate.
- The MQTT gateway's projected Thing Description carries each affordance as the source declares it (input, output, description, `synchronous`, a property's schema), not only the bus forms, so a consumer sees parameters and knows when to await a reply.
- The gateway waits for a long running action, up to 30 seconds, and replies with its state as JSON, instead of the text form of the status handle.
- The MQTT binding reads a property: the retained value when the form has `mqv:retain`, otherwise a request on the topic answered on `<topic>/reply`.
- MQTT requests carry an MQTT 5 Response Topic and Correlation Data, and the MQTT gateway copies the data into its reply, so two calls in flight on one topic no longer take each other's replies. A request now needs a broker that speaks MQTT 5.
- An MQTT request expires with the binding's timeout, so a broker never delivers it after the caller stopped waiting, and a request no subscriber matched (PUBACK reason 0x10) fails at once instead of after the timeout.

## 0.2.3 - 2026-08-30

### Fixed

- `pip install thingctx[mcp]` works again: the bridge is pinned below `mcp` 2.0, which redesigned the server API. Also fixes the Claude Desktop bundle.
- The CLI reports input errors without a traceback (#119, @lntutor).
- The default path no longer reaches the registry during packaging (#115).

### Added

- Redis transport binding: properties to keys, events to pub/sub, over `redis://` and `rediss://`, behind the `redis` extra (#130, @avishekrao).
- Per caller authorization on the MCP HTTP bridge: each call is authorized against the request's validated caller, not the bridge's own identity (#141, @KrzysiekSko).

### Changed

- Every GitHub Action is pinned by commit SHA (#127, @WAHIB-EL-KHADIRI).
- ruff moves to 0.16.0 (#125, @TalhaTahir24).
