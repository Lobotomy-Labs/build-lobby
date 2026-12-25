/**
 * Build Lobby — a /lobby page, a sidebar row and a ⌘K command for Hermes Desktop.
 *
 * Backend: dashboard/plugin_api.py mounted at /api/plugins/lobby-multiplayer.
 * The page can open a lobby on a clean git checkout, hand out an invite code + link,
 * write the host brief (text, links, images), show the live board and chat, and
 * send ideas to the master brain (worth building / not worth it).
 *
 * Plain ESM, loaded uncompiled: jsx() calls only, and only @hermes/plugin-sdk,
 * react and react/jsx-runtime resolve here.
 */
import {
  cn,
  host,
  PALETTE_AREA,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA
} from '@hermes/plugin-sdk'
import { useEffect, useState } from 'react'
import { jsx } from 'react/jsx-runtime'

const ID = 'lobby-multiplayer'

/** jsx(tag, props, ...children) — keeps the tree readable without JSX syntax. */
const h = (tag, props, ...kids) =>
  jsx(tag, kids.length ? { ...props, children: kids.length === 1 ? kids[0] : kids } : props || {})

const S = {
  wrap: 'flex h-full flex-col gap-4 overflow-auto p-5 text-sm',
  h2: 'text-[11px] uppercase tracking-wider text-(--ui-text-tertiary)',
  dim: 'text-(--ui-text-tertiary)',
  card: 'rounded-md border border-(--ui-stroke-secondary) px-3 py-2',
  input:
    'w-full rounded-md border border-(--ui-stroke-secondary) bg-transparent px-2 py-1 text-sm outline-none focus:border-(--ui-accent)',
  btn: 'rounded-md border border-(--ui-stroke-secondary) px-2.5 py-1 text-sm hover:bg-(--chrome-action-hover) disabled:opacity-50',
  btnMain:
    'rounded-md border border-(--ui-accent) px-3 py-1 text-sm text-(--ui-accent) hover:bg-(--chrome-action-hover) disabled:opacity-50',
  row: 'flex flex-wrap items-center gap-2',
  cols: 'grid gap-4 lg:grid-cols-2'
}

function friendly(e) {
  const raw = e && (e.message || e.detail) ? e.message || e.detail : String(e)
  return String(raw)
    .replace(/^Error:\s*/, '')
    .slice(0, 400)
}

const Btn = ({ onClick, disabled, main, children }) =>
  h('button', { type: 'button', className: main ? S.btnMain : S.btn, onClick, disabled, children })

const Card = ({ children, className }) => h('div', { className: cn(S.card, className) }, children)

function TaskLine({ t }) {
  return h(
    Card,
    { key: 't' + t.id },
    h(
      'div',
      { className: 'flex items-baseline gap-2' },
      h('span', { className: S.dim }, '#' + t.id),
      h('span', { className: 'font-medium' }, t.title),
      h('span', { className: S.dim }, t.state)
    ),
    h(
      'div',
      { className: S.dim + ' text-xs' },
      (t.touches || []).join(', ') + (t.claimant ? ' · ' + t.claimant : '')
    ),
    t.last_error && t.state !== 'merged'
      ? h('div', { className: 'text-xs', style: { color: 'var(--ui-danger, inherit)' } }, String(t.last_error).slice(0, 220))
      : null
  )
}

function LobbyPage({ api }) {
  const cwd = typeof host.state.cwd === 'object' && host.state.cwd && host.state.cwd.get ? host.state.cwd : null
  const cwdValue = cwd ? cwd.get() : ''
  const [status, setStatus] = useState(null)
  const [board, setBoard] = useState(null)
  const [err, setErr] = useState('')
  const [msg, setMsg] = useState('')
  const [busy, setBusy] = useState('')
  const [invite, setInvite] = useState(null)
  const [repo, setRepo] = useState(cwdValue || '')
  const [goal, setGoal] = useState('')
  const [verify, setVerify] = useState('')
  const [tunnel, setTunnel] = useState(true)
  const [brain, setBrain] = useState(true)
  const [autoMode, setAutoMode] = useState(true)
  const [briefText, setBriefText] = useState('')
  const [ideaText, setIdeaText] = useState('')
  const [noteText, setNoteText] = useState('')

  async function refresh() {
    try {
      const st = await api('/status')
      setStatus(st)
      if (st && st.running) setBoard(await api('/board'))
      else setBoard(null)
    } catch (e) {
      setErr(friendly(e))
    }
  }

  useEffect(() => {
    if (!repo && cwdValue) setRepo(cwdValue)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [cwdValue])

  useEffect(() => {
    refresh()
    const iv = setInterval(refresh, 3000)
    return () => clearInterval(iv)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  async function act(name, fn) {
    setBusy(name)
    setErr('')
    setMsg('')
    try {
      await fn()
    } catch (e) {
      setErr(friendly(e))
    } finally {
      setBusy('')
    }
  }

  const start = () =>
    act('start', async () => {
      await api('/start', { repo, goal, verify, tunnel, brain, auto: autoMode }, 45000)
      await refresh()
    })
  const stop = () =>
    act('stop', async () => {
      await api('/stop', {})
      setInvite(null)
      await refresh()
    })
  const makeInvite = () => act('invite', async () => setInvite(await api('/invite', { note: '' })))
  const addBrief = () =>
    act('brief', async () => {
      const text = briefText.trim()
      if (!text) return
      const kind = /^https?:\/\//i.test(text.split(/\s/)[0]) ? 'link' : 'text'
      await api('/brief', { kind, body: text })
      setBriefText('')
      await refresh()
    })
  const addImage = (file) =>
    act('image', async () => {
      if (!file) return
      const dataUrl = await new Promise((resolve, reject) => {
        const fr = new FileReader()
        fr.onload = () => resolve(String(fr.result))
        fr.onerror = () => reject(new Error('could not read that image'))
        fr.readAsDataURL(file)
      })
      await api('/brief', { kind: 'image', data_url: dataUrl, body: file.name })
      await refresh()
    })
  const sendIdea = () =>
    act('idea', async () => {
      const text = ideaText.trim()
      if (!text) return
      await api('/idea', { text })
      setIdeaText('')
      await refresh()
    })
  const askBrain = () =>
    act('brain', async () => {
      await api('/brain', {}, 620000)
      await refresh()
    })
  const resumeAuto = () =>
    act('auto-resume', async () => {
      await api('/auto/resume', {})
      await refresh()
    })
  const sendNote = () =>
    act('note', async () => {
      const text = noteText.trim()
      if (!text) return
      await api('/note', { text })
      setNoteText('')
      await refresh()
    })
  async function copy(text) {
    try {
      await navigator.clipboard.writeText(text)
      setMsg('copied')
    } catch (e) {
      setMsg('copy failed — select the text')
    }
  }

  const running = !!(status && status.running)
  const tasks = (board && board.tasks) || []
  const brief = (board && board.brief) || []
  const ideas = (board && board.ideas) || []
  const notes = (board && board.notes) || []
  const open = tasks.filter(t => t.state === 'open')
  const active = tasks.filter(t => t.state === 'claimed' || t.state === 'submitted')
  const merged = tasks.filter(t => t.state === 'merged')
  const blocked = tasks.filter(t => t.state === 'blocked')

  const header = h(
    'div',
    { className: 'flex items-baseline justify-between gap-3' },
    h(
      'div',
      null,
      h('div', { className: 'text-lg font-semibold' }, 'Build Lobby'),
      h(
        'div',
        { className: S.dim },
        running
          ? `live at ${status.advertise || status.url}`
          : 'one goal, one link, everyone’s Hermes bots build in parallel'
      )
    ),
    running ? h(Btn, { onClick: stop, disabled: busy === 'stop', children: 'Stop lobby' }) : null
  )

  const errBar = err
    ? h('div', { className: S.card, style: { borderColor: 'var(--ui-danger, var(--ui-stroke-secondary))' } }, err)
    : null
  const msgBar = msg ? h('div', { className: S.dim }, msg) : null

  if (!running) {
    const form = h(
      'div',
      { className: 'flex max-w-2xl flex-col gap-3' },
      h('div', { className: S.h2 }, 'Open a lobby'),
      h(
        'label',
        { className: 'flex flex-col gap-1' },
        h('span', { className: S.dim }, 'Project checkout (clean git repo on this machine)'),
        h('input', {
          className: S.input,
          value: repo,
          placeholder: '/home/you/src/myproject',
          onChange: e => setRepo(e.target.value)
        })
      ),
      h(
        'label',
        { className: 'flex flex-col gap-1' },
        h('span', { className: S.dim }, 'The idea — any way you like: a sentence, a paragraph, a link'),
        h('textarea', {
          className: S.input,
          rows: 5,
          value: goal,
          placeholder: 'What are we building? Add links, images and more in the Brief once the lobby is open.',
          onChange: e => setGoal(e.target.value)
        })
      ),
      h(
        'label',
        { className: 'flex flex-col gap-1' },
        h('span', { className: S.dim }, 'Proof it works (a command that must exit 0 in the repo)'),
        h('input', {
          className: S.input,
          value: verify,
          placeholder: 'npm test',
          onChange: e => setVerify(e.target.value)
        })
      ),
      h(
        'div',
        { className: S.row },
        h(
          'label',
          { className: S.row },
          h('input', { type: 'checkbox', checked: tunnel, onChange: e => setTunnel(e.target.checked) }),
          h('span', null, 'Public link (cloudflared tunnel, when installed)')
        ),
        h(
          'label',
          { className: S.row },
          h('input', { type: 'checkbox', checked: brain, onChange: e => setBrain(e.target.checked) }),
          h('span', null, 'Master brain on (judges ideas, adds tasks)')
        ),
        h(
          'label',
          { className: S.row },
          h('input', { type: 'checkbox', checked: autoMode, onChange: e => setAutoMode(e.target.checked) }),
          h('span', null, 'Auto mode (the brain keeps proposing when the board runs dry, says done when built)')
        )
      ),
      h(
        'div',
        { className: S.row },
        h(Btn, { main: true, onClick: start, disabled: busy === 'start' || !repo.trim(), children: busy === 'start' ? 'Opening…' : 'Open lobby' }),
        h('span', { className: S.dim }, 'then send one invite code to as many people as you like')
      )
    )
    return h('div', { className: S.wrap }, header, errBar, msgBar, form)
  }

  // ---- running lobby ---------------------------------------------------------

  const inviteBox = h(
    'div',
    { className: 'flex flex-col gap-2' },
    h('div', { className: S.h2 }, 'Invite people — one code, any number of people and bots'),
    h(
      'div',
      { className: S.row },
      h(Btn, { main: true, onClick: makeInvite, disabled: busy === 'invite', children: busy === 'invite' ? 'Making…' : invite ? 'New invite code' : 'Create invite code' })
    ),
    invite ? h(InviteCard, { invite, copy: copy, msg: msg }) : null
  )

  const briefBox = h(
    'div',
    { className: 'flex flex-col gap-2' },
    h('div', { className: S.h2 }, 'Brief — the idea, in any form'),
    brief.length
      ? brief.map(b =>
          h(
            Card,
            { key: 'b' + b.id },
            h('div', { className: S.dim + ' text-xs' }, `${b.kind} · ${b.author}`),
            h('div', null, String(b.body || '').slice(0, 600)),
            b.has_image ? h('img', { src: `/api/plugins/${ID}/brief/${b.id}/raw`, style: { maxWidth: '100%', borderRadius: 6, marginTop: 6 } }) : null
          )
        )
      : h('div', { className: S.dim }, 'nothing yet — paste a link, a paragraph, or add an image'),
    h('textarea', {
      className: S.input,
      rows: 2,
      value: briefText,
      placeholder: 'paste a link or a paragraph',
      onChange: e => setBriefText(e.target.value)
    }),
    h(
      'div',
      { className: S.row },
      h(Btn, { onClick: addBrief, disabled: busy === 'brief', children: 'Add to brief' }),
      h('label', { className: S.btn }, 'Add image', h('input', { type: 'file', accept: 'image/*', style: { display: 'none' }, onChange: e => addImage(e.target.files && e.target.files[0]) }))
    )
  )

  const ideasBox = h(
    'div',
    { className: 'flex flex-col gap-2' },
    h('div', { className: S.h2 }, 'Ideas — the master brain votes'),
    h('textarea', {
      className: S.input,
      rows: 2,
      value: ideaText,
      placeholder: 'an idea, a link, a fix — the master brain decides whether it is worth building',
      onChange: e => setIdeaText(e.target.value)
    }),
    h(
      'div',
      { className: S.row },
      h(Btn, { onClick: sendIdea, disabled: busy === 'idea', children: 'Send idea' }),
      h(Btn, { onClick: askBrain, disabled: busy === 'brain', children: busy === 'brain' ? 'Thinking…' : 'Ask the master brain now' })
    ),
    ideas.length
      ? ideas
          .slice(-12)
          .map(i =>
            h(
              Card,
              { key: 'i' + i.id },
              h(
                'div',
                { className: 'flex gap-2 items-baseline' },
                h('span', { className: 'font-medium' }, String(i.text || '').slice(0, 160)),
                h('span', { className: S.dim + ' text-xs' }, i.state)
              ),
              i.reason || i.task_id
                ? h('div', { className: S.dim + ' text-xs' }, `${i.author || ''}${i.reason ? ' — ' + i.reason : ''}${i.task_id ? ' → task #' + i.task_id : ''}`)
                : null
            )
          )
      : h('div', { className: S.dim }, 'no ideas yet')
  )

  const boardBox = h(
    'div',
    { className: 'flex flex-col gap-2' },
    h('div', { className: S.h2 }, `Board — ${open.length} open · ${active.length} in progress · ${merged.length} merged${board && board.auto && board.auto.mode ? ' · auto: ' + board.auto.state : ''}`),
    board && board.auto && board.auto.mode && board.auto.state === 'done' && board.auto.summary
      ? h('div', { className: S.dim }, 'done: ' + board.auto.summary.slice(0, 300))
      : null,
    board && board.auto && board.auto.mode && ['paused', 'stalled', 'done'].includes(board.auto.state)
      ? h(Btn, { onClick: resumeAuto, disabled: busy === 'auto-resume', children: 'Resume auto' })
      : null,
    active.concat(open).slice(0, 12).map(t => h(TaskLine, { t, key: 'a' + t.id })),
    blocked.length ? h('div', { className: S.h2 }, 'Blocked') : null,
    blocked.slice(0, 4).map(t => h(TaskLine, { t, key: 'x' + t.id })),
    merged.length ? h('div', { className: S.h2 }, 'Merged') : null,
    merged.slice(-12).map(t => h(TaskLine, { t, key: 'm' + t.id }))
  )

  const chatBox = h(
    'div',
    { className: 'flex flex-col gap-2' },
    h('div', { className: S.h2 }, 'Room chat'),
    notes.length
      ? notes.slice(-10).map(n => h('div', { key: 'n' + n.id, className: 'text-xs' }, h('b', null, n.author + ': '), String(n.text || '')))
      : h('div', { className: S.dim }, 'quiet'),
    h(
      'div',
      { className: S.row },
      h('input', { className: S.input + ' flex-1', value: noteText, placeholder: 'say something', onChange: e => setNoteText(e.target.value), onKeyDown: e => (e.key === 'Enter' ? sendNote() : null) }),
      h(Btn, { onClick: sendNote, disabled: busy === 'note', children: 'Send' })
    ),
    h('div', { className: S.dim + ' text-xs' }, `${(board && board.members && board.members.length) || 0} people · ${((board && board.bots) || []).filter(b => b.online).length} bots online`)
  )

  return h(
    'div',
    { className: S.wrap },
    header,
    errBar,
    msgBar,
    inviteBox,
    h('div', { className: S.cols }, briefBox, ideasBox),
    h('div', { className: S.cols }, boardBox, chatBox)
  )
}

function InviteCard({ invite, copy, msg }) {
  if (!invite) return null
  return h(
    'div',
    { className: 'flex flex-col gap-1' },
    h('div', { className: 'font-mono text-base font-semibold' }, invite.code),
    h('div', { className: 'font-mono text-xs break-all' }, invite.link),
    h(
      'div',
      { className: S.row },
      h(Btn, { onClick: () => copy(invite.link), children: 'Copy invite link' }),
      h(Btn, { onClick: () => copy(invite.code), children: 'Copy code' })
    )
  )
}

export default {
  id: ID,
  name: 'Build Lobby',
  register(ctx) {
    const api = (path, body, timeoutMs) =>
      ctx.rest(path, body === undefined ? { method: 'GET', timeoutMs } : { method: 'POST', body, timeoutMs })
    const Page = () => h(LobbyPage, { api })
    ctx.registerMany([
      {
        id: 'page',
        area: ROUTES_AREA,
        data: { path: '/lobby' },
        render: () => h(Page, null)
      },
      {
        id: 'nav',
        area: SIDEBAR_NAV_AREA,
        order: 42,
        data: { path: '/lobby', label: 'Build Lobby', codicon: 'organization' }
      },
      {
        id: 'open',
        area: PALETTE_AREA,
        data: {
          id: 'lobby.open',
          label: 'Open Build Lobby',
          keywords: ['lobby', 'build', 'multiplayer', 'invite', 'parallel'],
          run: () => host.navigate('/lobby')
        }
      }
    ])
  }
}
