# Deploying

hermes-openrouter-live-voice is meant for a home lab or office LAN: one container next to your Hermes gateway.

## Docker Compose (recommended)

```bash
git clone https://github.com/sanderkooger/hermes-openrouter-live-voice.git && cd hermes-openrouter-live-voice
cp .env.example .env         # fill in keys — see README and docs/configuration.md
docker compose up -d --build
docker compose ps            # STATUS should show "healthy" after ~15 s
docker compose logs -f hermes-openrouter-live-voice
```

What the Compose file does:

- builds a `python:3.13-slim` based image that runs as an unprivileged user (uid 10001), read-only root
  filesystem, all capabilities dropped;
- publishes port **8787**;
- reads secrets from `.env` (never baked into the image — `.env` is excluded from the build context);
- mounts `./personas` read-only at `/app/personas`;
- maps `host.docker.internal` to the Docker host, so the container can reach a Hermes gateway on the same machine
  (**Hermes must listen on an address the container can reach** — see
  [hermes-setup.md](hermes-setup.md#4-make-hermes-reachable-from-the-container));
- defines a healthcheck against `/healthz`.

Useful commands:

```bash
docker compose restart                  # after editing personas
docker compose up -d                    # after editing .env
git pull && docker compose up -d --build   # update
curl -s localhost:8787/healthz          # {"status":"ok","personas":1,"active_sessions":0,...}
```

### Hermes on the same Linux host: host networking

The simplest way to reach a Hermes api_server that is bound to `127.0.0.1` is to share the host's network:

```yaml
services:
  hermes-openrouter-live-voice:
    network_mode: host      # replaces the ports: and extra_hosts: blocks
```

```dotenv
HERMES_API_BASE=http://127.0.0.1:8642
```

To keep the sidecar itself off the LAN in this mode (reverse proxy on the same host), add `HOST=127.0.0.1`.

## HTTPS (required for other devices)

Browsers only allow microphone access in a **secure context**: `https://…` or `http://localhost`. So:

- `http://localhost:8787` on the Docker host works as is.
- `http://<server-ip>:8787` from your phone or laptop **will not** get a microphone. The page tells you so.

Put a TLS-terminating reverse proxy in front. WebSockets must be proxied, and the `Host` header should be
preserved (the sidecar compares the browser's `Origin` to `Host`).

**Caddy** (proxies WebSockets and preserves `Host` by default):

```caddyfile
voice.home.example {
    tls internal                      # or a real certificate / DNS challenge
    reverse_proxy 127.0.0.1:8787
}
```

With `tls internal`, install Caddy's root certificate on your devices, or use a real certificate.

**nginx:**

```nginx
server {
    listen 443 ssl;
    server_name voice.home.example;
    ssl_certificate     /etc/ssl/voice.crt;
    ssl_certificate_key /etc/ssl/voice.key;

    location / {
        proxy_pass http://127.0.0.1:8787;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $http_host;      # keep Host, or set ALLOWED_ORIGINS instead
        proxy_read_timeout 3600s;              # voice sessions are long-lived
        proxy_send_timeout 3600s;
        proxy_buffering off;
    }
}
```

**Tailscale:** `tailscale serve --bg 8787` gives you an `https://<machine>.<tailnet>.ts.net` URL with a valid
certificate, reachable only from your tailnet — HTTPS and access control in one step.

When a proxy on the same host fronts the service, publish the port on loopback only:

```yaml
    ports:
      - "127.0.0.1:8787:8787"
```

If your proxy cannot preserve `Host`, list the public origin explicitly: `ALLOWED_ORIGINS=https://voice.home.example`.

The client uses relative URLs, so serving it under a sub-path (e.g. `https://home.example/voice/`) works as long
as the proxy strips the prefix and the path ends with a slash.

**Quick test without a proxy** (Chrome/Edge on a desktop): open
`chrome://flags/#unsafely-treat-insecure-origin-as-secure`, add `http://<host>:8787`, relaunch. Fine for trying
it out, not a deployment.

## Access control

**There is no built-in authentication.** Whoever can load the page can instruct your Hermes agent (which can run
commands) and spend OpenRouter credit. Therefore:

- Do not port-forward it to the internet.
- On a shared or untrusted network, add authentication at the reverse proxy (basic auth, an SSO proxy such as
  Authelia/Authentik/oauth2-proxy) or restrict access with a VPN/Tailscale.
- Give each persona its own OpenRouter key with a spend limit.
- Keep `MAX_SESSIONS` low (default 5) — it bounds how many paid sessions can be open at once.

## Running without Docker

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install .
set -a && . ./.env && set +a
export HERMES_API_BASE=http://127.0.0.1:8642 PERSONAS_DIR=./personas CLIENT_DIR=./client
python -m sidecar.main
```

Requires Python 3.13+. Running directly on the Hermes host avoids the container-to-host networking question.
A minimal systemd unit:

```ini
[Unit]
Description=hermes-openrouter-live-voice
After=network-online.target

[Service]
WorkingDirectory=/opt/hermes-openrouter-live-voice
EnvironmentFile=/opt/hermes-openrouter-live-voice/.env
Environment=HERMES_API_BASE=http://127.0.0.1:8642 CLIENT_DIR=/opt/hermes-openrouter-live-voice/client
ExecStart=/opt/hermes-openrouter-live-voice/.venv/bin/python -m sidecar.main
Restart=on-failure
User=hermes-openrouter-live-voice
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
```

## Costs

Two separate bills:

1. **The voice model (OpenRouter Realtime).** See the [cost table](../README.md#choosing-a-voice-model-cost-table).
   - Per-minute / per-hour models charge for the **whole time a session is connected**, silence included.
     An hour of an open `fish-audio/realtime-1-mini` session is $1.20; `x-ai/grok-voice` is $4.80.
   - Token-priced models charge for audio in and out; long agent answers read aloud are the expensive part.
   - Each session places a $0.50 hold on your OpenRouter balance.
2. **The agent (your Hermes profile's model).** Every `ask_hermes` call is a normal Hermes agent turn, billed
   however that profile's model is billed.

How hermes-openrouter-live-voice keeps the first bill honest:

- The upstream session is closed the moment the browser disconnects (button, closed tab, network loss).
- OpenRouter itself closes sessions idle for 5 minutes.
- A leftover open tab **does** keep a session alive while there is sound in the room. Disconnect when done.

## Monitoring

- `GET /healthz` → `200` with `{status, version, personas, personas_unavailable, active_sessions, max_sessions,
  uptime_s}`. Used by the container healthcheck; suitable for Uptime Kuma and friends.
- Logs go to stdout. One line when a voice session starts and one when it ends (persona, reason, duration);
  warnings for delegate failures with the HTTP status. API keys are never logged, and neither are transcripts
  or task texts.
