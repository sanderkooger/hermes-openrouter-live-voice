# Hermes setup: enabling the API server for your profiles

hermes-openrouter-live-voice reaches your agent through Hermes' OpenAI-compatible **API server**
(`POST /p/<profile>/v1/chat/completions`). This page shows how to switch it on, give each profile a key,
make it reachable from Docker, and test it.

> Sections 1–3 and the request shapes in section 5 were verified against a running gateway on
> **Hermes Agent main @ 364f658202 (2026-12-17)**. If your version differs, the "API Server" page of the Hermes
> docs is authoritative.

## How Hermes exposes profiles

- The gateway has one HTTP listener for the API server (default port `8642`).
- Every profile is served on that same listener under a URL prefix: `/p/<profile>/v1/...`
  (multi-profile routing, gateway setting `multiplex_profiles`).
- **Authentication is per profile.** A request to `/p/coder/v1/...` must carry *coder's own* `API_SERVER_KEY`.
  The default profile's key gets `401` on another profile's prefix.
- The default profile is `/p/default/v1/...` with the default profile's key. In a persona, use
  `hermes_profile: default`.

## 1. Enable the API server — per profile

The switch is the config key `platforms.api_server.enabled`, set in **each profile** you want to talk to:

```bash
# default profile
hermes config set platforms.api_server.enabled true

# a named profile (replace "assistant") — either form works
hermes -p assistant config set platforms.api_server.enabled true
HERMES_HOME=~/.hermes/profiles/assistant hermes config set platforms.api_server.enabled true
```

It lands in that profile's `config.yaml` as:

```yaml
platforms:
  api_server:
    enabled: true
```

## 2. Give every profile its own key

Put an `API_SERVER_KEY` in each profile's `.env` file — `~/.hermes/profiles/<profile>/.env`
(`~/.hermes/.env` for the default profile):

```bash
echo "API_SERVER_KEY=$(openssl rand -hex 32)" >> ~/.hermes/profiles/assistant/.env
```

```dotenv
API_SERVER_KEY=<64 hex characters>
```

- Use a **different** key for every profile. `/p/<profile>/…` only accepts that profile's own key.
- The key must be at least 16 characters and not a placeholder value; generate a real one as above.

## 3. Restart the gateway

Keys and the enabled flag are read when the gateway starts, so **restart the gateway** after changing them:

```bash
hermes gateway restart
# or, when the gateway runs as a systemd unit:
sudo systemctl restart hermes-gateway.service
```

If a profile's prefix answers `404` afterwards, check that multi-profile routing is on (gateway setting
`multiplex_profiles`) — the `/p/<profile>/…` routes only exist with it.

## 4. Make Hermes reachable from the container

First check where your API server listens: the bind address and port come from `platforms.api_server` in the
config, or the `API_SERVER_HOST` / `API_SERVER_PORT` environment variables. **If it already listens on
`0.0.0.0:8642`** (this is the case on the maintainer's install), nothing needs changing: the container reaches it
through the `extra_hosts: host.docker.internal:host-gateway` entry in the Compose file and
`HERMES_API_BASE=http://host.docker.internal:8642`. Remember that such a listener is reachable from your whole
network — firewall port 8642 as needed.

If instead Hermes listens on `127.0.0.1` only, a container cannot reach it. A Docker container is a different network namespace: its
`host.docker.internal` points at the host's Docker bridge address, where nothing is listening. The symptom is
the bot saying *"I couldn't reach the agent just now"* and `ConnectError` in the sidecar log. Choose one:

**Option A — host networking (Linux, simplest, keeps Hermes on loopback).**
In `docker-compose.yml`, replace the `ports:` and `extra_hosts:` blocks with `network_mode: host`, and set in `.env`:

```dotenv
HERMES_API_BASE=http://127.0.0.1:8642
```

The sidecar then listens directly on the host's port 8787.

**Option B — bind Hermes to the Docker bridge address (Linux).**
Find the bridge address (usually `172.17.0.1`): `docker network inspect bridge -f '{{(index .IPAM.Config 0).Gateway}}'`

```bash
hermes config set API_SERVER_HOST 172.17.0.1
hermes gateway restart
```

Keep `HERMES_API_BASE=http://host.docker.internal:8642`. Only containers on this host can reach it. If you run a
host firewall, allow port 8642 from Docker's networks.

**Option C — bind Hermes to all interfaces (works everywhere, including Docker Desktop; the setup described at the top of this section).**

```bash
hermes config set API_SERVER_HOST 0.0.0.0
hermes gateway restart
```

This makes the API server reachable from your whole network. It grants full agent access — **including terminal
commands** — to anyone holding a key, so firewall port 8642 to what you need. Hermes logs a warning in this
configuration for that reason.

If Hermes runs on a **different machine**, use option C there (firewalled to the hermes-openrouter-live-voice host) and set
`HERMES_API_BASE=http://<that-host>:8642`.

## 5. Test it

From the Hermes host (use the profile's key from `~/.hermes/profiles/assistant/.env`):

```bash
KEY='<assistant API_SERVER_KEY>'

# 1. Auth + routing: returns {"object":"list","data":[{"id":"assistant", ...}]}
curl -sS -H "Authorization: Bearer $KEY" http://127.0.0.1:8642/p/assistant/v1/models

# 2. A real turn — exactly what hermes-openrouter-live-voice sends
curl -sS -i http://127.0.0.1:8642/p/assistant/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model": "assistant", "messages": [{"role": "user", "content": "Say hello in five words."}], "stream": false}'
```

The second call prints the response headers: note `X-Hermes-Session-Id`, which hermes-openrouter-live-voice sends back on the
next call to continue the same session.

Then test from **inside the container**, which is what actually matters:

```bash
docker compose exec hermes-openrouter-live-voice python -c "
import os, urllib.request as u
r = u.Request(os.environ['HERMES_API_BASE'] + '/p/assistant/v1/models',
              headers={'Authorization': 'Bearer ' + os.environ['HERMES_API_KEY_ASSISTANT']})
print(u.urlopen(r, timeout=5).read().decode())"
```

| Result | Meaning |
|---|---|
| JSON model list | Everything works. |
| `Connection refused` / timeout | Hermes is not reachable from the container → step 4. |
| `HTTP Error 401` | Wrong key for that profile, the profile has no `API_SERVER_KEY` of its own, or the gateway was not restarted after setting it. |
| `HTTP Error 404` | Hermes does not serve a profile with that name: check the spelling, that the profile has `platforms.api_server.enabled: true`, and `multiplex_profiles`. |

## 6. Put the key into hermes-openrouter-live-voice

In hermes-openrouter-live-voice's `.env`, the variable name is `HERMES_API_KEY_` + the **persona** name in upper case:

```dotenv
HERMES_API_KEY_ASSISTANT=<assistant API_SERVER_KEY>
```

and in the persona file: `hermes_profile: assistant`. Restart the sidecar: `docker compose up -d`.

## Good to know

- **Voice sessions are API sessions.** They are separate from your CLI, desktop or messaging conversations with
  the same profile; they share the profile's memory, skills and tools, not the transcript.
- **Session continuity.** Within one voice connection, every `ask_hermes` call continues the same Hermes session
  (via `X-Hermes-Session-Id`). A new connection starts without a session id; Hermes then derives the session from
  the first message, so a new voice conversation that opens with exactly the same first request as an earlier one
  may continue that earlier API session.
- **Approvals.** If your profile asks for approval before dangerous commands, there is nobody to click "approve"
  on a voice call. Configure the profile's approval policy with that in mind.
- **Concurrency.** Hermes caps concurrent API runs (`gateway.api_server.max_concurrent_runs`, default 10) and
  answers `429` beyond that; the bot then says it could not reach the agent.
- **Interruptions.** When you barge in, hermes-openrouter-live-voice aborts the HTTP request. Whether the agent run on the Hermes
  side stops at once or finishes in the background is up to Hermes.
