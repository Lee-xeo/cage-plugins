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

// Cage rewrites its filtered Desktop identity summary on a login change.
// Read only file metadata. A default Desktop notice carries the timestamp in
// the private notification queue for login matching; public snapshots omit it.
async function accountStamp($) {
  let runtime = await $.env.get('XDG_RUNTIME_DIR')
  if (!/^\/run\/(?:cage-desktop|desktop-[A-Za-z0-9_-]+)$/.test(runtime || '')) {
    const display = await $.env.get('DISPLAY')
    if (!/^:78(?:\.0)?$/.test(display || '')) {
      // Some Desktop launchers suppress both display environment variables.
      // Only an attached Desktop with Cage's default (unwrapped) HOME can
      // use the default guest Desktop's private, per-login timestamp.
      if (display || !(await $.session.surfaces()).includes('desktop')) return null
      const home = await $.env.get('HOME')
      if (typeof home !== 'string' || home.replace(/\/+$/, '') + '/.local/state/cage-xiaoke' !== bridgeDirectory(home)) return null
    }
    runtime = '/run/cage-desktop'
  }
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
  if ((start.fiveHour && start.sevenDay) || !start.account?.startsWith('/run/cage-desktop/')) return start
  try {
    const file = JSON.parse(await $.fs.read(state.directory + '/default-account-meter.json'))
    if (Number.isSafeInteger(file.accountMtimeMs) && start.account === '/run/cage-desktop/' + file.accountMtimeMs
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
  if (!account?.startsWith('/run/cage-desktop/') || state.launchAccount !== account) return null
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
  const stamp = Number(account.slice('/run/cage-desktop/'.length))
  if (!Number.isSafeInteger(stamp) || stamp <= 0) return null
  return { desktop: 'default', accountMtimeMs: stamp, hostId, cliId: state.nativeId }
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
