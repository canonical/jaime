# Design: Integrate Harvest as an AI provider

## Decision 1: call Harvest's `/v1/chat` API with a dedicated `HarvestProvider`

Harvest exposes `POST /v1/chat` (`knowledge-server/src/api/external_chat.rs`)
authenticated with `Authorization: Bearer hk_live_...`. It does not expose an
inbound OpenAI `/chat/completions` endpoint (its `llm/openai_compat.rs` module
is an outbound client used by Harvest to call upstream servers). `HarvestProvider`
therefore subclasses `HTTPProvider` directly and speaks `/v1/chat` using Python's
standard library only.

Rejected:

- **Reuse `RemoteProvider` against Harvest.** Harvest has no inbound
  `/chat/completions` route, so `RemoteProvider` cannot talk to it.
- **Add an OpenAI-compatible inbound endpoint to Harvest.** Modifying Harvest is
  unnecessary when `/v1/chat` already exists, and bypassing Harvest's chat API
  would either skip its grounded agent and thread tracking or force an ill-fitting
  wire format onto stateful agent runs.

## Decision 2: dedicated `harvest-url` option and symmetric URL validation

Add a shared string config option `harvest-url` (default `""`) holding the
Harvest server root (for example `https://harvest.internal` or a reverse-proxy
prefix such as `https://ops.internal/harvest`). Trailing slashes are stripped;
any path prefix is preserved so `{base_url}/v1/chat` resolves cleanly.

Validation rules in `_shared_config_error` and `_get_ai_provider`:

- `provider=harvest` with empty `harvest-url` -> error
  `provider=harvest but harvest-url is not set` (blocks in `suggest` mode).
- `provider=harvest` with empty `api-token` -> error
  `provider=harvest but api-token is not set` (blocks in `suggest` mode).
- `harvest-url` set while `provider` is `gemini`, `openrouter` or `remote` ->
  blocks with `harvest-url is set but provider is not 'harvest'`.
- `provider-remote-url` set while `provider` is `gemini`, `openrouter` or
  `harvest` -> blocks with
  `provider-remote-url is set but provider is not 'remote'`.
- When `provider=none`, both `harvest-url` and `provider-remote-url` are inert
  and left alone, matching `provider-remote-url` today.

`_check_provider` includes `harvest-url` in its `CheckCache` SHA-256 key so
changing the target server immediately invalidates a cached connectivity check.

Rejected:

- **Overload `provider-remote-url` for both `remote` and `harvest`.** Already
  rejected in `ARCHITECTURE.md` for mixing distinct protocols under one option;
  an operator switching between Ollama (`/v1`) and Harvest would have to know
  two different URL conventions for the same key.
- **Name the option `provider-harvest-url`.** `remote` needed the `provider-`
  prefix because `remote-url` alone is ambiguous; `harvest-url` already names
  the target system unambiguously.

## Decision 3: request `sources: "raw"`, disable `diagrams`, and persist per-turn code-reference files

`HarvestProvider.generate(prompt)` sends:

```json
{
  "message": "<prompt>",
  "sources": "raw",
  "diagrams": "disabled",
  "tracking_id": "jaime-<incident-id>"
}
```

(`tracking_id` is included only when non-empty; see Decision 4.)

- `diagrams: "disabled"` causes Harvest's `with_diagram_instruction` helper
  (`external_chat.rs:103`) to append `"Do not include diagrams in the answer."`
  instead of inviting ASCII or Mermaid diagrams into plain-text Juju action
  results.
- `sources: "raw"` returns the exact code locations Harvest's agent read while
  answering (`{repo, version, file, line, end_line?}` from `agent/mod.rs:91`),
  with no extra database lookups in Harvest. Unlike `sources: "url"`
  (`external_chat.rs:182`), `"raw"` never drops citations for repositories that
  lack a configured upstream URL in Harvest's `repositories` table.

How code references flow and are persisted (Option B - separate per-turn file in
`report-dir`, mirroring `Turn.report_file`):

1. **Provider capture without changing `AIProvider.generate`:**
   `HarvestProvider.generate(prompt)` resets `self.last_sources: tuple[dict, ...]
   = ()` before the HTTP request, then validates `result.get("sources")`:
   non-list or missing values yield `()`, malformed items are skipped, valid
   items keep `{repo, version, file, line}` plus optional `end_line`, and the
   tuple is capped at `MAX_SOURCES = 50`. Because `_get_ai_provider` builds a
   fresh provider per call, `last_sources` has no cross-call state hazard, and
   `AIProvider.generate(prompt) -> tuple[str, UsageMetadata]` stays unchanged.
2. **In-memory hand-off (`suggest.py` -> `incident.py`):**
   `run_suggest` and `run_ask` read `raw = getattr(provider, "last_sources", ())`
   (accepting it only when `isinstance(raw, (list, tuple))` so `MagicMock` test
   doubles evaluate to `()`) and pass it to `Suggestion.from_llm(...,
   sources=...)`. `Suggestion` carries `sources: tuple[dict, ...] = ()`
   transiently in memory.
3. **Write-once file in `report-dir` (`report.py` and `core.py`):**
   `Turn` gains `sources_file: str = ""` (a file name in `report-dir`, omitted
   from `Turn.to_dict()` when empty, just like `report_file`). In `_store_turn`,
   after `incident.append_turn(turn)` assigns the monotonic per-incident
   `turn.id` (`turn_seq` never repeats even after `prune_turns`), non-empty
   sources are written to `<report-dir>/<incident-id>-turn-<turn-id>-sources.json`
   via `write_sources_file`:

   ```json
   {
     "kind": "code-references",
     "provider": "harvest",
     "incident_id": "<incident-id>",
     "turn_id": 1,
     "generated_at": "<utc-iso>",
     "sources": [
       {
         "repo": "postgresql-operator",
         "version": "abc1234",
         "file": "src/charm.py",
         "line": 142,
         "end_line": 168
       }
     ]
   }
   ```

   The envelope sets `"kind": "code-references"` explicitly so static charm/code
   citations are never mistaken for collected host or cluster runtime evidence.
   When `sources` is empty (other providers, or a Harvest turn that read no
   indexed code), no file is written and `sources_file` remains `""`. If writing
   the file raises `OSError`, Jaime logs a warning and keeps the turn with
   `sources_file = ""` so the diagnosis itself is never lost.
4. **Action results, audit log and prompts:**
   - `_store_suggestion` returns the persisted `Turn` alongside `Suggestion` (or
     propagates `turn.sources_file`) so `get-suggestion` (both fresh and cached
     hits) and `ask` include `"sources-path": report_path(report_dir,
     sources_file)` whenever `sources_file` is non-empty.
   - `list-suggestions` includes `"sources_file"` on turn records that have one.
   - `_store_turn` includes `sources_file` in the `suggestion-generated`
     `events.jsonl` entry when non-empty.
   - Prompts (`build_suggest_prompt`, `build_ask_prompt`) do **not** include
     `sources`, keeping prompts bounded and leaving the redacted report as the
     only evidence embedded in the prompt.

Rejected:

- **`sources: "disabled"`.** Discards verifiable code citations that explain
  which charm files and lines grounded Harvest's diagnosis.
- **`sources: "url"`.** Runs one Harvest DB query per source and silently omits
  sources whose repository has no upstream URL configured.
- **Inline `sources` array inside `status-state.json` (Option A).** Grows the
  mutable state file with every turn and loses citations when `prune_turns`
  rotates turns past `MAX_TURNS = 20`, whereas a file in `report-dir` stays small
  in state and survives turn pruning alongside report versions.
- **Return a 3-tuple from `AIProvider.generate`.** Breaks every existing
  provider implementation and test double for metadata only Harvest produces.

## Decision 4: one Harvest thread per incident; report always sent, Jaime history omitted

Each incident maps to one Harvest conversation thread via
`tracking_id = f"jaime-{incident_id}"`. Harvest scopes `api_chat_threads` by
`(api_key_id, tracking_id)`, and `incident_id` is a UUID4, so threads never
collide across incidents or API keys and an operator can inspect the full
incident thread in the Harvest UI.

`tracking_id` is an optional client-supplied request field, not a read-only
server id: Harvest persists the supplied value as the thread key and echoes it
in the response, and reuses the thread on later calls with the same key. When
Jaime omits it, Harvest generates `trk_<uuid>` and returns it (the `trk_...`
value in the review example is this omitted case). `conversation_id` is always
server-generated and informational to Jaime. `include_history` is unrelated: it
only adds a `history` array to the response and does not skip loading prior turns
into the agent. The full contract, including its error table and `tracking_id`
lifecycle, is recorded in `api-contract.md`.

How context is split between Jaime and Harvest:

- **Initial suggestion (`run_suggest`) and `get-suggestion`:** prompt is
  unchanged (`build_suggest_prompt`).
- **Follow-up questions (`run_ask`):** `AIProvider` defines a class attribute
  `keeps_conversation: bool = False`, overridden to `True` on `HarvestProvider`.
  In `_run_mode_logic`, when `getattr(provider, "keeps_conversation", False) is
  True`, `run_ask` is called with `history=None` so Jaime omits its local
  `Previous conversation:` block (which truncates prior answers to 400
  characters). Harvest loads the full prior turns from `api_chat_threads`
  server-side instead.
- **Report sent on every turn:** the redacted report remains in every `suggest`
  and `ask` prompt. Jaime refreshes reports on cooldown (`<id>-v2.md`, ...), so
  a later `ask` may target newer evidence than turn 1; furthermore, Harvest
  compacts conversation history once it exceeds `compaction_threshold_chars`
  (40,000 characters by default, keeping the last 6 messages verbatim), which
  could otherwise summarise an earlier report into lossy prose.
- **Threading `incident_id` without changing `AIProvider.generate`:**
  `_run_mode_logic` gains `incident_id: str = ""` (passed by `_open_incident`,
  `_on_action_get_suggestion` and `_on_action_ask`) and forwards it to
  `_get_ai_provider(incident_id: str = "")`, which constructs
  `HarvestProvider(api_token, base_url, tracking_id=f"jaime-{incident_id}" if
  incident_id else "")`. Callers without an incident (config check and machine
  `relation-joined` diagnostics-plan generation) omit `incident_id`, so
  `tracking_id` is omitted from the request body and Harvest assigns a fresh
  one-off `trk_...` id. Existing `AIProvider` subclasses and test doubles that
  implement `generate(self, prompt)` require no signature changes.

Costs accepted:

- Every `ask` turn stores another copy of the report in the Harvest thread until
  Harvest's 40k-character compaction summarises older messages.
- Harvest retains all turns in PostgreSQL even after Jaime's local `prune_turns`
  cap rotates old turns out of `status-state.json`.

Rejected:

- **Stateless per call (no `tracking_id`).** Simpler and cheaper per turn, but
  scatters a single incident across unrelated conversations in Harvest and
  forces `ask` to rely on Jaime's 400-character answer truncation.
- **Send the report only once per report version.** Cheapest in tokens, but
  breaks if Harvest compacts the turn that held the report, and adds stateful
  version tracking across provider calls.
- **Add `thread_id` to `AIProvider.generate(prompt, ...)`.** Touches the base
  ABC, `suggest.py` and every fake provider in tests that defines a one-argument
  `generate(prompt)`.

## Decision 5: zero-token connectivity and auth check via `GET /v1/chat/<probe>`

Harvest's `/health` route is public and does not inspect the `Authorization`
header, while `POST /v1/chat` runs the full LLM agent and spends tokens. Only
`/v1/chat` and `/v1/chat/:tracking_id` sit behind the `require_api_key`
middleware (`knowledge-server/src/api/mod.rs:1066`).

`HarvestProvider.check()` therefore sends
`GET {base_url}/v1/chat/jaime-auth-check-{uuid4_hex}` with
`Authorization: Bearer <api-token>` and a 15-second timeout:

- **HTTP 404:** `require_api_key` authenticated the Bearer key against the
  database, and `external_chat::history` found no thread for the random probe
  id. Returns `None` (healthy).
- **HTTP 200:** Unexpected for a fresh UUID, but still proves reachability and
  valid auth. Returns `None`.
- **HTTP 401:** Invalid, missing or revoked API key. Returns
  `Harvest API HTTP 401: <body[:500]>`.
- **Any other HTTP status or `URLError`:** Returns a formatted error string,
  matching `HTTPProvider._check_url`.

Rejected:

- **Probe `GET /health`.** Accepts invalid or revoked API keys, letting a
  broken secret pass `config-changed` and fail only during a real incident.
- **Probe `POST /v1/chat` with a tiny prompt.** Invokes the LLM, incurs cost and
  pollutes the user's Harvest conversation list with health-check threads.

## Decision 6: usage and cost mapping

Harvest's `/v1/chat` response aggregates token usage across every LLM call the
agent made during the turn (`llm_call_count` >= 1) into `usage`:

```json
{
  "input_tokens": 1200,
  "output_tokens": 350,
  "cache_read_tokens": 400,
  "cache_creation_tokens": 0,
  "reasoning_tokens": 50
}
```

plus integer `cost_microusd` and optional `provider: {provider_id, kind, model}`.
`HarvestProvider` maps these to `UsageMetadata`:

- `prompt_tokens = input_tokens + cache_read_tokens + cache_creation_tokens`
- `completion_tokens = output_tokens + reasoning_tokens`
- `total_tokens = prompt_tokens + completion_tokens`
- `cost_usd = None` when `cost_microusd` is missing or `<= 0`, else
  `cost_microusd / 1_000_000`
- `model = response.get("provider", {}).get("model") or "harvest"`

Why `cost_microusd == 0` maps to `None`, and its limitation:

In Harvest (`knowledge-server/src/cost/mod.rs` and `cost/rates.rs`),
`default_pricing_for()` always returns a rate, falling back to a built-in
placeholder `UNKNOWN_MODEL` (`1_000` input / `3_000` output micro-USD per 1k
tokens) for unrecognised models. Consequently:

1. `cost_microusd == 0` occurs only when token counts are zero, when an operator
   explicitly configured zero rates, or when sub-microdollar usage truncated to
   `0`. Treating `0` as `None` avoids reporting `$0.000000` when no meaningful
   cost was computed, at the minor cost of hiding an operator-configured `$0`
   rate.
2. Harvest does **not** return `0` for an unknown model; it returns a non-zero
   estimate indistinguishable from a real list price. Jaime records that figure
   as reported today; see *Future / upstream Harvest* for how Harvest can expose
   pricing provenance.

A missing, non-string or whitespace-only `response` field raises `RuntimeError`,
matching `GeminiProvider` and `OpenAIChatProvider`.

## Decision 7: Harvest owns model selection

In `external_chat.rs` (`selection_from`), Harvest ignores `req.model` unless
`req.provider_id` is also supplied:

```rust
fn selection_from(req: &ChatRequest) -> Option<ProviderSelection> {
    req.provider_id.clone().map(|provider_id| ProviderSelection {
        provider_id,
        model: req.model.clone(),
        cache_breakpoint_index: None,
    })
}
```

`HarvestProvider` sends neither `provider_id` nor `model`, delegating provider
routing and fallback to Harvest's configured chain. Jaime's `model` charm option
is documented as ignored when `provider=harvest` (left unblocked if set, so
switching providers remains frictionless).

Because Jaime does not choose the model for `harvest`, `actions.py`
`_cached_suggestion` skips the `stored_model != current_model` cache
invalidation check when `current_provider == Provider.HARVEST`. Otherwise
`current_model` (`""`) would never match `stored_model` (for example
`"claude-sonnet-5-5"`), causing every `get-suggestion` call to bypass the cache
and re-query Harvest.

Rejected:

- **Add a `harvest-provider-id` charm option now.** Expands config surface and
  couples charm configuration to internal Harvest provider IDs before operators
  have asked for per-charm model overrides. Noted under *Future / upstream
  Harvest*.

## Decision 8: 600-second generation timeout

Set `_generate_timeout_seconds = 600` on `HarvestProvider` (matching
`RemoteProvider`), while keeping `_check_timeout_seconds = 15`. Harvest's
`/v1/chat` call is synchronous and runs a multi-turn tool-using agent loop that
Harvest's own documentation notes can take a minute or more.

The socket timeout only bounds Jaime's connection to `harvest-url`. It does not
override a reverse proxy in front of Harvest: the hosted deployment behind
Cloudflare returns `524` after its default ~100-second origin timeout, well
before Jaime's 600 seconds. This is a deployment limitation, not an auth problem
(a bad key returns a fast `401`), and it affects Jaime's long code-crawl
diagnoses in particular. When Harvest finishes the run server-side after a
`524`, Jaime cannot tell and does not retry, so a manual retry may duplicate
work. See the deployment caveat in `api-contract.md`; until Harvest ships
streaming or async retrieval, operators should target the origin directly or
raise Cloudflare's origin timeout.

## Bounds and safety

- **No remote command execution (observe/report boundary preserved).** Harvest's
  `/v1/chat` handler constructs its agent in `Space::personal(&principal.user_id)`,
  whose mode is `Mode::Chat`. In `knowledge-server/src/toolsets/mod.rs`
  (`for_mode`), `Mode::Chat` receives only `&[Knowledge, Artifacts, Skills]`;
  `DeployAgents`, `Terraform` and `Sandboxes` are restricted to `Mode::Deploy`
  (enforced by Harvest's unit test `only_deploy_mode_reaches_deployment_agents`).
  A Harvest call triggered by Jaime therefore cannot execute commands on managed
  machines or mutate infrastructure.
- **Secrets redaction and token safety.** Prompts sent to Harvest are built from
  the already-redacted report file on disk (`redact.py`), and operator `ask`
  questions pass through `redact_text` before `_run_mode_logic`. The `hk_live_`
  Bearer token lives only in request headers and is never logged or echoed in
  error strings; HTTP error bodies remain capped at 500 characters by
  `HTTPProvider`.
- **New data-retention boundary.** Unlike stateless LLM gateways, Harvest
  persists every `/v1/chat` user message and assistant reply in PostgreSQL
  (`conversations` and `conversation_messages`) under the user who owns the API
  key, tagged `origin_type = 'api'`. Redacted incident reports sent by Jaime
  therefore remain in Harvest's database according to Harvest's retention policy,
  even after `juju run jaime/0 reset` or local turn pruning on the charm unit.
  Configuration and how-to docs must call this out explicitly.
- **Auditability and bounded artifacts.** Raw collected evidence and the non-AI
  Markdown report are still written to disk before any Harvest call. If Harvest
  is unreachable or errors, the report remains intact and auditable. Every
  successful call records the actual model Harvest reported (`provider.model`)
  in `UsageMetadata`, `status-state.json` and `events.jsonl`, and any Harvest
  code references (capped at `MAX_SOURCES = 50` entries per turn) are persisted
  as a write-once `<incident-id>-turn-<turn-id>-sources.json` artifact in
  `report-dir` and linked from `status-state.json` and `events.jsonl`.

## Edge cases

| Case | Behaviour |
|---|---|
| Invalid or revoked `hk_live_` key (`401`) | `check()` returns `Harvest API HTTP 401: ...`; `config-changed` or `get-suggestion` blocks the unit; `ask` fails the action without blocking |
| Harvest reachable, probe thread absent (`404` on `check()`) | Treated as healthy (`None`) and cached in `CheckCache` |
| Harvest returns `500` (`query failed` / DB failure) or `503` | `generate()` logs and raises `HTTPError`; incident report stays on disk; unit records AI error (or `ask` fails cleanly) |
| Harvest returns `524` after a long run (Cloudflare origin timeout) | `generate()` logs and raises `HTTPError`; the run may still have completed server-side; report and evidence stay on disk and the AI error is audited; no automatic retry, so a manual retry may duplicate work |
| Harvest returns empty or missing `response` | `generate()` raises `RuntimeError("Harvest returned empty response")` |
| `harvest-url` has trailing `/` or subpath `/harvest/` | Normalised with `.rstrip("/")`; requests hit `<base>/v1/chat` |
| `cost_microusd` is `0` or absent | `UsageMetadata.cost_usd` is `None` |
| `provider` block absent in `/v1/chat` response | `UsageMetadata.model` falls back to `"harvest"` |
| Harvest returns `sources: []` or omits `sources` | `last_sources` is `()`; no `*-sources.json` file is written; `sources_file` and `sources-path` are omitted |
| Harvest returns > 50 `sources` or malformed entries | Malformed items are skipped; valid items are truncated to `MAX_SOURCES = 50` |
| `OSError` writing `<incident-id>-turn-<turn-id>-sources.json` | Warning logged; turn and answer still saved with `sources_file = ""` |
| Turn pruned past `MAX_TURNS = 20` | `<incident-id>-turn-<turn-id>-sources.json` remains in `report-dir`; monotonic `turn_seq` prevents `turn.id` collision |
| `get-suggestion` called twice on unchanged report with `provider=harvest` | Second call returns cached suggestion (`cached=true`, including `sources-path` if stored) despite `model` config being empty |
| Machine charm `relation-joined` diagnostics plan with `provider=harvest` | Calls `_get_ai_provider()` with no `incident_id`; `tracking_id` omitted; if Harvest wraps JSON in prose and validation fails, `_generate_diagnostics` falls back to `make_empty_plan` as with other providers |
| `model` config left non-empty when switching from `gemini` to `harvest` | Allowed (not blocked) and ignored; documented |

## Non-goals

- Changes to the `canonical/harvest` codebase in this feature.
- Streaming SSE responses from Harvest (`/v1/chat` is synchronous JSON today;
  Harvest plans streaming or async retrieval for long runs).
- Sending Juju `Idempotency-Key` headers (Jaime does not automatically retry
  failed `POST /v1/chat` calls within a hook).
- Synchronising `juju run jaime/0 reset` with conversation deletion in Harvest.

## Future / upstream Harvest

1. **Expose pricing provenance (`cost_basis`) on `/v1/chat`.** Because Harvest's
   `default_pricing_for()` falls back to `UNKNOWN_MODEL`, clients cannot tell an
   operator-configured rate, a built-in vendor list price, a fallback guess for
   an unknown model, and a genuinely free (`$0`) model apart. Adding
   `"cost_basis": "configured" | "builtin" | "estimated" | "none"` to `/v1/chat`
   (derived from `PricingTable::lookup` and `rates::vendor_rate`) would let
   `HarvestProvider` record `0.0` when `cost_basis == "configured"` and `None`
   when `cost_basis` is `"estimated"` or `"none"`.
2. **Model override support.** If Harvest relaxes `selection_from` to honour
   `model` against the default provider without requiring `provider_id` (or
   introduces stable model aliases), Jaime can forward a non-empty `model`
   option directly (or add an optional `harvest-provider-id` config key) and
   re-enable model-change cache invalidation when `model` is set.
3. **Optional stateless / per-turn history control on `/v1/chat`.** The existing
   `include_history` field only adds a `history` array to the response; Harvest
   still loads prior messages for the agent, so it is not this control. If
   Harvest adds a request flag to skip loading prior messages while still
   grouping turns under `tracking_id` (or pins the initial message against
   compaction), Jaime could avoid sending repeated report copies on long `ask`
   threads.
4. **Streaming or async `POST /v1/chat`.** Once Harvest ships its preferred
   streaming response (or a fast `200`/`201` with a `tracking_id` to poll),
   `HarvestProvider` can avoid Cloudflare's ~100-second `524` on long code-crawl
   diagnoses without targeting the origin directly.
