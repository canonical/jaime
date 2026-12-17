# Harvest API contract

Reference contract for the two Harvest endpoints `HarvestProvider` uses. It is
recorded here so the spec and its tests have a fixed target, and so the
`tracking_id` direction (request input or response output) is unambiguous.

## Source and scope

- Captured from `canonical/harvest` at commit
  `93e340320928b994f0ccdba2d3ce150886a8e93a` (2026-11-18).
- Source files: `knowledge-server/src/api/external_chat.rs`,
  `knowledge-server/src/api/mod.rs` (routes and auth),
  `knowledge-server/src/auth/api_keys.rs` (`401` body),
  `knowledge-server/src/agent/mod.rs` (`Source`),
  `knowledge-server/src/llm/types.rs` (`Usage`),
  `knowledge-server/src/turns/idempotency.rs`.
- In scope: `POST /v1/chat` and `GET /v1/chat/{tracking_id}`. Everything else in
  Harvest is out of scope.
- Recap of `harvest-url`: a base URL such as `https://harvest.internal` or a
  reverse-proxy prefix such as `https://ops.internal/harvest`. Trailing slashes
  are stripped before `/v1/chat` is appended.

## Authentication

- Both endpoints sit behind the `require_api_key` middleware
  (`api/mod.rs:1066-1073`).
- Send `Authorization: Bearer hk_live_...`.
- A missing, malformed, unknown or revoked key returns `401` with body
  `{"error": "unauthorized"}` (`auth/api_keys.rs:177-198`). The check is fast and
  happens before any LLM work.
- Send `Content-Type: application/json` on `POST`.
- Harvest's `/health` route is public and does not inspect the header, so it is
  not a valid auth probe.

## POST /v1/chat

### Request body

| Field             | Type    | Default  | Meaning                                                                 |
| ----------------- | ------- | -------- | ----------------------------------------------------------------------- |
| `message`         | string  | —        | Required, must be non-empty. The prompt.                                |
| `tracking_id`     | string  | omitted  | Optional thread key. When set, Harvest persists it and reuses the thread. When omitted, Harvest generates `trk_<uuid>`. |
| `sources`         | enum    | `"url"`  | `raw`, `url` or `disabled`. `raw` returns code locations verbatim.       |
| `diagrams`        | enum    | `"ascii"`| `mermaid`, `ascii` or `disabled`. `disabled` appends "Do not include diagrams in the answer." |
| `include_history` | boolean | `false`  | When `true`, adds a `history` array to the response. It does **not** skip loading prior turns into the agent. |
| `provider_id`     | string  | omitted  | Optional Harvest provider id.                                           |
| `model`           | string  | omitted  | Optional model; ignored unless `provider_id` is also supplied.          |

Jaime sends `sources: "raw"`, `diagrams: "disabled"` and, when it has an
incident, `tracking_id: "jaime-<incident-id>"`. It sends neither `provider_id`
nor `model`.

### Response `200`

| Field              | Type    | Meaning                                                              |
| ------------------ | ------- | -------------------------------------------------------------------- |
| `tracking_id`      | string  | The effective thread key: the request value, or a generated `trk_<uuid>`. |
| `conversation_id`  | string  | Server-generated conversation UUID for the thread.                    |
| `response`         | string  | The assistant answer.                                                 |
| `usage`            | object  | Aggregated token usage, see below.                                   |
| `tool_calls_made`  | integer | Number of tool calls the agent made.                                 |
| `tool_errors`      | integer | Number of tool calls that errored.                                   |
| `turns`            | integer | Number of agent turns.                                               |
| `duration_ms`      | integer | Server-side duration in milliseconds.                                |
| `llm_call_count`   | integer | Number of upstream LLM calls.                                        |
| `cost_microusd`    | integer | Cost in micro-USD, computed by Harvest pricing.                      |
| `provider`         | object  | Optional: `{provider_id, kind, model}` when a provider was used.     |
| `sources`          | array   | Present when `sources` is `raw` or `url`; absent when `disabled`.    |
| `history`          | array   | Present only when `include_history` is `true`.                       |

`usage` fields:

| Field                       | Type    |
| --------------------------- | ------- |
| `input_tokens`              | integer |
| `output_tokens`             | integer |
| `cache_read_tokens`         | integer |
| `cache_creation_tokens`     | integer |
| `reasoning_tokens`          | integer |

With `sources: "raw"`, each `sources` entry is (`agent/mod.rs:90-98`):

```json
{
  "repo": "postgresql-operator",
  "version": "abc1234",
  "file": "src/charm.py",
  "line": 142,
  "end_line": 168
}
```

`end_line` is omitted when absent. With `sources: "url"`, entries are
`{title, url}` instead, and repositories without a configured URL are dropped.

## GET /v1/chat/{tracking_id}

- Query parameter `limit`, default `200`, clamped to `1..=1000`.
- `200` body:

  ```json
  {
    "tracking_id": "jaime-<incident-id>",
    "conversation_id": "<uuid>",
    "history": []
  }
  ```

- `404` with body `{"error": "not found"}` when no thread exists for that key
  under the calling API key. This is the response `check()` relies on.

## Errors

| Status | Body                                                                 | Cause                                                     |
| ------ | -------------------------------------------------------------------- | --------------------------------------------------------- |
| `400`  | `{"error": "message must not be empty"}`                             | `message` is empty or whitespace.                         |
| `401`  | `{"error": "unauthorized"}`                                          | Missing/invalid/revoked API key.                          |
| `404`  | `{"error": "not found"}`                                             | `GET` thread does not exist.                              |
| `409`  | `{"error": "this request was already accepted", "duplicate": true, "turn_id": "..."}` | Replayed `Idempotency-Key`.                  |
| `500`  | `{"error": "server error"}` / `"query failed"` / `"failed to persist conversation"` | Harvest DB or agent failure. |
| `503`  | `{"error": "could not register the request, retry"}`                 | Idempotency reservation failure.                          |

A reverse proxy in front of Harvest can add its own statuses (`502`, `503`,
`504`, Cloudflare `524`); those bodies are proxy-generated, not Harvest's.

## `Idempotency-Key` header

Harvest accepts an optional `Idempotency-Key` header (max 200 characters,
`turns/idempotency.rs`). A replay returns `409` with `"duplicate": true`; a
reservation failure returns `503`. Jaime does **not** send this header and does
not automatically retry `POST /v1/chat` within a hook, so this remains a
non-goal.

## `tracking_id` lifecycle (clarification)

`tracking_id` is a field in both the request and the response, so the review
question is answered as follows:

- **When Jaime supplies it**, Harvest writes it into `api_chat_threads` keyed by
  `(api_key_id, tracking_id) -> conversation_id`, stamps
  `conversations.origin_tracking_id`, and echoes it in the response. On the next
  call with the same key, Harvest finds the thread and reuses its conversation.
  This is what groups every turn of one incident under one thread.
- **When Jaime omits it**, Harvest generates `trk_<uuid>` (`tracking_id()` in
  `external_chat.rs`), stores the thread under that key, and returns it. Jaime
  does not persist the generated id; the next call without `tracking_id` starts
  a new thread.
- The `trk_9ea82d5d...` value in the review example is the **omitted** case. It
  is server-generated, not a value the client supplied.
- `conversation_id` is always server-generated and stable per thread. Jaime does
  not need it; it is informational.
- `include_history` is unrelated to threading. It only adds a `history` array to
  the response. Harvest always loads prior turns of the thread into the agent,
  so Jaime still omits its own truncated history block on `ask`.

## Deployment caveat: Cloudflare `524`

- The hosted deployment at `https://harvest.thinking-cloud.net` sits behind
  Cloudflare, whose default origin timeout is about 100 seconds. A request that
  runs longer returns `524`.
- This is **not** an auth failure. In the review, the same `HARVEST_API_KEY`
  returned `200` for a short question and `524` for a long one. A bad key would
  instead return a fast `401` from Harvest.
- Long agent runs (code crawl, multi-turn reasoning) are exactly Jaime's
  incident-diagnosis case, so `524` is a real operational risk, not an edge
  case. Jaime's 600-second socket timeout does not override the proxy.
- On `524` Jaime cannot tell whether Harvest finished the turn server-side. It
  records an AI error and keeps the report and evidence; it does not retry
  automatically. A manual retry may duplicate work because Jaime sends no
  `Idempotency-Key`.
- Mitigations until Harvest ships streaming or async retrieval: point
  `harvest-url` at the origin rather than through Cloudflare, or use a Cloudflare
  plan with a longer origin timeout.

## Examples

Short request (omitted `tracking_id`, so Harvest generates one):

```bash
curl -sS -X POST "$HARVEST_URL/v1/chat" \
  -H "Authorization: Bearer $HARVEST_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"message": "Hello, who are you?"}'
```

`200` response (abridged from the review):

```json
{
  "conversation_id": "1fe53171-874d-4258-9bfc-a1cdc5296c6e",
  "cost_microusd": 5726,
  "duration_ms": 2964,
  "llm_call_count": 1,
  "provider": {
    "kind": "openai-compatible",
    "model": "openai/gpt-5.3-codex",
    "provider_id": "openrouter"
  },
  "response": "I'm an AI code analysis assistant.",
  "sources": [],
  "tool_calls_made": 0,
  "tool_errors": 0,
  "tracking_id": "trk_9ea82d5d4026400d9a2cc7c3368b711d",
  "turns": 0,
  "usage": {
    "cache_creation_tokens": 0,
    "cache_read_tokens": 4864,
    "input_tokens": 5054,
    "output_tokens": 62,
    "reasoning_tokens": 26
  }
}
```

Long request through Cloudflare:

```text
error code: 524
```
