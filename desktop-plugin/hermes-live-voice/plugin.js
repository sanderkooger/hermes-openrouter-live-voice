/**
 * Live Voice — Hermes desktop plugin for hermes-openrouter-live-voice.
 *
 * Embeds the sidecar's web client (an <iframe>) as a full page inside the
 * Hermes desktop app. Four ways to open it: a sidebar row, a ⌘K command, a
 * mic button in the chat composer's tool lane, and a status-bar chip.
 *
 * Install: copy this folder to <hermes home>/desktop-plugins/hermes-live-voice/
 * (folder name == plugin id), then ⌘K → "Reload desktop plugins".
 *
 * Plain ESM, loaded uncompiled — UI is jsx() calls, not JSX syntax.
 * Only these imports resolve: @hermes/plugin-sdk, react, react/jsx-runtime.
 * No backend, no RPC, no polling: the page talks to the sidecar on its own.
 */

import {
  Button,
  cn,
  Codicon,
  COMPOSER_AREAS,
  host,
  Input,
  PALETTE_AREA,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  STATUSBAR_AREAS,
  Tip,
  usePluginI18n
} from '@hermes/plugin-sdk'
import { useEffect, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'hermes-live-voice'
const ROUTE = '/live-voice'
const STORAGE_KEY = 'sidecarUrl'
const DEFAULT_URL = 'http://localhost:8787'

const EN = {
  title: 'Live Voice',
  open: 'Open Live Voice',
  composerButton: 'Live Voice',
  chipLabel: 'Live Voice',
  chipTip: 'Open Live Voice',
  urlLabel: 'Sidecar URL',
  save: 'Save',
  reload: 'Reload',
  openInBrowser: 'Open in browser',
  hint:
    'Voice needs microphone permission — allow it when the app asks. ' +
    'A non-localhost URL must be HTTPS (e.g. `tailscale serve`).',
  invalidUrl: 'Enter a valid http:// or https:// URL.',
  insecureUrl: 'Saved — but the microphone only works over HTTPS or on localhost.',
  openFailed: 'Could not open the browser. Open the sidecar URL manually.'
}

/** A stored/typed value → a usable http(s) URL string, or null. Anything that
 *  is not http/https is refused so it can never reach the iframe `src` or the
 *  OS URL handler. */
function normalizeUrl(value) {
  if (typeof value !== 'string' || !value.trim()) {
    return null
  }

  try {
    const url = new URL(value.trim())

    if (url.protocol !== 'http:' && url.protocol !== 'https:') {
      return null
    }

    // Drop a bare trailing slash so the saved value stays as typed.
    return url.pathname === '/' && !url.search && !url.hash ? url.origin : url.href
  } catch {
    return null
  }
}

/** Browsers expose the microphone only on https:// and loopback http://. */
function micCapable(value) {
  try {
    const url = new URL(value)
    const name = url.hostname

    return (
      url.protocol === 'https:' ||
      name === 'localhost' ||
      name.endsWith('.localhost') ||
      name === '127.0.0.1' ||
      name === '[::1]'
    )
  } catch {
    return false
  }
}

function readSavedUrl(storage) {
  return normalizeUrl(storage.get(STORAGE_KEY, DEFAULT_URL)) ?? DEFAULT_URL
}

function LiveVoicePage({ os, storage }) {
  const t = usePluginI18n(ID)
  const [savedUrl, setSavedUrl] = useState(() => readSavedUrl(storage))
  const [draft, setDraft] = useState(savedUrl)
  const [reloadCount, setReloadCount] = useState(0)

  // The same page can be mounted in more than one tile; pick up a URL saved
  // elsewhere when this one is (re)mounted or regains focus.
  useEffect(() => {
    const sync = () => {
      const next = readSavedUrl(storage)

      setSavedUrl(current => {
        if (current !== next) {
          setDraft(next)
        }

        return next
      })
    }

    window.addEventListener('focus', sync)

    return () => window.removeEventListener('focus', sync)
  }, [storage])

  const save = () => {
    const next = normalizeUrl(draft)

    if (!next) {
      host.notify({ kind: 'error', message: t('invalidUrl') })

      return
    }

    storage.set(STORAGE_KEY, next)
    setDraft(next)
    setSavedUrl(next)

    if (!micCapable(next)) {
      host.notify({ kind: 'warning', message: t('insecureUrl') })
    }
  }

  const openInBrowser = async () => {
    const ok = await os.openExternal(savedUrl)

    if (!ok) {
      host.notify({ kind: 'error', message: t('openFailed') })
    }
  }

  // Disk plugins are not scanned by Tailwind, so a class the app itself never
  // uses would be a no-op. The sizing that the page depends on is therefore
  // repeated as inline layout styles (layout only — colors stay on theme vars).
  return jsxs('div', {
    className: 'flex h-full min-h-0 w-full flex-col bg-transparent',
    style: { display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0, width: '100%' },
    children: [
      jsxs('div', {
        className: 'flex shrink-0 flex-wrap items-center gap-2 border-b border-(--ui-stroke-secondary) px-3 py-1.5 text-xs',
        style: { display: 'flex', flexShrink: 0, flexWrap: 'wrap', alignItems: 'center' },
        children: [
          jsx('span', { className: 'font-medium text-(--ui-text-primary)', children: t('title') }),
          jsx(Input, {
            'aria-label': t('urlLabel'),
            className: 'h-6 w-64 min-w-0',
            style: { width: '16rem', minWidth: 0 },
            placeholder: DEFAULT_URL,
            type: 'url',
            value: draft,
            onChange: event => setDraft(event.target.value),
            onKeyDown: event => {
              if (event.key === 'Enter') {
                save()
              }
            }
          }),
          jsx(Button, { size: 'xs', variant: 'secondary', type: 'button', onClick: save, children: t('save') }),
          jsx(Button, {
            size: 'xs',
            variant: 'ghost',
            type: 'button',
            onClick: () => setReloadCount(count => count + 1),
            children: t('reload')
          }),
          jsx(Button, {
            size: 'xs',
            variant: 'ghost',
            type: 'button',
            onClick: openInBrowser,
            children: t('openInBrowser')
          }),
          jsx('span', {
            className: 'min-w-0 flex-1 truncate text-(--ui-text-tertiary)',
            style: { flex: '1 1 12rem', minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' },
            title: t('hint'),
            children: t('hint')
          })
        ]
      }),
      jsx(
        'iframe',
        {
          allow: 'microphone; autoplay; clipboard-write',
          allowFullScreen: true,
          className: 'flex-1 w-full h-full border-0',
          referrerPolicy: 'no-referrer',
          src: savedUrl,
          style: { flex: '1 1 0%', minHeight: 0, width: '100%', height: '100%', border: 0 },
          title: t('title')
        },
        // Keyed on the saved URL so Save remounts the frame; the counter makes
        // Reload remount it at an unchanged URL.
        `${savedUrl}#${reloadCount}`
      )
    ]
  })
}

const openLiveVoice = () => host.navigate(ROUTE)

/** Composer tool lane (beside Send). Wears exactly the classes of the app's own
 *  ghost icon buttons in that lane (composer/control-classes.ts GHOST_ICON_BTN),
 *  so Tailwind already ships them and the size follows the composer's own
 *  `--composer-control-size`. Takes no props from the slot. */
function LiveVoiceComposerButton() {
  const t = usePluginI18n(ID)
  const label = t('composerButton')

  return jsx(Tip, {
    label,
    placement: 'control',
    children: jsx(Button, {
      'aria-label': label,
      className: cn(
        'size-(--composer-control-size) shrink-0 rounded-md',
        'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground'
      ),
      size: 'icon',
      type: 'button',
      variant: 'ghost',
      onClick: openLiveVoice,
      children: jsx(Codicon, { name: 'mic', size: '0.875rem' })
    })
  })
}

/** Status bar chip — the same shape as the app's own chips (e.g. Kanban count). */
function LiveVoiceChip() {
  const t = usePluginI18n(ID)

  return jsx(Tip, {
    label: t('chipTip'),
    children: jsxs('button', {
      'aria-label': t('chipTip'),
      className: cn(
        'inline-flex h-full items-center gap-1 rounded-none px-1.5 text-[0.6875rem] transition-colors',
        'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground'
      ),
      type: 'button',
      onClick: openLiveVoice,
      children: [jsx(Codicon, { name: 'mic', size: '0.7rem' }), jsx('span', { children: t('chipLabel') })]
    })
  })
}

export default {
  id: ID, // must match the folder name
  name: 'Live Voice',
  description: 'Embeds the hermes-openrouter-live-voice web client as a page inside the app.',
  register(ctx) {
    ctx.i18n.register({ en: EN })

    // a) Full page in the workspace pane.
    ctx.register({
      id: 'page',
      area: ROUTES_AREA,
      title: ctx.i18n.t('title'),
      data: { path: ROUTE },
      render: () => jsx(LiveVoicePage, { os: ctx.os, storage: ctx.storage })
    })

    // b) Sidebar row (below Artifacts), lit while the app is at the route.
    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      data: { path: ROUTE, label: ctx.i18n.t('title'), codicon: 'mic' }
    })

    // c) ⌘K command.
    ctx.register({
      id: 'open',
      area: PALETTE_AREA,
      data: {
        id: `${ID}.open`,
        label: ctx.i18n.t('open'),
        keywords: ['voice', 'live', 'realtime', 'microphone', 'talk', 'openrouter'],
        run: openLiveVoice
      }
    })

    // d) Mic button in the chat composer's tool lane, beside Send.
    ctx.register({
      id: 'composer-button',
      area: COMPOSER_AREAS.actions,
      render: () => jsx(LiveVoiceComposerButton, {})
    })

    // e) Always-visible status bar chip.
    ctx.register({
      id: 'chip',
      area: STATUSBAR_AREAS.right,
      order: 130,
      render: () => jsx(LiveVoiceChip, {})
    })
  }
}
