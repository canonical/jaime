# Use a local model

Jaime can send incidents to a model that runs on your own hardware. Any server
that speaks the OpenAI Chat Completions protocol works through the `remote`
provider, so incidents are diagnosed locally and no report leaves the host.

This guide covers three common model servers. Pick one in any set of tabs below,
and every set switches to it:

- **Inference snap**:
  [inference snaps](https://documentation.ubuntu.com/inference-snaps/) package
  an open-weight model with a runtime tuned for the host's hardware.
- **Ollama**: [Ollama](https://ollama.com/) serves many models, on a CPU or a
  GPU.
- **vLLM**: [vLLM](https://docs.vllm.ai/) suits a server with an NVIDIA GPU, and
  can require an API key.

The guide uses the machine charm on a Juju `localhost` (LXD) cloud, and these
models, which were tested with Jaime: the `gemma4` snap, `gemma4:e4b` on Ollama,
and `Qwen/Qwen2.5-1.5B-Instruct` on vLLM. Any other model works the same way:
replace the model ID in the commands with your own.

## Before you begin

You need:

- an Ubuntu 24.04 LTS host with enough free memory for the model, and an
  NVIDIA GPU for vLLM
- a Juju controller on a `localhost` (LXD) cloud
- Jaime deployed and related to a principal on that cloud; see
  [Installing on a machine](../tutorials/getting_started.md)

This guide uses `postgresql` as the principal; replace it with yours.

The model server runs on the host; Jaime runs inside an LXD container. By
default the servers listen on `127.0.0.1` only, which the container cannot
reach, so the steps below bind them to the host's address on the LXD bridge.
Find that address:

```bash
BRIDGE_IP=$(lxc network get lxdbr0 ipv4.address | cut -d/ -f1)
echo "${BRIDGE_IP}"
```

Binding to the bridge keeps the API off other networks. Binding to `0.0.0.0`
also works, but exposes the API on every interface of the host.

## Serve the model

Jaime sends the whole incident report to the model in one prompt, typically
over 10,000 tokens, so the server needs a context of at least 16384 tokens. A
truncated prompt produces answers that ignore the expected format.

`````{tabs}
````{group-tab} Inference snap
Install the snap:

```bash
sudo snap install gemma4
```

The snap detects the host's hardware and selects an engine. The server starts
automatically. Check it:

```bash
gemma4 status
```

```text
engine: nvidia-gpu
services:
    server: active
    server-webui: active
entrypoints:
    openai:
        url: http://127.0.0.1:8336/v1
    webui:
        url: http://127.0.0.1:8337
model:
    name: gemma4-e4b
```

Your engine and model may differ; `gemma4 engines` lists the engines your
hardware supports. Other inference snaps work the same way: replace `gemma4`
with the snap name.

Bind the server to the bridge address:

```bash
sudo gemma4 set http.host="${BRIDGE_IP}"
```

`set` asks to restart the snap to apply the change; answer `y`.

The engine sizes the context to fit the memory it has, but guarantees only
4096 tokens by default (`min-context-size`). Raise the minimum, and answer `y`
to restart:

```bash
sudo gemma4 set min-context-size=16384
```

A larger context uses more memory. If the server fails to start, lower the
value or switch to a smaller model.

The API is now at `http://${BRIDGE_IP}:8336/v1`. Confirm the model name it
reports:

```bash
curl -s "http://${BRIDGE_IP}:8336/v1/models"
```

Use the `id` under `data` (`gemma4-e4b`) as Jaime's `model`.
````

````{group-tab} Ollama
Install Ollama:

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

Ollama gives each request a 4096-token context by default, and silently drops
the start of a prompt that does not fit. Set the address and the context
through environment variables on the service:

```bash
sudo systemctl edit ollama.service
```

Add the following, replacing `10.11.199.1` with your bridge address:

```ini
[Service]
Environment="OLLAMA_HOST=10.11.199.1:11434"
Environment="OLLAMA_CONTEXT_LENGTH=16384"
```

Save the file and restart the service:

```bash
sudo systemctl restart ollama.service
```

A larger context uses more memory. If the model fails to load, lower
`OLLAMA_CONTEXT_LENGTH` (but not below 16384) or switch to a smaller model.

The `ollama` command connects to `127.0.0.1` by default, so point it at the new
address from now on:

```bash
export OLLAMA_HOST="${BRIDGE_IP}:11434"
```

After a few seconds, the API is at `http://${BRIDGE_IP}:11434/v1`. Confirm the
model name it reports:

```bash
curl -s "http://${BRIDGE_IP}:11434/v1/models"
```

```text
{"object":"list","data":[{"id":"gemma4:e4b","object":"model","created":1796299677,"owned_by":"library"}]}
```

Use the `id` (`gemma4:e4b`) as Jaime's `model`.
````

````{group-tab} vLLM
vLLM serves one model per process, sets the context size exactly, and can
require an API key. If another model server uses the same GPU, stop it first.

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

`--max-model-len` is the context size. vLLM rejects a prompt that does not fit
instead of truncating it, so keep it at 16384 or more.

vLLM loads the model at full precision, about 2 GB per billion parameters,
plus memory for the context. The command above fits an 8 GB GPU;
`--enforce-eager` skips a start-up compilation step that otherwise runs out of
memory on a card that size. With 24 GB or more, serve a larger model such as
`Qwen/Qwen2.5-7B-Instruct` and drop `--enforce-eager`.

Open a second shell, set `BRIDGE_IP` and `VLLM_API_KEY` to the same values, and
check that the API at `http://${BRIDGE_IP}:8000/v1` requires the key:

```bash
curl -s "http://${BRIDGE_IP}:8000/v1/models"
curl -s -H "Authorization: Bearer ${VLLM_API_KEY}" \
  "http://${BRIDGE_IP}:8000/v1/models"
```

The first request returns `{"error":"Unauthorized"}`; the second lists the
model with `"max_model_len":16384`.
````
`````

## Configure Jaime to use the model

Jaime runs on the principal's machine, so first check that the machine can reach
the API, then point Jaime at the model.

`````{tabs}
````{group-tab} Inference snap
```bash
juju ssh postgresql/0 -- curl -s "http://${BRIDGE_IP}:8336/v1/models"
```

If this returns the model list, configure Jaime:

```bash
juju config jaime mode=suggest provider=remote \
  provider-remote-url="http://${BRIDGE_IP}:8336/v1" \
  model=gemma4-e4b
```

No `api-token` is needed: the inference snap does not require authentication,
and Jaime sends no `Authorization` header when the token is empty.
````

````{group-tab} Ollama
```bash
juju ssh postgresql/0 -- curl -s "http://${BRIDGE_IP}:11434/v1/models"
```

If this returns the model list, configure Jaime:

```bash
juju config jaime mode=suggest provider=remote \
  provider-remote-url="http://${BRIDGE_IP}:11434/v1" \
  model=gemma4:e4b
```

No `api-token` is needed: Ollama does not require authentication, and Jaime
sends no `Authorization` header when the token is empty.
````

````{group-tab} vLLM
```bash
juju ssh postgresql/0 -- curl -s -H "Authorization: Bearer ${VLLM_API_KEY}" \
  "http://${BRIDGE_IP}:8000/v1/models"
```

If this returns the model list, store the key in a Juju secret and configure
Jaime:

```bash
SECRET_URI=$(juju add-secret jaime-token token="${VLLM_API_KEY}")
juju grant-secret jaime-token jaime

juju config jaime mode=suggest provider=remote \
  provider-remote-url="http://${BRIDGE_IP}:8000/v1" \
  model=Qwen/Qwen2.5-1.5B-Instruct \
  api-token="${SECRET_URI}"
```
````
`````

If the model server runs on another machine, use that machine's address
instead of `BRIDGE_IP`, and check that the principal's machine can reach it.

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

Then check the context the model was loaded with:

`````{tabs}
````{group-tab} Inference snap
```bash
curl -s "http://${BRIDGE_IP}:8336/v1/models" | grep -o '"n_ctx":[0-9]*'
```

`n_ctx` must be at least 16384.
````

````{group-tab} Ollama
Ollama loads the model on its first request, for example after recreating the
relation above. Then run:

```bash
ollama ps
```

```text
NAME          ID              SIZE      PROCESSOR    CONTEXT    RUNNER      UNTIL
gemma4:e4b    dc35e8d9c606    406 MB    100% GPU     16384      llamacpp    3 minutes from now
```

`CONTEXT` must be at least 16384.
````

````{group-tab} vLLM
vLLM loads the model with exactly the context set by `--max-model-len`, which
the model list reports as `max_model_len`. Nothing else to check.
````
`````

## Read a suggestion

When the principal stays in `error` or `blocked` for `failure-timeout-minutes`,
Jaime opens an incident. In `suggest` mode it asks the model straight away and
stores the answer on the incident. A local model on a CPU can take several
minutes to answer; Jaime waits up to ten. Read the stored answer:

```bash
juju run jaime/0 get-suggestion
```

For the incident in
[PostgreSQL plugin dependency misconfiguration](../tutorials/examples/example_postgresql_plugins/index.md),
the answers look like this:

`````{tabs}
````{group-tab} Inference snap
The `gemma4` snap named the right cause and the fix:

```text
cached: "true"
command-count: "1"
commands: juju config postgresql plugin-postgis-enable=true
description: |-
  The unit is in a `blocked` state because the PostgreSQL service cannot start or operate correctly due to a dependency failure. The specific error is: `cannot enable address_standardizer, extension required postgis to be enabled before`. This indicates that the `address_standardizer` configuration is attempting to use the PostGIS extension, but the PostGIS plugin is currently disabled (`plugin-postgis-enable: False`). To resolve this, the PostGIS plugin must be enabled.
generated-at: "2026-12-02T12:19:36.272136+00:00"
incident-id: df6718f7-d2fa-4ef0-8493-f4806f625b60
turn-id: "1"
```
````

````{group-tab} Ollama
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
````

````{group-tab} vLLM
The answer should name the cause, that PostGIS must be enabled before
`address_standardizer`, and suggest this fix:

```text
commands: juju config postgresql plugin-postgis-enable=true
```

```{warning}
Some models name the right cause but suggest commands that do not exist, such
as `juju config postgresql extensions=PostGIS`. Small models, such as
`Qwen2.5-1.5B-Instruct`, are more likely to. Choose the largest model your GPU
can hold, and check every suggested command before you run it.
```
````
`````

`cached: "true"` means the answer was stored when the incident opened, so the
action returns at once. If the action fails because no suggestion exists yet,
the model is still answering; run it again later.

Nothing is executed automatically. Smaller models sometimes blame the wrong
error or get command syntax wrong, so always check a suggested command against
the report before applying it.

To ask follow-up questions about the incident, use the `ask` action; see
[Actions](../reference/actions.md). Token usage is recorded per model with
`juju run jaime/0 show-usage`; a local model reports no cost.

## Troubleshooting

- **`AI provider error: remote provider connection error`.** The unit cannot
  reach the API. Check that the server is running and listens on the address
  you configured, and that a host firewall (for example `ufw`) allows the port
  from the LXD bridge.
- **`AI provider error: remote provider API HTTP 404`.** `provider-remote-url`
  must end at the API root, including `/v1`, with no trailing path.
- **The unit is `active` but no suggestion appears, and `juju debug-log`
  shows `remote provider API HTTP 404`.** The connection check does not test
  the model name. `model` must match an `id` from `/v1/models` exactly.
- **No suggestion appears, or `force=true` times out.** The model took longer
  than ten minutes to answer. Use a smaller model, or a host with a GPU.

`````{tabs}
````{group-tab} Inference snap
- **The server is not running.** Check that `gemma4 status` shows the server
  `active` and the `openai` URL on the address you configured.
- **The answer has no command, or invents actions.** The prompt was probably
  cut off. Raise `min-context-size`, then run
  `juju run jaime/0 get-suggestion force=true` to ask again.
- **The first answer after a quiet period is slow.** The snap unloads the model
  after ten idle minutes (`sleep-idle-seconds`) and reloads it on the next
  request.
- **Answers are slow.** The engine runs on the CPU. `gemma4 engines` lists
  the engines your hardware supports, including those that use the GPU.
````

````{group-tab} Ollama
- **The server is not running.** Check `systemctl status ollama.service`, and
  that it listens on the address you configured (`ss -ltn | grep 11434`).
- **Ollama fails to start after a reboot.** The LXD bridge did not exist yet
  when Ollama started, so it could not bind to the address. Restart it with
  `sudo systemctl restart ollama.service`.
- **The answer has no command, or invents actions.** The prompt was probably
  cut off. Check `CONTEXT` in `ollama ps`, raise `OLLAMA_CONTEXT_LENGTH`, then
  run `juju run jaime/0 get-suggestion force=true` to ask again.
- **The first answer after a quiet period is slow.** Ollama unloads a model
  after five idle minutes and reloads it on the next request. Set
  `OLLAMA_KEEP_ALIVE` on the service to keep it loaded longer.
````

````{group-tab} vLLM
- **`AI provider error: remote provider API HTTP 401`.** `api-token` is
  missing, or the secret holds a different key from `VLLM_API_KEY`.
- **`vllm serve` runs out of GPU memory at start-up.** Serve a smaller model,
  lower `--max-model-len` (but not below 16384), or add `--enforce-eager`.
- **The answer suggests commands that do not exist.** The model is too small
  for the incident. Serve the largest model your GPU can hold.
````
`````

For the other providers and every option, see
[Enable AI-assisted diagnosis](enable_ai_diagnosis.md) and the
[configuration reference](../reference/configuration.md).

## Tear down

To stop using the local model, return Jaime to its defaults: `observe` mode
with no provider. Jaime keeps monitoring and still writes non-AI reports.

```bash
juju config jaime --reset mode,provider,provider-remote-url,model,api-token
```

Then remove the model server:

`````{tabs}
````{group-tab} Inference snap
```bash
sudo snap remove --purge gemma4
```
````

````{group-tab} Ollama
Remove the service, its override, the binary, the downloaded models, and the
`ollama` system user:

```bash
sudo systemctl disable --now ollama.service
sudo rm -rf /etc/systemd/system/ollama.service \
  /etc/systemd/system/ollama.service.d
sudo systemctl daemon-reload
sudo rm -f /usr/local/bin/ollama
sudo rm -rf /usr/local/lib/ollama /usr/share/ollama
sudo userdel ollama
sudo groupdel ollama
unset OLLAMA_HOST
```
````

````{group-tab} vLLM
Remove the secret that holds the API key:

```bash
juju remove-secret jaime-token
```

Stop `vllm serve` with `Ctrl+C`, then remove the virtual environment and the
model that was downloaded from Hugging Face:

```bash
deactivate
rm -rf ~/vllm ~/.cache/huggingface/hub/models--Qwen--Qwen2.5-1.5B-Instruct
```
````
`````
