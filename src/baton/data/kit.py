# ── baton kit v0.0.8a (agy) ─────────────────────────────────────────────────
# Lets an Antigravity (`agy`) `run_workflow` Python script survive quota limits,
# account switches, and session restarts.
# https://github.com/GrayManSam/baton
#
# When an Antigravity account hits an individual quota limit (HTTP 429 /
# RESOURCE_EXHAUSTED) or rotates sign-ins mid-workflow, in-flight `agent()`
# calls raise an error or return a limit/refusal notice, aborting the workflow.
# And because `workspace="branch"` and `workspace="share"` working copies are
# deleted as soon as an agent exits, durability requires deterministic step
# checkpoints on disk. This kit:
#   1. checkpoints every finished `step()` (and multi-turn `a = step(...);
#      await a(...)` turn) directly from Python to
#      <runRoot>/<workflow>/<runId>/<key>.json as {"value": <result>} using an
#      atomic .tmp write + os.replace — zero extra ledger-agent token cost;
#   2. records the run in <runDir>/_run.json (workflow, runId, assistant="agy",
#      argsHash, startedAt) in the exact same directory format as Claude Code;
#   3. treats None results, limit/quota/refusal notices, and transient transport
#      errors as failures, retries once, and fails fast on deterministic setup
#      errors (invalid workspace mode, invalid schema, git repo errors) with an
#      exact `run_workflow(...)` resume call;
#   4. provides `step_all(thunks, width=4)` to bound how many concurrent agents
#      are exposed to a quota/account interruption at once, plus `step_parallel`
#      and `step_pipeline` (routed by `baton apply --assistant agy`).
#
# Use `await step(prompt, schema, role=...)` wherever you would call
# `await agent(prompt, schema, role=...)` (or `a = step(...); await a(...)` for
# multi-turn agents), and pass `Args={"runId": "..."}` to `run_workflow`.
# Inject or refresh with:
#   baton apply FILE.py
# ─────────────────────────────────────────────────────────────────────────────
import asyncio as _baton_asyncio
import datetime as _baton_dt
import tempfile as _baton_tempfile
import json as _baton_json
import os as _baton_os
import re as _baton_re

try:
    _BATON_ARGS = args if isinstance(args, dict) else {}  # type: ignore[name-defined]
except NameError:
    _BATON_ARGS = {}

BATON_RUN_ID = _baton_re.sub(r"[^A-Za-z0-9._-]", "-", str(_BATON_ARGS.get("runId") or "")) if _BATON_ARGS.get("runId") else ""
if BATON_RUN_ID in (".", ".."):
    raise ValueError("baton: invalid runId")
BATON_RUN_ROOT = str(_BATON_ARGS.get("runRoot") or "__BATON_RUN_ROOT__")
BATON_NAME = "__BATON_NAME__"
RUN_DIR = str(_BATON_ARGS.get("runDir") or (f"{BATON_RUN_ROOT}/{BATON_NAME}/{BATON_RUN_ID}" if BATON_RUN_ID else ""))

BATON_REFUSAL = _baton_re.compile(
    r"hit your (?:5-hour|weekly|usage|[a-z0-9 -]*) limit|individual quota reached|"
    r"^(?:error:\s*)?(?:http(?:/\d(?:\.\d)?)?\s+429\b|429 too many requests|quota exceeded|rate limit exceeded|usage limit reached)|"
    r"resource_exhausted|belongs to another account|nothing was sent|"
    r"can't continue on your current sign-in|stored_login_refused|please upgrade your subscription",
    _baton_re.I,
)
BATON_SETUP_ERR = _baton_re.compile(
    r"not a git repository|failed to resolve base branch|worktree.*already (?:exists|checked out|registered)|"
    r"already checked out at|unsatisfiable|invalid schema|schema is required|"
    r"invalid workspace|workspace must be|unknown agent type|invalid model|unknown model|unsupported model",
    _baton_re.I,
)
BATON_MAX_RESULT = 8000
_BATON_LEDGER = None
_BATON_SEEN = {}


def _baton_log(msg):
    try:
        log(msg)  # type: ignore[name-defined]
    except NameError:
        print(msg)


def baton_hash(s):
    a, b = 0x811C9DC5, 0x01000193
    for ch in str(s):
        c = ord(ch)
        a = ((a ^ c) * 16777619) & 0xFFFFFFFF
        b = ((b ^ c) * 2246822519) & 0xFFFFFFFF
    return f"{a:08x}{b:08x}"


def baton_slug(s):
    out = _baton_re.sub(r"[^a-z0-9]+", "-", str(s or "step").lower()).strip("-")[:48]
    return out or "step"


def _baton_resume_error(label, reason):
    rid = BATON_RUN_ID or "(none set: finished steps cannot be skipped)"
    hint = (
        f" Exact call: baton runs {BATON_NAME} {BATON_RUN_ID} --resume-hint. Handoff brief: baton brief show."
        if BATON_RUN_ID
        else " Handoff brief: baton brief show."
    )
    return RuntimeError(
        f'baton: step "{label}" {reason}. Switch or refresh your account if quota was reached, then resume by '
        f're-running `run_workflow(ScriptPath=..., Args={{"runId": "{rid}"}})` so finished steps reuse their checkpoints.{hint}'
    )


def _baton_write(path, record):
    with _baton_tempfile.NamedTemporaryFile(
        mode="w", dir=RUN_DIR, encoding="utf-8", delete=False,
    ) as fh:
        try:
            _baton_json.dump(record, fh, allow_nan=False)
            fh.flush()
            _baton_os.fsync(fh.fileno())
        except BaseException:
            _baton_os.unlink(fh.name)
            raise
    try:
        _baton_os.replace(fh.name, path)
    except BaseException:
        _baton_os.unlink(fh.name)
        raise


def _baton_valid(value):
    if isinstance(value, str):
        return bool(value.strip()) and not BATON_REFUSAL.search(value.strip()[:400])
    return value is not None


def _baton_load_ledger():
    global _BATON_LEDGER
    if _BATON_LEDGER is not None:
        return _BATON_LEDGER
    ledger = {}
    if not RUN_DIR:
        _BATON_LEDGER = ledger
        return ledger
    _baton_os.makedirs(RUN_DIR, mode=0o700, exist_ok=True)
    meta_path = _baton_os.path.join(RUN_DIR, "_run.json")
    expected = {
        "workflow": BATON_NAME,
        "runId": BATON_RUN_ID,
        "assistant": "agy",
        "argsHash": baton_hash(_baton_json.dumps(_BATON_ARGS, sort_keys=True, default=str)),
    }
    cwd = _baton_os.getcwd()
    if _baton_os.path.exists(meta_path):
        try:
            with open(meta_path, encoding="utf-8") as fh:
                meta = _baton_json.load(fh)
        except (OSError, ValueError) as exc:
            raise RuntimeError("baton: unreadable run metadata. Choose a new runId") from exc
        if (not isinstance(meta, dict) or meta.get("cwd", cwd) != cwd
                or any(meta.get(k) != v for k, v in expected.items())):
            raise RuntimeError("baton: different workspace, workflow, assistant or arguments. Choose a new runId")
    else:
        if any(name.endswith(".json") for name in _baton_os.listdir(RUN_DIR)):
            raise RuntimeError("baton: checkpoints without metadata. Choose a new runId")
        started = _baton_dt.datetime.now(_baton_dt.timezone.utc).isoformat(timespec="seconds")
        _baton_write(meta_path, dict(expected, startedAt=started, cwd=cwd))
    for base in _baton_os.listdir(RUN_DIR):
        if base.startswith("_") or not base.endswith(".json"):
            continue
        p = _baton_os.path.join(RUN_DIR, base)
        if _baton_os.path.islink(p) or not _baton_os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8") as fh:
                v = _baton_json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(v, dict) and _baton_valid(v.get("value")):
            ledger[base[:-5]] = v["value"]
    _BATON_LEDGER = ledger
    _baton_log(f"baton: run {BATON_RUN_ID}, {len(ledger)} checkpoint(s) in {RUN_DIR}")
    return ledger


def _baton_status(status):
    if RUN_DIR:
        path = _baton_os.path.join(RUN_DIR, "_run.json")
        with open(path, encoding="utf-8") as fh:
            meta = _baton_json.load(fh)
        if meta.get("status") != status:
            _baton_write(path, dict(meta, status=status))


def baton_complete():
    """Mark an explicitly successful workflow after all its steps have finished."""
    _baton_load_ledger()
    _baton_status("completed")


def _baton_save_checkpoint(key, value):
    if not RUN_DIR:
        return
    dst = _baton_os.path.join(RUN_DIR, f"{key}.json")
    _baton_write(dst, {"value": value})
    if _BATON_LEDGER is not None:
        _BATON_LEDGER[key] = value


def _baton_next_key(title, prompt_sig, schema_obj):
    schema_sig = _baton_json.dumps(schema_obj, sort_keys=True, default=str) if schema_obj is not None else "null"
    base = f"{baton_slug(title)}-{baton_hash(str(prompt_sig) + schema_sig)}"
    n = _BATON_SEEN.get(base, 0) + 1
    _BATON_SEEN[base] = n
    return base if n == 1 else f"{base}-{n}"


def _baton_check_size(name, value, max_chars):
    limit = BATON_MAX_RESULT if max_chars is None else max_chars
    if not limit:
        return
    text = value if isinstance(value, str) else (_baton_json.dumps(value, default=str) or "")
    if len(text) > limit:
        _baton_log(
            f"baton: warning: {name} returned {len(text)} characters (over {limit}); "
            "return file paths and short summaries instead of payloads"
        )


async def _baton_exec_turn(name, key, schema_obj, max_chars, invoke_coro_fn):
    if schema_obj is None:
        raise _baton_resume_error(name, "failed on setup (schema is required in Antigravity run_workflow)")
    ledger = _baton_load_ledger()
    if key in ledger:
        _baton_log(f"baton: {name} finished in an earlier session, reusing its checkpoint")
        return ledger[key]
    _baton_status("running")
    last_reason = "failed twice"
    for attempt in (1, 2):
        try:
            r = await invoke_coro_fn()
        except Exception as exc:
            msg = str(exc)
            _baton_log(f"baton: {name} raised an error (attempt {attempt}/2): {msg}")
            if BATON_SETUP_ERR.search(msg):
                _baton_status("failed")
                raise _baton_resume_error(name, f"failed on setup ({msg})") from exc
            if BATON_REFUSAL.search(msg):
                last_reason = f"hit quota or account limit ({msg})"
            else:
                last_reason = f"failed twice (last error: {msg})"
            continue
        if _baton_valid(r):
            _baton_save_checkpoint(key, r)
            _baton_check_size(name, r, max_chars)
            return r
        last_reason = "failed twice (empty response or limit notice)"
        _baton_log(
            f"baton: {name} returned nothing or a limit notice (attempt {attempt}/2); "
            "an account switch or quota limit is the usual cause"
        )
    _baton_status("failed")
    raise _baton_resume_error(name, last_reason)


class _BatonStepHandle:
    """Lazy single-turn awaitable AND multi-turn callable wrapper around Antigravity's `agent()`."""

    def __init__(self, prompt=None, schema=None, *, role=None, label=None, type_name="self",
                 workspace="inherit", model=None, max_result_chars=None, **extra):
        self._prompt = prompt
        self._schema = schema
        self._role = role or label
        self._label = label or role
        self._type_name = type_name
        self._workspace = workspace
        self._model = model
        self._max_chars = max_result_chars
        self._extra = extra
        self._raw_agent = None
        self._single_task = None
        self._turn_idx = 0
        self._history = []
        self.conversation_id = None

    def _agent_kwargs(self, include_schema=False, schema_override=None):
        kw = {"type_name": self._type_name, "workspace": self._workspace}
        if self._role is not None:
            kw["role"] = self._role
        if self._model is not None:
            kw["model"] = self._model
        if include_schema:
            kw["schema"] = self._schema if schema_override is None else schema_override
        kw.update(self._extra)
        return kw

    async def _run_once(self):
        title = self._label or "step"
        key = _baton_next_key(title, self._prompt or "", self._schema)
        name = self._label or key

        async def _call():
            a = agent(self._prompt, **self._agent_kwargs(include_schema=True))  # type: ignore[name-defined]
            try:
                res = await a
                self.conversation_id = getattr(a, "conversation_id", None)
                return res
            finally:
                if self.conversation_id is None:
                    self.conversation_id = getattr(a, "conversation_id", None)

        return await _baton_exec_turn(name, key, self._schema, self._max_chars, _call)

    def __await__(self):
        if self._turn_idx > 0:
            raise RuntimeError("baton: a multi-turn step() handle cannot be awaited directly after calling it")
        if self._single_task is None:
            self._single_task = _baton_asyncio.ensure_future(self._run_once())
        return self._single_task.__await__()

    def __call__(self, turn_prompt, schema=None, *, label=None, max_result_chars=None):
        if self._single_task is not None:
            raise RuntimeError("baton: an awaited single-turn step() handle cannot also be called for multiple turns")
        self._turn_idx += 1
        t_num = self._turn_idx
        eff_schema = self._schema if schema is None else schema
        eff_max = self._max_chars if max_result_chars is None else max_result_chars
        turn_title = label or (f"{self._label}-turn-{t_num}" if self._label else f"turn-{t_num}")

        async def _run_turn():
            prior_sig = _baton_json.dumps(self._history, sort_keys=True, default=str)
            sig = f"{self._prompt or ''}\n--turn:{t_num}--\n{prior_sig}\n{turn_prompt}"
            key = _baton_next_key(turn_title, sig, eff_schema)
            name = turn_title
            invoked = False

            async def _invoke():
                nonlocal invoked
                # A failed handle may belong to an interrupted conversation.
                if invoked:
                    self._raw_agent = None
                invoked = True
                if self._raw_agent is None:
                    standing = self._prompt or ""
                    if self._history:
                        # Rehydrate prior checkpointed turns if an earlier turn came from disk in this run
                        recap = "\n\n".join(
                            f"[Completed turn {idx}]\nPrompt: {tp}\nYour result: {_baton_json.dumps(tr, default=str)}"
                            for idx, (tp, tr) in enumerate(self._history, 1)
                        )
                        standing = (f"{standing}\n\nPrior completed turns in this session:\n{recap}").strip()
                    self._raw_agent = agent(  # type: ignore[name-defined]
                        standing or None,
                        **self._agent_kwargs(include_schema=(self._schema is not None)),
                    )
                res = await self._raw_agent(turn_prompt, eff_schema)
                self.conversation_id = getattr(self._raw_agent, "conversation_id", None)
                return res

            val = await _baton_exec_turn(name, key, eff_schema, eff_max, _invoke)
            if not invoked:
                # A cached intermediate turn was absent from the live conversation.
                self._raw_agent = None
            self._history.append((turn_prompt, val))
            return val

        return _run_turn()


def step(prompt=None, schema=None, role=None, type_name="self", workspace="inherit",
         model=None, *, label=None, max_result_chars=None, **extra):
    return _BatonStepHandle(
        prompt,
        schema,
        role=role,
        label=label,
        type_name=type_name,
        workspace=workspace,
        model=model,
        max_result_chars=max_result_chars,
        **extra,
    )


async def step_all(thunks, opts=None, *, width=None):
    """Run zero-arg step thunks (`lambda: step(...)`) at most `width` at a time, preserving item order."""
    thunks = list(thunks)
    if not thunks:
        return []
    w = width if width is not None else ((opts or {}).get("width") if isinstance(opts, dict) else 4)
    w = max(1, int(w or 4))
    out = [None] * len(thunks)
    nxt = 0
    failed = None

    async def _worker():
        nonlocal nxt, failed
        while failed is None and nxt < len(thunks):
            i = nxt
            nxt += 1
            try:
                out[i] = await thunks[i]()
            except Exception as exc:
                if failed is None:
                    failed = exc

    await _baton_asyncio.gather(*(_worker() for _ in range(min(w, len(thunks)))))
    if failed is not None:
        raise failed
    return out


async def step_parallel(items, fn=None):
    """Fail-fast parallel barrier compatible with both AGY `parallel(items, fn)` and thunk lists."""
    items = list(items)
    if not items:
        return []
    if fn is None:
        return await step_all(items, width=len(items))
    failed = None

    async def _wrapped(item):
        nonlocal failed
        if failed is not None:
            return None
        try:
            return await fn(item)
        except Exception as exc:
            if failed is None:
                failed = exc
            raise

    if "parallel" in globals() and callable(globals()["parallel"]):
        out = await globals()["parallel"](items, _wrapped)
    else:
        out = await _baton_asyncio.gather(*(_wrapped(x) for x in items))
    if failed is not None:
        raise failed
    return out


async def step_pipeline(items, *stages):
    """Fail-fast sequential pipeline compatible with AGY `pipeline(items, fn)` and multi-stage chains."""
    items = list(items)
    if not items or not stages:
        return items
    if len(stages) == 1 and "pipeline" in globals() and callable(globals()["pipeline"]):
        fn = stages[0]
        failed = None

        async def _wrapped(item):
            nonlocal failed
            if failed is not None:
                return None
            try:
                return await fn(item)
            except Exception as exc:
                if failed is None:
                    failed = exc
                raise

        out = await globals()["pipeline"](items, _wrapped)
        if failed is not None:
            raise failed
        return out

    out = []
    for item in items:
        acc = item
        for st in stages:
            acc = await st(acc)
        out.append(acc)
    return out


stepAll = step_all
stepParallel = step_parallel
stepPipeline = step_pipeline
# ── end baton kit ────────────────────────────────────────────────────────────
