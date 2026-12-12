// ── baton kit v0.0.2a ─────────────────────────────────────────────────────
// Lets a Claude Code workflow survive account switches and session changes.
// https://github.com/GrayManSam/baton
//
// When the Claude login changes under a running session (for example after an
// account switcher rotates accounts), Claude Code refuses that session's
// requests until the user sends one message. Agents that are in flight then
// return null, or return a limit notice as if it were their answer. This kit:
//   1. checkpoints every finished step to <runRoot>/<workflow>/<runId>/<key>.json,
//      written by the agent itself as its last action, so any later session on
//      any account can rerun the workflow with the same args.runId and skip
//      finished steps;
//   2. treats null results and limit/refusal notices as failures, retries once,
//      then stops with a message that says how to resume;
//   3. records the run in <runDir>/_run.json (workflow, runId, argsHash,
//      startedAt) and warns in the log when a step returns more than
//      opts.maxResultChars characters (default 8000), since big results fill
//      the orchestrator's context;
//   4. offers stepAll(thunks, {width}) to run steps in parallel, at most
//      `width` at a time, so a switch can only interrupt that many.
//
// Use step(prompt, opts) wherever you would call agent(prompt, opts), and start
// the workflow with args.runId. Without a runId, checkpoints are off and step()
// is agent() plus the retry. Inject or refresh this block with: baton apply FILE.js
// ───────────────────────────────────────────────────────────────────────────
const BATON_RUN_ID = (args && args.runId) ? String(args.runId).replace(/[^A-Za-z0-9._-]/g, '-') : ''
const BATON_RUN_ROOT = (args && args.runRoot) || '__BATON_RUN_ROOT__'
const BATON_NAME = '__BATON_NAME__' // the workflow runtime strips `meta`, so `baton apply` bakes the name in
const RUN_DIR = (args && args.runDir) || (BATON_RUN_ID ? `${BATON_RUN_ROOT}/${BATON_NAME}/${BATON_RUN_ID}` : '')
// Limit and account notices sometimes come back as an agent's final text.
const BATON_REFUSAL = /hit your (5-hour|weekly|usage|[a-z0-9 -]*) limit|belongs to another account|nothing was sent|can't continue on your current sign-in/i
const BATON_MAX_RESULT = 8000
let BATON_LEDGER = null // a promise, so steps started together share one ledger read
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

function batonLedger() {
  if (!BATON_LEDGER) BATON_LEDGER = batonReadLedger()
  return BATON_LEDGER
}

async function batonReadLedger() {
  const ledger = new Map()
  if (!RUN_DIR) return ledger
  // The runtime has no clock or file access, so the reader also records _run.json
  // (once) with the start time taken by python.
  const r = await agent(`Read the checkpoint ledger of a workflow run. Do not change anything else.
Run exactly: python3 -c 'import json,glob,os,sys,datetime; d=sys.argv[1]; os.makedirs(d,exist_ok=True); out=[]
m=os.path.join(d,"_run.json")
if not os.path.exists(m):
    t=m+".tmp"
    with open(t,"w") as f: json.dump({"workflow":sys.argv[2],"runId":sys.argv[3],"argsHash":sys.argv[4],"startedAt":datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")},f)
    os.replace(t,m)
for p in sorted(glob.glob(os.path.join(d,"*.json"))):
    try: v=json.load(open(p))
    except Exception: continue
    if isinstance(v,dict) and "value" in v: out.append({"key":os.path.basename(p)[:-5],"json":json.dumps(v["value"])})
print(json.dumps(out))' '${RUN_DIR}' '${BATON_NAME}' '${BATON_RUN_ID}' '${batonHash(JSON.stringify(args || null))}'
Return the printed list as entries, copying every key and json string exactly.`, {
    label: 'baton:ledger', effort: 'low',
    schema: { type: 'object', properties: { entries: { type: 'array', items: { type: 'object', properties: { key: { type: 'string' }, json: { type: 'string' } }, required: ['key', 'json'] } } }, required: ['entries'] },
  })
  for (const e of (r && r.entries) || []) {
    try { ledger.set(e.key, JSON.parse(e.json)) } catch (_) { /* unreadable checkpoint: that step reruns */ }
  }
  log(`baton: run ${BATON_RUN_ID}, ${ledger.size} checkpoint(s) in ${RUN_DIR}`)
  return ledger
}

async function step(prompt, opts) {
  opts = opts || {}
  const { maxResultChars, ...agentOpts } = opts // baton-only options never reach agent()
  const ledger = await batonLedger()
  const base = `${batonSlug(opts.label)}-${batonHash(prompt + JSON.stringify(opts.schema || null))}`
  const n = (BATON_SEEN.get(base) || 0) + 1
  BATON_SEEN.set(base, n)
  const key = n === 1 ? base : `${base}-${n}`
  if (ledger.has(key)) {
    log(`baton: ${opts.label || key} finished in an earlier session, reusing its checkpoint`)
    return ledger.get(key)
  }
  const full = RUN_DIR ? `${prompt}

CHECKPOINT (required, last action before you return): write your final result to ${RUN_DIR}/${key}.json as a JSON object {"value": <result>}, where <result> is exactly what you return (the structured object, or your final text as a JSON string). Write it to ${RUN_DIR}/${key}.json.tmp first, then mv it into place. Create the directory if needed.` : prompt
  for (let attempt = 1; attempt <= 2; attempt++) {
    const r = await agent(full, agentOpts)
    const refused = typeof r === 'string' && BATON_REFUSAL.test(r.slice(0, 400))
    if (r !== null && r !== undefined && !refused) {
      const max = maxResultChars === undefined ? BATON_MAX_RESULT : maxResultChars
      const size = (typeof r === 'string' ? r : JSON.stringify(r) || '').length
      if (max && size > max) log(`baton: warning: ${opts.label || key} returned ${size} characters (over ${max}); return file paths and short summaries instead of payloads`)
      return r
    }
    log(`baton: ${opts.label || key} returned nothing or a limit notice (attempt ${attempt}/2); an account switch or usage limit is the usual cause`)
  }
  const hint = BATON_RUN_ID ? ` Exact call: baton runs ${BATON_NAME} ${BATON_RUN_ID} --resume-hint. Handoff brief: baton brief show.` : ' Handoff brief: baton brief show.'
  throw new Error(`baton: step "${opts.label || key}" failed twice. Send any message to re-link the session to the current account, then resume: same session -> Workflow({scriptPath, resumeFromRunId}); new session -> run the workflow again with args.runId "${BATON_RUN_ID || '(none set: finished steps cannot be skipped)'}".${hint}`)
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
// ── end baton kit ──────────────────────────────────────────────────────────
