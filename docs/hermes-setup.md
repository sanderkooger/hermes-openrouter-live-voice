# Hermes setup: enabling the API server for your profiles

hermes-voice reaches your agent through Hermes' OpenAI-compatible **API server**
(`POST /p/<profile>/v1/chat/completions`). This page shows how to switch it on, give each profile a key,
make it reachable from Docker, and test it.

> Written against **Hermes Agent v1.0.7**. Commands were taken from that version's documentation and source;
> if your version differs, `hermes config --help` and the "API Server" page of the Hermes docs are authoritative.

## How Hermes exposes profiles

- The **default agent** owns one HTTP listener (default `127.0.0.1:8642`).
- With multi-agent routing (`gateway.multiplex_profiles`, **on by default**), that same listener serves every
  other profile under a URL prefix: `/p/<profile>/v1/...`.
- **Authentication is per profile.** A request to `/p/coder/v1/...` must carry *coder's own* `API_SERVER_KEY`.
  The default agent's key is rejected there (`401`). A named profile without a key is unreachable.
- The default agent itself is reachable at `/p/default/v1/...` with the default agent's key. In a persona, use
  `hermes_profile: default`.

## 1. Enable the API server on the default agent

```bash
hermes config set API_SERVER_ENABLED true
hermes config set API_SERVER_KEY "$(openssl rand -hex 32)"
```

`hermes config set` stores `UPPER_SNAKE_CASE` keys in the agent's `.env` file, so this is equivalent to adding
these lines to `~/.hermes/.env` by hand:

```dotenv
API_SERVER_ENABLED=true
API_SERVER_KEY=<64 hex characters>
```

Hermes refuses to start the API server without a key, with a key shorter than 16 characters, or with an obvious
placeholder value — generate a real one.

## 2. Give every profile you want to talk to its own key

For each named profile (replace `assistant`):

```bash
hermes -p assistant config set API_SERVER_KEY "$(openssl rand -hex 32)"
```

This writes `API_SERVER_KEY=...` to `~/.hermes/profiles/assistant/.env`.

- Use a **different** key for every profile.
- Do **not** set `API_SERVER_ENABLED` in a named profile. The default agent's listener already answers for it
  under `/p/assistant/`; the key alone wires up the credential.

If you turned multi-agent routing off at some point, turn it back on:

```bash
hermes config set gateway.multiplex_profiles true
```

## 3. Restart the gateway

```bash
hermes gateway restart
```

**This step is required.** Keys and the enabled flag are read when the gateway starts. The gateway log should
show a line like `API server listening on http://127.0.0.1:8642`. `hermes gateway status` lists the
`/p/<profile>/v1` URL of every served profile.

## 4. Make Hermes reachable from the container

By default Hermes listens on `127.0.0.1` only. A Docker container is a different network namespace: its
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

**Option C — bind Hermes to all interfaces (works everywhere, including Docker Desktop).**

```bash
hermes config set API_SERVER_HOST 0.0.0.0
hermes gateway restart
```

This makes the API server reachable from your whole network. It grants full agent access — **including terminal
commands** — to anyone holding a key, so firewall port 8642 to what you need. Hermes logs a warning in this
configuration for that reason.

If Hermes runs on a **different machine**, use option C there (firewalled to the hermes-voice host) and set
`HERMES_API_BASE=http://<that-host>:8642`.

## 5. Test it

From the Hermes host (use the profile's key from `~/.hermes/profiles/assistant/.env`):

```bash
KEY='<assistant API_SERVER_KEY>'

# 1. Auth + routing: should return a JSON model list naming the profile
curl -sS -H "Authorization: Bearer $KEY" http://127.0.0.1:8642/p/assistant/v1/models

# 2. A real turn — exactly what hermes-voice sends
curl -sS -i http://127.0.0.1:8642/p/assistant/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"model": "assistant", "messages": [{"role": "user", "content": "Say hello in five words."}], "stream": false}'
```

The second call prints the response headers: note `X-Hermes-Session-Id`, which hermes-voice sends back on the
next call to continue the same session.

Then test from **inside the container**, which is what actually matters:

```bash
docker compose exec hermes-voice python -c "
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
| `HTTP Error 404` | Hermes does not serve a profile with that name. |

## 6. Put the key into hermes-voice

In hermes-voice's `.env`, the variable name is `HERMES_API_KEY_` + the **persona** name in upper case:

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
- **Interruptions.** When you barge in, hermes-voice aborts the HTTP request. Whether the agent run on the Hermes
  side stops at once or finishes in the background is up to Hermes.
