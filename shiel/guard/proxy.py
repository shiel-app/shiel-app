"""The API proxy's side of the context guard: per-model facts, the summary store, compaction jobs, stats.

api_proxy.py makes one GuardHost per server and, for each model request, calls

    prep = host.prepare(path, doc, headers, cfg, endpoint, api_key, keepalive)

after it has a model endpoint (a broker lease, or the single upstream) and before it forwards the request:
  prep.doc       the request to send (the original object when the guard changed nothing)
  prep.filter    a ReplyFilter for the reply, or None: feed(bytes) -> bytes, flush() -> bytes, .stopped.
                 It strips the guard's invisible separators and, on a stream at the "full" level, ends a
                 reply that degenerates into repeating itself (repeat.StreamGuard): when .stopped turns
                 True, write what feed returned, end the response and close the upstream connection
                 (that makes llama-server stop generating).
  prep.error     (status, body) to answer instead of forwarding: the prompt can't fit even after compaction.
                 The body is the harness's own "prompt is too long" error, so Claude Code compacts and retries.

Compaction ("pause the reply to compact"): when apply() returns a Job, prepare() runs it before forwarding.
A summary job asks the same model endpoint for a summary (non-streaming, see compact.py); meanwhile
keepalive(text) is called every few seconds so a streaming caller can send SSE comments. Then apply()
runs again on the original request; it now finds the stored entry, so this and every later request of the
session render the same way.

Model facts (per endpoint, probed once in the background; defaults until then):
  n_ctx     GET /props default_generation_settings.n_ctx (per slot); on another kind of server, the size
            its model listing reports (shiel/runtime/compat.py: vLLM/SGLang max_model_len, LM Studio)
  special   tokens.Special.probe over POST /tokenize ({"content"}; {"prompt", "add_special_tokens": false}
            on the broker's "omlx" engine, whose /tokenize is vLLM-style), plus the media marker from /props

Other model servers: a summary request goes through compat.adapt_chat when compat.CACHE knows the endpoint
as an "openai" server (vLLM, Ollama, ...) or the broker's "omlx" engine, so it carries no llama-server-only fields
(an "omlx" summary keeps its "lora", so it reuses the request's adapter and cached prefix).

Freehand sessions: Code mode sends X-Shiel-Context-Dir (its per-session temp folder, writable inside the
agent's sandbox). session_for() accepts it only from a local caller (no Cloudflare headers) and only when the
folder exists inside Code mode's own state folder (config dir "code-agents") or a "self_manage_roots" entry;
the guard then keeps the model's editable context file there (freehand.py).

Context size: context_size() is what api_proxy.py sends as the `X-Shiel-Context-Size` response header on
/v1/chat/completions: budget.window() (the "window" setting, else the cached per-slot n_ctx, capped at the
native 262144), or 0 (no header) when neither is known. It never blocks: it reads the cached facts, and works
the same when the guard is off for the request.

GET /api/runtime/guard (master key) returns stats() — counters and the last requests' notes.

Standard library only.
"""
import collections
import http.client
import json
import logging
import os
import threading
import time
import urllib.parse

import shiel.guard as guard
from shiel.runtime import compat

log = logging.getLogger("shiel.guard")

ENDPOINTS = {"/v1/messages": guard.ANTHROPIC, "/v1/chat/completions": guard.OPENAI,
             "/chat/completions": guard.OPENAI}
SUMMARY_TIMEOUT = 900        # seconds for one summary call
FAILED_JOB_PAUSE = 600       # seconds before a compaction that failed is tried again for the same history
REPROBE_S = 60               # seconds before model facts are probed again after a failure
MAX_JOBS = 2                 # compaction jobs per request (a mask, then a summary)
KEEPALIVE_S = 4.0


def fmt_for(path):
    return ENDPOINTS.get(path)


class ReplyFilter:
    """tokens.OutputFilter, then (streams only) repeat.StreamGuard."""

    def __init__(self, out_filter=None, stream_guard=None):
        self.of = out_filter
        self.sg = stream_guard
        self.stopped = False

    def feed(self, data):
        if self.stopped:
            return b""
        out = self.of.feed(data) if self.of is not None else data
        if self.sg is not None and out:
            try:
                out2, stop = self.sg.feed(out)
            except Exception:  # noqa: BLE001  (a guard bug must not cut a reply: stop watching instead)
                log.exception("guard: stream guard failed; passing the reply through")
                self.sg, held = None, out
                return held
            out = out2
            if stop:
                self.stopped = True
        return out

    def flush(self):
        if self.stopped:
            return b""
        out = self.of.flush() if self.of is not None else b""
        if self.sg is None:
            return out
        try:
            if out:
                out, stop = self.sg.feed(out)
                if stop:
                    self.stopped = True
                    return out
            return out + self.sg.flush()
        except Exception:  # noqa: BLE001
            log.exception("guard: stream guard failed at the end of a reply")
            return out


class Prepared:
    __slots__ = ("doc", "filter", "error", "level", "notes")

    def __init__(self, doc, filter=None, error=None, level="off", notes=None):
        self.doc = doc
        self.filter = filter
        self.error = error
        self.level = level
        self.notes = notes or {}


def _post(endpoint, path, body, api_key, timeout):
    u = urllib.parse.urlsplit(endpoint)
    conn = (http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection)(
        u.hostname, u.port, timeout=timeout)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
        conn.request("POST" if body is not None else "GET", (u.path.rstrip("/") + path), body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}: {raw[:300]!r}")
        return json.loads(raw)
    finally:
        conn.close()


def reply_text(obj, fmt):
    """The text of a non-streaming reply (thinking left out)."""
    if fmt == guard.ANTHROPIC:
        return "".join(b.get("text") or "" for b in obj.get("content") or [] if b.get("type") == "text")
    ch = (obj.get("choices") or [{}])[0]
    return (ch.get("message") or {}).get("content") or ""


class GuardHost:
    """probe=False (tests, make_server) never contacts the model server for facts: built-in defaults."""

    def __init__(self, store_dir=None, probe=False):
        from shiel.guard import compact
        self.store = compact.Store(store_dir)
        self.probe = probe
        self._facts = {}
        self._lock = threading.Lock()
        self.counts = collections.Counter()
        self.recent = collections.deque(maxlen=50)
        self._failed = {}                     # job key -> monotonic time it failed (don't retry at once)
        self._running = {}                    # job key -> Event: one compaction per history at a time

    # -- model facts
    def facts(self, endpoint, api_key):
        """{"n_ctx": int, "special": tokens.Special | None} for a model endpoint; probes in the background."""
        with self._lock:
            f = self._facts.get(endpoint)
            stale = f is not None and f["special"] is None and not f.get("busy") \
                and time.monotonic() - f.get("at", 0) > REPROBE_S
            if f is None or stale:
                if f is None:
                    f = self._facts[endpoint] = {"n_ctx": 0, "special": None}
                f["at"] = time.monotonic()
                if not self.probe:
                    return f
                f["busy"] = True
                threading.Thread(target=self._probe, args=(endpoint, api_key, f),
                                 name="shiel-guard-probe", daemon=True).start()
            return f

    def context_size(self, path, cfg, endpoint, api_key):
        """Effective context window in tokens for X-Shiel-Context-Size on a chat-completions reply, or 0
        when unknown (or another endpoint). Cached facts only: the probe, if due, runs in the background."""
        if fmt_for(path) != guard.OPENAI:
            return 0
        try:
            from shiel.guard import budget
            s = guard.settings(cfg)
            n = int(self.facts(endpoint, api_key)["n_ctx"] or 0) if endpoint else 0
            if not (budget._int(s.get("window")) > 0 or n > 0):
                return 0
            return int(budget.window(guard.Ctx("off", "", s, n_ctx=n)))
        except Exception:  # noqa: BLE001  (a header is never worth failing a request)
            log.exception("guard: context size failed")
            return 0

    def _probe(self, endpoint, api_key, f):
        from shiel.guard import tokens
        extra = []
        try:
            props = _post(endpoint, "/props", None, api_key, 10)
            f["n_ctx"] = int((props.get("default_generation_settings") or {}).get("n_ctx") or 0)
            if isinstance(props.get("media_marker"), str):
                extra.append(props["media_marker"])
        except Exception as e:  # noqa: BLE001
            log.info("guard: no /props from %s (%s)", endpoint, e)
        if not f["n_ctx"]:
            try:
                f["n_ctx"] = int(compat.CACHE.get(endpoint, api_key)["n_ctx"] or 0)
            except Exception as e:  # noqa: BLE001
                log.info("guard: no context size from %s (%s)", endpoint, e)

        omlx = compat.CACHE.peek(endpoint)["kind"] == "omlx"

        def tokenize(text):
            # llama-server takes {"content"}; the oMLX fork's vLLM-style /tokenize takes {"prompt"} (422 else)
            body = {"prompt": text, "add_special_tokens": False} if omlx else {"content": text}
            try:
                return [t if isinstance(t, int) else t.get("id")
                        for t in _post(endpoint, "/tokenize", body, api_key, 10).get("tokens") or []]
            except Exception:  # noqa: BLE001
                return None
        try:
            if tokenize("<|im_end|>") is not None:     # the server answers: probe (else try again later)
                f["special"] = tokens.Special.probe(tokenize, extra=extra)
        except Exception as e:  # noqa: BLE001
            log.info("guard: special-token probe failed on %s (%s)", endpoint, e)
        finally:
            f["busy"] = False
            f["at"] = time.monotonic()

    # -- one request
    def prepare(self, path, doc, headers, cfg, endpoint, api_key, keepalive=None):
        fmt = fmt_for(path)
        if fmt is None or not isinstance(doc, dict):
            return Prepared(doc)
        try:
            return self._prepare(fmt, doc, headers, cfg, endpoint, api_key, keepalive)
        except Exception as e:  # noqa: BLE001  (never into the request path; never unchecked tokens either)
            log.exception("guard: prepare failed; neutralizing the raw request")
            from shiel.guard import tokens
            try:
                new, _ = tokens.neutralize_json(doc)
            except Exception:  # noqa: BLE001
                return Prepared(doc, error=_refusal(fmt), notes={"refused": 1})
            return Prepared(new, ReplyFilter(tokens.OutputFilter()), None, "safe", {"error": str(e)[:200]})

    def _prepare(self, fmt, doc, headers, cfg, endpoint, api_key, keepalive):
        s = guard.settings(cfg)
        if _header(headers, "cf-ray") or _header(headers, "cf-connecting-ip"):
            # Through the tunnel: a client can't switch the guard off or pick its profile.
            headers = {k: v for k, v in headers.items() if k.lower() not in ("x-shiel-guard", "x-shiel-profile")}
        source = guard.detect_source(headers, doc)
        level = guard.level_for(source, headers, s)
        if level == "off":
            return Prepared(doc)
        from shiel.guard import budget, tokens
        f = self.facts(endpoint, api_key) if endpoint else {"n_ctx": 0, "special": None}
        profile = guard.profile_for(doc.get("model"), headers, s, source)
        session = session_for(headers, s) if profile == "freehand" else None
        ctx = guard.Ctx(level, source, s, n_ctx=f["n_ctx"], store=self.store, special=f["special"],
                        profile=profile, session=session)
        res = guard.apply(doc, fmt, ctx)
        jobs = 0
        while res.job is not None and jobs < MAX_JOBS and not res.reject:
            jobs += 1
            if not self._run_job(res.job, fmt, endpoint, api_key, keepalive):
                break
            res = guard.apply(doc, fmt, ctx)
        self._record(source, level, res)
        error = None
        if res.reject:
            error = _refusal(fmt)
        elif res.over:      # still too long (no job, or the compaction failed): the harness compacts itself
            error = budget.too_long_error(fmt, *res.over)
        out = res.doc if (res.changed or res.doc is not doc) else doc
        sg = None
        if level == "full" and s.get("repeat_guard", True) and doc.get("stream"):
            from shiel.guard import repeat
            sg = repeat.StreamGuard(fmt)
        of = tokens.OutputFilter() if s.get("neutralize", True) else None
        filt = ReplyFilter(of, sg) if (of is not None or sg is not None) else None
        return Prepared(out, filt, error, level, res.notes)

    def _run_job(self, job, fmt, endpoint, api_key, keepalive):
        """Run a compaction job (one per history at a time; a failed one waits FAILED_JOB_PAUSE)."""
        key = (getattr(job, "kind", ""), getattr(job, "key", None) or id(job))
        with self._lock:
            failed = self._failed.get(key)
            if failed is not None and time.monotonic() - failed < FAILED_JOB_PAUSE:
                return False
            ev = self._running.get(key)
            mine = ev is None
            if mine:
                ev = self._running[key] = threading.Event()
        if not mine:   # the same history is being compacted for another request (a retry): wait for it
            t0 = time.monotonic()
            while not ev.wait(KEEPALIVE_S):
                if keepalive:
                    try:
                        keepalive(f"Shiel is compacting the conversation ({int(time.monotonic() - t0)} s)")
                    except Exception:  # noqa: BLE001
                        pass
            with self._lock:
                return key not in self._failed
        ok = False
        try:
            ok = self._run_job_now(job, fmt, endpoint, api_key, keepalive)
        finally:
            with self._lock:
                if ok:
                    self._failed.pop(key, None)
                else:
                    self._failed[key] = time.monotonic()
                self._running.pop(key, None)
            ev.set()
        return ok

    def _run_job_now(self, job, fmt, endpoint, api_key, keepalive):
        def summarize(req, req_fmt):
            p = "/v1/messages" if req_fmt == guard.ANTHROPIC else "/v1/chat/completions"
            kind = compat.CACHE.peek(endpoint)["kind"]
            if req_fmt != guard.ANTHROPIC and kind in compat.ADAPTED_KINDS:
                req = compat.adapt_chat(req, kind)
            return reply_text(_post(endpoint, p, req, api_key, SUMMARY_TIMEOUT), req_fmt)

        box = {"ok": False, "msg": "Shiel is compacting the conversation"}

        def progress(msg):
            box["msg"] = msg

        def work():
            try:
                job.run(summarize, on_progress=progress)
                box["ok"] = True
            except Exception as e:  # noqa: BLE001
                log.warning("guard: compaction failed (%s: %s)", e.__class__.__name__, e)
                with self._lock:
                    self.counts["compaction_failed"] += 1

        t = threading.Thread(target=work, name="shiel-guard-compact", daemon=True)
        t0 = time.monotonic()
        t.start()
        while t.is_alive():
            t.join(KEEPALIVE_S)
            if t.is_alive() and keepalive:
                try:
                    keepalive(f"{box['msg']} ({int(time.monotonic() - t0)} s)")
                except Exception:  # noqa: BLE001
                    pass
        if box["ok"]:
            with self._lock:
                self.counts[f"job_{job.kind}"] += 1
            log.info("guard: %s job done in %.1f s", job.kind, time.monotonic() - t0)
        return box["ok"]

    def _record(self, source, level, res):
        with self._lock:
            self.counts["requests"] += 1
            for k, v in (res.notes or {}).items():
                self.counts[k] += v
            if res.error:
                self.counts["errors"] += 1
            if res.notes or res.error:
                self.recent.append({"at": int(time.time()), "source": source, "level": level,
                                    "notes": res.notes, "ms": res.ms, "error": res.error})

    def stats(self):
        with self._lock:
            return {"counts": dict(self.counts), "recent": list(self.recent),
                    "models": {ep: {"n_ctx": f["n_ctx"], "special_probed": f["special"] is not None}
                               for ep, f in self._facts.items()}}


def _refusal(fmt):
    msg = "Shiel's context guard couldn't check this request, so it wasn't sent to the model."
    if fmt == guard.ANTHROPIC:
        return 400, {"type": "error", "error": {"type": "invalid_request_error", "message": msg}}
    return 400, {"error": {"message": msg, "type": "invalid_request_error", "code": 400}}


def _header(headers, name):
    return next((v for k, v in (headers or {}).items() if k.lower() == name), "") or ""


def session_for(headers, s):
    """{"id", "dir"} for a freehand context file, or None (see the module docstring)."""
    import hashlib
    import hostos
    if _header(headers, "cf-ray") or _header(headers, "cf-connecting-ip"):
        return None
    want = _header(headers, "x-shiel-context-dir").strip()
    if not want or not os.path.isabs(want):
        return None
    real = os.path.realpath(want)
    roots = [hostos.config_path("code-agents")] + [os.path.expanduser(r) for r in s.get("self_manage_roots") or []
                                                   if isinstance(r, str) and r.strip()]
    for root in roots:
        root = os.path.realpath(root)
        if real.startswith(root + os.sep) and os.path.isdir(real) and not os.path.islink(want):
            return {"id": hashlib.sha256(real.encode()).hexdigest()[:16], "dir": real}
    return None


def default_store_dir():
    import hostos
    return os.path.join(hostos.cache_dir("Shiel"), "context-guard")
