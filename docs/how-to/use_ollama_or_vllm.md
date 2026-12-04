# Use a local model with Ollama or vLLM

[Ollama](https://ollama.com/) and [vLLM](https://docs.vllm.ai/) serve
open-weight models over the OpenAI Chat Completions protocol. Jaime talks to
that API through the `remote` provider, so incidents are diagnosed by a model
on your own hardware and no report leaves the host.

This guide uses Ollama with the `gemma4:e4b` model and the machine charm,
deployed on a Juju `localhost` (LXD) cloud. It covers everything from installing
the model to reading a suggestion for a real incident. To use vLLM instead of
Ollama, see Use vLLM instead below; that section uses
`Qwen/Qwen2.5-1.5B-Instruct`. Any other model works the same way: replace the
model ID in the commands with your own.

## Before you begin

You need:

- an Ubuntu 24.04 LTS host with enough free memory for the model
- a Juju controller on a `localhost` (LXD) cloud
- Jaime deployed and related to a principal on that cloud; see
  [Installing on a machine](../tutorials/getting_started.md)

This guide uses `postgresql` as the principal; replace it with yours.

Ollama runs on the host; Jaime runs inside an LXD container. The steps below
make the model's API reachable from that container.

## Install Ollama and pull a model

```bash
curl -fsSL https://ollama.com/install.sh | sh
```

The install script adds an `ollama` systemd service that starts automatically.
Give it a few seconds to start, then pull the model:

```bash
ollama pull gemma4:e4b
```

If `pull` fails with `could not connect to ollama server`, the service is still
starting; run it again. Check that the model is available:

```bash
ollama list
```

```text
NAME          ID              SIZE      MODIFIED
gemma4:e4b    dc35e8d9c606    6.6 GB    2 minutes ago
```

The `NAME` column, including the tag after the colon, is the model ID Jaime
uses.

The model must be able to tell the real error from unrelated warnings in the
logs. On the PostgreSQL incident below, `gemma4:e4b` named the right cause,
while `gemma3:4b` and `qwen2.5:7b` blamed unrelated backup warnings and
suggested the wrong fix. If your hardware allows it, prefer a larger model.

Avoid models that "think" before answering, such as `qwen3` or `deepseek-r1`.
Their reasoning text can contain commands that Jaime would read as part of the
suggestion.

## Make the API reachable and raise the context size

By default Ollama listens on `127.0.0.1` only, which an LXD container cannot
reach, and gives each request a 4096-token context. Jaime sends the whole
incident report to the model in one prompt, typically over 10,000 tokens, and
Ollama silently drops the start of a prompt that does not fit. A truncated
prompt produces answers that ignore the expected format.

Both are set through environment variables on the service. Find the host's
address on the LXD bridge:

```bash
BRIDGE_IP=$(lxc network get lxdbr0 ipv4.address | cut -d/ -f1)
echo "${BRIDGE_IP}"
```

Then add an override to the service, replacing `10.11.199.1` with the address
printed above:

```bash
sudo systemctl edit ollama.service
```

```ini
[Service]
Environment="OLLAMA_HOST=10.11.199.1:11434"
Environment="OLLAMA_CONTEXT_LENGTH=16384"
```

Save the file and restart the service:

```bash
sudo systemctl restart ollama.service
```

The API is now at `http://${BRIDGE_IP}:11434/v1`, once the service has finished
restarting, which takes a few seconds. Binding to the bridge keeps it
off other networks. `OLLAMA_HOST=0.0.0.0:11434` also works, but exposes an
unauthenticated API on every interface of the host.

The `ollama` command connects to `127.0.0.1` by default, so point it at the new
address from now on:

```bash
export OLLAMA_HOST="${BRIDGE_IP}:11434"
```

A larger context uses more memory. If the model fails to load, lower
`OLLAMA_CONTEXT_LENGTH` (but not below 16384) or switch to a smaller model.

Confirm the model name the API reports:

```bash
curl -s "http://${BRIDGE_IP}:11434/v1/models"
```

```text
{"object":"list","data":[{"id":"gemma4:e4b","object":"model","created":1796299677,"owned_by":"library"}]}
```

Use the `id` (`gemma4:e4b`) as Jaime's `model`.

## Configure Jaime to use the local model

Jaime runs on the principal's machine, so check that the machine can reach the
API:

```bash
juju ssh postgresql/0 -- curl -s "http://${BRIDGE_IP}:11434/v1/models"
```

If this returns the model list, point Jaime at the model:

```bash
juju config jaime mode=suggest provider=remote \
  provider-remote-url="http://${BRIDGE_IP}:11434/v1" \
  model=gemma4:e4b
```

No `api-token` is needed: Ollama does not require authentication, and Jaime
sends no `Authorization` header when the token is empty.

Jaime keeps its existing diagnostics plan, because the plan is generated only
when the relation is created. To have the local model generate a new plan,
recreate the relation:

```bash
juju remove-relation postgresql jaime && juju relate postgresql jaime
```

See [Configure a diagnostics plan](configure_diagnostics_plan.md) for details.

## Check the connection

Jaime checks the provider every time its configuration changes. If it can reach
the API, the unit stays `active`:

```bash
juju status
```

```text
Unit           Workload  Agent  Machine  Public address  Ports     Message
postgresql/0*  active    idle   0        10.11.199.84    5432/tcp  Primary
  jaime/0*     active    idle            10.11.199.84              Ready: monitoring postgresql
```

A `blocked` status with `AI provider error: remote provider connection error`
means the unit cannot reach the API; see Troubleshooting below.

Once the model has answered a request, for example after recreating the
relation above, check the context it was loaded with:

```bash
ollama ps
```

```text
NAME          ID              SIZE      PROCESSOR    CONTEXT    RUNNER      UNTIL
gemma4:e4b    dc35e8d9c606    406 MB    100% GPU     16384      llamacpp    3 minutes from now
```

`CONTEXT` must be at least 16384.

## Read a suggestion

When the principal stays in `error` or `blocked` for `failure-timeout-minutes`,
Jaime opens an incident. In `suggest` mode it asks the model straight away and
stores the answer on the incident. A local model on a CPU can take several
minutes to answer; Jaime waits up to ten. Read the stored answer:

```bash
juju run jaime/0 get-suggestion
```

For the incident in
[PostgreSQL plugin dependency misconfiguration](../tutorials/examples/example_postgresql_plugins.md),
`gemma4:e4b` named the right cause and the fix:

```text
cached: "true"
command-count: "1"
commands: juju config postgresql plugin-postgis-enable=true
description: |-
  The unit `postgresql/0` is blocked due to a configuration dependency failure. The most critical error reported is: `cannot enable address_standardizer, extension required postgis to be enabled before`. This indicates that the charm attempted to enable features reliant on the PostGIS extension, but the extension itself was not activated. Reviewing the provided charm config, the key `plugin-postgis-enable` is unset/empty. The root cause is the lack of PostGIS plugin activation.
generated-at: "2026-12-03T12:09:45.793284+00:00"
incident-id: 222ad33f-76e8-445c-a2a4-c7605f52dbdc
turn-id: "1"
```

`cached: "true"` means the answer was stored when the incident opened, so the
action returns at once. If the action fails because no suggestion exists yet,
the model is still answering; run it again later.

Nothing is executed automatically. Smaller models sometimes blame the wrong
error or get command syntax wrong, so always check a suggested command against
the report before applying it.

To ask follow-up questions about the incident, use the `ask` action; see
[Actions](../reference/actions.md). Token usage is recorded per model with
`juju run jaime/0 show-usage`; a local model reports no cost.

## Use vLLM instead

vLLM suits a server with an NVIDIA GPU. It serves one model per process, sets
the context size exactly, and can require an API key. The steps are the same as
above, except for how the model is served and configured. If Ollama is running
on the same GPU, stop it first with `sudo systemctl stop ollama.service`.

Install vLLM in a virtual environment and serve a model on the bridge address:

```bash
python3 -m venv ~/vllm && source ~/vllm/bin/activate
pip install vllm

export VLLM_API_KEY=$(openssl rand -hex 16)
vllm serve Qwen/Qwen2.5-1.5B-Instruct \
  --host "${BRIDGE_IP}" --port 8000 \
  --max-model-len 16384 --enforce-eager
```

`vllm serve` reads the key from `VLLM_API_KEY`, which keeps it out of the
process list. It downloads the model from Hugging Face on first run and stays in
the foreground; wait for `Application startup complete`. The model ID Jaime
uses is the Hugging Face name, `Qwen/Qwen2.5-1.5B-Instruct`, unless you set
`--served-model-name`.

`--max-model-len` is the context size. Unlike Ollama, vLLM rejects a prompt that
does not fit instead of truncating it, so keep it at 16384 or more.

vLLM loads the full, unquantised weights, about 2 GB per billion parameters,
plus memory for the context. The command above fits an 8 GB GPU;
`--enforce-eager` skips a start-up compilation step that otherwise runs out of
memory on a card that size. With 24 GB or more, serve a larger model such as
`Qwen/Qwen2.5-7B-Instruct` and drop `--enforce-eager`.

Open a second shell, set `BRIDGE_IP` and `VLLM_API_KEY` to the same values, and
check that the API requires the key:

```bash
curl -s "http://${BRIDGE_IP}:8000/v1/models"
curl -s -H "Authorization: Bearer ${VLLM_API_KEY}" \
  "http://${BRIDGE_IP}:8000/v1/models"
```

The first request returns `{"error":"Unauthorized"}`; the second lists the
model with `"max_model_len":16384`.

Store the key in a Juju secret and configure Jaime:

```bash
SECRET_URI=$(juju add-secret jaime-token token="${VLLM_API_KEY}")
juju grant-secret jaime-token jaime

juju config jaime mode=suggest provider=remote \
  provider-remote-url="http://${BRIDGE_IP}:8000/v1" \
  model=Qwen/Qwen2.5-1.5B-Instruct \
  api-token="${SECRET_URI}"
```

On the same PostgreSQL incident, `Qwen2.5-1.5B-Instruct` named the right
cause, that PostGIS must be enabled first, but suggested commands that do not
exist, such as `juju config postgresql extensions=PostGIS`. A model this small
is enough to check the setup; for real incidents, use the largest model your GPU
can hold, and always review commands before you run them.

If vLLM runs on another machine, use that machine's address instead of
`BRIDGE_IP`, and check that the PostgreSQL machine can reach it.

## Troubleshooting

- **`AI provider error: remote provider connection error`.** The unit cannot
  reach the API. Check that the service is running
  (`systemctl status ollama.service`), that it listens on the address you
  configured (`ss -ltn | grep 11434`), and that a host firewall (for example
  `ufw`) allows the port from the LXD bridge.
- **Ollama fails to start after a reboot.** The LXD bridge did not exist yet
  when Ollama started, so it could not bind to the address. Restart it with
  `sudo systemctl restart ollama.service`.
- **`AI provider error: remote provider API HTTP 401`.** The server requires a
  key (vLLM with `--api-key`) and `api-token` is missing or wrong.
- **`AI provider error: remote provider API HTTP 404`.** `provider-remote-url`
  must end at the API root, including `/v1`, with no trailing path.
- **The unit is `active` but no suggestion appears, and `juju debug-log`
  shows `remote provider API HTTP 404`.** The connection check does not test
  the model name. `model` must match an `id` from `/v1/models` exactly,
  including the Ollama tag.
- **The answer has no command, or invents actions.** The prompt was probably
  cut off. Check `CONTEXT` in `ollama ps`, raise `OLLAMA_CONTEXT_LENGTH`, then
  run `juju run jaime/0 get-suggestion force=true` to ask again.
- **The first answer after a quiet period is slow.** Ollama unloads a model
  after five idle minutes and reloads it on the next request. Set
  `OLLAMA_KEEP_ALIVE` on the service to keep it loaded longer.
- **No suggestion appears, or `force=true` times out.** The model took longer
  than ten minutes to answer. Use a smaller model, or a host with a GPU.

For the other providers and every option, see
[Enable AI-assisted diagnosis](enable_ai_diagnosis.md) and the
[configuration reference](../reference/configuration.md).
