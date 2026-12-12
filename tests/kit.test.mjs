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
  const out = JSON.parse(execFileSync('python3', ['-c', cmd, dir], { encoding: 'utf8' }))
  assert.deepEqual(out, [{ key: 'a', json: '{"ok": 1}' }])
})
