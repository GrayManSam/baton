// Runs the kit against a fake agent(): node --test tests/*.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'

const KIT = fs.readFileSync(new URL('../src/baton/data/kit.js', import.meta.url), 'utf8').replace('__BATON_RUN_ROOT__', '/runs').replace('__BATON_NAME__', 'demo')
const run = (body, args, agent, log = () => {}, host = {}) =>
  // no `meta` in scope, as in the real workflow runtime
  new Function('args', 'agent', 'log', 'parallel', 'pipeline', `return (async () => { ${KIT}\n${body} })()`)(
    args, agent, log, host.parallel, host.pipeline,
  )

// Mimic Claude Code's native parallel() and pipeline(), which swallow thrown errors into null!
const hostSwallowingParallel = async (thunks) =>
  Promise.all(thunks.map(async (fn) => { try { return await fn() } catch (_) { return null } }))

const hostSwallowingPipeline = async (items, ...stages) =>
  Promise.all(items.map(async (item, idx) => {
    let acc = item
    for (const st of stages) {
      try { acc = await st(acc, item, idx) } catch (_) { return null }
    }
    return acc
  }))

const BODY = `const a = await step('do A', {label: 'build:a'})
  const b = await step('do B ' + a, {label: 'build:b'})
  const c = await step('do A', {label: 'build:a'})
  return {a, b, c, RUN_DIR}`

// Checkpoints as {key, json}: the ledger agent returns the index, a load agent returns one value.
function fakeStore(entries) {
  const index = entries.map((e, i) => ({ key: e.key, size: e.json.length, mtime: 1000 + i }))
  return (prompt, opts) => {
    if (opts.label === 'baton:ledger') return { entries: index }
    if (opts.label.startsWith('baton:load:')) {
      const e = entries.find((x) => prompt.includes(`/${x.key}.json`))
      try { return { value: JSON.parse(e.json) } } catch (_) { return null }
    }
    return undefined
  }
}

function fakeAgent(entries, calls, reply = (o) => `R(${o.label})`) {
  const store = fakeStore(entries)
  return async (prompt, opts) => {
    const hit = store(prompt, opts)
    if (hit !== undefined) { calls.push(opts.label === 'baton:ledger' ? 'baton:ledger' : 'load'); return hit }
    calls.push(opts.label + (prompt.includes('CHECKPOINT') ? '+ck' : ''))
    return reply(opts, prompt)
  }
}

test('fresh run reads the ledger once and checkpoints every step', async () => {
  const calls = []
  const out = await run(BODY, { runId: 'r 1' }, fakeAgent([], calls))
  assert.equal(out.RUN_DIR, '/runs/demo/r-1')
  assert.deepEqual(calls, ['baton:ledger', 'build:a+ck', 'build:b+ck', 'build:a+ck'])
})

test('a resumed run skips steps that have a checkpoint', async () => {
  const key = await run(`return 'build-a-' + batonHash('do A' + JSON.stringify(null))`, {}, null)
  const calls = []
  const out = await run(BODY, { runId: 'r' }, fakeAgent([{ key, json: '"CACHED"' }], calls))
  assert.equal(out.a, 'CACHED')
  assert.equal(out.c, 'R(build:a)', 'the second identical call has its own key')
  assert.deepEqual(calls, ['baton:ledger', 'load', 'build:b+ck', 'build:a+ck'])
})

test('no runId: no ledger, no checkpoint instruction', async () => {
  const calls = []
  const out = await run(BODY, {}, fakeAgent([], calls))
  assert.equal(out.RUN_DIR, '')
  assert.deepEqual(calls, ['build:a', 'build:b', 'build:a'])
})

test('a step that keeps coming back empty stops after the interruption limit, with resume instructions', async () => {
  const calls = []
  await assert.rejects(run(BODY, { runId: 'x' }, fakeAgent([], calls, () => null)), /was interrupted 5 times.*runId "x"/s)
  assert.deepEqual(calls, ['baton:ledger', ...Array(5).fill('build:a+ck')])
})

const ACCOUNT = 'This session belongs to another account, so nothing was sent. Send a message to choose which account to use.'

test('several account switches do not use up the retry kept for real errors', async () => {
  const replies = [ACCOUNT, null, new Error(ACCOUNT), new Error('socket hang up'), "You've hit your 5-hour limit", 'done']
  let n = 0
  const out = await run(`return await step('x', {label: 'l'})`, {}, async () => {
    const r = replies[n++]
    if (r instanceof Error) throw r
    return r
  })
  assert.equal(out, 'done')
  assert.equal(n, 6)
})

test('real errors still stop after one retry', async () => {
  let n = 0
  await assert.rejects(run(`return await step('x', {label: 'l'})`, {}, async () => { n++; throw new Error('socket hang up') }), /failed twice \(last error: socket hang up\)/)
  assert.equal(n, 2)
})

test('parallel steps all survive one switch', async () => {
  const seen = {}
  const out = await run(`return await stepParallel([0, 1, 2, 3, 4].map((i) => () => step('t' + i, {label: 'p' + i})))`, {},
    async (_, o) => { seen[o.label] = (seen[o.label] || 0) + 1; return seen[o.label] === 1 ? null : o.label }, () => {}, { parallel: hostSwallowingParallel })
  assert.deepEqual(out, ['p0', 'p1', 'p2', 'p3', 'p4'])
})

test('only restarted or resumed steps are told to continue partial work', async () => {
  const prompts = []
  const agent = (entries) => async (p, o) => {
    if (o.label === 'baton:ledger') return { entries }
    prompts.push(p)
    return prompts.length === 1 ? null : 'ok'
  }
  await run(`return await step('x', {label: 'l'})`, { runId: 'r' }, agent([]))
  assert.deepEqual(prompts.map((p) => p.includes('CONTINUE PARTIAL WORK')), [false, true])
  await run(`return await step('y', {label: 'm'})`, { runId: 'r' }, agent([{ key: 'other-1', json: '1' }]))
  assert.ok(prompts[2].includes('CONTINUE PARTIAL WORK'))
})

test('the refusal regex matches known notices (including stored_login_refused) and not ordinary text', async () => {
  const rx = await run('return BATON_REFUSAL', {}, null)
  assert.ok(rx.test("You've hit your 5-hour limit · resets 3:30pm"))
  assert.ok(rx.test('This session belongs to another account, so nothing was sent.'))
  assert.ok(rx.test('apiError: stored_login_refused'))
  assert.ok(!rx.test('The limit of the series is 5.'))
})

test('limit and account notices count as failures', async () => {
  for (const notice of ["You've hit your 5-hour limit · resets 3:30pm", 'This session belongs to another account, so nothing was sent.']) {
    let n = 0
    const out = await run(`return await step('x', {label: 'l'})`, {}, async () => (++n === 1 ? notice : 'ok'))
    assert.equal(out, 'ok')
    assert.equal(n, 2)
  }
})

test('ledger read retries once on account switch / null, and throws instead of poisoning checkpoints if both fail', async () => {
  let ledgerTries = 0
  const key = await run(`return 'build-a-' + batonHash('do A' + JSON.stringify(null))`, {}, null)
  const out = await run(BODY, { runId: 'r-retry' }, async (p, o) => {
    if (o.label === 'baton:ledger') {
      ledgerTries++
      return ledgerTries === 1 ? null : { entries: [{ key, size: 7, mtime: 1 }] }
    }
    if (o.label.startsWith('baton:load:')) return { value: 'SAVED' }
    return `R(${o.label})`
  })
  assert.equal(ledgerTries, 2)
  assert.equal(out.a, 'SAVED', 'checkpoint was recovered after transient ledger failure')

  // If ledger fails twice, step throws and clears BATON_LEDGER so a subsequent attempt can still succeed
  let failMode = true
  const body = `
    let firstErr = null
    try { await step('do A', {label: 'build:a'}) } catch (e) { firstErr = e.message }
    const second = await step('do A', {label: 'build:a'})
    return { firstErr, second }
  `
  const recovered = await run(body, { runId: 'r-unpoison' }, async (p, o) => {
    if (o.label === 'baton:ledger') {
      if (failMode) return null
      return { entries: [{ key, size: 11, mtime: 1 }] }
    }
    if (o.label.startsWith('baton:load:')) return { value: 'RECOVERED' }
    return 'LIVE'
  }, (m) => { if (m.includes('attempt 2/2')) failMode = false })
  assert.match(recovered.firstErr, /baton:ledger.*could not read checkpoints/)
  assert.equal(recovered.second, 'RECOVERED')
})

test('deterministic setup errors (cwd not a git repo, worktree collision) fail fast on attempt 1 without wasting a retry', async () => {
  const calls = []
  await assert.rejects(
    run(`return await step('build page', {label: 'build:institute', isolation: 'worktree'})`, { runId: 'v1' },
      async (p, o) => {
        calls.push(o.label)
        if (o.label === 'baton:ledger') return { entries: [] }
        throw new Error('Failed to resolve base branch "HEAD": git rev-parse failed (git said “fatal: not a git repository: \'/home/user/.git\'”).')
      }),
    /step "build:institute" failed on setup.*not a git repository/s,
  )
  assert.deepEqual(calls, ['baton:ledger', 'build:institute'], 'must not retry deterministic git cwd setup errors')
})

test('transient thrown errors from agent() retry once and succeed if second attempt works', async () => {
  let tries = 0
  const out = await run(`return await step('work', {label: 'flaky'})`, {}, async () => {
    tries++
    if (tries === 1) throw new Error('socket hang up')
    return 'done'
  })
  assert.equal(out, 'done')
  assert.equal(tries, 2)
})

test('stepParallel prevents host parallel() from swallowing step errors into null and running QA on missing builds', async () => {
  const stages = []
  const workflowBody = `
    stages.push('foundation')
    const foundation = await step('build foundation', {label: 'build:foundation'})
    stages.push('divisions')
    const divisions = await stepParallel(['institute', 'manufacturing'].map((arm) => () =>
      step('build ' + arm, {label: 'build:' + arm, isolation: 'worktree'})))
    stages.push('qa-should-never-run')
    const qa = await step('run qa on ' + divisions.filter(Boolean).length, {label: 'qa'})
    return { foundation, divisions, qa }
  `
  const fn = new Function('args', 'agent', 'log', 'parallel', 'stages', `return (async () => { ${KIT}\n${workflowBody} })()`)
  await assert.rejects(
    fn({ runId: 'design-1' }, async (p, o) => {
      if (o.label === 'baton:ledger') return { entries: [] }
      if (o.label === 'build:foundation') return 'eba72e1'
      if (o.label.startsWith('build:')) {
        throw new Error("Failed to resolve base branch \"HEAD\": fatal: not a git repository: '/home/user/.git'")
      }
      return 'qa-ran-on-broken-build'
    }, () => {}, hostSwallowingParallel, stages),
    /step "build:institute" failed on setup/,
  )
  assert.deepEqual(stages, ['foundation', 'divisions'], 'QA stage must never start when parallel division builders fail')
})

test('stepPipeline prevents host pipeline() from swallowing stage errors into null', async () => {
  let integrateRan = false
  const workflowBody = `
    const pages = await stepPipeline(['institute', 'manufacturing'],
      (p) => step('build ' + p, {label: 'build:' + p}),
      (built, p) => step('review ' + p + ':' + built, {label: 'review:' + p}),
    )
    integrateRan = true
    return pages
  `
  const fn = new Function('args', 'agent', 'log', 'pipeline', 'setRan', `return (async () => { ${KIT}\n${workflowBody} })()`)
  await assert.rejects(
    fn({}, async (p, o) => {
      if (o.label === 'build:manufacturing') return null // fails twice (account switch)
      return `ok(${o.label})`
    }, () => {}, hostSwallowingPipeline, () => { integrateRan = true }),
    /step "build:manufacturing" was interrupted 5 times/,
  )
  assert.equal(integrateRan, false, 'downstream integration must not run when a pipeline item fails')

  // When all stages succeed, stepPipeline returns all transformed items in order
  const okOut = await run(
    `return await stepPipeline(['a', 'b'], (x) => step('s1:' + x, {label: '1:' + x}), (r, x) => step('s2:' + r + ':' + x, {label: '2:' + x}))`,
    {},
    async (_, o) => `R(${o.label})`,
    () => {},
    { pipeline: hostSwallowingPipeline },
  )
  assert.deepEqual(okOut, ['R(2:a)', 'R(2:b)'])
})

test('unreadable checkpoints are ignored and the step reruns', async () => {
  const calls = []
  const out = await run(BODY, { runId: 'r' }, fakeAgent([{ key: 'build-a-whatever', json: '{not json' }], calls))
  assert.equal(out.a, 'R(build:a)')
})

const ledgerCmd = () => KIT.match(/python3 -c '([\s\S]*?)' \$\{batonShellQuote/)[1]

test('ledger reader command parses a real directory and ignores _*.json metadata files', async () => {
  const { execFileSync } = await import('node:child_process')
  const os = await import('node:os')
  const path = await import('node:path')
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'baton-'))
  fs.writeFileSync(path.join(dir, 'a.json'), '{"value":{"ok":1}}')
  fs.writeFileSync(path.join(dir, 'b.json'), 'junk')
  fs.writeFileSync(path.join(dir, 'c.json'), '{"no":"value"}')
  fs.writeFileSync(path.join(dir, '_extra.json'), '{"value":"must-ignore-metadata"}')
  const out = JSON.parse(execFileSync('python3', ['-c', ledgerCmd(), dir, 'demo', 'r1', 'abc'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'] }))
  assert.deepEqual(out.map((e) => e.key), ['a'])
  assert.equal(out[0].size, 18)
  assert.ok(!('json' in out[0]), 'the index never carries values')
})

test('the ledger command passes the run facts as quoted shell arguments (even with apostrophes in runDir)', async () => {
  const prompts = []
  await run(`return await step('x', {label: 'l'})`, { runId: 'r1', runDir: "/tmp/sam's-runs/r1" },
    async (p, o) => { prompts.push(p); return o.label === 'baton:ledger' ? { entries: [] } : 'ok' })
  const hash = await run(`return batonHash(JSON.stringify(args || null))`, { runId: 'r1', runDir: "/tmp/sam's-runs/r1" }, null)
  assert.match(prompts[0], new RegExp(`'/tmp/sam'\\\\''s-runs/r1' 'demo' 'r1' '${hash}'\n`))
})

test('the ledger command writes _run.json once and keeps it on a second run', async () => {
  const { execFileSync } = await import('node:child_process')
  const os = await import('node:os')
  const path = await import('node:path')
  const dir = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'baton-')), 'new')
  const first = execFileSync('python3', ['-c', ledgerCmd(), dir, 'demo', 'r1', 'h1'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'] })
  assert.deepEqual(JSON.parse(first), [], '_run.json is not a checkpoint')
  const meta = fs.readFileSync(path.join(dir, '_run.json'), 'utf8')
  const m = JSON.parse(meta)
  assert.deepEqual(Object.keys(m), ['workflow', 'runId', 'argsHash', 'startedAt'])
  assert.equal(m.workflow, 'demo'); assert.equal(m.runId, 'r1'); assert.equal(m.argsHash, 'h1')
  assert.match(m.startedAt, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$/)
  execFileSync('python3', ['-c', ledgerCmd(), dir, 'demo', 'r1', 'other'], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'] })
  assert.equal(fs.readFileSync(path.join(dir, '_run.json'), 'utf8'), meta)
  assert.deepEqual(fs.readdirSync(dir), ['_run.json'], 'no tmp file left behind')
})

test('the kit itself uses no clock or randomness (the runtime forbids them)', () => {
  assert.doesNotMatch(KIT.replace(/python3 -c '[\s\S]*?' \$\{batonShellQuote/, ''), /Date\.now|Math\.random|new Date/)
})

test('a large result logs exactly one warning and is still returned', async () => {
  const logs = []
  const big = 'x'.repeat(9000)
  const out = await run(`const a = await step('big', {label: 'fat'}); const b = await step('small', {label: 'thin'}); return [a, b]`,
    {}, async (_, o) => (o.label === 'fat' ? big : 'ok'), (m) => logs.push(m))
  assert.deepEqual(out, [big, 'ok'])
  const warnings = logs.filter((m) => /warning/.test(m))
  assert.equal(warnings.length, 1)
  assert.match(warnings[0], /fat returned 9000 characters \(over 8000\)/)
})

test('maxResultChars is honoured and never reaches agent()', async () => {
  const logs = [], seen = []
  await run(`return await step('obj', {label: 'o', maxResultChars: 10})`, {},
    async (_, o) => { seen.push(o); return { long: 'abcdefghijk' } }, (m) => logs.push(m))
  assert.equal(logs.filter((m) => /warning/.test(m)).length, 1)
  assert.deepEqual(seen, [{ label: 'o' }])
  const quiet = []
  await run(`return await step('obj', {label: 'o', maxResultChars: 0})`, {}, async () => 'y'.repeat(20000), (m) => quiet.push(m))
  assert.equal(quiet.filter((m) => /warning/.test(m)).length, 0, '0 turns the warning off')
})

function countingAgent(stats, entries = []) {
  const store = fakeStore(entries)
  return async (prompt, o) => {
    if (o.label === 'baton:ledger') { await new Promise((r) => setTimeout(r, 5)); return store(prompt, o) }
    if (o.label.startsWith('baton:load:')) return store(prompt, o)
    stats.live++; stats.max = Math.max(stats.max, stats.live); stats.calls.push(o.label)
    await new Promise((r) => setTimeout(r, 2 + (Number(o.label.slice(1)) % 3) * 3))
    stats.live--
    return `R(${o.label})`
  }
}
const ALL = `return await stepAll(Array.from({length: 10}, (_, i) => () => step('task ' + i, {label: 's' + i})), {width: 3})`

test('stepAll never exceeds the width and keeps the order of results', async () => {
  const stats = { live: 0, max: 0, calls: [] }
  const out = await run(ALL, {}, countingAgent(stats))
  assert.equal(stats.max, 3)
  assert.deepEqual(out, Array.from({ length: 10 }, (_, i) => `R(s${i})`))
})

test('checkpoints still skip under stepAll, and the ledger is read once', async () => {
  const keys = await run(`return [0, 4, 9].map((i) => 's' + i + '-' + batonHash('task ' + i + JSON.stringify(null)))`, {}, null)
  const stats = { live: 0, max: 0, calls: [] }
  let ledgerReads = 0
  const inner = countingAgent(stats, keys.map((key) => ({ key, json: '"CACHED"' })))
  const out = await run(ALL, { runId: 'r' }, async (p, o) => { if (o.label === 'baton:ledger') ledgerReads++; return inner(p, o) })
  assert.equal(ledgerReads, 1)
  assert.deepEqual([out[0], out[4], out[9]], ['CACHED', 'CACHED', 'CACHED'])
  assert.equal(out[1], 'R(s1)')
  assert.deepEqual(stats.calls.sort(), ['s1', 's2', 's3', 's5', 's6', 's7', 's8'])
})

test('stepAll stops starting new steps after a failure and rethrows it', async () => {
  const started = []
  await assert.rejects(run(`return await stepAll([0,1,2,3,4,5].map((i) => () => step('t' + i, {label: 'k' + i})), {width: 2})`, {},
    async (_, o) => { started.push(o.label); if (o.label === 'k1') throw new Error('boom'); return 'ok' }), /step "k1" failed twice/)
  assert.ok(!started.includes('k5'))
})

test('the failure message names the resume hint and the brief', async () => {
  await assert.rejects(run(`return await step('x', {label: 'l'})`, { runId: 'r9' }, fakeAgent([], [], () => null)),
    /baton runs demo r9 --resume-hint.*baton brief show/s)
})

test('a long run reloads every checkpoint one at a time, and the index carries no values', async () => {
  const big = 'x'.repeat(50000)
  const keys = await run(`return [0, 1, 2].map((i) => 's' + i + '-' + batonHash('task ' + i + JSON.stringify(null)))`, {}, null)
  const seen = []
  const agent = fakeStore(keys.map((key) => ({ key, json: JSON.stringify(big) })))
  const out = await run(`return await stepAll([0, 1, 2].map((i) => () => step('task ' + i, {label: 's' + i})), {width: 1})`, { runId: 'r' },
    async (p, o) => { seen.push(o.label); const hit = agent(p, o); if (o.label === 'baton:ledger') assert.ok(JSON.stringify(hit).length < 400); return hit === undefined ? 'LIVE' : hit })
  assert.deepEqual(out.map((v) => v.length), [50000, 50000, 50000])
  assert.deepEqual(seen, ['baton:ledger', 'baton:load:s0', 'baton:load:s1', 'baton:load:s2'])
})

test('when a reloaded result changes later prompts, the step reuses the checkpoint with its label', async () => {
  const oldKey = 'build-b-0123456789abcdef'
  const calls = []
  const out = await run(BODY, { runId: 'r' }, fakeAgent([{ key: oldKey, json: '"OLD-B"' }], calls))
  assert.equal(out.b, 'OLD-B', 'build:b had a different prompt hash but the same label')
  assert.deepEqual(calls, ['baton:ledger', 'build:a+ck', 'load', 'build:a+ck'])
})

test('batonStrictKeys turns label matching off', async () => {
  const calls = []
  const out = await run(BODY, { runId: 'r', batonStrictKeys: true }, fakeAgent([{ key: 'build-b-0123456789abcdef', json: '"OLD-B"' }], calls))
  assert.equal(out.b, 'R(build:b)')
})

test('a checkpoint that cannot be loaded makes the step run again', async () => {
  const key = await run(`return 'build-a-' + batonHash('do A' + JSON.stringify(null))`, {}, null)
  const out = await run(`return await step('do A', {label: 'build:a'})`, { runId: 'r' }, async (p, o) => {
    if (o.label === 'baton:ledger') return { entries: [{ key, size: 5, mtime: 1 }] }
    if (o.label.startsWith('baton:load:')) return null
    return 'LIVE'
  })
  assert.equal(out, 'LIVE')
})
