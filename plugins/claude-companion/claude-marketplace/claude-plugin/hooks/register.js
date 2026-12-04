// A numbered Cage Desktop uses an alternate HOME under the guest user's home.
// The guest MCP process runs as that same Linux user, with the ordinary HOME.
function bridgeDirectory(home) {
  if (typeof home !== 'string' || !home.startsWith('/') || home === '/') {
    throw new Error('A Cage Linux home is required')
  }
  const realHome = home.replace(/\/+$/, '').replace(/\/\.local\/share\/desktop-profiles\/[^/]+\/home$/, '')
  return realHome + '/.local/state/cage-xiaoke'
}

function quota(windows, kind) {
  const window = windows?.find(item => item.kind === kind)
  if (!window || !Number.isFinite(window.percentUsed) ||
      window.percentUsed < 0 || window.percentUsed > 100) return null
  const resetsAt = window.resetsAt
  if (resetsAt != null && !Number.isFinite(Date.parse(resetsAt))) return null
  return {
    remainingPercent: Math.round((100 - window.percentUsed) * 10) / 10,
    resetsAt: resetsAt == null ? null : new Date(resetsAt).toISOString()
  }
}

const DEFAULT_RUNTIME = '/run/desktop-session'
const LEGACY_RUNTIME = '/run/cage-desktop'

async function defaultRuntime($, requested) {
  const current = await $.fs.stat(DEFAULT_RUNTIME, { resolve: true }).catch(error => {
    if (/\bENOENT\b/.test(String(error))) return null
    throw error
  })
  if (current && !current.isLink) {
    // Two real directories can coexist. A still-running legacy process must
    // not attribute an old login to the new default Desktop.
    return current.kind === 'dir' && requested !== LEGACY_RUNTIME ? DEFAULT_RUNTIME : null
  }
  if (current && (current.kind !== 'dir' || current.realPath !== LEGACY_RUNTIME)) return null
  if (!current && requested === DEFAULT_RUNTIME) return null
  // During a live upgrade Cage may point the neutral name at the old service.
  const legacy = await $.fs.stat(LEGACY_RUNTIME)
  return legacy?.kind === 'dir' && !legacy.isLink ? LEGACY_RUNTIME : null
}

function defaultAccount(stamp) {
  const parts = stamp?.match(/^(\/run\/(?:desktop-session|cage-desktop))\/([1-9]\d*)$/)
  if (!parts) return null
  const mtime = Number(parts[2])
  return Number.isSafeInteger(mtime) ? { runtime: parts[1], mtime } : null
}

// Bind readings to the runtime as well as the login timestamp. Only metadata
// from Cage's identity summary is needed; snapshots omit these private fields.
async function accountStamp($) {
  let runtime = await $.env.get('XDG_RUNTIME_DIR')
  if (!runtime || /^\/run\/user\/\d+$/.test(runtime)) {
    const home = await $.env.get('HOME')
    if (typeof home !== 'string' || home.replace(/\/+$/, '') + '/.local/state/cage-xiaoke' !== bridgeDirectory(home)) return null
    const display = await $.env.get('DISPLAY')
    if (!/^:78(?:\.0)?$/.test(display || '')) {
      if (display || !(await $.session.surfaces()).includes('desktop')) return null
    }
    runtime = await defaultRuntime($)
  } else if (runtime === DEFAULT_RUNTIME || runtime === LEGACY_RUNTIME) {
    runtime = await defaultRuntime($, runtime)
  } else if (!/^\/run\/desktop-[A-Za-z0-9_-]+$/.test(runtime)) {
    // The 0.2.4 launcher can export a temporary symlink to the default desktop.
    if (!runtime.startsWith('/')) return null
    const resolved = await $.fs.stat(runtime, { resolve: true }).catch(() => null)
    if (resolved?.kind !== 'dir' || !resolved.isLink ||
        (resolved.realPath !== DEFAULT_RUNTIME && resolved.realPath !== LEGACY_RUNTIME)) return null
    runtime = await defaultRuntime($, resolved.realPath)
  }
  if (!runtime) return null
  const info = await $.fs.stat(runtime + '/account.json').catch(() => null)
  return info && info.kind === 'file' && !info.isLink && info.size > 0 && Number.isFinite(info.mtimeMs)
    ? runtime + '/' + Math.floor(info.mtimeMs) : null
}

function cachedBaseline(window, now) {
  if (!window || !Number.isFinite(window.remainingPercent) || window.remainingPercent < 0 || window.remainingPercent > 100) return null
  const observedAt = Date.parse(window.observedAt)
  const reset = Date.parse(window.resetsAt)
  if (!Number.isFinite(observedAt) || !Number.isFinite(reset) || reset <= now || now < observedAt || now - observedAt > 90000) return null
  return { remainingPercent: window.remainingPercent, resetsAt: new Date(reset).toISOString(), age: Math.floor((now - observedAt) / 1000) }
}

async function startMeasurement($, state) {
  const now = await $.clock.now()
  const start = await measurement($)
  start.steps = new Map()
  if (state.launchAccount === undefined) state.launchAccount = start.account
  start.desktop = await desktopOrigin($, state, start.account).catch(() => null)
  for (const key of ['fiveHour', 'sevenDay']) {
    if (!start[key]?.resetsAt || Date.parse(start[key].resetsAt) <= now) start[key] = null
  }
  const account = defaultAccount(start.account)
  if ((start.fiveHour && start.sevenDay) || !account) return start
  try {
    const file = JSON.parse(await $.fs.read(state.directory + '/default-account-meter.json'))
    const meterRuntime = file.accountRuntime === undefined ? LEGACY_RUNTIME : file.accountRuntime
    if (file.accountMtimeMs === account.mtime && meterRuntime === account.runtime
        && start.account === await accountStamp($)) {
      if (!start.fiveHour) start.fiveHour = cachedBaseline(file.fiveHour, now)
      if (!start.sevenDay) start.sevenDay = cachedBaseline(file.sevenDay, now)
    }
  } catch {}
  return start
}

async function measurement($) {
  const before = await accountStamp($).catch(() => null)
  const usage = await $.session.usage().catch(() => null)
  const after = await accountStamp($).catch(() => null)
  return {
    account: before !== null && before === after ? before : null,
    fiveHour: quota(usage?.rateLimits, 'five_hour'), sevenDay: quota(usage?.rateLimits, 'seven_day'),
    usd: Number.isFinite(usage?.cost?.usd) && usage.cost.usd >= 0 ? usage.cost.usd : null
  }
}

function windowReadings(before, after, endedAt) {
  if (!before?.resetsAt || before.resetsAt !== after?.resetsAt || Date.parse(before.resetsAt) <= endedAt) return null
  return { beforeRemainingPercent: before.remainingPercent, afterRemainingPercent: after.remainingPercent,
    baselineSource: before.age == null ? 'session' : 'desktop-cache' }
}

function windowDelta(readings) {
  if (!readings || readings.afterRemainingPercent > readings.beforeRemainingPercent) return null
  return Math.round((readings.beforeRemainingPercent - readings.afterRemainingPercent) * 10) / 10
}

function count(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value : null
}

// Standard global, on-demand API USD per million tokens, checked 2026-12-03.
// https://platform.claude.com/docs/en/about-claude/pricing
// Order: uncached input, output, cache hit, 5-minute write, 1-hour write.
const RATES = {
  'claude-opus-5-5': [4, 20, 0.20, 5, 8],
  'claude-sonnet-5-5': [2, 10, 0.10, 2.5, 4],
  'claude-fable-5-2': [8, 40, 0.20, 10, 16],
  'claude-haiku-5-5': [0.10, 0.50, 0.01, 0.125, 0.20]
}

function tokenCounts(usage) {
  return [count(usage?.input_tokens), count(usage?.output_tokens),
    count(usage?.cache_read_input_tokens), count(usage?.cache_creation_input_tokens)]
}

function referencePrice(steps, counts) {
  if (!steps?.size || counts.some(n => n === null)) return null
  const sums = [0, 0, 0, 0]
  let min = 0, max = 0
  for (const step of steps.values()) {
    if (!step || step.counts.some(n => n === null) || !Object.hasOwn(RATES, step.model)) return null
    const [input, output, reads, writes] = step.counts
    const longHaiku = step.model === 'claude-haiku-5-5' && input + reads + writes > 100000
    const [inRate, outRate, readRate, shortRate, longRate] = longHaiku
      ? [0.50, 2.50, 0.05, 0.625, 1] : RATES[step.model]
    const fixed = input * inRate + output * outRate + reads * readRate
    min += fixed + writes * shortRate
    max += fixed + writes * longRate
    for (let i = 0; i < sums.length; i++) sums[i] += step.counts[i]
  }
  return sums.every((sum, i) => sum === counts[i]) ? { min: min / 1000000, max: max / 1000000 } : null
}

function turnUsage(usage, start, end, endedAt) {
  const counts = tokenCounts(usage)
  const [inputTokens, outputTokens, cacheReadTokens, cacheWriteTokens] = counts
  const comparable = start?.account != null && start.account === end.account
  const sameLedger = !!start && start.account === end.account
  const hasResponse = counts.some(n => n !== null)
  const fiveHour = comparable && hasResponse ? windowReadings(start.fiveHour, end.fiveHour, endedAt) : null
  const sevenDay = comparable && hasResponse ? windowReadings(start.sevenDay, end.sevenDay, endedAt) : null
  return {
    tokens: counts.every(n => n !== null) ? count(counts.reduce((sum, n) => sum + n, 0)) : null,
    inputTokens, outputTokens, cacheReadTokens, cacheWriteTokens,
    sessionCostDeltaUsd: sameLedger && start.usd !== null && end.usd !== null && end.usd >= start.usd
      ? end.usd - start.usd : null,
    referenceApiUsd: referencePrice(start?.steps, counts),
    quotaReadings: { fiveHour, sevenDay },
    quotaDelta: { fiveHour: windowDelta(fiveHour), sevenDay: windowDelta(sevenDay) },
    quotaBaselineAgeSeconds: { fiveHour: fiveHour !== null ? start.fiveHour.age ?? null : null,
      sevenDay: sevenDay !== null ? start.sevenDay.age ?? null : null }
  }
}

// A Desktop-created SDK process can start before its renderer attaches.
async function desktopOrigin($, state, account) {
  const login = defaultAccount(account)
  if (!login || state.launchAccount !== account) return null
  if (state.launchSurface && state.launchSurface !== 'desktop') return null
  const home = (await $.env.get('HOME'))?.replace(/\/+$/, '')
  const display = await $.env.get('DISPLAY')
  const entry = await $.env.get('CLAUDE_CODE_ENTRYPOINT').catch(() => null)
  const host = await $.env.get('CLAUDE_CODE_HOST_SESSION_ID').catch(() => null)
  if (!home || bridgeDirectory(home) !== home + '/.local/state/cage-xiaoke'
      || (display && !/^:78(?:\.0)?$/.test(display))
      || (entry && entry !== 'claude-desktop')) return null
  const surfaces = await $.session.surfaces()
  if (surfaces.length && surfaces[0] !== 'desktop') return null
  const hostId = /^local_[0-9a-f-]{36}$/i.test(host || '') ? host : null
  if (state.launchSurface !== 'desktop' && surfaces[0] !== 'desktop'
      && !(entry === 'claude-desktop' && hostId && display)) return null
  return { desktop: 'default', accountRuntime: login.runtime, accountMtimeMs: login.mtime, hostId, cliId: state.nativeId }
}

async function current($, sessions) {
  const nativeId = await $.session.id()
  if (!nativeId) throw new Error('Missing session')
  let state = sessions.get(nativeId)
  if (!state) {
    const directory = bridgeDirectory(await $.env.get('HOME'))
    const id = crypto.randomUUID().replace(/-/g, '')
    state = {
      directory, id, nativeId, launchSurface: null, launchAccount: undefined, revision: 0, turns: new Set(), starts: new Map(), pending: new Map(),
      quotaAt: null, fiveHour: null, sevenDay: null, lastEvent: null
    }
    sessions.set(nativeId, state)
  }
  return state
}

// Alternating snapshots keep one complete copy readable during a write.
// Each public ID belongs to exactly one writer and writes are serialized.
async function save($, state, at) {
  const revision = state.revision + 1
  const snapshot = {
    sessionId: state.id, revision, updatedAt: at, quotaAt: state.quotaAt,
    fiveHour: state.fiveHour, sevenDay: state.sevenDay, lastEvent: state.lastEvent
  }
  await $.fs.write(
    state.directory + '/' + state.id + '.' + (revision % 2) + '.json',
    JSON.stringify(snapshot)
  )
  state.revision = revision
}

async function flushEvents($, state) {
  for (const [turnId, {event, notice}] of state.pending) {
    // Queue first. The archive deduplicates the UUID even after a consumer
    // ingested the first write but a failed snapshot needs another attempt.
    await $.fs.write(state.directory + '/inbox/' + event.id + '.json',
      JSON.stringify({ sessionId: state.id, event, ...(notice && { notice }) }))
    const previous = state.lastEvent
    if (!previous || previous.at <= event.at) state.lastEvent = event
    try {
      await save($, state, new Date(await $.clock.now()).toISOString())
    } catch (error) {
      state.lastEvent = previous
      throw error
    }
    state.turns.add(turnId)
    state.pending.delete(turnId)
  }
}

async function saveQuota($, sessions, windows) {
  const state = await current($, sessions)
  const at = new Date(await $.clock.now()).toISOString()
  state.fiveHour = quota(windows, 'five_hour')
  state.sevenDay = quota(windows, 'seven_day')
  state.quotaAt = state.fiveHour || state.sevenDay ? at : null
  await save($, state, at)
  await flushEvents($, state)
}

export function register(on) {
  // Different running instances, including two accounts resuming the same
  // transcript, get different public IDs. Only private default Desktop notices
  // carry the native session IDs so the local consumer can resolve a title.
  const sessions = new Map()
  let tail = Promise.resolve()

  function serialize(action) {
    const pending = tail.then(action)
    tail = pending.catch(() => {})
    return pending
  }

  on('session.start', async ($, e, next) => {
    await $.command.register({ name: 'xiaoke-session', description: '查看 Cage 小克的本地会话编号' })
    await serialize(async () => {
      const state = await current($, sessions)
      state.launchSurface = e.surface
      if (state.launchAccount === undefined) state.launchAccount = await accountStamp($).catch(() => null)
      const usage = await $.session.usage()
      await saveQuota($, sessions, usage.rateLimits)
    }).catch(() => {})
    return next(e)
  })

  on('session.measure', async ($, e, next) => {
    if (e.changed.includes('rateLimits')) {
      await serialize(() => saveQuota($, sessions, e.rateLimits)).catch(() => {})
    }
    return next(e)
  })

  on('turn.start', async ($, e, next) => {
    if (e.agentId) return next(e)
    await serialize(async () => {
      const state = await current($, sessions)
      if (e.turnId && !state.starts.has(e.turnId)) state.starts.set(e.turnId, await startMeasurement($, state))
      await flushEvents($, state)
    }).catch(() => {})
    return next(e)
  })

  on('turn.step', async function* ($, e, next) {
    let start
    if (!e.agentId) {
      start = await serialize(async () => {
        const state = await current($, sessions)
        if (e.index === 0 && !state.starts.has(e.turnId)) state.starts.set(e.turnId, await startMeasurement($, state))
        return state.starts.get(e.turnId)
      }).catch(() => null)
    }
    const result = yield* next(e)
    if (start && result.usage) {
      start.steps.set(e.index, { model: result.usage.model, counts: tokenCounts(result.usage) })
    }
    return result
  })

  on('turn.complete', async ($, e, next) => {
    const kind = e.reason === 'answer' ? 'success'
      : (e.reason === 'error' || e.reason === 'refusal') ? 'failure' : null
    if (!e.agentId && e.turnId) {
      await serialize(async () => {
        const state = await current($, sessions)
        if (!kind || e.isAborted) {
          state.starts.delete(e.turnId)
          return
        }
        if (state.turns.has(e.turnId)) return
        if (!state.pending.has(e.turnId)) {
          const now = await $.clock.now()
          const end = await measurement($)
          const start = state.starts.get(e.turnId)
          const event = { id: crypto.randomUUID(), kind, at: new Date(now).toISOString(),
            usage: turnUsage(e.usage, start, end, now) }
          state.fiveHour = end.fiveHour
          state.sevenDay = end.sevenDay
          state.quotaAt = end.fiveHour || end.sevenDay ? event.at : null
          const origin = start?.desktop && start.account === end.account
            ? await desktopOrigin($, state, end.account).catch(() => null) : null
          const notice = origin && origin.hostId === start.desktop.hostId ? origin : null
          state.pending.set(e.turnId, { event, notice })
          state.starts.delete(e.turnId)
        }
        await flushEvents($, state)
      }).catch(() => {})
    }
    return next(e)
  })

  on('command.run', { command: 'xiaoke-session' }, async ($, e) => {
    try {
      if (e.args.trim() === 'usage') {
        const sample = await measurement($)
        return { text: '当前会话本地用量读数 · 账号窗口标识'
          + (sample.account ? '可用' : '缺失') + ' · 五小时'
          + (sample.fiveHour ? '有读数' : '未提供') + ' · 周窗口'
          + (sample.sevenDay ? '有读数' : '未提供') + ' · 会话美元账本'
          + (sample.usd === null ? '未提供' : ' USD ' + sample.usd) }
      }
      const id = await serialize(async () => {
        const state = await current($, sessions)
        await save($, state, new Date(await $.clock.now()).toISOString())
        return state.id
      })
      return { text: '小克会话编号 ' + id + '（简写 ' + id.slice(0, 8) + '）。' }
    } catch {
      return { text: '尚未写入 Cage 小克状态。请在 Cage 的本地 Code 会话运行，并检查当前 Linux 用户主目录的写入权限。' }
    }
  })
}
