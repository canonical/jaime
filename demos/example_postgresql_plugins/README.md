# Demo: PostgreSQL plugin dependency misconfiguration

Scripts that drive a real Juju model through one incident - deploy Jaime,
break PostgreSQL, diagnose, converse, fix - and record it with asciinema. The
walkthrough and the published recording are at
[PostgreSQL plugin dependency misconfiguration](../../docs/tutorials/examples/example_postgresql_plugins/index.md).

## Before you start

`prestage.sh` only checks; it does not set anything up. Prepare the environment
first:

1. **A model with PostgreSQL active.** Create one if needed, then deploy and
   wait for the unit:

   ```bash
   juju add-model data
   juju deploy postgresql --channel 16/stable
   juju wait-for application postgresql --query='status=="active"'
   ```

2. **Set the update-status hook interval to 1m.** The default is 5m, which
   makes the incident take far too long to open:

   ```bash
   juju model-config -m data update-status-hook-interval=1m
   ```

3. **Export the OpenRouter API key.** `demo.sh` creates a Juju secret from it
   on camera and never prints the token:

   ```bash
   export OPENROUTER_API_KEY=<your-api-key>
   ```

4. **Leave Jaime undeployed.** The demo deploys it on camera, and `prestage.sh`
   refuses to run if `jaime` or the `jaime-token` secret already exists. If a
   previous take left them, start from a clean model.

The tools `juju`, `jq`, `asciinema`, `byobu`/`tmux`, `agg` and `ffmpeg` must be
installed. See [`demos/README.md`](../README.md) for the full record, sanitize
and publish flow.

## Record

```bash
./prestage.sh      # checks the environment; changes nothing
./demo-byobu.sh    # records a 50/50 split screen into demo.cast.YYMMDDHHMM
```

The recording is written to a timestamped `demo.cast.YYMMDDHHMM` by default. Set
`DEMO_CAST_TIMESTAMP=0` to write plain `demo.cast` instead, overwriting the
reference recording kept here (sanitize it before committing).

`demo.cast` here is the recording behind the published GIF, kept for reference
and re-rendering; it is not built into the documentation site.
