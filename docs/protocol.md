# OpenCode 2.7.0 Server API — Protocol Reference

Reverse-engineered from the Bun-compiled binary
`@opencode/cli/bin/opencode.exe` (2.7.0) and verified live against
`opencode serve --service` on `http://127.0.0.1:49374`.

**Golden source:** the server itself exposes a complete OpenAPI 3.1 spec at
`GET /openapi.json` (592 KB, title `"opencode HttpApi"`). Everything below was
cross-checked against it. Scratch artifacts live in `/tmp/opencode-re`
(`doc_openapi.json`, `endpoints.tsv`, `sse_raw.txt`, carved binary regions).

> Note: this is opencode **2.x**, whose chat protocol is *inbox-based*, not the
> 1.x `POST /session/:id/message` + `parts:[...]` shape. The 1.x style
> (`providerID`/`modelID`/`parts`/`agent` in the body) is gone.

---

## 1. Base URL, auth, transport

- Base: `http://127.0.0.1:49374`. API routes under `/api/*`; web UI SPA at root;
  OpenAPI spec at `/openapi.json`.
- Auth: **HTTP Basic**. Username is always `opencode`; password is the `password`
  field of `~/.config/opencode/service.json`.
  - Header form: `Authorization: Basic base64("opencode:<password>")`.
  - Alternative: **`?auth_token=<token>` query parameter**, where token is
    base64 (standard or URL-safe) of `anything:<password>`; the server takes the
    part after the first `:` as the password. Query param is checked before the
    header. (Used by the desktop/web bootstrapping; the web UI strips it from
    the URL and converts it to a Basic header.)
- 401 response:
  - Status `401`, body `{"_tag":"UnauthorizedError","message":"Authentication required"}`.
  - The `www-authenticate: Basic realm="Secure Area"` header is only sent when
    the request's `sec-fetch-mode` is absent or `navigate` (i.e. browser navigations).
- Some routes skip auth: static web assets, PTY/artifact connect endpoints that
  carry a one-shot ticket (`x-opencode-ticket`), etc.
- Request bodies and responses are JSON (`content-type: application/json`).
- SSE stream: `text/event-stream`, headers include
  `cache-control: no-cache, no-transform`, `x-accel-buffering: no`.

## 2. Conventions

- **Response envelope:** `{"data": <payload>}`. List endpoints add
  `"cursor": {"previous": <opaque|null>, "next": <opaque|null>}`.
  Some location-scoped endpoints (e.g. `GET /api/provider`) additionally return
  a top-level `"location": {"directory": "<abs path>"}`.
- **Error envelope:** Effect-schema tagged errors, e.g.
  `{"_tag":"InvalidRequestError","message":"...","kind":...,"field":...}` with
  matching status: `400` InvalidRequest, `401` Unauthorized, `404`
  SessionNotFoundError / LocationNotFoundError / MessageNotFoundError,
  `409` ConflictError, `502` SkillLoadError.
- **IDs:**
  - Session: `ses_` + 26-char identifier (schema pattern just `^ses`).
  - Message / inbox item: `msg_` + 26 chars (`^msg_`).
  - Event: `evt_` + 26 chars (`^evt_`).
  - Project: bare hex (`projectID`); credential: `cred_...`; event watch stream: UUID.
- **Timestamps:** epoch **milliseconds** (JS numbers).
- **Pagination cursors** are base64(JSON), e.g.
  `{"id":"msg_...","order":"desc","direction":"next"}` — treat as opaque.
- **Model reference (`Model.Ref`):** `{"id":"<modelID>","providerID":"<providerID>","variant":"<optional string>"}`.
- **Token usage (`TokenUsage.Info`):**
  `{"input":n,"output":n,"reasoning":n,"cache":{"read":n,"write":n}}`.
- **Money:** `cost` is a plain number (USD).

## 3. Location (directory) selection

Every session belongs to a *location* = absolute directory. The server's
default location is its working directory; **`opencode serve --service`
chdirs to the user's home directory**, hence default location `/home/<user>`.
Per-request location resolution order (from the server middleware):

1. Body field `location: {"directory": "/abs/path"}` (session create only;
   ignored when `parentID` is set).
2. Query parameter `location[directory]=/abs/path` (deepObject style; used by
   location-scoped endpoints such as form/shell lists).
3. Header `x-opencode-directory: <URI-encoded absolute path>` (e.g. `%2Fhome%2Fmaple`).
4. Otherwise: session's own location (endpoints with a sessionID), or the
   server's default location.

`GET /api/session` additionally accepts a plain `directory` query param
(*filter* for sessions whose directory is exactly that path — not a location switch).

Verified quirks:
- A session can be created at a **nonexistent directory** (no mkdir happens at
  create time; the directory is resolved lazily by tools).
- Unknown directories get a `LocationNotFoundError` 404 in some flows; the
  desktop client auto-authorizes new external directories (`authorizeExternal`)
  before hitting the API.

## 4. Core endpoints

All paths below verified against `/openapi.json`; live-verified ones marked ✔.

### Sessions

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/session` | Create session (`session.create`) |
| GET | `/api/session` | List sessions (`session.list`) |
| GET | `/api/session/{sessionID}` | Get session |
| PATCH | `/api/session/{sessionID}` | Update (title/metadata/permissions/archived) |
| DELETE | `/api/session/{sessionID}` | Delete (204) ✔ |
| GET | `/api/session/active` | Sessions whose agent is running: `{"data":{"<ses_id>":{...}}}` (map) ✔ |

**POST /api/session** — request body (all optional):

```jsonc
{
  "id": "ses_...",            // idempotency: existing ID returned unchanged
  "parentID": "ses_...",      // creates child session at parent's location
  "title": "string",
  "agent": "build",           // Agent.ID (string)
  "model": {"id":"...","providerID":"...","variant":"..."},  // Model.Ref
  "location": {"directory": "/abs/path"},   // default: server cwd; ignored w/ parentID
  "metadata": {},             // opaque, Session.Metadata
  "permissions": []           // Permission.Ruleset = array of Permission.Rule
}
```

Response ✔: `{"data": <Session.Info>}`.

**Session.Info** (exact fields):

```jsonc
{
  "id": "ses_...",
  "parentID": "ses_...",           // optional
  "fork": {"sessionID":"ses_...","boundary":...},  // optional
  "projectID": "...",
  "agent": "build",                // optional
  "model": {"id":"...","providerID":"...","variant":"..."},  // optional
  "cost": 0,
  "tokens": {"input":0,"output":0,"reasoning":0,"cache":{"read":0,"write":0}},
  "outcome": "succeeded",          // "succeeded"|"failed"|"interrupted", optional
  "time": {"created":...,"updated":...,"busy":...,"idle":...,"viewed":...,"archived":...},
  "title": "...",
  "subpath": "...",                // optional relative path
  "metadata": {},
  "permissions": [],
  "revert": {...},
  "location": {"directory": "/home/maple"}
}
```
Required: `id, projectID, cost, tokens, time, location`.

**GET /api/session** query params: `limit` (default newest 50), `order`
(`asc`|`desc`), `search` (title contains), `parentID` (`null` = roots only),
`archived` (`true`|`false`), `directory` (exact-path filter), `project`,
`subpath`, `cursor`.

### Sending a message (the chat path)

**POST `/api/session/{sessionID}/prompt`** (`session.prompt`) — ✔ live-verified.

Request body:

```jsonc
{
  "text": "Reply with exactly one word: pong",   // REQUIRED, the only required field
  "id": "msg_...",          // optional; idempotent retry key (409 on cross-session reuse)
  "files": [                // optional PromptInput.FileAttachment
    {"uri": "file:///abs/path?start=0&end=50",  // file:, data:, or media: ref; ≤20 MB
     "source": {"type":"inline"} | {"type":"uri","uri":"..."},
     "name": "...", "description": "...",
     "mention": {"start":0,"end":4,"text":"@foo"}}
  ],
  "agents": [{"name": "explore", "mention": {...}}],   // @-mentioned agents
  "skills": [{"id": "skill_...", "mention": {...}}],
  "metadata": {},            // stored on message, invisible to model
  "delivery": "steer",       // "steer" (default; before next model call) | "queue" (after current work)
  "resume": true             // false = enqueue in inbox only, don't start the agent
}
```

Response ✔: `{"data": <Session.Inbox.User>}` — the queued inbox item, **not** the
reply:

```json
{"data":{"id":"msg_2ce2a568c001BYJwwSB3agXRx8","sessionID":"ses_...",
 "time":{"created":1798755210902},"type":"user",
 "payload":{"text":"Reply with exactly one word: pong"},"delivery":"steer"}}
```

The prompt call **returns when queued, not when finished.** Completion is
signaled by SSE events (`session.execution.succeeded` / `.failed` /
`.interrupted`) or by `POST /api/experimental/session/{sessionID}/wait`
(`experimental.session.wait`, blocks until the agent stops; returns empty body).

Model and agent are *not* prompt parameters — they're session state:

- **POST `/api/session/{id}/model`** — body `{"model": Model.Ref}` (`session.switchModel`).
- **POST `/api/session/{id}/agent`** — body `{"agent": "build"}` (`session.switchAgent`).
- **POST `/api/session/{id}/interrupt`** — query param `resume` (bool);
  response `{"interrupted": false}` when nothing was running ✔.

### Inbox

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/session/{id}/inbox` | Pending items (`Session.Inbox.Info[]`) ✔ |
| PATCH | `/api/session/{id}/inbox/{inboxID}` | Change delivery: `{"delivery":"steer"\|"queue"}` |
| DELETE | `/api/session/{id}/inbox/{inboxID}` | Cancel a queued item |

Inbox item = union tagged by `type`: `user` (`Session.Inbox.UserPayload`:
`{text, files?, agents?, skills?, metadata?}`), `synthetic`
(`{text, description?, metadata?}`), `compaction`, `move`.

Related: **POST `/api/session/{id}/synthetic`** enqueues a synthetic user
message (body: `{id?, text (req), description?, metadata?, delivery?, resume?}`).

### Messages

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/session/{id}/message` | List (`session.message.list`) |
| GET | `/api/session/{id}/message/{messageID}` | Get one (`{"data": <Message.Info>}`) ✔ |

List query params: `limit`, `order` (`asc`|`desc`, default desc — newest
first ✔), `cursor`, `type` filter: `agent-switched | model-switched |
location-switched | user | synthetic | system | skill | shell | assistant |
compaction | idle`. Items still in the inbox are excluded. Response:
`{"data": [...], "cursor": {"previous":..., "next":...}}`.

**Message types** (`Session.Message.Info` union, discriminated by `type`):

- `user` ✔: `{id, time:{created}, text, type:"user", files?, agents?, skills?, metadata?}`
- `assistant` ✔:

```jsonc
{
  "id": "msg_...", "time": {"created":..., "firstToken":..., "streamed":..., "completed":...},
  "type": "assistant",
  "agent": "build",
  "model": {"id":"deepseek-v4.1-flash-free","providerID":"opencode","variant":...},
  "credentialID": "cred_...",
  "content": [ /* ordered parts: */
    {"type":"reasoning","text":"...","time":{"created":...,"completed":...},"native":{...}},
    {"type":"text","text":"pong","native":{...}},
    {"type":"tool","id":"...","name":"bash","executed":true,
     "state": {"status":"streaming","input":"<partial json string>"}
            | {"status":"running","input":{...},"metadata":{...},"data":...}
            | {"status":"completed","input":{...},"content":[{"type":"text","text":"..."}|{"type":"file","uri":"...","mime":"...","name":null}],"metadata":{...}}
            | {"status":"error","input":{...},"error":<StructuredError>,...},
     "time":{"created":...,"ran":...,"completed":...}}
  ],
  "snapshot": {"start":"...","end":"...","files":[...]},
  "finish": "stop",           // "stop"|"length"|"tool-calls"|"content-filter"|"error"|"unknown"
  "rawFinish": "stop",
  "cost": 0,
  "tokens": {"input":6795,"output":3,"reasoning":11,"cache":{"read":1792,"write":0}},
  "error": {...}, "retry": {...}, "metadata": {...}
}
```

- `idle` ✔ (terminal marker appended after each execution):
  `{"id":"msg_...","time":{"created":...},"type":"idle","outcome":"succeeded"|"failed"|"interrupted","error":{...}}`
- `system`, `synthetic`, `skill`, `shell`, `compaction`,
  `agent-switched`/`model-switched`/`location-switched` (see
  `Session.Message.System/Synthetic/Skill/Shell/Compaction/AgentSelected/ModelSelected/LocationSwitched`).

`Session.StructuredError`: `{"type":string,"message":string,"status":100-599?,"response":{"body":string}?,"retryAfterMs":number?}`.

### Misc useful endpoints

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/session/{id}/compact` | Queue compaction (`{id?, delivery?}`) |
| POST | `/api/session/{id}/generate` | One-shot text from session context: body `{"prompt":string,"files"?,"skills"?}` → `{"data":{"text":...,"tokens":...,"cost":...}}` (no user message persisted) |
| GET | `/api/session/{id}/context` | Context usage report |
| GET | `/api/session/{id}/diff` | Working-tree diff |
| POST | `/api/session/{id}/permission/{requestID}/reply` | Answer a permission ask |
| GET/POST | `/api/session/{id}/permission`, `/form` | List permissions / forms |
| GET | `/api/provider`, `/api/provider/{providerID}` | Providers ✔ (`{"location":...,"data":[{"id","integrationID","name","activation","package","settings":{"baseURL"},...}]}`) — models come from `/api/config` |
| GET | `/api/config` | Merged config |
| GET | `/api/agent`, `/api/command`, `/api/path`… | Agents, commands, paths |
| GET | `/api/location`, `/api/project` | Location & project info |
| POST | `/api/experimental/session/{id}/wait` | Block until agent idle (empty body) ✔ |
| GET | `/api/event` | SSE bus (below) |

(Old `GET /api/config/providers` is gone in 2.7.0 — now 404; use `/api/provider`.)

## 5. SSE event stream — `GET /api/event`

- Query: `types` — repeatable (`?types=session.text.delta&types=session.idle`),
  single value, or a JSON array; also accepts anything matching `^rpc\.`.
  Omit to receive everything. Verified with repeated params ✔.
- Wire format: standard SSE `data:` lines, each one JSON event. Heartbeats are
  comment lines `: heartbeat`. First event on connect:

```json
{"id":"evt_...","type":"server.connected","data":{"stream":"<uuid>"}}
```

**Event envelope** (all events):

```jsonc
{
  "id": "evt_...",              // Event.ID
  "created": 1798755210902,     // epoch ms
  "metadata": {...},            // optional
  "type": "session.text.delta", // event name
  "location": {"directory": "/home/maple"},   // optional; present for most session events
  "data": { ... },              // payload per type (below)
  "durable": {                  // optional; absent on high-frequency deltas
    "aggregateID": "<ses_id>",  // = sessionID
    "seq": 4,                   // monotonic per aggregate
    "version": 1                // Event.VersionEncoded, currently enum [1]
  }
}
```

### Full event-type catalog (the `types` enum in openapi, 109 events)

`location.shutdown`, `models-dev.refreshed`, `credential.updated`,
`credential.switched`, `integration.updated`, `provider.updated`,
`model.updated`, `agent.updated`, `session.created`, `session.agent.selected`,
`session.model.selected`, `session.moved`, `session.renamed`,
`session.metadata.updated`, `session.permissions`, `session.viewed`,
`session.archived`, `session.unarchived`, `session.usage.updated`,
`session.deleted`, `session.forked`, `session.inbox.delivered`,
`session.inbox.enqueued`, `session.inbox.cancelled`,
`session.inbox.delivery.changed`, `session.execution.started`,
`session.execution.succeeded`, `session.execution.failed`,
`session.execution.interrupted`, `session.instructions.updated`,
`session.synthetic`, `session.skill.activated`, `session.shell.started`,
`session.shell.ended`, `session.step.started`, `session.step.first-token`,
`session.step.streamed`, `session.step.ended`, `session.step.failed`,
`session.text.started`, `session.text.delta`, `session.text.ended`,
`session.reasoning.started`, `session.reasoning.delta`,
`session.reasoning.ended`, `session.tool.input.started`,
`session.tool.input.delta`, `session.tool.input.ended`, `session.tool.called`,
`session.tool.durable`, `session.tool.progress`, `session.tool.success`,
`session.tool.failed`, `session.retry.scheduled`,
`session.compaction.started`, `session.compaction.delta`,
`session.compaction.ended`, `session.compaction.failed`,
`session.revert.staged`, `session.revert.cleared`, `session.revert.committed`,
`filesystem.changed`, `reference.updated`, `permission.asked`,
`permission.replied`, `plugin.updated`, `project.updated`, `worktree.updated`,
`worktree.resolved`, `command.updated`, `config.updated`, `skill.updated`,
`pty.created|updated|exited|deleted`, `persistent-pty.added|removed|updated`,
`shell.created|exited|deleted`, `experimental.job.updated`, `form.created`,
`form.replied`, `form.cancelled`, `websearch.updated`,
`experimental.push.updated`, `artifact.updated`, `session.asset.added|updated|removed`,
`session.status`, `session.idle`, `tui.prompt.append`, `tui.command.execute`,
`tui.toast.show`, `tui.session.select`, `installation.updated`,
`installation.update-available`, `vcs.branch.updated`, `mcp.status.changed`,
`mcp.resources.changed`, `experimental.mcp.event`,
`experimental.space.resync|updated|deleted`, `server.connected`, plus
`rpc.*` (pattern-matched).

> Important for a gateway: the 1.x names `message.part.updated` /
> `message.updated` do **not** exist here (they survive only as legacy strings
> in the binary). Streaming text arrives via `session.text.delta` /
> `session.text.ended`, not part-update events.

### Payloads for the chat-relevant events (exact, from openapi + live)

Common to all: `data.sessionID` is always present.

- **`session.inbox.enqueued`** ✔ —
  `{"sessionID","inboxID":"msg_...","item":{"type":"user","payload":{"text":...},"delivery":"steer"}}`
- **`session.inbox.delivered`** ✔ — `{"sessionID","inboxID"}` (fired right when the steer/queue item is handed to the agent)
- **`session.execution.started`** ✔ — `{"sessionID"}` (no `location` field; no `durable`? — it *has* `durable`)
- **`session.execution.succeeded` / `.failed` / `.interrupted`** ✔ —
  `{"sessionID"}`; failed adds `"error": <StructuredError>`; interrupted adds
  `"reason": "user"|"shutdown"|"superseded"|"inactivity"`
- **`session.text.started`** — `{"sessionID","assistantMessageID","ordinal"}`
- **`session.text.delta`** ✔ — `{"sessionID","assistantMessageID","ordinal":0,"delta":"pong"}` (no `durable`)
- **`session.text.ended`** ✔ — `{...,"ordinal", "text":"pong", "native"?}`
- **`session.reasoning.started|delta|ended`** — same shape with `delta`/`text`
- **`session.step.started`** — `{"sessionID","assistantMessageID","agent","model":Model.Ref,"credentialID"?,"snapshot"?,"started":ts}`
- **`session.step.first-token`** — `{"sessionID","assistantMessageID"}`
- **`session.step.ended`** — `{...,"finish","rawFinish"?,"native"?,"cost","tokens","snapshot"?,"files"?}`
- **`session.step.failed`**, **`session.step.streamed`** — streamed carries token deltas
- **`session.tool.input.started|delta|ended`** — tool-call argument streaming
- **`session.tool.called`** — `{"sessionID","assistantMessageID","id","input":{...},"executed":bool,"native"?}`
- **`session.tool.success`** — `{...,"id","content":[Tool.Content...],"metadata"?,"executed"}`
- **`session.tool.failed`** — `{...,"id","error":<StructuredError>,"content"?,"executed"}`
- **`session.tool.progress`**, **`session.tool.durable`**
- **`session.compaction.started|delta|ended|failed`**
- **`session.model.selected`** — `{"sessionID","model","previous"?}`
- **`session.agent.selected`** — `{"sessionID","agent","previous"?}`
- **`session.idle`** — `{"sessionID"}` (fires when session goes idle; pairs with the `idle` message)
- **`session.status`** — `{"sessionID","status": SessionStatus}` where status is `{"type":"idle"}` or `{"type":"retry","attempt","message"?,"action"?}`
- **`permission.asked`** — `{"id","sessionID","action":string,"resources":string[],"save"?,"metadata"?,"source"?,"message"?}`
- **`permission.replied`** — `{"sessionID","requestID","reply"}`
- **`form.created`** — `{"form": <Form.Info>}` (question forms; global ones carry `location`)
- **`form.replied` / `form.cancelled`**
- **`session.created`** — `{"sessionID","projectID","location","subpath"?,"parentID"?,"slug","title"?,"agent"?,"model"?,"metadata"?,"permissions"?,"version"}`

`Tool.Content` = `{"type":"text","text":...}` | `{"type":"file","uri":...,"mime":...,"name":...|null}`.

### Live-verified chat sequence (one prompt, filtered stream)

```
data: {"id":"evt_...","type":"server.connected","data":{"stream":"<uuid>"}}

: heartbeat

data: {... "type":"session.inbox.enqueued","data":{"inboxID":"msg_...","sessionID":"ses_...","item":{"type":"user","payload":{"text":"..."},"delivery":"steer"}},"durable":{"aggregateID":"ses_...","seq":1,"version":1}}
data: {... "type":"session.execution.started","data":{"sessionID":"ses_..."},"durable":{...,"seq":2,...}}
data: {... "type":"session.inbox.delivered","data":{...},"durable":{...,"seq":4,...}}
data: {... "type":"session.text.delta","data":{...,"ordinal":0,"delta":"pong"}}          <- no durable
data: {... "type":"session.text.ended","data":{...,"ordinal":0,"text":"pong"},"durable":{...,"seq":10,...}}
data: {... "type":"session.execution.succeeded","data":{"sessionID":"ses_..."},"durable":{...,"seq":13,...}}
```

Then `GET /api/session/{id}/message` shows `[idle, assistant, user]` (desc).

## 6. Official client identity

Headers the clients send to the **server**:

- `Authorization: Basic base64("opencode:<password>")` — web UI (`boot.js`
  computes exactly this from `?password=` / `?auth_token=` and stores the token
  in localStorage).
- `x-opencode-directory: <encodeURIComponent(absolute path)>` — sent by the
  web SDK glue and desktop for the server's current directory and required for
  `"global"`-scope endpoints (forms, shell, file). Values are URI-encoded
  (double-decodable).
- `X-OpenCode-Capabilities: experimental-media-uri` — sent by the web UI on
  message GETs (media-URI capability negotiation).
- Desktop (`opencode://` fetch bridge): appends `?auth_token=...` (base64 of
  `user:password`, rejected on API paths that already have one), strips
  hop-by-hop headers, and defaults `x-opencode-directory` when unset.

Headers sent to the **LLM provider** (not the server) — from the session
runtime: `x-opencode-session-id`, `x-opencode-parent-session-id`,
`x-session-affinity` / `X-Session-Id` (session hex), `x-opencode-project`,
`x-opencode-client: <client name>`, and User-Agent of the form
`` `opencode/${channel}/${version}/${name}` `` (e.g. `opencode/.../2.7.0/...`).
Pane/SDK variants send `user-agent: opencode/<version>`.

## 7. Quirks checklist for the gateway

1. **Prompt is async + inbox**: `POST .../prompt` returns the queued item;
   collect the reply by tailing `GET /api/event` (filter
   `session.text.delta`/`session.text.ended`, terminate on
   `session.execution.*`) or blocking on `POST .../wait`, then read
   `GET .../message`. The `assistantMessageID` in the delta events is the id to
   fetch/attribute the reply.
2. **Model/agent selection**: set via `POST /api/session/{id}/model` /
   `/agent` (or at create time); no per-prompt override. `variant` is part of
   `Model.Ref`.
3. **Message ordering**: message list is newest-first by default; an `idle`
   message closes each execution. User text is the plain `text` field.
4. **ID formats**: `ses_`, `msg_`, `evt_` prefixes, 26-char suffix; inbox item
   IDs share the `msg_` space; deltas reference `assistantMessageID`.
5. **`durable.seq`** is per-session monotonic — usable for resume/gap
   detection; deltas omit it. There's also `/api/event-watches/*` (durable
   event watch/replay with `x-opencode-event-watches` ack header) for
   replay-after-disconnect.
6. **Directory**: default is the service's cwd (= home in `--service` mode).
   Pass `location.directory` at create time or `x-opencode-directory` per
   request; nonexistent dirs are accepted at session-create time.
7. **Idempotency**: `id` fields on session create and prompt; reuse across
   sessions/kinds → 409 ConflictError.
8. **`resume:false`** parks a message in the inbox (useful to batch prompts).
9. **Auth realm** string is `Basic realm="Secure Area"`; password compare is
   hash + timing-safe server-side; `auth_token` query beats the header.
10. **Web UI is wasm** (Leptos/Rune, `app_bg.wasm`); `boot.js` handles auth
    token exchange (`?password=`/`?auth_token=`, `/api/pair`,
    `/auth/connect/{code}`) and primes with `/api/project`,
    `/api/session?parentID=null&archived=false&order=desc&limit=500`,
    `/api/session/active`.
11. **Heartbeats** are SSE comments (`: heartbeat`) — skip when parsing.
12. `session.execution.started`/`succeeded` payloads carry no `location`
    field; most others do.
13. Errors are tagged-union JSON (`_tag`), not OpenAI-style `{error:{...}}`.

## 8. Minimal gateway flow (curl transcript, all live-verified)

```bash
AUTH="opencode:$(jq -r .password ~/.config/opencode/service.json)"
BASE=http://127.0.0.1:49374

# 1. create session
SID=$(curl -s -u "$AUTH" -X POST $BASE/api/session \
  -H 'content-type: application/json' -d '{"title":"gw"}' | jq -r .data.id)

# 2. pick model/agent
curl -s -u "$AUTH" -X POST $BASE/api/session/$SID/model \
  -H 'content-type: application/json' \
  -d '{"model":{"id":"deepseek-v4.1-flash-free","providerID":"opencode"}}'

# 3. subscribe to the bus (background)
curl -sN -u "$AUTH" "$BASE/api/event?types=session.text.delta&types=session.execution.succeeded&types=session.execution.failed"

# 4. send prompt
curl -s -u "$AUTH" -X POST $BASE/api/session/$SID/prompt \
  -H 'content-type: application/json' -d '{"text":"hello"}'

# 5. wait for completion, read reply
curl -s -u "$AUTH" -X POST $BASE/api/experimental/session/$SID/wait
curl -s -u "$AUTH" "$BASE/api/session/$SID/message?type=assistant&limit=1" | jq '.data[0].content[].text'

# 6. cleanup
curl -s -u "$AUTH" -X DELETE $BASE/api/session/$SID   # -> 204
```
