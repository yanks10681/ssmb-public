import { useState, useEffect, useRef } from 'react'
import { createPortal } from 'react-dom'

// ── Static agent metadata ────────────────────────────────────────────────────
const AGENTS = {
  // Lucas at center; others on a circle (rx=36, ry=37, origin 50/50)
  // angles clockwise from top: -90, -50, -10, 30, 70, 110, 150, 190, 230
  lucas:    { name: 'Lucas',    title: 'El Administrador',           role: 'Admin Intel',   color: '#c8d0e0', pos: [50, 45] },
  cynthia:  { name: 'Cynthia',  title: 'The Eldest Sister',          role: 'Intelligence',  color: '#e2c97e', pos: [50,  8] },
  andres:   { name: 'Andres',   title: 'El Jefe',                    role: 'Command',       color: '#7eb8e2', pos: [73, 17] },
  nieves:   { name: 'Nieves',   title: 'La Jefa',                    role: 'Risk',          color: '#e27e7e', pos: [86, 39] },
  adrienne: { name: 'Adrienne', title: 'The Second Youngest Sister', role: 'Execution',     color: '#e27eb8', pos: [81, 64] },
  amauri:   { name: 'Amauri',   title: 'The Youngest',              role: 'Infrastructure', color: '#c8f06e', pos: [62, 80] },
  mila:     { name: 'Mila',     title: 'The Watchful One',           role: 'News Intel',    color: '#e2a87e', pos: [38, 80] },
  cathy:    { name: 'Cathy',    title: 'The Most Loyal Sister',      role: 'Optimization',  color: '#7ee2e2', pos: [19, 64] },
  fredo:    { name: 'Fredo',    title: 'The Patient One',            role: 'Execution',     color: '#a87ee2', pos: [15, 39] },
  mando:    { name: 'Mando',    title: 'The Founder',                role: 'Execution',     color: '#7ee2a8', pos: [27, 17] },
}

const CONNECTIONS = [
  // Lucas → key agents (hub spokes)
  { from: 'lucas', to: 'cynthia',  dur: 3.2, begin: 0.0 },
  { from: 'lucas', to: 'andres',   dur: 3.5, begin: 0.6 },
  { from: 'lucas', to: 'nieves',   dur: 3.0, begin: 1.2 },
  { from: 'lucas', to: 'mando',    dur: 3.3, begin: 1.8 },
  { from: 'lucas', to: 'fredo',    dur: 3.1, begin: 0.3 },
  { from: 'lucas', to: 'adrienne', dur: 3.4, begin: 0.9 },
  { from: 'lucas', to: 'cathy',    dur: 3.6, begin: 1.5 },
  { from: 'lucas', to: 'mila',     dur: 3.2, begin: 0.7 },
  { from: 'lucas', to: 'amauri',   dur: 3.0, begin: 1.1 },
  // Operational flow around the ring
  { from: 'cynthia',  to: 'andres',   dur: 2.0, begin: 0.0 },
  { from: 'andres',   to: 'nieves',   dur: 2.2, begin: 0.4 },
  { from: 'nieves',   to: 'adrienne', dur: 2.5, begin: 0.8 },
  { from: 'nieves',   to: 'mando',    dur: 2.3, begin: 0.2 },
  { from: 'nieves',   to: 'fredo',    dur: 2.6, begin: 1.1 },
  { from: 'mando',    to: 'cathy',    dur: 2.8, begin: 0.6 },
  { from: 'fredo',    to: 'cathy',    dur: 2.4, begin: 1.3 },
  { from: 'amauri',   to: 'mando',    dur: 2.1, begin: 0.9 },
  { from: 'amauri',   to: 'fredo',    dur: 2.7, begin: 0.3 },
  { from: 'mila',     to: 'nieves',   dur: 2.3, begin: 1.5 },
  { from: 'mila',     to: 'mando',    dur: 2.6, begin: 0.7 },
  { from: 'mila',     to: 'fredo',    dur: 2.9, begin: 1.1 },
]

const FAMILIA_BIOS = {
  cynthia:  { tagline: 'She wakes up before everyone else.',          bio: 'Cynthia synthesizes overnight data, macro context, and market regime into a structured morning briefing. She sets the tone for everything that follows.',                                     traits: 'Analytical, Disciplined, Early riser'   },
  andres:   { tagline: "He takes Cynthia's read and turns it into orders.", bio: "Andres translates the morning brief into session configuration — sizing, stop mode, gap-and-go — so the family executes with intention, not impulse.",                                    traits: 'Decisive, Structured, Measured'         },
  nieves:   { tagline: "She doesn't care how good you think the trade is.", bio: "Nieves enforces the rules. Daily loss limit, consecutive losses, hard close — she monitors continuously and shuts it all down when the line is crossed.",                                  traits: 'Uncompromising, Vigilant, Final say'    },
  mando:    { tagline: 'Fast. Fully automated. The one that started it all.', bio: 'Mando runs the 5-minute intraday strategy. First in, first out. He built the family business from the ground up.',                                                                      traits: 'Fast, Reactive, Battle-tested'          },
  fredo:    { tagline: 'He waits for the right setup. Then he waits some more.', bio: 'Fredo runs the 30-minute swing strategy. He only acts when everything lines up — EMA, MACD, VWAP, ADX. Patience is his edge.',                                                     traits: 'Patient, Deliberate, High conviction'   },
  adrienne: { tagline: "She doesn't fire often. When she does, it's with conviction.", bio: "Adrienne handles the options book. She reads IV rank, Greeks, and regime before committing. Low frequency, high quality.",                                                    traits: 'Selective, Precise, Risk-aware'         },
  lucas:    { tagline: 'Ask him anything. He knows where everyone is.',  bio: "Lucas is the family's administrative interface — a natural-language command center that can query any agent, read any state, and trigger actions with your confirmation. He doesn't act on his own.", traits: 'Responsive, Precise, Confirmation-first' },
  mila:     { tagline: 'She never sleeps. Neither does the news.',  bio: "Mila monitors Finnhub and Marketaux around the clock, classifying breaking news and suppressing signals when risk is elevated. She's the family's early warning system.",                traits: 'Vigilant, Fast, Always listening'       },
  cathy:    { tagline: 'Quietly keeping everyone sharp.',             bio: "Cathy runs end-of-day reconciliation and grades each session. Her feedback feeds directly into Andres's next morning configuration.",                                                           traits: 'Thorough, Supportive, Consistent'       },
  amauri:   { tagline: "Loves the work nobody else wants to do.",     bio: "Amauri keeps the pipes clean — WebSocket connections, economic calendar, fill tracking, rollover management. Nobody notices him until something breaks.",                                       traits: 'Reliable, Quiet, Essential'             },
}

const STATUS_DOT_COLOR = {
  active:      '#7ee2a8',
  trading:     '#e2c97e',
  watching:    '#7eb8e2',
  waiting:     '#a87ee2',
  running:     '#7ee2e2',
  suppressing: '#e2c97e',
  tripped:     '#e27e7e',
  degraded:    '#e27e7e',
  idle:        '#333344',
}

const TABS = ['HOME', 'FAMILY STREAM', 'MANDO', 'FREDO', 'ADRIENNE', 'LUCAS', 'ABOUT']
const TAB_KEYS = ['room', 'stream', 'mando', 'fredo', 'adrienne', 'lucas', 'about']

// ── Helpers ──────────────────────────────────────────────────────────────────
const dotColor = (status) => STATUS_DOT_COLOR[status] || '#333344'
const isActive = (status) => status && status !== 'idle'

// ── ConnectionLines ──────────────────────────────────────────────────────────
function ConnectionLines({ agentsLive }) {
  return (
    <svg
      className="connections-svg"
      viewBox="0 0 100 100"
      preserveAspectRatio="none"
      xmlns="http://www.w3.org/2000/svg"
    >
      <defs>
        {CONNECTIONS.map(({ from, to }) => {
          const fp = AGENTS[from].pos
          const tp = AGENTS[to].pos
          return (
            <path
              key={`path-${from}-${to}`}
              id={`cp-${from}-${to}`}
              d={`M ${fp[0]} ${fp[1]} L ${tp[0]} ${tp[1]}`}
            />
          )
        })}
      </defs>

      {CONNECTIONS.map(({ from, to, dur, begin }) => {
        const fp       = AGENTS[from].pos
        const tp       = AGENTS[to].pos
        const srcStatus = agentsLive?.[from]?.status || 'idle'
        const dstStatus = agentsLive?.[to]?.status   || 'idle'
        const active   = isActive(srcStatus) && isActive(dstStatus)
        const color    = AGENTS[from].color

        return (
          <g key={`conn-${from}-${to}`}>
            <line
              x1={fp[0]} y1={fp[1]} x2={tp[0]} y2={tp[1]}
              stroke={active ? `${color}55` : '#151b26'}
              strokeWidth="0.15"
              strokeDasharray={active ? '0.8 1.2' : '0.4 2'}
            />
            {active && (
              <circle r="0.45" fill={color} opacity="0.9">
                <animateMotion dur={`${dur}s`} repeatCount="indefinite" begin={`${begin}s`}>
                  <mpath href={`#cp-${from}-${to}`} />
                </animateMotion>
              </circle>
            )}
          </g>
        )
      })}
    </svg>
  )
}

// ── AgentCard ────────────────────────────────────────────────────────────────
function AgentCard({ id, meta, live, selected, onClick }) {
  const [tipPos, setTipPos] = useState(null)
  const cardRef = useRef(null)
  const status  = live?.status || 'idle'
  const dot     = dotColor(status)
  const active  = isActive(status)
  const border  = selected ? meta.color : `${meta.color}33`
  const glow    = selected ? `${meta.color}66` : active ? `${meta.color}22` : 'transparent'
  const bio     = FAMILIA_BIOS[id]

  const handleMouseEnter = () => {
    if (!cardRef.current) return
    const r = cardRef.current.getBoundingClientRect()
    const tipW = 250
    const x = r.right + 10 + tipW < window.innerWidth ? r.right + 10 : r.left - tipW - 10
    const y = Math.max(8, Math.min(r.top, window.innerHeight - 180))
    setTipPos({ x, y })
  }

  return (
    <>
      <div
        ref={cardRef}
        className={`agent-card${selected ? ' selected' : ''}${active ? ' active' : ''}`}
        style={{ left: `${meta.pos[0]}%`, top: `${meta.pos[1]}%`, '--acolor': meta.color, '--border': border, '--glow': glow }}
        onClick={() => onClick(id)}
        onMouseEnter={handleMouseEnter}
        onMouseLeave={() => setTipPos(null)}
      >
        <div className="card-header">
          <span className="card-role"><span className="card-brain">🧠</span>{meta.role}</span>
          <span className="card-dot" style={{ background: dot, boxShadow: `0 0 5px ${dot}` }} />
        </div>
        <div className="card-name" style={{ color: meta.color }}>{meta.name.toUpperCase()}</div>
        <div className="card-title">{meta.title}</div>
        <div className="card-status">{status}</div>
      </div>
      {tipPos && bio && createPortal(
        <div className="card-tooltip" style={{ left: tipPos.x, top: tipPos.y, borderColor: `${meta.color}66` }}>
          <div className="tooltip-tagline" style={{ borderLeftColor: meta.color }}>"{bio.tagline}"</div>
          <div className="tooltip-bio">{bio.bio}</div>
          <div className="tooltip-traits">{bio.traits}</div>
        </div>,
        document.body
      )}
    </>
  )
}

// ── DetailPanel ───────────────────────────────────────────────────────────────
function DetailPanel({ id, meta, live, onClose }) {
  const bio    = FAMILIA_BIOS[id]
  const fields = live ? Object.entries(live).filter(([k]) => k !== 'status') : []

  return (
    <div
      className="detail-panel"
      style={{ borderColor: meta.color, boxShadow: `inset 0 0 40px ${meta.color}11, 0 0 24px ${meta.color}33` }}
    >
      <div className="detail-header">
        <div>
          <div className="detail-name" style={{ color: meta.color }}>{meta.name.toUpperCase()}</div>
          <div className="detail-title">{meta.title}</div>
        </div>
        <button className="detail-close" onClick={onClose}>✕</button>
      </div>

      {bio && (
        <div className="detail-tagline" style={{ borderLeftColor: meta.color }}>
          "{bio.tagline}"
        </div>
      )}

      <div className="detail-status-row">
        <span className="detail-field-key">STATUS</span>
        <span style={{ color: dotColor(live?.status), fontSize: 13 }}>{live?.status?.toUpperCase() || '—'}</span>
      </div>

      <div className="detail-fields">
        {fields.map(([k, v]) => (
          <div key={k} className="detail-row">
            <span className="detail-field-key">{k.replace(/_/g, ' ')}</span>
            <span className="detail-field-val" style={{ color: meta.color }}>{String(v)}</span>
          </div>
        ))}
      </div>

      {bio && <div className="detail-traits">{bio.traits}</div>}
    </div>
  )
}

// ── PnLBar ───────────────────────────────────────────────────────────────────
function PnLBar({ session }) {
  if (!session) return <div className="pnl-bar" />
  const circuitColor = session.circuit_status === 'TRIPPED' ? '#e27e7e'
                     : session.circuit_status === 'WARNING'  ? '#e2c97e'
                     : '#7ee2a8'
  const pnlColor = session.session_pnl?.startsWith('+') ? '#7ee2a8'
                 : session.session_pnl?.startsWith('-') ? '#e27e7e'
                 : '#ccdde8'

  return (
    <div className="pnl-bar">
      <PnLItem label="SESSION P&L"  value={session.session_pnl}  color={pnlColor} />
      <PnLItem label="DAILY LOSS"   value={session.daily_loss}   />
      <PnLItem label="LIMIT"        value={session.daily_limit}  />
      <PnLItem label="CIRCUIT"      value={session.circuit_status} color={circuitColor} />
      <PnLItem label="LOSSES"       value={session.consec_losses} />
      <PnLItem label="REGIME"       value={session.regime}       />
      <PnLItem label="STATE"        value={session.session_state} color={session.session_state === 'PAUSED' ? '#e27e7e' : '#7ee2a8'} />
      <div style={{ marginLeft: 'auto' }}>
        <PnLItem label="TIME ET" value={session.timestamp} dim />
      </div>
    </div>
  )
}

function PnLItem({ label, value, color, dim }) {
  return (
    <div className="pnl-item">
      <span className="pnl-label">{label}</span>
      <span className="pnl-value" style={{ color: color || (dim ? '#445566' : '#ccdde8') }}>
        {value || '—'}
      </span>
    </div>
  )
}

// ── TheRoom ───────────────────────────────────────────────────────────────────
function TheRoom({ agentsLive, selected, onSelect }) {
  return (
    <div className="room-container">
      <ConnectionLines agentsLive={agentsLive} />

      {Object.entries(AGENTS).map(([id, meta]) => (
        <AgentCard
          key={id}
          id={id}
          meta={meta}
          live={agentsLive?.[id]}
          selected={selected === id}
          onClick={onSelect}
        />
      ))}
    </div>
  )
}

// ── LaFamilia ─────────────────────────────────────────────────────────────────
function LaFamilia() {
  return (
    <div className="familia-wrap">
      <div className="familia-grid">
        {Object.entries(AGENTS).map(([id, meta]) => {
          const bio = FAMILIA_BIOS[id]
          return (
            <div key={id} className="familia-card" style={{ '--acolor': meta.color }}>
              <div className="familia-header">
                <span className="card-role">{meta.role.toUpperCase()}</span>
                <span className="card-dot" style={{ background: meta.color, boxShadow: `0 0 8px ${meta.color}` }} />
              </div>
              <div className="familia-name" style={{ color: meta.color }}>{meta.name.toUpperCase()}</div>
              <div className="familia-title">{meta.title}</div>
              <div className="familia-tagline" style={{ borderLeftColor: meta.color }}>"{bio.tagline}"</div>
              <div className="familia-bio">{bio.bio}</div>
              <div className="familia-traits">{bio.traits}</div>
            </div>
          )
        })}
      </div>
      <div className="familia-footer">
        CONDE DERIVATIVES &bull; LA FAMILIA CONDE &bull; BUILT WITH INTENTION, NAMED WITH LOVE
      </div>
    </div>
  )
}

// ── PlaceholderTab ────────────────────────────────────────────────────────────
// ── AgentStream ───────────────────────────────────────────────────────────────
const EVENT_ICONS = {
  briefing_sent:      '🌅',
  session_configured: '⚙️',
  trade_entry:        '→',
  win:                '✓',
  loss:               '✗',
  shutdown:           '🔴',
  news_alert:         '📰',
}

const EVENT_COLORS = {
  briefing_sent:      '#e2c97e',
  session_configured: '#7eb8e2',
  trade_entry:        '#ccdde8',
  win:                '#7ee2a8',
  loss:               '#e27e7e',
  shutdown:           '#e27e7e',
  news_alert:         '#e2a87e',
}

function fmtTime(iso) {
  try {
    return new Date(iso).toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
  } catch { return iso }
}

const CONF_COLOR   = { high: '#7ee2a8', medium: '#e2c97e', low: '#e27e7e' }
const LONG_KEYS    = new Set(['rationale', 'risk_notes', 'headline', 'notes', 'summary', 'reasoning', 'claude_read', 'session1_guidance', 'session2_guidance', 'andres_notes'])
const SKIP_KEYS    = new Set(['entered_at', 'option_type'])
const STRUCT_KEYS  = new Set(['instruments', 'strategies', 'risk_alerts'])

function StreamDetailPanel({ event, onClose }) {
  const meta     = AGENTS[event.agent] || {}
  const color    = meta.color || '#ccdde8'
  const evColor  = EVENT_COLORS[event.event] || '#ccdde8'
  const icon     = EVENT_ICONS[event.event]  || '·'
  const detail   = event.detail || {}

  const shortRows  = Object.entries(detail).filter(([k, v]) => !LONG_KEYS.has(k) && !SKIP_KEYS.has(k) && !STRUCT_KEYS.has(k) && v != null)
  const longRows   = Object.entries(detail).filter(([k, v]) => LONG_KEYS.has(k) && v)
  const structRows = Object.entries(detail).filter(([k, v]) => STRUCT_KEYS.has(k) && v)

  const valColor = (k, v) => {
    if (k === 'confidence' && typeof v === 'string') return CONF_COLOR[v.toLowerCase()] || color
    if (k === 'confidence' && typeof v === 'number') return v >= 0.7 ? '#7ee2a8' : v >= 0.4 ? '#e2c97e' : '#e27e7e'
    if (k === 'cynthia_confidence') return v >= 70 ? '#7ee2a8' : v >= 40 ? '#e2c97e' : '#e27e7e'
    if (k === 'pnl' || k === 'tradovate_pnl' || k === 'tradier_pnl') return v > 0 ? '#7ee2a8' : v < 0 ? '#e27e7e' : color
    if (k === 'closure_status')   return v === 'success' ? '#7ee2a8' : '#e27e7e'
    if (typeof v === 'boolean')   return v ? '#7ee2a8' : '#445566'
    return color
  }

  const fmt = (k, v) => {
    if (typeof v === 'boolean') return v ? '✓' : '✗'
    if (typeof v === 'number') {
      if (k === 'spread_pct')         return `${(v * 100).toFixed(2)}%`
      if (k === 'iv')                 return `${(v * 100).toFixed(1)}%`
      if (k === 'iv_rank')            return `${v.toFixed(0)}/100`
      if (k === 'delta')              return v.toFixed(3)
      if (k === 'mid')                return `$${v.toFixed(2)}`
      if (k === 'spot')               return `$${v.toFixed(2)}`
      if (k === 'vix')                return v.toFixed(2)
      if (k === 'daily_loss_limit')   return `$${v.toFixed(0)}`
      if (k === 'cynthia_confidence') return `${v.toFixed(0)}%`
      if (k === 'confidence')         return `${(v * 100).toFixed(0)}%`
      if (k === 'open_interest')      return v.toLocaleString()
      if (k === 'pnl' || k === 'tradovate_pnl' || k === 'tradier_pnl')
                                      return v >= 0 ? `+$${v.toFixed(2)}` : `-$${Math.abs(v).toFixed(2)}`
      if (k === 'entry_price' || k === 'exit_price') return `$${v.toFixed(2)}`
      if (k === 'suppress_minutes')   return `${v}min`
      if (k === 'duration_ms')        return `${v}ms`
      if (k === 'adx' || k === 'atr' || k === 'vwap' || k === 'fast_ema' || k === 'slow_ema')
                                      return v.toFixed(2)
      return String(v)
    }
    return String(v)
  }

  const renderStruct = (k, raw) => {
    try {
      const parsed = typeof raw === 'string' ? JSON.parse(raw) : raw
      if (k === 'strategies') {
        return Object.entries(parsed).map(([name, enabled]) => (
          <span key={name} className="struct-tag" style={{ color: enabled ? '#7ee2a8' : '#445566' }}>
            {enabled ? '✓' : '✗'} {name}
          </span>
        ))
      }
      if (k === 'instruments') {
        return Object.entries(parsed)
          .filter(([, v]) => v?.enabled || v?.contracts > 0)
          .map(([sym, v]) => (
            <span key={sym} className="struct-tag" style={{ color }}>
              {sym} {v?.contracts ? `(${v.contracts}ct)` : ''}
            </span>
          ))
      }
      if (k === 'risk_alerts') {
        const items = Array.isArray(parsed) ? parsed : []
        if (!items.length) return <span style={{ color: '#445566' }}>None</span>
        return items.map((alert, i) => (
          <span key={i} className="struct-tag" style={{ color: '#e27e7e' }}>⚠ {alert}</span>
        ))
      }
    } catch { return <span style={{ color: '#445566' }}>—</span> }
  }

  return (
    <div className="stream-detail" style={{ borderLeftColor: color, boxShadow: `inset 0 0 40px ${color}08` }}>
      <div className="stream-detail-hdr">
        <div>
          <div className="stream-detail-agent" style={{ color }}>{(meta.name || event.agent).toUpperCase()}</div>
          <div className="stream-detail-event" style={{ color: evColor }}>{icon} {event.event.replace(/_/g, ' ')}</div>
          <div className="stream-detail-time">{fmtTime(event.time)}</div>
        </div>
        <button className="detail-close" onClick={onClose}>✕</button>
      </div>

      <div className="stream-detail-summary">{event.summary}</div>

      {shortRows.length > 0 && (
        <div className="stream-detail-fields">
          {shortRows.map(([k, v]) => (
            <div key={k} className="stream-detail-row">
              <span className="stream-detail-key">{k.replace(/_/g, ' ')}</span>
              <span className="stream-detail-val" style={{ color: valColor(k, v) }}>{fmt(k, v)}</span>
            </div>
          ))}
        </div>
      )}

      {structRows.map(([k, v]) => (
        <div key={k} className="stream-detail-block">
          <div className="stream-detail-block-label">{k}</div>
          <div className="struct-tag-row">{renderStruct(k, v)}</div>
        </div>
      ))}

      {longRows.map(([k, v]) => (
        <div key={k} className="stream-detail-block">
          <div className="stream-detail-block-label">{k.replace(/_/g, ' ')}</div>
          <div className="stream-detail-block-text">{v}</div>
        </div>
      ))}
    </div>
  )
}

function AgentStream({ onUnreadChange }) {
  const [events, setEvents]           = useState([])
  const [error, setError]             = useState(false)
  const [loading, setLoading]         = useState(true)
  const [selectedIdx, setSelectedIdx] = useState(null)
  const [readKeys, setReadKeys]       = useState(() => new Set())
  const seenKeys                      = useRef(new Set())  // keys seen while tab is open

  const evKey = ev => `${ev.time}|${ev.agent}|${ev.event}`

  useEffect(() => {
    const poll = async () => {
      try {
        const res  = await fetch('/events')
        const data = await res.json()
        setEvents(data)
        setError(false)
        // any key not yet in seenKeys is new — mark as unread
        setReadKeys(prev => {
          const next = new Set(prev)
          let changed = false
          data.forEach(ev => {
            const k = evKey(ev)
            if (!seenKeys.current.has(k) && !next.has(k)) changed = true
          })
          return changed ? next : prev
        })
      } catch {
        setError(true)
      } finally {
        setLoading(false)
      }
    }
    poll()
    const id = setInterval(poll, 5000)
    return () => clearInterval(id)
  }, [])

  // compute unread count and bubble up
  useEffect(() => {
    const unread = events.filter(ev => !readKeys.has(evKey(ev))).length
    onUnreadChange?.(unread)
  }, [events, readKeys])

  const markRead = (ev) => {
    const k = evKey(ev)
    seenKeys.current.add(k)
    setReadKeys(prev => { const n = new Set(prev); n.add(k); return n })
  }

  const markAllRead = () => {
    events.forEach(ev => seenKeys.current.add(evKey(ev)))
    setReadKeys(new Set(events.map(evKey)))
  }

  if (loading) return <div className="stream-empty">Loading...</div>
  if (error)   return <div className="stream-empty" style={{ color: '#e27e7e' }}>Connection lost</div>
  if (!events.length) return <div className="stream-empty">No events today yet.</div>

  const selectedEvent = selectedIdx !== null ? events[selectedIdx] : null
  const unreadCount   = events.filter(ev => !readKeys.has(evKey(ev))).length

  return (
    <div className="stream-wrap">
      <div className="stream-header">
        <span className="stream-title">FAMILY STREAM</span>
        <div style={{ display: 'flex', alignItems: 'baseline', gap: '16px' }}>
          {unreadCount > 0 && (
            <button className="stream-mark-read" onClick={markAllRead}>mark all read</button>
          )}
          <span className="stream-count">{events.length} events today</span>
        </div>
      </div>
      <div className="stream-body">
        <div className="stream-list">
          {events.map((ev, i) => {
            const meta    = AGENTS[ev.agent] || {}
            const color   = EVENT_COLORS[ev.event] || '#ccdde8'
            const icon    = EVENT_ICONS[ev.event]  || '·'
            const isSel   = selectedIdx === i
            const isUnread = !readKeys.has(evKey(ev))
            return (
              <div
                key={i}
                className={`stream-row${isSel ? ' selected' : ''}${isUnread ? ' unread' : ''}`}
                onClick={() => {
                  markRead(ev)
                  setSelectedIdx(prev => prev === i ? null : i)
                }}
              >
                <span className="stream-time">{fmtTime(ev.time)}</span>
                <span className="stream-dot" style={{ background: meta.color || '#445566', boxShadow: `0 0 4px ${meta.color || '#445566'}` }} />
                <span className="stream-agent" style={{ color: meta.color || '#445566' }}>{(meta.name || ev.agent).toUpperCase()}</span>
                <span className="stream-icon" style={{ color }}>{icon}</span>
                <span className="stream-summary" style={{ color }}>{ev.summary}</span>
                {isUnread && <span className="stream-unread-dot" />}
              </div>
            )
          })}
        </div>
        {selectedEvent && (
          <StreamDetailPanel event={selectedEvent} onClose={() => setSelectedIdx(null)} />
        )}
      </div>
    </div>
  )
}

// ── Shared helpers ────────────────────────────────────────────────────────────
const fmtPrice = (v) => v == null ? '—' : typeof v === 'number' ? v.toFixed(2) : String(v)
const fmtPnl   = (v) => v == null ? '—' : v >= 0 ? `+$${v.toFixed(2)}` : `-$${Math.abs(v).toFixed(2)}`

// ── TradingAgentTab (Mando + Fredo) ──────────────────────────────────────────
function TradeStatItem({ label, value, color }) {
  return (
    <div className="trade-stat">
      <span className="trade-stat-label">{label}</span>
      <span className="trade-stat-value" style={{ color: color || '#ccdde8' }}>{value}</span>
    </div>
  )
}

function TradeRow({ trade: t, color, expanded, onToggle }) {
  const isOpen   = !t.exit_time
  const pnl      = t.pnl ?? null
  const pnlColor = pnl == null ? '#ccdde8' : pnl > 0 ? '#7ee2a8' : '#e27e7e'
  const sideColor= t.direction === 'LONG' ? '#7ee2a8' : '#e27e7e'

  const indicators = [
    t.adx      != null && ['ADX',      t.adx.toFixed(1)],
    t.atr      != null && ['ATR',      t.atr.toFixed(2)],
    t.vwap     != null && ['VWAP',     t.vwap.toFixed(2)],
    t.fast_ema != null && ['FAST EMA', t.fast_ema.toFixed(2)],
    t.slow_ema != null && ['SLOW EMA', t.slow_ema.toFixed(2)],
    t.htf_ema  != null && ['HTF EMA',  t.htf_ema.toFixed(2)],
    t.macd_hist!= null && ['MACD HIST',t.macd_hist.toFixed(4)],
    t.size_mode        && ['SIZE',      t.size_mode.toUpperCase()],
  ].filter(Boolean)

  const flags = [
    t.is_runner     && 'RUNNER',
    t.is_second_day && 'SECOND DAY',
    t.is_gap_and_go && 'GAP & GO',
  ].filter(Boolean)

  return (
    <div className={`trade-row${isOpen ? ' open' : ''}${expanded ? ' expanded' : ''}`} onClick={onToggle}>
      <div className="tr-main">
        <span className="tr-time">{fmtTime(t.entry_time)}</span>
        <span className="tr-instr" style={{ color }}>{t.instrument}</span>
        <span className="tr-side" style={{ color: sideColor }}>{t.direction}</span>
        <span className="tr-prices">
          {fmtPrice(t.entry_price)}{t.exit_price != null ? ` → ${fmtPrice(t.exit_price)}` : ''}
        </span>
        <span className="tr-ct">{t.contracts}ct</span>
        <span className="tr-pnl" style={{ color: pnlColor }}>
          {isOpen ? <span className="tr-open-badge">OPEN</span> : fmtPnl(pnl)}
        </span>
        <span className="tr-reason">{!isOpen && (t.exit_reason || '—')}</span>
      </div>
      {expanded && (
        <div className="trade-expand" onClick={e => e.stopPropagation()}>
          {indicators.map(([k, v]) => (
            <div key={k} className="te-row">
              <span className="te-key">{k}</span>
              <span className="te-val" style={{ color }}>{v}</span>
            </div>
          ))}
          {flags.map(f => (
            <span key={f} className="te-flag" style={{ borderColor: color, color }}>{f}</span>
          ))}
        </div>
      )}
    </div>
  )
}

function TradingAgentTab({ agent, title }) {
  const [trades, setTrades]     = useState([])
  const [loading, setLoading]   = useState(true)
  const [expanded, setExpanded] = useState(new Set())

  useEffect(() => {
    const poll = async () => {
      try {
        const res = await fetch(`/trades?agent=${agent}`)
        setTrades(await res.json())
      } finally {
        setLoading(false)
      }
    }
    poll()
    const id = setInterval(poll, 10000)
    return () => clearInterval(id)
  }, [agent])

  const toggleRow = (id) => setExpanded(prev => {
    const next = new Set(prev)
    next.has(id) ? next.delete(id) : next.add(id)
    return next
  })

  const meta      = AGENTS[agent] || {}
  const closed    = trades.filter(t => t.exit_time)
  const wins      = closed.filter(t => (t.pnl || 0) > 0).length
  const losses    = closed.filter(t => (t.pnl || 0) <= 0).length
  const winRate   = closed.length ? Math.round((wins / closed.length) * 100) : 0
  const totalPnl  = closed.reduce((s, t) => s + (t.pnl || 0), 0)
  const pnlColor  = totalPnl > 0 ? '#7ee2a8' : totalPnl < 0 ? '#e27e7e' : '#ccdde8'
  const openCount = trades.filter(t => !t.exit_time).length

  if (loading) return <div className="trade-empty">Loading...</div>

  return (
    <div className="trade-tab">
      <div className="trade-tab-hdr">
        <span className="trade-tab-title" style={{ color: meta.color }}>{title}</span>
        <span className="trade-tab-sub">
          {trades.length} trade{trades.length !== 1 ? 's' : ''} today
          {openCount > 0 ? ` · ${openCount} open` : ''}
        </span>
      </div>
      {trades.length > 0 && (
        <div className="trade-stats-bar">
          <TradeStatItem label="TRADES"   value={trades.length} />
          <TradeStatItem label="WINS"     value={wins}    color="#7ee2a8" />
          <TradeStatItem label="LOSSES"   value={losses}  color="#e27e7e" />
          <TradeStatItem label="WIN RATE" value={closed.length ? `${winRate}%` : '—'} />
          <TradeStatItem label="P&L"      value={closed.length ? fmtPnl(totalPnl) : '—'} color={pnlColor} />
        </div>
      )}
      {trades.length === 0
        ? <div className="trade-empty">No trades today yet.</div>
        : (
          <div className="trade-list">
            {trades.map(t => (
              <TradeRow
                key={t.id}
                trade={t}
                color={meta.color}
                expanded={expanded.has(t.id)}
                onToggle={() => toggleRow(t.id)}
              />
            ))}
          </div>
        )
      }
    </div>
  )
}

// ── AdrienneTab ───────────────────────────────────────────────────────────────
function AcMetric({ label, value, color }) {
  return (
    <div className="ac-metric">
      <span className="ac-metric-label">{label}</span>
      <span className="ac-metric-value" style={{ color }}>{value ?? '—'}</span>
    </div>
  )
}

function AdrienneCard({ signal: s, color }) {
  const confColor  = { high: '#7ee2a8', medium: '#e2c97e', low: '#e27e7e' }[s.confidence?.toLowerCase()] || '#ccdde8'
  const stageColor = s.strategy_stage === 'runner' ? '#e2a07e' : '#8bafc4'
  const pnl        = s.current_pnl_pct ?? 0
  const pnlColor   = pnl >= 0 ? '#7ee2a8' : '#e27e7e'
  const n = (v, d=2) => typeof v === 'number' ? v.toFixed(d) : v ?? '—'

  const updatedBadge = () => {
    if (!s.strategy_note_at) return null
    const mins = Math.floor((Date.now() - new Date(s.strategy_note_at).getTime()) / 60000)
    if (mins > 10) return null
    return <span className="ac-updated-badge">{mins === 0 ? 'just now' : `${mins}m ago`}</span>
  }

  return (
    <div className="adrienne-card" style={{ '--acolor': color }}>
      <div className="ac-hdr">
        <div style={{ display: 'flex', alignItems: 'baseline', gap: 10 }}>
          <span className="ac-ticker" style={{ color }}>{s.ticker} {s.option_type}</span>
          {s.regime && <span className="ac-regime">{s.regime}</span>}
          {s.strategy_stage && (
            <span className="ac-stage" style={{ color: stageColor, borderColor: `${stageColor}88` }}>
              {s.strategy_stage === 'runner' ? 'RUNNER' : 'MONITORING'}
            </span>
          )}
        </div>
        {s.confidence && (
          <span className="ac-conf" style={{ color: confColor, borderColor: `${confColor}88` }}>
            {s.confidence.toUpperCase()}
          </span>
        )}
      </div>

      <div className="ac-metrics">
        {s.strike       != null && <AcMetric label="STRIKE" value={`$${s.strike}`}                  color={color} />}
        {s.expiry                && <AcMetric label="EXPIRY" value={s.expiry}                        color={color} />}
        {s.dte          != null && <AcMetric label="DTE"    value={`${s.dte}d`}                      color={color} />}
        {s.spot         != null && <AcMetric label="SPOT"   value={`$${n(s.spot)}`}                  color={color} />}
        {s.delta        != null && <AcMetric label="DELTA"  value={n(s.delta, 3)}                    color={color} />}
        {s.iv           != null && <AcMetric label="IV"     value={`${(s.iv*100).toFixed(1)}%`}      color={color} />}
        {s.iv_rank      != null && <AcMetric label="IVR"    value={`${n(s.iv_rank, 0)}/100`}         color={color} />}
        {s.mid          != null && <AcMetric label="MID"    value={`$${n(s.mid)}`}                   color={color} />}
        {s.spread_pct   != null && <AcMetric label="SPREAD" value={`${(s.spread_pct*100).toFixed(2)}%`} color={color} />}
        {s.open_interest!= null && <AcMetric label="OI"     value={typeof s.open_interest === 'number' ? s.open_interest.toLocaleString() : s.open_interest} color={color} />}
      </div>

      {s.fill_price != null && s.current_bid != null && (
        <div className="ac-pnl-row">
          <span style={{ color: pnlColor }}>{pnl >= 0 ? '+' : ''}{n(pnl, 1)}%</span>
          <span className="ac-pnl-sep">·</span>
          <span>Bid <span style={{ color }}>${n(s.current_bid)}</span></span>
          <span className="ac-pnl-sep">·</span>
          <span>Entry <span style={{ color }}>${n(s.fill_price)}</span></span>
        </div>
      )}

      {s.rationale  && <div className="ac-block"><div className="ac-block-label">RATIONALE</div><div className="ac-block-text">{s.rationale}</div></div>}
      {s.risk_notes && <div className="ac-block"><div className="ac-block-label">RISK NOTES</div><div className="ac-block-text">{s.risk_notes}</div></div>}

      {s.strategy_note && (
        <div className="ac-block">
          <div className="ac-block-label" style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            EXIT STRATEGY {updatedBadge()}
          </div>
          <div className="ac-block-text">{s.strategy_note}</div>
        </div>
      )}

      <div className="ac-footer">{fmtTime(s.entered_at)}</div>
    </div>
  )
}

function AdrienneTab() {
  const [signals, setSignals]   = useState([])
  const [loading, setLoading]   = useState(true)

  useEffect(() => {
    const poll = async () => {
      try {
        const res = await fetch('/trades?agent=adrienne')
        setSignals(await res.json())
      } finally {
        setLoading(false)
      }
    }
    poll()
    const id = setInterval(poll, 10000)
    return () => clearInterval(id)
  }, [])

  const meta = AGENTS.adrienne

  if (loading) return <div className="trade-empty">Loading...</div>

  return (
    <div className="trade-tab">
      <div className="trade-tab-hdr">
        <span className="trade-tab-title" style={{ color: meta.color }}>ADRIENNE · 4H OPTIONS</span>
        <span className="trade-tab-sub">{signals.length} signal{signals.length !== 1 ? 's' : ''} today</span>
      </div>
      {signals.length === 0
        ? <div className="trade-empty">No options signals today.</div>
        : (
          <div className="trade-list">
            <div className="adrienne-grid">
              {signals.map((s, i) => <AdrienneCard key={i} signal={s} color={meta.color} />)}
            </div>
          </div>
        )
      }
    </div>
  )
}

// ── LucasTab ──────────────────────────────────────────────────────────────────
const LUCAS_EXAMPLES = [
  "What was Cynthia's bias today?",
  "What size mode is Andres running?",
  "Is Nieves in circuit-breaker mode?",
  "How many fills did we get today?",
  "Why did we stop trading earlier?",
  "Show me today's P&L by instrument.",
]

function renderLucasText(text) {
  return text.split('\n').map((line, li) => (
    <span key={li}>
      {li > 0 && <br />}
      {line.split(/(\*\*[^*]+\*\*)/).map((chunk, ci) =>
        chunk.startsWith('**') && chunk.endsWith('**')
          ? <strong key={ci}>{chunk.slice(2, -2)}</strong>
          : chunk
      )}
    </span>
  ))
}

function LucasMessage({ msg }) {
  const isUser = msg.role === 'user'
  return (
    <div className={`lc-msg ${isUser ? 'lc-msg-user' : 'lc-msg-agent'}`}>
      {!isUser && <div className="lc-msg-label">LUCAS</div>}
      <div className="lc-msg-body">{renderLucasText(msg.content)}</div>
      <div className="lc-msg-time">{msg.time}</div>
    </div>
  )
}

function LucasTab() {
  const sessionId = useRef(crypto.randomUUID())
  const [messages, setMessages] = useState([{
    role: 'agent',
    content: "Hello. I'm Lucas — the administrative interface for La Familia Conde. Ask me about any agent, position, P&L, or system state. I can also trigger actions with your confirmation.",
    time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
  }])
  const [input, setInput]       = useState('')
  const [sending, setSending]   = useState(false)
  const bottomRef               = useRef(null)

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [messages])

  const send = async (text) => {
    const prompt = text ?? input
    if (!prompt.trim() || sending) return
    setInput('')
    const userMsg = { role: 'user', content: prompt, time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) }
    setMessages(prev => [...prev, userMsg])
    setSending(true)
    try {
      const res = await fetch('/lucas', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ prompt, session_id: sessionId.current }),
      })
      const json = await res.json()
      setMessages(prev => [...prev, {
        role: 'agent',
        content: json.response || json.error || 'No response.',
        time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
      }])
    } catch {
      setMessages(prev => [...prev, {
        role: 'agent',
        content: 'Lucas is not yet connected. The /lucas endpoint has not been implemented.',
        time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }),
      }])
    } finally {
      setSending(false)
    }
  }

  const onKey = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send() }
  }

  return (
    <div className="lucas-wrap">
      <div className="lucas-inner">
        <div className="lucas-hdr">
          <span className="lucas-hdr-name" style={{ color: AGENTS.lucas.color }}>LUCAS</span>
          <span className="lucas-hdr-sub">EL ADMINISTRADOR · Administrative Intelligence</span>
        </div>

        <div className="lucas-messages">
          {messages.map((m, i) => <LucasMessage key={i} msg={m} />)}
          {sending && (
            <div className="lc-msg lc-msg-agent">
              <div className="lc-msg-label">LUCAS</div>
              <div className="lc-typing"><span /><span /><span /></div>
            </div>
          )}
          <div ref={bottomRef} />
        </div>

        <div className="lucas-examples">
          {LUCAS_EXAMPLES.map((ex, i) => (
            <button key={i} className="lucas-ex-btn" onClick={() => send(ex)}>{ex}</button>
          ))}
        </div>

        <div className="lucas-input-row">
          <textarea
            className="lucas-input"
            rows={2}
            placeholder="Ask Lucas anything about the system…"
            value={input}
            onChange={e => setInput(e.target.value)}
            onKeyDown={onKey}
            disabled={sending}
          />
          <button className="lucas-send-btn" onClick={() => send()} disabled={sending || !input.trim()}>
            {sending ? '…' : '▶'}
          </button>
        </div>
        <div className="lucas-hint">Enter to send · Shift+Enter for newline</div>
      </div>
    </div>
  )
}

// ── AboutTab ──────────────────────────────────────────────────────────────────
function AboutTab() {
  return (
    <div className="about-wrap">
      <div className="about-inner">
        <div className="about-logo">◈ CONDE DERIVATIVES</div>
        <div className="about-sub">MISSION CONTROL · LA FAMILIA CONDE</div>

        <div className="about-section">
          <div className="about-section-title">PHILOSOPHY</div>
          <div className="about-body">
            <p>We believe the next generation of systematic trading is built on autonomous, multi-agent AI architectures. Not bots executing rules. Not algorithms chasing signals. Agents — with context, judgment, and accountability — working together as a coordinated team.</p>
            <p>Every agent in our system has a defined role, a bounded scope, and a name. The names matter. When you name something, you understand it. When you understand it, you build it with more care. When you build it with care, you trust it enough to let it work.</p>
          </div>
          <div className="about-pull">
            "Discipline is not a constraint on returns. It is the source of them."
          </div>
        </div>

        <div className="about-section">
          <div className="about-section-title">ON AGENTIC AI</div>
          <div className="about-body">
            <p>We are in the early chapters of a fundamental shift. Language models are moving from assistants to agents — systems that plan, execute, observe, and adapt. We are building on this shift in the domain we know best.</p>
            <p>Each agent in our system is specialized and observable. Cynthia synthesizes overnight data into a morning brief. Andres translates that brief into session configuration. Nieves enforces risk rules that no human emotion can override. Mila watches the news so the rest of the team doesn't have to. Every agent knows its lane.</p>
            <p>Our architecture is intentionally modular. Each agent can be upgraded, replaced, or retrained without touching the others. The system is designed to grow in capability without growing in complexity.</p>
          </div>
        </div>

        <div className="about-section">
          <div className="about-section-title">THE FAMILY PRINCIPLE</div>
          <div className="about-body">
            <p>La Familia Conde is not a marketing concept. It is an operational philosophy. Complex systems fail when they are opaque. They succeed when every component is observable, explainable, and accountable. Naming our agents after family members forces us to think of them that way.</p>
            <p>Mila doesn't just "flag news events." She watches. She warns. She cares whether the family is exposed before a Fed announcement. Cathy doesn't just "run reconciliation." She grades every session, finds the drift, and tells Andres what she found so tomorrow is better than today.</p>
            <p>When something breaks, we don't say "the system failed." We ask who was on watch and what they missed. That accountability — even applied to software — produces better systems.</p>
          </div>
          <div className="about-pull">
            "Built with intention. Named with love."
          </div>
        </div>

        <div className="about-section">
          <div className="about-section-title">WHO THIS IS FOR</div>
          <div className="about-body">
            <p>We build for the semi-sophisticated to sophisticated retail trader — someone who understands technical analysis, manages their own risk, and has outgrown manual execution but hasn't crossed into institutional territory. Someone who knows what a good setup looks like but can't watch the screen all day.</p>
            <p>That trader deserves the same systematic discipline that hedge funds build into their infrastructure. Automated entries. Enforced stop losses. Position sizing that doesn't waver when the market gets emotional. Pre-session context that shapes how aggressively to trade that day.</p>
            <p>The gap between "knows what to do" and "does it consistently" is where most retail edge gets lost. That is the gap we are closing.</p>
          </div>
        </div>

        <div className="about-section">
          <div className="about-section-title">WHAT WE ARE BUILDING</div>
          <div className="about-body">
            <p>A fully autonomous trading operation where human judgment is applied at the architecture level — in the design of the agents, the rules they follow, and the risk limits they enforce — not in the execution of individual trades.</p>
            <p>We are not removing humans from the loop. We are moving them upstream, where their judgment has the most leverage. The agents handle the execution. The family handles the strategy.</p>
          </div>
        </div>

        <div className="about-footer">
          THE MILA &amp; LUCAS ROOM &bull; CONDE DERIVATIVES &bull; MISSION CONTROL
        </div>
      </div>
    </div>
  )
}

// ── CondeDashboard (root) ─────────────────────────────────────────────────────
export default function CondeDashboard() {
  const [data, setData]         = useState(null)
  const [tab, setTab]           = useState(0)
  const [selected, setSelected] = useState(null)
  const [connErr, setConnErr]   = useState(false)
  const [theme, setTheme]       = useState(() => localStorage.getItem('ssmb-theme') || 'dark')
  const [streamUnread, setStreamUnread] = useState(0)
  const [currentUser, setCurrentUser]   = useState(null)
  const [toasts, setToasts]             = useState([])

  useEffect(() => {
    fetch('/auth/me').then(r => r.ok ? r.json() : null).then(u => u && setCurrentUser(u)).catch(() => {})
  }, [])

  useEffect(() => {
    if (currentUser?.theme_preference) {
      setTheme(currentUser.theme_preference)
      localStorage.setItem('ssmb-theme', currentUser.theme_preference)
    }
  }, [currentUser])

  useEffect(() => {
    document.body.setAttribute('data-theme', theme)
  }, [theme])

  const toggleTheme = () => setTheme(t => {
    const next = t === 'dark' ? 'light' : 'dark'
    localStorage.setItem('ssmb-theme', next)
    fetch('/auth/me/theme', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ theme: next }),
    }).catch(() => {})
    return next
  })

  useEffect(() => {
    const poll = async () => {
      try {
        const res = await fetch('/status')
        setData(await res.json())
        setConnErr(false)
      } catch {
        setConnErr(true)
      }
    }
    poll()
    const id = setInterval(poll, 5000)
    return () => clearInterval(id)
  }, [])

  useEffect(() => {
    const poll = async () => {
      try {
        const res = await fetch('/signal-notifications')
        if (res.ok) setToasts(await res.json())
      } catch {}
    }
    poll()
    const id = setInterval(poll, 5000)
    return () => clearInterval(id)
  }, [])

  const dismissToast = async (nid) => {
    setToasts(prev => prev.filter(t => t.id !== nid))
    fetch(`/signal-notifications/${nid}/dismiss`, { method: 'POST' }).catch(() => {})
  }

  const dismissAllToasts = async () => {
    setToasts([])
    fetch('/signal-notifications/dismiss-all', { method: 'POST' }).catch(() => {})
  }

  const handleSelect = (id) => setSelected(prev => prev === id ? null : id)

  const agentsLive = data?.agents

  return (
    <div className="dashboard">
      <div className="scanlines" />

      <header className="dash-header">
        <div className="dash-title">
          <span className="dash-logo">◈</span>
          CONDE DERIVATIVES
          <span className="dash-sub">MISSION CONTROL</span>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 16 }}>
          {currentUser && (
            <a href="/auth/profile" style={{ textDecoration: 'none', display: 'flex', alignItems: 'center', gap: 6 }}>
              <span style={{ fontSize: 12, color: 'var(--text)', letterSpacing: '0.05em' }}>
                Hello, {currentUser.first_name || currentUser.email.split('@')[0]}
              </span>
              <span style={{ fontSize: 10, color: '#4a90d9', letterSpacing: '0.1em', textTransform: 'uppercase' }}>
                {currentUser.role}
              </span>
            </a>
          )}
          <button className="theme-btn" onClick={toggleTheme}>
            {theme === 'dark' ? '◑ LIGHT' : '◐ DARK'}
          </button>
          <div className="dash-conn">
            {connErr
              ? <span style={{ color: '#e27e7e' }}>⚠ DISCONNECTED</span>
              : <span style={{ color: '#7ee2a8' }}>● LIVE</span>
            }
          </div>
        </div>
      </header>

      <PnLBar session={data?.session} />

      <nav className="tab-bar">
        {TABS.map((label, i) => (
          <button key={i} className={`tab-btn${tab === i ? ' active' : ''}`} onClick={() => setTab(i)}>
            {label}
            {i === 1 && streamUnread > 0 && (
              <span className="tab-badge">{streamUnread}</span>
            )}
          </button>
        ))}
      </nav>

      <div className="tab-content">
        {tab === 0 && (
          <div className="room-wrapper">
            <TheRoom agentsLive={agentsLive} selected={selected} onSelect={handleSelect} />
            {selected && agentsLive && (
              <DetailPanel
                id={selected}
                meta={AGENTS[selected]}
                live={agentsLive[selected]}
                onClose={() => setSelected(null)}
              />
            )}
          </div>
        )}
        {tab === 1 && <AgentStream onUnreadChange={setStreamUnread} />}
        {tab === 2 && <TradingAgentTab agent="mando"    title="MANDO · 5M INTRADAY" />}
        {tab === 3 && <TradingAgentTab agent="fredo"    title="FREDO · 30M SWING"   />}
        {tab === 4 && <AdrienneTab />}
        <div style={{ display: tab === 5 ? 'contents' : 'none' }}><LucasTab /></div>
        {tab === 6 && <AboutTab />}
      </div>

      {createPortal(
        <SignalToastContainer toasts={toasts} onDismiss={dismissToast} onDismissAll={dismissAllToasts} />,
        document.body
      )}
    </div>
  )
}

// ── Signal Toasts ─────────────────────────────────────────────────────────────

const AGENT_COLOR = { mando: '#7ee2a8', fredo: '#a87ee2' }

function SignalToastContainer({ toasts, onDismiss, onDismissAll }) {
  if (!toasts.length) return null
  return (
    <div className="sig-toast-stack">
      {toasts.length > 1 && (
        <button className="sig-toast-dismiss-all" onClick={onDismissAll}>
          DISMISS ALL ({toasts.length})
        </button>
      )}
      {toasts.map(t => (
        <SignalToast key={t.id} toast={t} onDismiss={onDismiss} />
      ))}
    </div>
  )
}

function SignalToast({ toast: t, onDismiss }) {
  const isBuy      = t.side === 'BUY'
  const sideColor  = isBuy ? '#26a69a' : '#ef5350'
  const agentColor = AGENT_COLOR[t.source] || '#7eb8e2'
  const strength   = Math.min(Math.max(t.signal_strength || 0, 0), 5)
  const stars      = '★'.repeat(strength) + '☆'.repeat(4 - strength)

  const tsAgo = (() => {
    if (!t.ts) return ''
    const secs = Math.floor((Date.now() - new Date(t.ts).getTime()) / 1000)
    if (secs < 60)  return `${secs}s ago`
    if (secs < 3600) return `${Math.floor(secs / 60)}m ago`
    return `${Math.floor(secs / 3600)}h ago`
  })()

  return (
    <div className={`sig-toast sig-toast--${t.side.toLowerCase()}`}>
      <div className="sig-toast-header">
        <span className="sig-toast-agent" style={{ color: agentColor }}>
          {t.source.toUpperCase()} · {t.interval}M
        </span>
        <span className="sig-toast-side" style={{ color: sideColor }}>{t.side}</span>
        <span className="sig-toast-ticker">{t.ticker}</span>
        <span className="sig-toast-time">{tsAgo}</span>
        <button className="sig-toast-x" onClick={() => onDismiss(t.id)}>✕</button>
      </div>

      <div className="sig-toast-grid">
        <div className="sig-toast-cell">
          <span className="sig-toast-label">ENTRY</span>
          <span className="sig-toast-val" style={{ color: sideColor }}>{t.entry?.toFixed(2)}</span>
        </div>
        <div className="sig-toast-cell">
          <span className="sig-toast-label">STOP</span>
          <span className="sig-toast-val">{t.stop?.toFixed(2)}</span>
        </div>
        <div className="sig-toast-cell">
          <span className="sig-toast-label">T1</span>
          <span className="sig-toast-val">{t.target1?.toFixed(2)}</span>
        </div>
        <div className="sig-toast-cell">
          <span className="sig-toast-label">T2</span>
          <span className="sig-toast-val">{t.target2?.toFixed(2)}</span>
        </div>
      </div>

      <div className="sig-toast-footer">
        <span style={{ color: '#e2c97e', letterSpacing: '1px' }}>{stars}</span>
        {t.adx != null && <span>ADX {t.adx?.toFixed(1)}</span>}
        {t.key_level && <span style={{ color: '#7eb8e2' }}>{t.key_level}</span>}
      </div>
    </div>
  )
}
