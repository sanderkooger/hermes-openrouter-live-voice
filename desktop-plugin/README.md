# Live Voice — Hermes desktop plugin

Use the hermes-openrouter-live-voice web client **inside the Hermes desktop app**. The plugin adds a
"Live Voice" page that embeds the sidecar's web page in the app window, and four ways to open it: a mic
button in the chat composer, a status-bar chip, a sidebar row and a ⌘K command.

It is a single plain-JavaScript file — no build step, no backend. The sidecar itself still has to be running
(see the [main README](../README.md#quickstart-about-15-minutes)); the plugin only shows its page.

## Install

1. **Copy the folder** `hermes-live-voice/` into `<hermes home>/desktop-plugins/`. The folder name must stay
   `hermes-live-voice`.

   ```bash
   # default profile
   mkdir -p ~/.hermes/desktop-plugins
   cp -r desktop-plugin/hermes-live-voice ~/.hermes/desktop-plugins/

   # under a named profile (hermes -p <name>)
   mkdir -p ~/.hermes/profiles/<name>/desktop-plugins
   cp -r desktop-plugin/hermes-live-voice ~/.hermes/profiles/<name>/desktop-plugins/
   ```

   `<hermes home>` is usually `~/.hermes`; under a named profile it is `~/.hermes/profiles/<name>`.

2. **Load it in the app:** ⌘K → **Reload desktop plugins** (or Settings → Plugins → enable "Live Voice").
   The app also watches the folder, so it normally appears by itself within a few seconds.

3. **Open "Live Voice"** — any of these works:

   | Where | What to click |
   | --- | --- |
   | Chat composer | The **mic button** in the tool lane next to Send. |
   | Status bar (bottom right) | The **Live Voice** chip — visible on every screen. |
   | Sidebar | The **Live Voice** row, below Artifacts. |
   | Command palette | ⌘K → **Open Live Voice**. |

   While the mic button is present, the composer uses its two-row layout (the input on its own row, the
   buttons below). That is how the app lays out the composer for any plugin button.

4. **Set the sidecar URL** in the toolbar and press **Save**. The default is `http://localhost:8787`, which
   is right when the sidecar runs on the same machine as the app. Otherwise enter the address of your
   deployed sidecar. A LAN / hostname URL **must be HTTPS** — browsers (and the app) only hand out the
   microphone on `https://` pages and on `http://localhost`. The quickest way to get HTTPS:

   ```bash
   # on the machine running the sidecar
   tailscale serve --bg http://127.0.0.1:8787
   # then use the https://<machine>.<tailnet>.ts.net URL it prints
   ```

   Other options (Caddy, nginx, …) are in [docs/deploying.md](../docs/deploying.md#https-required-for-other-devices).
   The URL is stored per plugin in the app and survives restarts.

## Microphone permission

The first time you start a conversation the app (Electron) and/or your operating system asks for microphone
access — allow it. On macOS you can change this later under System Settings → Privacy & Security →
Microphone.

If the embedded page stays blank, or the microphone is refused inside the app, press **Open in browser**:
it opens the same sidecar URL in your default browser, where everything works as described in the main README.

## Toolbar

| Control | What it does |
| --- | --- |
| Sidecar URL + **Save** | Stores the URL and reloads the embedded page from it (Enter also saves). |
| **Reload** | Reloads the embedded page (e.g. after restarting the sidecar). |
| **Open in browser** | Opens the sidecar URL in the default browser — the fallback when embedding or the mic is blocked. |

## Uninstall

Delete the folder `<hermes home>/desktop-plugins/hermes-live-voice/`. Nothing else is installed.

## Notes

- The plugin talks to nothing but the URL you configure; there are no API keys in it. The
  [security notes](../README.md#security) of the sidecar apply unchanged — anyone who can open that URL can
  talk to your Hermes profiles.
- Only `http://` and `https://` URLs are accepted.
