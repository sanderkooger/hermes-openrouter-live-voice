// hermes-openrouter-live-voice web client. Vanilla JS, no build step.
// Wire protocol (see docs/architecture.md):
//   binary frames  = raw PCM16 mono 24 kHz, both directions
//   text frames    = JSON events from the sidecar
"use strict";

const RATE = 24000;
const $ = (id) => document.getElementById(id);
const ui = {
  persona: $("persona"), toggle: $("toggle"), dot: $("dot"), status: $("statusText"),
  meter: $("meter").firstElementChild, notice: $("notice"), log: $("log"), model: $("model"),
  modelSel: $("modelSel"), voiceSel: $("voiceSel"), allRow: $("allModelsRow"), all: $("allModels"),
  usageBox: $("usageBox"), usage: $("usage"), accent: $("accent"),
};

let personas = [];
let ws = null;
let ctx = null;
let micStream = null;
let micNodes = [];
let connected = false;
let activeModel = "";      // model of the current session, as confirmed by the sidecar
let modelOptions = [];     // what the model <select> currently offers
const liveModels = {};     // persona name -> models fetched from /api/realtime-models
// Models known not to support function calling (so ask_hermes cannot work with them).
const NO_TOOLS = [/^google\/gemini-live/, /^meta\/muse/];

// ---- playback -------------------------------------------------------------
const playing = new Set();
let nextStart = 0;
let carry = null; // odd trailing byte of a frame, if any

function playPcm(arrayBuffer) {
  if (!ctx) return;
  let bytes = new Uint8Array(arrayBuffer);
  if (carry) {
    const joined = new Uint8Array(bytes.length + 1);
    joined[0] = carry[0];
    joined.set(bytes, 1);
    bytes = joined;
    carry = null;
  }
  if (bytes.length % 2) {
    carry = bytes.slice(-1);
    bytes = bytes.subarray(0, bytes.length - 1);
  }
  const n = bytes.length / 2;
  if (!n) return;
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.length);
  const buffer = ctx.createBuffer(1, n, RATE); // resampled to the device rate by the browser
  const data = buffer.getChannelData(0);
  for (let i = 0; i < n; i++) data[i] = view.getInt16(i * 2, true) / 0x8000;

  const src = ctx.createBufferSource();
  src.buffer = buffer;
  src.connect(ctx.destination);
  const now = ctx.currentTime;
  if (nextStart < now + 0.01) nextStart = now + 0.06; // (re)start with a small jitter buffer
  src.start(nextStart);
  nextStart += buffer.duration;
  playing.add(src);
  src.onended = () => playing.delete(src);
}

// Barge-in: stop everything that is playing or scheduled, right now.
function stopPlayback() {
  for (const src of playing) {
    src.onended = null;
    try { src.stop(); } catch (_) { /* not started yet */ }
    try { src.disconnect(); } catch (_) { /* already gone */ }
  }
  playing.clear();
  nextStart = 0;
  carry = null;
}

// ---- transcript -----------------------------------------------------------
const open = { user: null, assistant: null };

function addMessage(role, text) {
  const el = document.createElement("div");
  el.className = `msg ${role}`;
  el.textContent = text; // textContent: transcripts are never interpreted as HTML
  ui.log.appendChild(el);
  ui.log.scrollTop = ui.log.scrollHeight;
  return el;
}

function onTranscript(role, text, final) {
  if (role !== "user" && role !== "assistant") return;
  if (!open[role]) {
    if (!text) return;
    open[role] = addMessage(role, "");
  }
  const el = open[role];
  if (final) {
    if (text) el.textContent = text;
    open[role] = null;
  } else {
    el.textContent += text;
  }
  ui.log.scrollTop = ui.log.scrollHeight;
}

function closeBubbles() { open.user = null; open.assistant = null; }

// ---- status ---------------------------------------------------------------
function setStatus(text, kind) {
  ui.status.textContent = connected && activeModel ? `${text} · ${activeModel}` : text;
  ui.dot.className = kind || "";
}

function showNotice(text) { ui.notice.textContent = text || ""; }

const STATE_TEXT = {
  connecting: ["Connecting to the voice model…", "busy"],
  ready: ["Listening — just talk", "on"],
  listening: ["Listening — just talk", "on"],
  responding: ["Speaking…", "busy"],
  working: ["Working on it (asking the agent)…", "busy"],
};

// ---- connection -----------------------------------------------------------
function wsUrl(name) {
  const url = new URL("ws", window.location.href); // relative: works behind a sub-path proxy
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  const params = new URLSearchParams({ persona: name });
  if (ui.modelSel.value) params.set("model", ui.modelSel.value);
  if (!ui.voiceSel.hidden && ui.voiceSel.value) params.set("voice", ui.voiceSel.value);
  const accent = (ui.accent.value || "").trim();
  if (accent) params.set("accent", accent);
  url.search = "?" + params.toString();
  return url.toString();
}

async function connect() {
  showNotice("");
  if (!window.isSecureContext || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    showNotice(
      "This browser will not allow microphone access on this address.\n" +
      "Browsers only expose the microphone on https:// pages or on http://localhost. " +
      "Open the page over HTTPS (see docs/deploying.md) or via localhost."
    );
    return;
  }
  ui.toggle.disabled = true;
  ui.persona.disabled = true;
  setStatus("Requesting microphone…", "busy");
  try {
    // Create/resume the AudioContext inside the click handler (autoplay policies).
    ctx = new (window.AudioContext || window.webkitAudioContext)({ latencyHint: "interactive" });
    await ctx.resume();
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    await ctx.audioWorklet.addModule("worklet.js");
  } catch (err) {
    await teardown();
    const denied = err && (err.name === "NotAllowedError" || err.name === "SecurityError");
    showNotice(denied ? "Microphone permission was denied." : `Could not start audio: ${err.message || err}`);
    setStatus("Disconnected", "err");
    return;
  }

  setStatus("Connecting…", "busy");
  const sock = new WebSocket(wsUrl(ui.persona.value));
  sock.binaryType = "arraybuffer";
  ws = sock;

  sock.onopen = () => {
    if (ws !== sock) return;
    connected = true;
    activeModel = ui.modelSel.value;
    ui.toggle.textContent = "Disconnect";
    ui.toggle.classList.add("live");
    ui.toggle.disabled = false;
    startCapture(sock);
  };
  sock.onmessage = (ev) => {
    if (ws !== sock) return;
    if (typeof ev.data === "string") onEvent(ev.data);
    else playPcm(ev.data);
  };
  sock.onerror = () => { /* onclose follows */ };
  sock.onclose = (ev) => {
    if (ws !== sock) return;
    const wasConnected = connected;
    teardown().then(() => {
      if (!ui.notice.textContent && ev.code !== 1000 && ev.code !== 1005) {
        showNotice(wasConnected ? "Connection lost." : "Could not connect to the sidecar.");
      }
      setStatus("Disconnected", ui.notice.textContent ? "err" : "");
    });
  };
}

function startCapture(sock) {
  const source = ctx.createMediaStreamSource(micStream);
  const node = new AudioWorkletNode(ctx, "pcm-capture", {
    numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1, channelCountMode: "explicit",
  });
  // Route through a muted gain so every browser keeps pulling the worklet.
  const sink = ctx.createGain();
  sink.gain.value = 0;
  source.connect(node).connect(sink).connect(ctx.destination);
  micNodes = [source, node, sink];

  let lastMeter = 0;
  node.port.onmessage = (ev) => {
    if (sock.readyState !== WebSocket.OPEN) return;
    if (sock.bufferedAmount < 256 * 1024) sock.send(ev.data); // drop mic audio if the link stalls
    const now = performance.now();
    if (now - lastMeter > 80) {
      lastMeter = now;
      const pcm = new Int16Array(ev.data);
      let sum = 0;
      for (let i = 0; i < pcm.length; i += 4) sum += pcm[i] * pcm[i];
      const rms = Math.sqrt(sum / (pcm.length / 4)) / 0x8000;
      ui.meter.style.width = Math.min(100, Math.round(rms * 400)) + "%";
    }
  };
}

function onEvent(text) {
  let msg;
  try { msg = JSON.parse(text); } catch (_) { return; }
  switch (msg.type) {
    case "speech_started": // barge-in: hard stop, flush everything queued
      stopPlayback();
      closeBubbles();
      setStatus("Listening…", "on");
      break;
    case "speech_stopped":
      setStatus("Thinking…", "busy");
      break;
    case "state": {
      if (msg.model) {
        activeModel = String(msg.model);
        if (msg.tools === false) addMessage("note", "This model cannot call tools: the Hermes agent is not reachable in this session.");
      }
      const s = STATE_TEXT[msg.state];
      if (s) setStatus(s[0], s[1]);
      break;
    }
    case "transcript":
      onTranscript(msg.role, String(msg.text || ""), !!msg.final);
      break;
    case "tool_call": {
      const what = { started: "Asking the agent…", done: "Agent answered", failed: "Agent call failed",
                     cancelled: "Agent call cancelled" }[msg.status] || `Tool: ${msg.name}`;
      addMessage("note", what);
      if (msg.status === "started") setStatus(STATE_TEXT.working[0], "busy");
      break;
    }
    case "error":
      if (msg.fatal) showNotice(String(msg.message || "Error"));
      else addMessage("note", "⚠ " + String(msg.message || "error"));
      break;
    default:
      break;
  }
}

async function teardown() {
  connected = false;
  activeModel = "";
  const sock = ws;
  ws = null;
  if (sock && sock.readyState <= WebSocket.OPEN) {
    try { sock.close(1000); } catch (_) { /* ignore */ }
  }
  stopPlayback();
  for (const node of micNodes) { try { node.disconnect(); } catch (_) { /* ignore */ } }
  micNodes = [];
  if (micStream) { micStream.getTracks().forEach((t) => t.stop()); micStream = null; }
  if (ctx) { try { await ctx.close(); } catch (_) { /* ignore */ } ctx = null; }
  closeBubbles();
  ui.meter.style.width = "0";
  ui.toggle.textContent = "Connect";
  ui.toggle.classList.remove("live");
  ui.toggle.disabled = !selectedPersona();
  ui.persona.disabled = personas.length === 0;
  ui.modelSel.disabled = modelOptions.length === 0;
}

function disconnect() {
  teardown().then(() => setStatus("Disconnected", ""));
}

// ---- personas -------------------------------------------------------------
function selectedPersona() {
  const p = personas.find((x) => x.name === ui.persona.value);
  return p && p.available ? p : null;
}

function toolsSupported(slug, flag) {
  if (flag === false) return false;
  return !NO_TOOLS.some((re) => re.test(slug));
}

// Rebuild the model picker: the persona's configured models, plus (optionally) every
// realtime model the account can use. Keeps the current selection when it still exists.
function renderModels(keep) {
  const p = selectedPersona();
  const configured = p ? (p.models || []) : [];
  modelOptions = configured.map((m) => ({ ...m, tools: toolsSupported(m.slug, m.tools_supported) }));
  if (p && ui.all.checked) {
    for (const m of liveModels[p.name] || []) {
      if (modelOptions.some((o) => o.slug === m.id)) continue;
      modelOptions.push({ slug: m.id, label: m.name && m.name !== m.id ? `${m.name} (${m.id})` : m.id,
                          voice: null, voices: [], default: false, adhoc: true,
                          tools: toolsSupported(m.id, m.tools_supported) });
    }
  }
  ui.modelSel.textContent = "";
  for (const m of modelOptions) {
    ui.modelSel.appendChild(new Option(m.tools ? m.label : `${m.label} — no tools`, m.slug));
  }
  const wanted = keep && modelOptions.some((m) => m.slug === keep) ? keep
    : (modelOptions.find((m) => m.default) || modelOptions[0] || {}).slug;
  if (wanted) ui.modelSel.value = wanted;
  ui.modelSel.disabled = modelOptions.length === 0;
  ui.allRow.hidden = !(p && p.allow_adhoc);
  onModelChange(true);
}

function onModelChange(silent) {
  const m = modelOptions.find((x) => x.slug === ui.modelSel.value);
  ui.model.textContent = m ? m.slug : "";
  // Voice names are model specific: only offer a picker when the persona lists several.
  const voices = m && m.voices ? m.voices : [];
  const labels = (m && m.voice_labels) || {};
  ui.voiceSel.textContent = "";
  for (const v of voices) ui.voiceSel.appendChild(new Option(labels[v] ? `${v} — ${labels[v]}` : v, v));
  if (m && m.voice && voices.includes(m.voice)) ui.voiceSel.value = m.voice;
  ui.voiceSel.hidden = voices.length < 2;

  const p = personas.find((x) => x.name === ui.persona.value);
  if (p && !p.available) showNotice(`Persona "${p.display_name}" is not usable: ${p.problem}`);
  else if (m && !m.tools) showNotice("Note: this voice model cannot call tools, so it cannot reach the Hermes agent (chat only).");
  else showNotice("");
  ui.modelSel.title = m && m.notes ? `Voice model — ${m.notes}` : "Voice model";

  // The realtime model is bound when the session opens: switching needs a reconnect.
  if (silent !== true && ws) {
    teardown().then(() => setStatus(`Model changed — press Connect to use ${m ? m.label : "it"}`, ""));
  }
}

async function onAllModelsToggle() {
  const p = selectedPersona();
  const keep = ui.modelSel.value;
  if (p && ui.all.checked && !liveModels[p.name]) {
    ui.all.disabled = true;
    try {
      const res = await fetch("api/realtime-models?persona=" + encodeURIComponent(p.name), { cache: "no-store" });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.error || `HTTP ${res.status}`);
      liveModels[p.name] = Array.isArray(body.data) ? body.data : [];
    } catch (err) {
      ui.all.checked = false;
      addMessage("note", `⚠ Could not load the OpenRouter model list: ${err.message || err}`);
    } finally {
      ui.all.disabled = false;
    }
  }
  renderModels(keep);
  if (ui.modelSel.value !== keep) onModelChange(); // selection changed: applies on reconnect
}

function onPersonaChange() {
  ui.toggle.disabled = !selectedPersona();
  ui.all.checked = false;
  renderModels(new URLSearchParams(window.location.search).get("model"));
}

async function loadPersonas() {
  try {
    const res = await fetch("api/personas", { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    personas = await res.json();
  } catch (err) {
    setStatus("Could not load personas", "err");
    showNotice(`Could not load personas: ${err.message || err}`);
    return;
  }
  ui.persona.textContent = "";
  if (!personas.length) {
    ui.persona.appendChild(new Option("No personas configured", ""));
    setStatus("No personas found — add a YAML file to the personas directory.", "err");
    return;
  }
  for (const p of personas) {
    const opt = new Option(p.available ? p.display_name : `${p.display_name} (unavailable)`, p.name);
    ui.persona.appendChild(opt);
  }
  const wanted = new URLSearchParams(window.location.search).get("persona");
  const preferred = personas.find((p) => p.name === wanted && p.available)
    || personas.find((p) => p.default) || personas.find((p) => p.available) || personas[0];
  ui.persona.value = preferred.name;
  ui.persona.disabled = false;
  setStatus("Ready — press Connect", "");
  onPersonaChange();
}

ui.persona.addEventListener("change", onPersonaChange);
ui.modelSel.addEventListener("change", () => onModelChange());
ui.voiceSel.addEventListener("change", () => {
  if (ws) teardown().then(() => setStatus("Voice changed — press Connect", ""));
});
ui.all.addEventListener("change", onAllModelsToggle);
ui.toggle.addEventListener("click", () => (ws ? disconnect() : connect()));
window.addEventListener("pagehide", () => { if (ws) { try { ws.close(1000); } catch (_) { /* ignore */ } } });
loadPersonas();

// ---- usage / cost ----------------------------------------------------------
function fmtDur(sec) {
  if (sec < 90) return `${Math.round(sec)}s`;
  if (sec < 5400) return `${(sec / 60).toFixed(1)}m`;
  return `${(sec / 3600).toFixed(2)}h`;
}
function fmtUsd(x) {
  if (x == null) return "—";
  if (x >= 1) return `$${x.toFixed(2)}`;
  if (x >= 0.01) return `$${x.toFixed(3)}`;
  return `$${x.toFixed(4)}`;
}
function esc(t) {
  return String(t).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}
async function loadUsage() {
  try {
    const res = await fetch("api/usage", { cache: "no-store" });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const groups = data.groups || [];
    if (!groups.length) {
      ui.usage.textContent = "No sessions recorded yet.";
      return;
    }
    const rows = groups.map((g) => `<tr>
      <td>${esc(g.channel)}</td>
      <td>${esc(g.model)}</td>
      <td class="num">${g.sessions}</td>
      <td class="num">${fmtDur(g.duration_s)}</td>
      <td class="num">${g.cost_rows ? fmtUsd(g.cost_usd) : "—"}</td>
      <td class="num" title="upstream-reported cost / wall-clock time">${fmtUsd(g.cost_per_hour_usd)}/h</td>
    </tr>`).join("");
    ui.usage.innerHTML = `<table class="usage">
      <thead><tr><th>Channel</th><th>Model</th><th class="num">Calls</th>
      <th class="num">Time</th><th class="num">Cost</th><th class="num">Rate</th></tr></thead>
      <tbody>${rows}</tbody></table>
      <div class="msg note">${data.rows} log rows · ${esc(data.log || "")}</div>`;
  } catch (err) {
    ui.usage.textContent = `Could not load usage: ${err.message || err}`;
  }
}
ui.usageBox.addEventListener("toggle", () => { if (ui.usageBox.open) loadUsage(); });
