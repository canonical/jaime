# Use a local model with an inference snap

[Inference snaps](https://documentation.ubuntu.com/inference-snaps/) package an
open-weight model with a runtime tuned for the host's hardware, and serve it
over the OpenAI Chat Completions protocol. Jaime talks to that API through the
`remote` provider, so incidents are diagnosed by a model on your own hardware
and no report leaves the host.

This guide uses the `gemma4` snap and the machine charm, deployed on a Juju
`localhost` (LXD) cloud. It covers everything from installing the model to
reading a suggestion for a real incident. Other inference snaps work the same
way: replace `gemma4` with the snap name, and take the URL and model ID from its
`status` and `/v1/models` output.

## Before you begin

You need:

- an Ubuntu 24.04 LTS host with enough free memory for the model
- a Juju controller on a `localhost` (LXD) cloud
- Jaime deployed and related to a principal on that cloud; see
  [Installing on a machine](../tutorials/getting_started.md)

This guide uses `postgresql` as the principal; replace it with yours.

The snap runs on the host; Jaime runs inside an LXD container. The steps below
make the model's API reachable from that container.

## Install the inference snap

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

Note the port (`8336`) and the model name (`gemma4-e4b`); both are needed later.
Your engine and model may differ; `gemma4 engines` lists the engines your
hardware supports.

## Make the API reachable from Jaime

By default the server listens on `127.0.0.1` only, which an LXD container
cannot reach. Bind it to the host's address on the LXD bridge instead:

```bash
BRIDGE_IP=$(lxc network get lxdbr0 ipv4.address | cut -d/ -f1)
echo "${BRIDGE_IP}"

sudo gemma4 set http.host="${BRIDGE_IP}"
```

`set` asks to restart the snap to apply the change; answer `y`. The API is now
at `http://${BRIDGE_IP}:8336/v1`. Binding to the bridge keeps it
off other networks. `http.host=0.0.0.0` also works, but exposes an
unauthenticated API on every interface of the host.

Confirm the model name the API reports:

```bash
curl -s "http://${BRIDGE_IP}:8336/v1/models"
```

Use the `id` under `data` (`gemma4-e4b`) as Jaime's `model`. The same entry
reports the context the server reserved, in `meta.n_ctx`.

## Raise the context size

Jaime sends the whole incident report to the model in one prompt, typically
over 10,000 tokens. The engine sizes the context to fit the memory it has, but
guarantees only 4096 tokens by default (`min-context-size`), so on a host with
little free memory the prompt is truncated. A truncated prompt produces answers
that ignore the expected format. Raise the minimum, whichever engine you use:

```bash
sudo gemma4 set min-context-size=16384
```

Answer `y` to restart. A larger context uses more memory. If the server fails
to start, lower the value or switch to a smaller model.

To see the context the server reserved, check `n_ctx` under `meta` in the
model list:

```bash
curl -s "http://${BRIDGE_IP}:8336/v1/models" | grep -o '"n_ctx":[0-9]*'
```

The value must be at least 16384.

## Configure Jaime to use the local model

Jaime runs on the principal's machine, so check that the machine can reach the
API:

```bash
juju ssh postgresql/0 -- curl -s "http://${BRIDGE_IP}:8336/v1/models"
```

If this returns the model list, point Jaime at the model:

```bash
juju config jaime mode=suggest provider=remote \
  provider-remote-url="http://${BRIDGE_IP}:8336/v1" \
  model=gemma4-e4b
```

No `api-token` is needed: the inference snap does not require authentication,
and Jaime sends no `Authorization` header when the token is empty.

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
postgresql/0*  active    idle   0        10.144.189.115  5432/tcp  Primary
  jaime/0*     active    idle            10.144.189.115            Ready: monitoring postgresql
```

A `blocked` status with `AI provider error: remote provider connection error`
means the unit cannot reach the API; see Troubleshooting below.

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
`gemma4` named the right cause and the fix:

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

`cached: "true"` means the answer was stored when the incident opened, so the
action returns at once. If the action fails because no suggestion exists yet,
the model is still answering; run it again later.

Nothing is executed automatically. Smaller models sometimes get command syntax
wrong, for example swapping the order of `juju config` arguments, so always
check a suggested command against the report before applying it.

To ask follow-up questions about the incident, use the `ask` action; see
[Actions](../reference/actions.md). Token usage is recorded per model with
`juju run jaime/0 show-usage`; a local model reports no cost.

## Troubleshooting

- **`AI provider error: remote provider connection error`.** The unit cannot
  reach the API. Check `gemma4 status` shows the server `active` and the
  `openai` URL on the address you configured, and that a host firewall (for
  example `ufw`) allows the port from the LXD bridge.
- **`AI provider error: remote provider API HTTP 404`.** `provider-remote-url`
  must end at the API root, including `/v1`, with no trailing path.
- **The answer has no command, or invents actions.** The prompt was probably
  cut off. Raise `min-context-size`, then run
  `juju run jaime/0 get-suggestion force=true` to ask again.
- **The first answer after a quiet period is slow.** The snap unloads the model
  after ten idle minutes (`sleep-idle-seconds`) and reloads it on the next
  request.
- **No suggestion appears, or `force=true` times out.** The model took longer
  than ten minutes to answer. Use a smaller model, or an engine that uses the
  GPU (`gemma4 engines` lists them).

For the other providers and every option, see
[Enable AI-assisted diagnosis](enable_ai_diagnosis.md) and the
[configuration reference](../reference/configuration.md).
