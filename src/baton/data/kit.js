// ── baton kit v0.0.7a ─────────────────────────────────────────────────────
// Lets a Claude Code workflow survive account switches and session changes.
// https://github.com/GrayManSam/baton
//
// When the Claude login changes under a running session (for example after an
// account switcher rotates accounts), Claude Code refuses that session's
// requests until the user sends one message. Agents that are in flight then
// return null, or return a limit notice as if it were their answer. And in
// Claude Code's workflow runtime, native parallel() and pipeline() swallow
// thrown errors into null, so failed steps silently disappear while downstream
// stages keep running on incomplete work. This kit:
//   1. checkpoints every finished step to <runRoot>/<workflow>/<runId>/<key>.json,
//      written by the agent itself as its last action, so any later session on
//      any account can rerun the workflow with the same args.runId and skip
//      finished steps;
//   2. reads only the index of checkpoints (keys, sizes, times) at the start and
//      loads one checkpoint when its step comes up, so the read stays small on
//      long runs; when a step's exact key is missing (an earlier result reloaded
//      with a tiny difference changes later prompts), it reuses the newest unused
//      checkpoint with the same step label. The index read retries once and
//      throws rather than poisoning the run with an empty map;
//   3. tells interruptions from failures. A null result, a usage limit or an
//      account refusal says nothing about the step, so it does not use up the
//      step's one retry: the step restarts, up to BATON_MAX_INTERRUPTIONS times,
//      and its agent is told to continue any partial work. (After a login change
//      Claude Code holds new agents until the user sends a message; the kit waits
//      for that and never works around it.) Other errors retry once, and setup
//      errors (worktree collisions, non-repo cwd) fail fast;
//   4. provides stepParallel() and stepPipeline() (routed by `baton apply` from
//      parallel() and pipeline()) so step failures abort the run cleanly instead
//      of being swallowed into null and corrupting downstream QA/integration;
//   5. records the run in <runDir>/_run.json (workflow, runId, argsHash,
//      startedAt), warns when a step returns more than opts.maxResultChars
//      characters (default 8000), and offers stepAll(thunks, {width}) to bound
//      the number of steps exposed to a switch at once.
//
// Use step(prompt, opts) wherever you would call agent(prompt, opts), and start
// the workflow with args.runId. Without a runId, checkpoints are off and step()
// is agent() plus the retry and failure propagation. Inject or refresh with:
//   baton apply FILE.js
// ───────────────────────────────────────────────────────────────────────────
const BATON_RUN_ID = (args && args.runId) ? String(args.runId).replace(/[^A-Za-z0-9._-]/g, '-') : ''
const BATON_RUN_ROOT = (args && args.runRoot) || '__BATON_RUN_ROOT__'
const BATON_NAME = '__BATON_NAME__' // the workflow runtime strips `meta`, so `baton apply` bakes the name in
const RUN_DIR = (args && args.runDir) || (BATON_RUN_ID ? `${BATON_RUN_ROOT}/${BATON_NAME}/${BATON_RUN_ID}` : '')
// Limit and account notices sometimes come back as an agent's final text.
const BATON_REFUSAL = /hit your (5-hour|weekly|usage|[a-z0-9 -]*) limit|belongs to another account|nothing was sent|can't continue on your current sign-in|stored_login_refused/i
// Setup errors thrown by the host runtime before an agent runs (cwd not a repo, worktree collision, bad schema).
const BATON_SETUP_ERR = /not a git repository|failed to resolve base branch|worktree.*already (exists|checked out|registered)|already checked out at|unsatisfiable|invalid schema/i
const BATON_MAX_RESULT = 8000
const BATON_MAX_FAILURES = 2 // real errors per step: the first try and one retry
const BATON_MAX_INTERRUPTIONS = 5 // account switches, limits and lost agents per step; bounded so a dead login cannot loop
const BATON_CONTINUE = `

CONTINUE PARTIAL WORK: an earlier attempt at this task may have been cut off by an account switch or usage limit. If your task creates branches, commits or files, look before you start: run git worktree list and git branch for the branch you were told to use (also with a -2 or -3 suffix), and check that worktree's git status for uncommitted files. If you find unfinished work for this same task, review it, continue from it and commit early; do not start over. Report the branch and worktree you actually used. Never take over work that belongs to a different task.`
let BATON_LEDGER = null // a promise, so steps started together share one ledger read
const BATON_USED = new Set() // checkpoints already handed to a step in this run
const BATON_SEEN = new Map()

function batonHash(s) {
  let a = 0x811c9dc5, b = 0x01000193
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i)
    a = Math.imul(a ^ c, 16777619) >>> 0
    b = Math.imul(b ^ c, 2246822519) >>> 0
  }
  return a.toString(16).padStart(8, '0') + b.toString(16).padStart(8, '0')
}

function batonSlug(s) {
  return String(s || 'step').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 48) || 'step'
}

function batonShellQuote(s) {
  return "'" + String(s).replace(/'/g, "'\\''") + "'"
}

function batonResumeError(label, reason) {
  const hint = BATON_RUN_ID ? ` Exact call: baton runs ${BATON_NAME} ${BATON_RUN_ID} --resume-hint. Handoff brief: baton brief show.` : ' Handoff brief: baton brief show.'
  return new Error(`baton: step "${label}" ${reason}. Send any message to re-link the session to the current account (and ensure cwd is inside the git repo if using worktree isolation), then resume: same session -> Workflow({scriptPath, resumeFromRunId}); new session -> run the workflow again with args.runId "${BATON_RUN_ID || '(none set: finished steps cannot be skipped)'}".${hint}`)
}

function batonLedger() {
  if (!BATON_LEDGER) {
    BATON_LEDGER = batonReadLedger().catch((e) => {
      BATON_LEDGER = null // never poison later attempts with a rejected promise
      throw e
    })
  }
  return BATON_LEDGER
}

async function batonReadLedger() {
  // key -> {size, mtime}. Values are not read here: a long run's results can be
  // hundreds of kilobytes, more than an agent can copy back exactly.
  const ledger = new Map()
  if (!RUN_DIR) return ledger
  // The runtime has no clock or file access, so the reader also records _run.json
  // (once) with the start time taken by python.
  const argsHash = batonHash(JSON.stringify(args || null))
  const prompt = `Read the checkpoint index of a workflow run. Do not change anything else.
Run exactly: python3 -c 'import json,glob,os,sys,datetime; d=sys.argv[1]; os.makedirs(d,exist_ok=True); out=[]
m=os.path.join(d,"_run.json")
if not os.path.exists(m):
    t=m+".tmp."+str(os.getpid())
    with open(t,"w") as f: json.dump({"workflow":sys.argv[2],"runId":sys.argv[3],"argsHash":sys.argv[4],"startedAt":datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")},f)
    os.replace(t,m)
for p in sorted(glob.glob(os.path.join(d,"*.json"))):
    if os.path.basename(p).startswith("_"): continue
    try:
        with open(p) as fh: v=json.load(fh)
    except Exception: continue
    if isinstance(v,dict) and "value" in v: out.append({"key":os.path.basename(p)[:-5],"size":os.path.getsize(p),"mtime":int(os.path.getmtime(p))})
print(json.dumps(out))' ${batonShellQuote(RUN_DIR)} ${batonShellQuote(BATON_NAME)} ${batonShellQuote(BATON_RUN_ID)} '${argsHash}'
Return the printed list as entries, copying every key, size and mtime exactly.`
  const opts = {
    label: 'baton:ledger', effort: 'low',
    schema: { type: 'object', properties: { entries: { type: 'array', items: { type: 'object', properties: { key: { type: 'string' }, size: { type: 'number' }, mtime: { type: 'number' } }, required: ['key'] } } }, required: ['entries'] },
  }
  let r = null, lastErr = null
  for (let attempt = 1; attempt <= 2; attempt++) {
    try {
      const cand = await agent(prompt, opts)
      const refused = typeof cand === 'string' && BATON_REFUSAL.test(cand.slice(0, 400))
      if (cand && typeof cand === 'object' && Array.isArray(cand.entries) && !refused) {
        r = cand
        break
      }
      lastErr = 'returned nothing or a limit notice'
    } catch (e) {
      const msg = (e && e.message) ? e.message : String(e)
      lastErr = `threw: ${msg}`
      if (BATON_SETUP_ERR.test(msg)) break
    }
    log(`baton: ledger read failed (attempt ${attempt}/2: ${lastErr})`)
  }
  if (!r) throw batonResumeError('baton:ledger', `could not read checkpoints (${lastErr || 'failed twice'})`)
  for (const e of r.entries) {
    if (e && typeof e.key === 'string') ledger.set(e.key, { size: Number(e.size) || 0, mtime: Number(e.mtime) || 0 })
  }
  log(`baton: run ${BATON_RUN_ID}, ${ledger.size} checkpoint(s) in ${RUN_DIR}`)
  return ledger
}

// Which checkpoint answers this step: its exact key, or else the newest unused
// checkpoint written for the same label (the prompt drifted, usually because an
// earlier result was reloaded with a tiny difference). Null when none.
function batonFindCheckpoint(ledger, key, label) {
  if (ledger.has(key) && !BATON_USED.has(key)) return { key, how: 'exact' }
  if (args && args.batonStrictKeys) return null
  const slug = batonSlug(label)
  const rx = new RegExp(`^${slug.replace(/[-]/g, '\\-')}-[0-9a-f]{16}(-\\d+)?$`)
  let best = null
  for (const [k, meta] of ledger) {
    if (BATON_USED.has(k) || !rx.test(k)) continue
    if (!best || meta.mtime > best.mtime) best = { key: k, mtime: meta.mtime }
  }
  return best ? { key: best.key, how: 'label' } : null
}

// Load one checkpoint's value. Returns undefined when it cannot be loaded, and
// the step then runs normally.
async function batonLoadCheckpoint(ckKey, name, schema) {
  const file = `${RUN_DIR}/${ckKey}.json`
  const prompt = `Load one saved workflow result. Do not change anything.
Run exactly: python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1]))["value"]))' ${batonShellQuote(file)}
Return what it printed as value, exactly: every field and every character, with nothing added, dropped or summarised.`
  const opts = {
    label: `baton:load:${name}`.slice(0, 80), effort: 'low',
    schema: { type: 'object', properties: { value: schema || { type: 'string' } }, required: ['value'] },
  }
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      const r = await agent(prompt, opts)
      if (r && typeof r === 'object' && 'value' in r) return r.value
    } catch (e) {
      const msg = (e && e.message) ? e.message : String(e)
      if (BATON_SETUP_ERR.test(msg)) break
    }
    log(`baton: loading the checkpoint of ${name} failed (attempt ${attempt}/3)`)
  }
  return undefined
}

// ── peer providers (Codex, Grok) ───────────────────────────────────────────
// args.peers (put there by `baton relay` from ~/.config/baton/relay.json) routes steps to other providers:
// {order: ['codex','grok'], agentTypes: ['*'], cmd: 'PYTHONPATH=... python3 -m baton'}. A step opts in or out
// with opts.peer (an array of providers, or false). A small dispatcher agent runs `baton peer run`, which reads
// the task from that agent's own transcript (nothing is retyped), runs the provider in the step's working
// directory, and writes the checkpoint. If no provider succeeds the step runs as a normal Claude agent.
function batonPeerRoute(opts) {
  if (opts.peer === false) return []
  if (Array.isArray(opts.peer)) return opts.peer
  const P = args && args.peers
  if (!P || !Array.isArray(P.order) || !P.order.length) return []
  const types = P.agentTypes || []
  const t = opts.agentType || ''
  if ((P.exclude || []).indexOf(t) >= 0) return []
  if (types.indexOf('*') >= 0 ? !!t : types.indexOf(t) >= 0) return P.order
  return []
}

async function batonPeerStep(prompt, opts, agentOpts, key, name, peers, restart) {
  const P = (args && args.peers) || {}
  const cmd = P.cmd || 'baton'
  const nonce = `${BATON_RUN_ID || 'run'}.${key}`
  const task = restart ? prompt + BATON_CONTINUE : prompt
  const schemaBlock = opts.schema ? `\n<<<BATON-PEER-SCHEMA ${nonce}>>>\n${JSON.stringify(opts.schema)}\n<<<END BATON-PEER-SCHEMA ${nonce}>>>` : ''
  const cp = RUN_DIR ? ` --checkpoint ${RUN_DIR}/${key}.json` : ''
  const run = `${cmd} peer run --nonce ${nonce} --providers ${peers.join(',')}${opts.agentType ? ` --agent-type ${opts.agentType}` : ''}${cp} --cwd "$PWD"`
  const dispatch = `You are a dispatcher for one workflow step. Do NOT do the task yourself and do not read or edit any files.
Run exactly this shell command from your current working directory, with your shell tool's longest timeout (10 minutes):

${run}

It prints either {"state": "running"} (the job is still going: run the SAME command again, as many times as it takes) or one line that starts with <<<RESULT>>>. When you get the <<<RESULT>>> line, your final reply must be that line, copied exactly and in full, and nothing else.

The task below is for the other provider; baton reads it from this message, so leave it alone.
<<<BATON-PEER-TASK ${nonce}>>>
${task}
<<<END BATON-PEER-TASK ${nonce}>>>${schemaBlock}`
  const { agentType, schema, ...rest } = agentOpts
  let r = null
  try {
    r = await agent(dispatch, { ...rest, model: 'haiku', effort: 'low', label: `${name} → ${peers.join('/')}` })
  } catch (e) {
    log(`baton: ${name}: peer dispatcher failed (${(e && e.message) || e}); running it as a Claude step`)
    return undefined
  }
  const text = typeof r === 'string' ? r : ''
  const m = text.match(/<<<RESULT>>>([\s\S]*?)<<<END RESULT>>>/)
  let res = null
  try { res = m ? JSON.parse(m[1]) : null } catch (e) { res = null }
  if (!res || !res.ok) {
    log(`baton: ${name}: no peer finished it (${res && res.errors ? res.errors.join('; ') : 'no result line'}); running it as a Claude step`)
    return undefined
  }
  if (opts.schema && (typeof res.result !== 'object' || res.result === null)) {
    log(`baton: ${name}: ${res.provider} returned no structured result; running it as a Claude step`)
    return undefined
  }
  log(`baton: ${name} done by ${res.provider} (${res.model}) in ${res.secs}s`)
  return res.result
}

async function step(prompt, opts) {
  opts = opts || {}
  const { maxResultChars, ...agentOpts } = opts // baton-only options never reach agent()
  const ledger = await batonLedger()
  const base = `${batonSlug(opts.label)}-${batonHash(prompt + JSON.stringify(opts.schema || null))}`
  const n = (BATON_SEEN.get(base) || 0) + 1
  BATON_SEEN.set(base, n)
  const key = n === 1 ? base : `${base}-${n}`
  const name = opts.label || key
  const found = RUN_DIR ? batonFindCheckpoint(ledger, key, opts.label || key) : null
  if (found) {
    BATON_USED.add(found.key)
    const value = await batonLoadCheckpoint(found.key, name, opts.schema)
    if (value !== undefined) {
      log(`baton: ${name} finished in an earlier session, reusing its checkpoint${found.how === 'label' ? ` (${found.key}, matched by label)` : ''}`)
      return value
    }
    log(`baton: ${name} has a checkpoint that could not be loaded; running the step again`)
  }
  const full = RUN_DIR ? `${prompt}

CHECKPOINT (required, last action before you return): write your final result to ${RUN_DIR}/${key}.json as a JSON object {"value": <result>}, where <result> is exactly what you return (the structured object, or your final text as a JSON string). Write it to ${RUN_DIR}/${key}.json.tmp first, then mv it into place. Create the directory if needed.` : prompt
  const peers = batonPeerRoute(opts)
  if (peers.length) {
    const viaPeer = await batonPeerStep(prompt, opts, agentOpts, key, name, peers, ledger.size > 0)
    if (viaPeer !== undefined) return viaPeer
  }
  let failures = 0, interruptions = 0, lastReason = ''
  while (failures < BATON_MAX_FAILURES && interruptions < BATON_MAX_INTERRUPTIONS) {
    // A resumed run, or any restart, may find half-finished work. The first try of
    // a fresh run keeps its prompt unchanged, so resumeFromRunId can still reuse it.
    const restart = failures + interruptions > 0 || ledger.size > 0
    let r = null, why = 'returned nothing'
    try {
      r = await agent(restart ? full + BATON_CONTINUE : full, agentOpts)
    } catch (e) {
      const msg = (e && e.message) ? e.message : String(e)
      if (BATON_SETUP_ERR.test(msg)) {
        log(`baton: ${name} threw a setup error: ${msg}`)
        throw batonResumeError(name, `failed on setup (${msg})`)
      }
      if (!BATON_REFUSAL.test(msg)) {
        failures++
        log(`baton: ${name} threw an error (failure ${failures}/${BATON_MAX_FAILURES}): ${msg}`)
        lastReason = `failed twice (last error: ${msg})`
        continue
      }
      r = null
      why = msg
    }
    if (typeof r === 'string' && BATON_REFUSAL.test(r.slice(0, 400))) {
      why = r.slice(0, 200)
      r = null
    }
    if (r !== null && r !== undefined) {
      const max = maxResultChars === undefined ? BATON_MAX_RESULT : maxResultChars
      const size = (typeof r === 'string' ? r : JSON.stringify(r) || '').length
      if (max && size > max) log(`baton: warning: ${name} returned ${size} characters (over ${max}); return file paths and short summaries instead of payloads`)
      return r
    }
    interruptions++
    log(`baton: ${name} was interrupted (${interruptions}/${BATON_MAX_INTERRUPTIONS}: ${why}); an account switch or usage limit is the usual cause. If the workflow is paused, send any message to continue`)
    lastReason = `was interrupted ${interruptions} times (last: ${why})`
  }
  throw batonResumeError(name, lastReason)
}

// Run step thunks (() => step(...)) at most `width` at a time; results keep the
// thunks' order. Fewer steps in flight means fewer to redo after a switch.
async function stepAll(thunks, opts) {
  const width = Math.max(1, Math.floor((opts && opts.width) || 4))
  const out = new Array(thunks.length)
  let next = 0, failed = null
  async function worker() {
    while (failed === null && next < thunks.length) {
      const i = next++
      try { out[i] = await thunks[i]() } catch (e) { if (failed === null) failed = e }
    }
  }
  await Promise.all(Array.from({ length: Math.min(width, thunks.length) }, worker))
  if (failed !== null) throw failed
  return out
}

// Native parallel() and pipeline() in Claude Code swallow thrown errors into
// null so downstream stages keep running on incomplete work. stepParallel() and
// stepPipeline() preserve their concurrency model while propagating the first
// unhandled failure after in-flight siblings settle.
async function stepParallel(thunks) {
  let failed = null
  const wrapped = thunks.map((fn) => async () => {
    if (failed !== null) return null
    try { return await fn() } catch (e) { if (failed === null) failed = e; throw e }
  })
  const out = typeof parallel === 'function' ? await parallel(wrapped) : await Promise.all(wrapped.map((fn) => fn().catch(() => null)))
  if (failed !== null) throw failed
  return out
}

async function stepPipeline(items, ...stages) {
  let failed = null
  const wrapped = stages.map((stage) => async (prev, item, idx) => {
    if (failed !== null) return null
    try { return await stage(prev, item, idx) } catch (e) { if (failed === null) failed = e; throw e }
  })
  let out
  if (typeof pipeline === 'function') {
    out = await pipeline(items, ...wrapped)
  } else {
    out = await Promise.all(items.map(async (item, idx) => {
      let acc = item
      for (const st of wrapped) {
        if (failed !== null) return null
        try { acc = await st(acc, item, idx) } catch (_) { return null }
        if (acc === null || acc === undefined) acc = acc ?? null
      }
      return acc
    }))
  }
  if (failed !== null) throw failed
  return out
}
// ── end baton kit ──────────────────────────────────────────────────────────
