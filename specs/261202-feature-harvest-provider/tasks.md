# Tasks: Integrate Harvest as an AI provider

## 1. Agree the design
- [x] [project] Review and agree `proposal.md`, `design.md` and `requirements.md`
- [x] [project] Address PR #70 review comments: record the Harvest API contract
      in `api-contract.md`
- [x] [project] Clarify `tracking_id` direction (client-supplied and persisted,
      or server-generated when omitted) in `design.md`, `requirements.md` and
      `api-contract.md`
- [x] [project] Record the Cloudflare `524` deployment limitation and the
      Harvest streaming/async follow-up

## 2. Architecture first
- [ ] [docs] Update the AI provider, incident artifacts and configuration
      sections of `ARCHITECTURE.md` to record `provider=harvest`, `harvest-url`,
      per-incident `tracking_id`, server-side history on `ask`, per-turn
      `<incident-id>-turn-<turn-id>-sources.json` code-reference files, cost
      mapping limitations, the chat-mode tool boundary, and Harvest-side report
      retention

## 3. Implement shared library and charm wiring
- [ ] [python] Add `keeps_conversation: bool = False` to `AIProvider` in
      `jaime-package/jaime/providers/base.py`
- [ ] [python] Add `jaime-package/jaime/providers/harvest.py`: `HarvestProvider`
      (`keeps_conversation = True`, 600s generate timeout, `/v1/chat` POST with
      `sources="raw"`, `diagrams="disabled"` and optional `tracking_id`,
      `last_sources` validation capped at `MAX_SOURCES = 50`, 404-tolerant
      `GET /v1/chat/<probe>` `check()`, `UsageMetadata` mapping with
      `cost_microusd <= 0 -> None`)
- [ ] [python] Add `Provider.HARVEST = "harvest"` in
      `jaime-package/jaime/modes.py`
- [ ] [python] Extend `Suggestion` (`sources: tuple[dict, ...] = ()`), `Turn`
      (`sources_file: str = ""`, omitted from `to_dict()` when empty),
      `suggest.py` (`run_suggest` / `run_ask` attach `provider.last_sources`),
      and `report.py` (`write_sources_file` writing
      `<incident-id>-turn-<turn-id>-sources.json` with `"kind":
      "code-references"`)
- [ ] [python] Wire `harvest` and sources persistence in
      `jaime-package/jaime/core.py`: `_shared_config_error` (`harvest-url` and
      `provider-remote-url` mutual exclusion), `_get_ai_provider(incident_id="")`,
      `_check_provider` cache key (`harvest-url` included),
      `_run_mode_logic(..., incident_id="")` (omits `history` when
      `getattr(provider, "keeps_conversation", False) is True`),
      `_store_turn` / `_store_suggestion` (write `sources_file` best-effort and
      include in `suggestion-generated` audit event), and `_open_incident`
      (`incident_id=incident.id`)
- [ ] [python] Update `jaime-package/jaime/actions.py`: pass
      `incident_id=inc["id"]` from `_on_action_get_suggestion` and
      `_on_action_ask`; skip `stored_model != current_model` invalidation in
      `_cached_suggestion` when `current_provider == Provider.HARVEST`; expose
      `sources-path` on `get-suggestion` (fresh and cached) and `ask`, and
      `sources_file` on `list-suggestions` when non-empty
- [ ] [charm] Update `charms/machine/config.yaml` and `charms/k8s/config.yaml`
      with identical shared definitions for `harvest-url` and updated
      descriptions for `provider`, `model`, `provider-remote-url` and
      `api-token`; note optional `sources-path` in both `actions.yaml` files

## 4. Test
- [ ] [test] `tests/unit/providers/test_harvest.py`: URL normalisation, `check()`
      (`404` -> `None`, `200` -> `None`, `401` -> error without token leak, `500`
      -> error, `URLError` -> error, 15s timeout), `generate()` (endpoint, Bearer
      header, `sources="raw"`, `diagrams="disabled"`, payload with and without
      `tracking_id`, 600s timeout, `last_sources` parsing/filtering/50-item cap
      and missing-field tolerance, token-sum and `cost_microusd` mapping,
      `cost_microusd=0` -> `None`, fallback model name, empty/missing `response`
      -> `RuntimeError`, HTTP/URL errors re-raised)
- [ ] [test] `tests/unit/test_incident.py` and `tests/unit/test_report.py`:
      `Turn.sources_file` round-trip and backwards compatibility when absent;
      `write_sources_file` JSON envelope (`"kind": "code-references"`)
- [ ] [test] `tests/unit/test_core.py`: `Provider.HARVEST`, config validation for
      `harvest-url` and `provider-remote-url` combinations, `_get_ai_provider`
      with plain and `secret:` tokens and `incident_id`, `CheckCache`
      invalidation on `harvest-url` change, `ask` omitting `Previous
      conversation:` for `HarvestProvider` while preserving it for other
      providers, `_cached_suggestion` returning a cache hit (with `sources-path`)
      when `provider=harvest` and `model=""`, per-turn `*-sources.json` creation
      and audit/action fields (`get-suggestion`, `ask`, `list-suggestions`),
      `OSError` fallback when writing sources, and prompts remaining free of
      sources
- [ ] [test] Run `make test`, `make lint` and `make test-docs` across shared,
      machine and k8s suites (including `test_config_consistency.py`)

## 5. Document and close
- [ ] [docs] Document `provider=harvest`, `harvest-url`, `hk_live_` secret setup,
      ignored `model` option, `sources-path` / `*-sources.json` code-reference
      files, and Harvest-side report retention in
      `docs/reference/configuration.md`, `docs/reference/actions.md`,
      `docs/how-to/enable_ai_diagnosis.md`, `charms/machine/README.md` and
      `charms/k8s/README.md`
- [ ] [project] On implementation completion: set `Status: done` in
      `proposal.md` and update `TASKS.md` and `CHANGELOG.md`
