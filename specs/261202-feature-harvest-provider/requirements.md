## Requirements

### Requirement: `harvest` is a supported AI provider

Jaime SHALL accept `provider=harvest` and validate `harvest-url` and `api-token`
consistently across both machine and Kubernetes charms.

#### Scenario: valid `harvest` configuration
- **WHEN** `mode=suggest`, `provider=harvest`, `harvest-url` is set to a
  reachable Harvest server, and `api-token` holds a valid Harvest API key (plain
  or `secret:<id>`)
- **THEN** `_shared_config_error` returns `None`
- **AND** `_get_ai_provider` returns a `HarvestProvider` instance

#### Scenario: missing `harvest-url`
- **WHEN** `mode=suggest`, `provider=harvest`, and `harvest-url` is empty
- **THEN** the unit enters `blocked` status with
  `provider=harvest but harvest-url is not set`

#### Scenario: missing `api-token`
- **WHEN** `mode=suggest`, `provider=harvest`, `harvest-url` is set, and
  `api-token` is empty
- **THEN** the unit enters `blocked` status with
  `provider=harvest but api-token is not set`

#### Scenario: `harvest-url` set with another active provider
- **WHEN** `harvest-url` is non-empty and `provider` is `gemini`, `openrouter`,
  or `remote`
- **THEN** the unit enters `blocked` status with
  `harvest-url is set but provider is not 'harvest'`

#### Scenario: `provider-remote-url` set with `harvest`
- **WHEN** `provider-remote-url` is non-empty and `provider` is `harvest`
- **THEN** the unit enters `blocked` status with
  `provider-remote-url is set but provider is not 'remote'`

#### Scenario: `harvest-url` set while `provider=none`
- **WHEN** `provider=none` and `harvest-url` is non-empty
- **THEN** `harvest-url` is ignored and does not block the unit

### Requirement: `check()` validates reachability and the API key without spending tokens

`HarvestProvider.check()` SHALL verify both network reachability and API key
validity against Harvest without invoking an LLM call.

#### Scenario: valid API key returns 404 on unknown probe thread
- **WHEN** `HarvestProvider.check()` sends `GET <harvest-url>/v1/chat/<probe>`
  with `Authorization: Bearer <token>` and Harvest responds HTTP `404`
- **THEN** `check()` returns `None`

#### Scenario: invalid or revoked API key returns 401
- **WHEN** Harvest responds HTTP `401` to the `check()` request
- **THEN** `check()` returns an error string containing `Harvest API HTTP 401`
- **AND** the API token appears nowhere in the returned message or logs

#### Scenario: server error or connection failure
- **WHEN** Harvest responds with HTTP `500` or the connection fails with
  `URLError`
- **THEN** `check()` returns a non-empty error description

#### Scenario: changing `harvest-url` invalidates the connectivity check cache
- **WHEN** a `check()` result is cached and the operator updates `harvest-url`
- **THEN** `_check_provider` performs a fresh `check()` against the new URL

### Requirement: `generate()` speaks Harvest's `/v1/chat` contract

`HarvestProvider.generate(prompt)` SHALL `POST` JSON to `<harvest-url>/v1/chat`
using the standard library only and return `(response_text, UsageMetadata)`.

#### Scenario: incident-scoped call sends `tracking_id`, requests raw sources, and disables diagrams
- **WHEN** `HarvestProvider` is constructed for incident `<id>` and
  `generate(prompt)` is called
- **THEN** it `POST`s to `<harvest-url>/v1/chat` (with any trailing slash on
  `harvest-url` stripped)
- **AND** sends header `Authorization: Bearer <token>` and
  `Content-Type: application/json`
- **AND** sends JSON body `{"message": prompt, "sources": "raw",
  "diagrams": "disabled", "tracking_id": "jaime-<id>"}`
- **AND** sends neither `model` nor `provider_id`
- **AND** uses a 600-second request timeout

#### Scenario: non-incident call omits `tracking_id`
- **WHEN** `_get_ai_provider()` is called without an `incident_id` (such as
  during machine diagnostics-plan generation)
- **THEN** `HarvestProvider.generate(prompt)` omits `tracking_id` from the
  request payload

#### Scenario: empty or missing `response` raises `RuntimeError`
- **WHEN** Harvest returns HTTP `200` with `{"response": ""}` or without a
  `response` key
- **THEN** `generate()` raises `RuntimeError`

### Requirement: one Harvest conversation per incident without duplicate Jaime history

All turns for a given incident SHALL share one Harvest `tracking_id`, and `ask`
calls SHALL carry the latest redacted report while omitting Jaime's truncated
history block.

#### Scenario: initial suggestion and follow-up `ask` share `tracking_id`
- **WHEN** an incident `<id>` opens in `suggest` mode and the operator later runs
  `ask` on `<id>`
- **THEN** both requests carry `"tracking_id": "jaime-<id>"`

#### Scenario: supplied `tracking_id` is persisted by Harvest and reused
- **WHEN** `HarvestProvider` sends `"tracking_id": "jaime-<id>"`
- **THEN** Harvest stores it as the thread key under the calling API key and
  resumes the same conversation for later calls with that key
- **AND** the `200` response echoes the same `"tracking_id": "jaime-<id>"`

#### Scenario: omitted `tracking_id` is generated by Harvest
- **WHEN** `_get_ai_provider()` is called without an `incident_id`
- **THEN** the request omits `tracking_id`
- **AND** the response carries a server-generated `trk_<uuid>` id that Jaime
  neither persists nor depends on

#### Scenario: `ask` with `provider=harvest` omits Jaime's `Previous conversation` block
- **WHEN** an incident already has prior turns and the operator runs `ask` with
  `provider=harvest`
- **THEN** the prompt sent to `HarvestProvider.generate()` contains the latest
  redacted incident report and the redacted operator question
- **AND** does NOT contain `Previous conversation:`

#### Scenario: `ask` with other providers still includes Jaime's history block
- **WHEN** an incident has prior turns and the operator runs `ask` with
  `provider=gemini`, `openrouter`, or `remote`
- **THEN** the prompt still includes `Previous conversation:`

### Requirement: usage, model and cost metadata are mapped accurately

`HarvestProvider` SHALL map Harvest's aggregated agent usage and cost into
`UsageMetadata`, treating zero cost as unknown (`None`).

#### Scenario: non-zero usage and cost
- **WHEN** Harvest returns `usage` with `input_tokens=1000`,
  `cache_read_tokens=200`, `cache_creation_tokens=50`, `output_tokens=300`,
  `reasoning_tokens=40`, `cost_microusd=4250`, and
  `provider={"provider_id": "p1", "kind": "anthropic", "model": "claude-sonnet-5-5"}`
- **THEN** `UsageMetadata` has `prompt_tokens=1250`, `completion_tokens=340`,
  `total_tokens=1590`, `cost_usd=0.00425`, and `model="claude-sonnet-5-5"`

#### Scenario: zero `cost_microusd` is recorded as unknown
- **WHEN** Harvest returns `"cost_microusd": 0` (or omits `cost_microusd`)
- **THEN** `UsageMetadata.cost_usd` is `None`

#### Scenario: missing `provider.model` falls back to `"harvest"`
- **WHEN** Harvest omits the `provider` object in the response
- **THEN** `UsageMetadata.model` is `"harvest"`

#### Scenario: `get-suggestion` cache hit with server-selected model
- **WHEN** `provider=harvest`, `model` config is empty, a one-shot suggestion
  with `usage.model="claude-sonnet-5-5"` is already stored for the current
  report version, and the operator runs `get-suggestion` without new
  `additional-context`
- **THEN** `get-suggestion` returns the cached suggestion (`cached="true"`)
  without calling Harvest again

### Requirement: Harvest code references are persisted per turn in `report-dir`

When Harvest returns non-empty `sources`, Jaime SHALL persist them as a separate
per-turn JSON file in `report-dir` labelled as code references, link that file
from the turn and audit records, and keep prompts free of source lists.

#### Scenario: non-empty `sources` writes per-turn file and surfaces `sources-path`
- **WHEN** Harvest returns `sources` containing valid `{repo, version, file,
  line, end_line?}` entries for incident `<id>` turn `<n>`
- **THEN** Jaime writes `<report-dir>/<id>-turn-<n>-sources.json` with
  `"kind": "code-references"`, `"provider": "harvest"`, `"incident_id": "<id>"`,
  `"turn_id": <n>`, `"generated_at"`, and `"sources"` (capped at 50 valid items)
- **AND** `Turn.to_dict()` and the `suggestion-generated` event in
  `events.jsonl` record `"sources_file": "<id>-turn-<n>-sources.json"`
- **AND** `get-suggestion` (both fresh and cached) and `ask` include
  `"sources-path": "<report-dir>/<id>-turn-<n>-sources.json"` in action results
- **AND** `list-suggestions` includes `"sources_file"` on that turn record

#### Scenario: empty or absent `sources` writes no file
- **WHEN** Harvest returns `"sources": []`, omits `sources`, or another provider
  is used
- **THEN** no `*-sources.json` file is created in `report-dir`
- **AND** `sources_file` and `sources-path` are omitted from state, audit and
  action results

#### Scenario: code references are not injected into prompts
- **WHEN** an incident has prior turns with stored `sources_file` artifacts and
  the operator runs `ask`
- **THEN** neither `build_suggest_prompt` nor `build_ask_prompt` embeds the
  stored `sources`

#### Scenario: failure writing sources file does not lose the diagnosis
- **WHEN** writing `<id>-turn-<n>-sources.json` fails with `OSError`
- **THEN** Jaime logs a warning and still stores and returns the turn diagnosis
  with `sources_file` empty

### Requirement: safety and non-AI fallback guarantees hold

#### Scenario: Harvest unreachable when an incident opens
- **WHEN** `mode=suggest`, `provider=harvest`, and Harvest is unreachable or
  returns HTTP `500` or a Cloudflare `524` (long run past the proxy timeout)
  when an incident opens
- **THEN** the incident still opens and the redacted non-AI Markdown report is
  written to disk and audited
- **AND** the AI error is recorded without losing collected evidence
- **AND** Jaime does not automatically retry the request

#### Scenario: API token never leaks
- **WHEN** any `check()` or `generate()` call fails
- **THEN** the `api-token` value never appears in unit status, action results,
  logs, reports, or `events.jsonl`
