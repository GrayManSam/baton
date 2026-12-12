// Runs the kit against a fake agent(): node --test tests/*.test.mjs
import { test } from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'

const KIT = fs.readFileSync(new URL('../src/baton/data/kit.js', import.meta.url), 'utf8').replace('__BATON_RUN_ROOT__', '/runs').replace('__BATON_NAME__', 'demo')
const run = (body, args, agent, log = () => {}) =>
  // no `meta` in scope, as in the real workflow runtime
  new Function('args', 'agent', 'log', `return (async () => { ${KIT}\n${body} })()`)(args, agent, log)

const BODY = `const a = await step('do A', {label: 'build:a'})
  const b = await step('do B ' + a, {label: 'build:b'})
  const c = await step('do A', {label: 'build:a'})
  return {a, b, c, RUN_DIR}`

function fakeAgent(entries, calls, reply = (o) => `R(${o.label})`) {
  return async (prompt, opts) => {
    calls.push(opts.label + (prompt.includes('CHECKPOINT') ? '+ck' : ''))
    return opts.label === 'baton:ledger' ? { entries } : reply(opts, prompt)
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
  assert.deepEqual(calls, ['baton:ledger', 'build:b+ck', 'build:a+ck'])
})

test('no runId: no ledger, no checkpoint instruction', async () => {
  const calls = []
  const out = await run(BODY, {}, fakeAgent([], calls))
  assert.equal(out.RUN_DIR, '')
  assert.deepEqual(calls, ['build:a', 'build:b', 'build:a'])
})

test('null results retry once, then stop with resume instructions', async () => {
  const calls = []
  await assert.rejects(run(BODY, { runId: 'x' }, fakeAgent([], calls, () => null)), /failed twice.*runId "x"/s)
  assert.deepEqual(calls, ['baton:ledger', 'build:a+ck', 'build:a+ck'])
})

test('the refusal regex matches the two known notices and not ordinary text', async () => {
  const rx = await run('return BATON_REFUSAL', {}, null)
  assert.ok(rx.test("You've hit your 5-hour limit · resets 3:30pm"))
  assert.ok(rx.test('This session belongs to another account, so nothing was sent.'))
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

test('unreadable checkpoints are ignored and the step reruns', async () => {
  const calls = []
  const out = await run(BODY, { runId: 'r' }, fakeAgent([{ key: 'build-a-whatever', json: '{not json' }], calls))
  assert.equal(out.a, 'R(build:a)')
})

test('ledger reader command parses a real directory', async () => {
  const { execFileSync } = await import('node:child_process')
  const os = await import('node:os')
  const path = await import('node:path')
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'baton-'))
  fs.writeFileSync(path.join(dir, 'a.json'), '{"value":{"ok":1}}')
  fs.writeFileSync(path.join(dir, 'b.json'), 'junk')
  fs.writeFileSync(path.join(dir, 'c.json'), '{"no":"value"}')
  const cmd = KIT.match(/python3 -c '([\s\S]*?)' '/)[1]
  const out = JSON.parse(execFileSync('python3', ['-c', cmd, dir, 'demo', 'r1', 'abc'], { encoding: 'utf8' }))
  assert.deepEqual(out, [{ key: 'a', json: '{"ok": 1}' }])
})

const ledgerCmd = () => KIT.match(/python3 -c '([\s\S]*?)' '/)[1]

test('the ledger command passes the run facts as quoted shell arguments', async () => {
  const prompts = []
  await run(`return await step('x', {label: 'l'})`, { runId: 'r1' }, async (p, o) => { prompts.push(p); return o.label === 'baton:ledger' ? { entries: [] } : 'ok' })
  const hash = await run(`return batonHash(JSON.stringify(args || null))`, { runId: 'r1' }, null)
  assert.match(prompts[0], new RegExp(`' '/runs/demo/r1' 'demo' 'r1' '${hash}'\n`))
})

test('the ledger command writes _run.json once and keeps it on a second run', async () => {
  const { execFileSync } = await import('node:child_process')
  const os = await import('node:os')
  const path = await import('node:path')
  const dir = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'baton-')), 'new')
  const first = execFileSync('python3', ['-c', ledgerCmd(), dir, 'demo', 'r1', 'h1'], { encoding: 'utf8' })
  assert.deepEqual(JSON.parse(first), [], '_run.json is not a checkpoint')
  const meta = fs.readFileSync(path.join(dir, '_run.json'), 'utf8')
  const m = JSON.parse(meta)
  assert.deepEqual(Object.keys(m), ['workflow', 'runId', 'argsHash', 'startedAt'])
  assert.equal(m.workflow, 'demo'); assert.equal(m.runId, 'r1'); assert.equal(m.argsHash, 'h1')
  assert.match(m.startedAt, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$/)
  execFileSync('python3', ['-c', ledgerCmd(), dir, 'demo', 'r1', 'other'], { encoding: 'utf8' })
  assert.equal(fs.readFileSync(path.join(dir, '_run.json'), 'utf8'), meta)
  assert.deepEqual(fs.readdirSync(dir), ['_run.json'], 'no tmp file left behind')
})

test('the kit itself uses no clock or randomness (the runtime forbids them)', () => {
  assert.doesNotMatch(KIT.replace(/python3 -c '[\s\S]*?' '/, ''), /Date\.now|Math\.random|new Date/)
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
  return async (prompt, o) => {
    if (o.label === 'baton:ledger') { await new Promise((r) => setTimeout(r, 5)); return { entries } }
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
    async (_, o) => { started.push(o.label); return o.label === 'k1' ? null : 'ok' }), /step "k1" failed twice/)
  assert.ok(!started.includes('k5'))
})

test('the failure message names the resume hint and the brief', async () => {
  await assert.rejects(run(`return await step('x', {label: 'l'})`, { runId: 'r9' }, fakeAgent([], [], () => null)),
    /baton runs demo r9 --resume-hint.*baton brief show/s)
})
