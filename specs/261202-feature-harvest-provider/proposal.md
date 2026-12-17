# Proposal: Integrate Harvest as an AI provider

Type: feature
Status: proposed

## Why

Today, operators who want AI-assisted incident suggestions must point Jaime
directly at a public LLM gateway (`gemini` or `openrouter`) or at an
OpenAI-compatible server (`remote`). Each Jaime deployment then holds its own
provider credentials, picks a single upstream model with no fallback, and
diagnoses incidents from collected runtime evidence alone.

Harvest (`canonical/harvest`) already acts as a central operator AI platform: it
manages LLM providers and fallback chains, enforces per-user API keys, records
token usage and cost, and runs an agent with read-only search over indexed charm
and workload source repositories. Routing Jaime's `suggest` and `ask` calls
through Harvest's `POST /v1/chat` endpoint gives operators a single place to
govern, audit and ground LLM access across Juju models without changing Harvest.

## What changes

- A new provider value, `provider=harvest`, in `jaime.modes.Provider`.
- A new stdlib-only provider module, `jaime-package/jaime/providers/harvest.py`,
  defining `HarvestProvider(HTTPProvider)`. It calls Harvest's `POST /v1/chat`
  endpoint with `Authorization: Bearer <api-token>`, requests raw code-reference
  `sources` while disabling diagrams, maps token usage and cost into
  `UsageMetadata`, and probes key validity and reachability via a zero-token
  `GET /v1/chat/<probe-id>` request.
- Per-turn code-reference files in `report-dir`: when Harvest returns `sources`
  (the indexed repository files and line ranges its agent read), Jaime writes
  `<incident-id>-turn-<turn-id>-sources.json` (labelled `"kind":
  "code-references"` to distinguish static code citations from collected host or
  cluster runtime evidence), records `sources_file` on `Turn` and in
  `events.jsonl`, and returns `sources-path` from `get-suggestion` (fresh and
  cached) and `ask` (plus `sources_file` in `list-suggestions`). Prompts stay
  unchanged and do not re-inject sources.
- A new shared charm configuration option, `harvest-url`, holding the Harvest
  server base URL. Setting `harvest-url` with an active non-`harvest` provider
  (or `provider-remote-url` with `provider=harvest`) blocks the unit; missing
  `harvest-url` or `api-token` when `provider=harvest` blocks the unit in
  `suggest` mode.
- One Harvest conversation thread per incident (`tracking_id =
  jaime-<incident-id>`), threaded from `_open_incident`, `get-suggestion` and
  `ask` into `_run_mode_logic` and `_get_ai_provider` without altering the
  `AIProvider.generate(prompt)` signature.
- A class attribute `keeps_conversation = False` on `AIProvider` (`True` on
  `HarvestProvider`). When true, `_run_mode_logic` omits Jaime's truncated
  `Previous conversation` prompt section on `ask` calls because Harvest supplies
  the full conversation history server-side, while still sending the latest
  redacted incident report on every turn.
- `_cached_suggestion` skips model-mismatch cache invalidation when
  `provider=harvest`, because Harvest selects (and may fall back across) models
  server-side while Jaime's `model` option is unused.
- Documentation of configuration, usage and the new data-retention boundary
  (Harvest persists submitted prompts, including redacted incident reports, in
  its PostgreSQL conversation store under the API key owner).

## Not changing

- Harvest itself. `POST /v1/chat` and `GET /v1/chat/:tracking_id` in
  `knowledge-server/src/api/external_chat.rs` already satisfy the contract.
- Prompt templates and command extraction in `jaime-package/jaime/suggest.py`
  (`run_suggest` and `run_ask` only forward `provider.last_sources` onto
  `Suggestion`).
- `AIProvider.generate(prompt)` signature in `providers/base.py`.
- Existing `Turn` and `Suggestion` JSON records without `sources_file` (remain
  valid on load), turn pruning rules, and existing JSONL event schemas (only an
  optional `sources_file` field is added when present).
- Existing `none`, `gemini`, `openrouter` and `remote` providers.
- Jaime's observe-only / no-remediation safety boundary.

## Impact

- `specs/261202-feature-harvest-provider/api-contract.md` (new; Harvest
  `/v1/chat` request/response/error contract and `tracking_id` semantics)
- `jaime-package/jaime/providers/harvest.py` (new)
- `jaime-package/jaime/providers/base.py` (`keeps_conversation = False`)
- `jaime-package/jaime/modes.py` (`Provider.HARVEST`)
- `jaime-package/jaime/incident.py` (`Suggestion.sources`, `Turn.sources_file`)
- `jaime-package/jaime/suggest.py` (`run_suggest` / `run_ask` attach
  `provider.last_sources`)
- `jaime-package/jaime/report.py` (`write_sources_file`)
- `jaime-package/jaime/core.py` (`_shared_config_error`, `_get_ai_provider`,
  `_run_mode_logic`, `_check_provider`, `_store_suggestion`, `_store_turn`,
  `_open_incident`)
- `jaime-package/jaime/actions.py` (`incident_id` passed to `_run_mode_logic`;
  `_cached_suggestion` server-managed model handling; `sources-path` /
  `sources_file` in action results)
- `charms/machine/config.yaml`, `charms/k8s/config.yaml` (`provider`, `model`,
  `provider-remote-url`, `harvest-url`, `api-token`)
- `charms/machine/actions.yaml`, `charms/k8s/actions.yaml` (document optional
  `sources-path` result)
- `tests/unit/providers/test_harvest.py` (new), `tests/unit/test_core.py`,
  `tests/unit/test_incident.py`, `tests/unit/test_report.py`,
  `tests/unit/test_config_consistency.py`
- `ARCHITECTURE.md`, `docs/reference/configuration.md`,
  `docs/reference/actions.md`, `docs/how-to/enable_ai_diagnosis.md`,
  `charms/machine/README.md`, `charms/k8s/README.md`, `TASKS.md`, `CHANGELOG.md`
