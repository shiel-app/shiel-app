"""A small MCP client: Streamable HTTP, the older HTTP+SSE transport, and stdio.

Standard library only. One Session talks to one server: initialize, then tools/list, prompts/list,
prompts/get and tools/call. Remote addresses go through the same public-address check as fetch_url
(tools._public_ip), unless the caller allows private ones (admins only, see connectors.py).

Errors: AuthRequired (the server answered 401/403: sign in or fix the token; carries the
WWW-Authenticate header) and McpError (anything else, with a message fit for the user).
"""
import http.client
import itertools
import json
import os
import queue
import shlex
import socket
import ssl
import subprocess
import threading
import time
import urllib.parse

import hostos
from shiel.chat import tools

PROTOCOL = "2025-06-18"
CLIENT = {"name": "shiel", "title": "Shiel", "version": "1.0"}
CONNECT_TIMEOUT = 15
READ_TIMEOUT = 180          # one tool call may take a while
MAX_MESSAGE = 8 * 1024 * 1024
UA = "shiel-mcp/1.0"


class McpError(Exception):
    never_sent = False      # True only when the request provably never reached the server (safe to send again)


class AuthRequired(McpError):
    def __init__(self, status, www=""):
        super().__init__("This server needs you to sign in." if status == 401 else "This server refused the credentials.")
        self.status = status
        self.www = www or ""


def check_url(url, allow_private=False):
    """A normalized http(s) URL, or McpError."""
    url = str(url or "").strip()
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise McpError("The address must start with https://")
    if p.username or p.password:
        raise McpError("Put credentials in a header, not in the address.")
    if p.scheme == "http" and not allow_private:
        raise McpError("Only https:// addresses can be added.")
    if not allow_private:
        try:
            tools._public_ip(p.hostname, p.port or (443 if p.scheme == "https" else 80))
        except tools.ToolError as e:
            raise McpError(str(e)[:1].upper() + str(e)[1:] + ".")
    return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path or "/", p.query, ""))


def _connection(url, allow_private, timeout):
    p = urllib.parse.urlsplit(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    if allow_private:
        cls = http.client.HTTPSConnection if p.scheme == "https" else http.client.HTTPConnection
        kw = {"context": ssl.create_default_context()} if p.scheme == "https" else {}
        return cls(p.hostname, port, timeout=timeout, **kw)
    if p.scheme == "https":
        return tools._PinnedHTTPS(p.hostname, port, timeout=timeout, context=ssl.create_default_context())
    return tools._PinnedHTTP(p.hostname, port, timeout=timeout)


def _target(url):
    p = urllib.parse.urlsplit(url)
    return (p.path or "/") + (f"?{p.query}" if p.query else "")


def _sse_events(resp, deadline=None):
    """Yields (event, data) from a text/event-stream response.
    One event's data may not exceed MAX_MESSAGE in total, and `deadline` (a time.monotonic() value)
    ends the stream with McpError even if the server keeps sending comments or other messages."""
    event, data, size = "message", [], 0
    while True:
        if deadline is not None and time.monotonic() > deadline:
            raise McpError("The server took too long to answer.")
        try:
            line = resp.readline(MAX_MESSAGE)
        except (socket.timeout, TimeoutError):
            raise McpError("The server stopped answering.")
        if not line:
            if data:
                yield event, "\n".join(data)
            return
        line = line.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data, size = "message", [], 0
        elif line.startswith(":"):
            continue
        else:
            k, _, v = line.partition(":")
            v = v[1:] if v.startswith(" ") else v
            if k == "event":
                event = v or "message"
            elif k == "data":
                size += len(v) + 1
                if size > MAX_MESSAGE:
                    raise McpError("The server's message is too large.")
                data.append(v)


def _rpc_error(msg):
    e = msg.get("error") or {}
    text = e.get("message") if isinstance(e, dict) else str(e)
    return McpError(f"The server answered with an error: {str(text or 'unknown error')[:300]}")


# ---------------------------------------------------------------- transports
class HttpTransport:
    """Streamable HTTP: every message is a POST; the answer is JSON or an SSE stream."""

    def __init__(self, url, headers=None, allow_private=False):
        self.url = url
        self.headers = dict(headers or {})
        self.allow_private = allow_private
        self.session_id = None
        self.protocol = None
        self._lock = threading.Lock()

    def _post(self, payload, timeout=READ_TIMEOUT):
        body = json.dumps(payload).encode()
        url = self.url
        for _ in range(3):  # 307/308 keep the method; anything else is not followed
            conn = _connection(url, self.allow_private, CONNECT_TIMEOUT)
            headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                       "User-Agent": UA, **self.headers}
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id
            if self.protocol:
                headers["MCP-Protocol-Version"] = self.protocol
            try:
                try:
                    conn.connect()
                except (OSError, http.client.HTTPException) as e:
                    err = McpError(f"Couldn't reach the server: {type(e).__name__}")
                    err.never_sent = True
                    raise err from e
                conn.request("POST", _target(url), body=body, headers=headers)
                if conn.sock:
                    conn.sock.settimeout(timeout)
                r = conn.getresponse()
            except tools.ToolError as e:
                conn.close()
                raise McpError(str(e))
            except McpError:
                conn.close()
                raise
            except (OSError, http.client.HTTPException) as e:
                conn.close()
                raise McpError(f"Couldn't reach the server: {type(e).__name__}")
            if r.status in (307, 308) and r.getheader("Location"):
                url = urllib.parse.urljoin(url, r.getheader("Location"))
                r.read()
                conn.close()
                url = check_url(url, self.allow_private)
                continue
            return conn, r
        raise McpError("The server redirected too many times.")

    def request(self, msg, on_request=None, timeout=READ_TIMEOUT):
        """Sends a request (msg has an id) and returns the response message."""
        deadline = time.monotonic() + timeout
        conn, r = self._post(msg, timeout)
        try:
            if r.status in (401, 403):
                r.read()
                raise AuthRequired(r.status, r.getheader("WWW-Authenticate"))
            if r.status == 404 and self.session_id:
                r.read()
                raise SessionExpired(never_ran=True)
            if r.status >= 400:
                text = r.read(2000).decode("utf-8", "replace").strip()
                raise McpError(f"The server answered {r.status}" + (f": {text[:200]}" if text else "."))
            sid = r.getheader("Mcp-Session-Id")
            if sid:
                self.session_id = sid
            ctype = (r.getheader("Content-Type") or "").split(";")[0].strip().lower()
            if ctype == "text/event-stream":
                for _ev, data in _sse_events(r, deadline):
                    try:
                        m = json.loads(data)
                    except ValueError:
                        continue
                    for one in (m if isinstance(m, list) else [m]):
                        if not isinstance(one, dict):
                            continue
                        if one.get("id") == msg["id"] and ("result" in one or "error" in one):
                            return one
                        if "method" in one and "id" in one and on_request:
                            self.notify(on_request(one))
                raise McpError("The server closed the stream without an answer.")
            raw = r.read(MAX_MESSAGE + 1)
            if len(raw) > MAX_MESSAGE:
                raise McpError("The server's answer is too large.")
            try:
                m = json.loads(raw or b"null")
            except ValueError:
                raise McpError("The server's answer isn't JSON. Is this an MCP address?")
            for one in (m if isinstance(m, list) else [m]):
                if isinstance(one, dict) and one.get("id") == msg["id"]:
                    return one
            raise McpError("The server's answer didn't match the request.")
        finally:
            conn.close()

    def notify(self, msg):
        if msg is None:
            return
        try:
            conn, r = self._post(msg, timeout=30)
            r.read()
            conn.close()
        except McpError:
            pass

    def close(self):
        if not self.session_id:
            return
        try:
            conn = _connection(self.url, self.allow_private, 5)
            conn.request("DELETE", _target(self.url), headers={"Mcp-Session-Id": self.session_id,
                                                                "User-Agent": UA, **self.headers})
            conn.getresponse().read()
            conn.close()
        except Exception:
            pass


class SessionExpired(McpError):
    def __init__(self, never_ran=False):
        """never_ran: the server refused the request before running it (HTTP 404 for a stale session id).
        A stream that died after the request was accepted leaves it False: the call may have run."""
        super().__init__("The server forgot this session.")
        self.never_ran = never_ran
        self.never_sent = never_ran


class SseTransport:
    """The 2024-11-05 HTTP+SSE transport: a GET stream for answers, POSTs to the endpoint it names."""

    def __init__(self, url, headers=None, allow_private=False):
        self.url = url
        self.headers = dict(headers or {})
        self.allow_private = allow_private
        self.endpoint = None
        self.waiting = {}
        self.on_request = None
        self.closed = False
        self.conn = _connection(url, allow_private, CONNECT_TIMEOUT)
        try:
            self._open(url)
        except BaseException:
            self.conn.close()
            raise

    def _open(self, url):
        try:
            self.conn.request("GET", _target(url), headers={"Accept": "text/event-stream", "User-Agent": UA,
                                                            **self.headers})
            r = self.conn.getresponse()    # still under the connect timeout: a silent server can't hang us
        except tools.ToolError as e:
            raise McpError(str(e))
        except (OSError, http.client.HTTPException) as e:
            raise McpError(f"Couldn't reach the server: {type(e).__name__}")
        if r.status in (401, 403):
            raise AuthRequired(r.status, r.getheader("WWW-Authenticate"))
        if r.status != 200:
            raise McpError(f"The server answered {r.status}.")
        try:    # the stream is long-lived: no read timeout from here on
            sock = self.conn.sock or getattr(getattr(getattr(r, "fp", None), "raw", None), "_sock", None)
            if sock:
                sock.settimeout(None)
        except Exception:
            pass
        self.resp = r
        ready = threading.Event()
        self.ready = ready
        threading.Thread(target=self._read, daemon=True, name="mcp-sse").start()
        if not ready.wait(CONNECT_TIMEOUT) or not self.endpoint:
            self.close()
            raise McpError("The server didn't send its message address.")

    def _read(self):
        try:
            for ev, data in _sse_events(self.resp):
                if ev == "endpoint":
                    ep = urllib.parse.urljoin(self.url, data.strip())
                    a, b = urllib.parse.urlsplit(ep), urllib.parse.urlsplit(self.url)
                    if (a.scheme, a.netloc) == (b.scheme, b.netloc):   # never post somewhere else
                        self.endpoint = ep
                    self.ready.set()
                    continue
                try:
                    m = json.loads(data)
                except ValueError:
                    continue
                if not isinstance(m, dict):
                    continue
                if "method" in m and "id" in m and self.on_request:
                    self.notify(self.on_request(m))
                elif m.get("id") in self.waiting:
                    self.waiting[m["id"]].put(m)
        except Exception:
            pass
        finally:
            self.closed = True
            self.ready.set()
            for q in list(self.waiting.values()):
                q.put(None)

    def _post(self, msg):
        conn = _connection(self.endpoint, self.allow_private, CONNECT_TIMEOUT)
        try:
            conn.request("POST", _target(self.endpoint), body=json.dumps(msg).encode(),
                         headers={"Content-Type": "application/json", "User-Agent": UA, **self.headers})
            r = conn.getresponse()
            r.read()
            if r.status in (401, 403):
                raise AuthRequired(r.status, r.getheader("WWW-Authenticate"))
            if r.status >= 400:
                raise McpError(f"The server answered {r.status}.")
        except (OSError, http.client.HTTPException) as e:
            raise McpError(f"Couldn't reach the server: {type(e).__name__}")
        finally:
            conn.close()

    def request(self, msg, on_request=None, timeout=READ_TIMEOUT):
        if self.closed:
            raise SessionExpired()
        self.on_request = on_request
        q = self.waiting[msg["id"]] = queue.Queue()
        try:
            self._post(msg)
            try:
                m = q.get(timeout=timeout)
            except queue.Empty:
                raise McpError("The server took too long to answer.")
            if m is None:
                raise SessionExpired()
            return m
        finally:
            self.waiting.pop(msg["id"], None)

    def notify(self, msg):
        if msg is not None and not self.closed:
            try:
                self._post(msg)
            except McpError:
                pass

    def close(self):
        self.closed = True
        try:
            self.conn.close()
        except Exception:
            pass


class StdioTransport:
    """A local process speaking newline-delimited JSON-RPC (admins only)."""

    def __init__(self, command, args=(), env=None, cwd=None):
        if isinstance(command, str) and not args and " " in command.strip():
            parts = shlex.split(command)
            command, args = parts[0], parts[1:]
        full_env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR", "USER", "SHELL")}
        path_parts = hostos.node_dirs() + hostos.tool_path().split(os.pathsep) + full_env.get("PATH", "").split(os.pathsep)
        full_env["PATH"] = os.pathsep.join(dict.fromkeys(p for p in path_parts if p))
        full_env.update({str(k): str(v) for k, v in (env or {}).items()})
        try:
            self.proc = subprocess.Popen([command, *map(str, args)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.PIPE, env=full_env, cwd=cwd, bufsize=0)
        except OSError as e:
            raise McpError(f"Couldn't start {command}: {e.strerror or e}")
        self.waiting = {}
        self.on_request = None
        self.closed = False
        self.err_tail = []
        self.wlock = threading.Lock()
        threading.Thread(target=self._read, daemon=True, name="mcp-stdio").start()
        threading.Thread(target=self._stderr, daemon=True, name="mcp-stdio-err").start()

    def _stderr(self):
        for line in iter(self.proc.stderr.readline, b""):
            self.err_tail = (self.err_tail + [line.decode("utf-8", "replace").strip()])[-5:]

    def _read(self):
        for line in iter(self.proc.stdout.readline, b""):
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if not isinstance(m, dict):
                continue
            if "method" in m and "id" in m and self.on_request:
                self.notify(self.on_request(m))
            elif m.get("id") in self.waiting:
                self.waiting[m["id"]].put(m)
        self.closed = True
        for q in list(self.waiting.values()):
            q.put(None)

    def _write(self, msg):
        try:
            with self.wlock:
                self.proc.stdin.write(json.dumps(msg).encode() + b"\n")
                self.proc.stdin.flush()
        except OSError:
            self.closed = True
            raise SessionExpired()

    def request(self, msg, on_request=None, timeout=READ_TIMEOUT):
        if self.closed:
            raise SessionExpired()
        self.on_request = on_request
        q = self.waiting[msg["id"]] = queue.Queue()
        try:
            self._write(msg)
            try:
                m = q.get(timeout=timeout)
            except queue.Empty:
                raise McpError("The server took too long to answer.")
            if m is None:
                tail = " ".join(self.err_tail)[-300:]
                raise McpError("The server process ended." + (f" It said: {tail}" if tail else ""))
            return m
        finally:
            self.waiting.pop(msg["id"], None)

    def notify(self, msg):
        if msg is not None and not self.closed:
            try:
                self._write(msg)
            except McpError:
                pass

    def close(self):
        self.closed = True
        try:
            self.proc.terminate()
            self.proc.wait(3)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


# ---------------------------------------------------------------- session
_ids = itertools.count(1)


def _answer_server(m):
    """Requests a server sends us. We support ping; sampling, roots and elicitation are declined."""
    if m.get("method") == "ping":
        return {"jsonrpc": "2.0", "id": m["id"], "result": {}}
    return {"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": "Not supported by this client"}}


class Session:
    def __init__(self, spec, allow_private=False):
        """spec: {"transport": "http"|"sse"|"stdio", "url", "headers", "command", "args", "env"}"""
        self.spec = spec
        self.allow_private = allow_private
        self.transport = None
        self.info = {}
        self.capabilities = {}
        self.lock = threading.Lock()
        self.used = time.time()

    def _open(self):
        kind = self.spec.get("transport") or "http"
        if kind == "stdio":
            t = StdioTransport(self.spec.get("command"), self.spec.get("args") or [], self.spec.get("env"),
                               self.spec.get("cwd"))
        elif kind == "sse":
            t = SseTransport(self.spec["url"], self.spec.get("headers"), self.allow_private)
        else:
            t = HttpTransport(self.spec["url"], self.spec.get("headers"), self.allow_private)
        try:
            r = t.request({"jsonrpc": "2.0", "id": next(_ids), "method": "initialize", "params": {
                "protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": CLIENT}}, _answer_server, 60)
        except SessionExpired:
            t.close()
            raise McpError("The server didn't accept a new session.")
        except BaseException:
            t.close()
            raise
        if "error" in r:
            t.close()
            raise _rpc_error(r)
        res = r.get("result") or {}
        if isinstance(t, HttpTransport):
            t.protocol = res.get("protocolVersion") or PROTOCOL
        self.info = res.get("serverInfo") or {}
        self.capabilities = res.get("capabilities") or {}
        self.instructions = str(res.get("instructions") or "")[:2000]
        t.notify({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.transport = t

    def call(self, method, params=None, timeout=READ_TIMEOUT):
        with self.lock:
            self.used = time.time()
            for attempt in range(2):
                if self.transport is None:
                    self._open()
                msg = {"jsonrpc": "2.0", "id": next(_ids), "method": method}
                if params is not None:
                    msg["params"] = params
                try:
                    r = self.transport.request(msg, _answer_server, timeout)
                except SessionExpired as e:
                    self.transport.close()
                    self.transport = None
                    if method == "tools/call" and not e.never_ran:
                        raise McpError("The connection dropped while the tool was running, so it may or may not have finished.")
                    if attempt:
                        raise McpError("The server keeps dropping the session.")
                    continue
                if "error" in r:
                    raise _rpc_error(r)
                return r.get("result") or {}

    def _paged(self, method, key):
        out, cursor = [], None
        for _ in range(20):
            res = self.call(method, {"cursor": cursor} if cursor else {}, timeout=60)
            out += [x for x in res.get(key) or [] if isinstance(x, dict) and x.get("name")]
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return out

    def list_tools(self):
        return self._paged("tools/list", "tools")

    def list_prompts(self):
        if self.transport is None:
            self._open()
        if "prompts" not in self.capabilities:
            return []
        try:
            return self._paged("prompts/list", "prompts")
        except McpError:
            return []

    def get_prompt(self, name, arguments=None):
        return self.call("prompts/get", {"name": name, "arguments": arguments or {}}, timeout=60)

    def call_tool(self, name, arguments):
        return self.call("tools/call", {"name": name, "arguments": arguments or {}})

    def close(self):
        """Closes the transport. If a call holds the lock (a stuck server), waits only 5 s and then
        closes the transport anyway, which also unblocks that call."""
        got = self.lock.acquire(timeout=5)
        try:
            t = self.transport
            if got:
                self.transport = None   # a running call still uses it, so only clear it when we hold the lock
            if t:
                t.close()
        finally:
            if got:
                self.lock.release()


def open_any(spec, allow_private=False):
    """Opens a session to a remote server, trying Streamable HTTP first and then the older SSE transport.
    Returns (session, transport used)."""
    kind = spec.get("transport") or "http"
    order = [kind] if kind in ("stdio", "sse") or spec.get("fixed") else ["http", "sse"]
    last = None
    for k in order:
        s = Session({**spec, "transport": k}, allow_private)
        try:
            s._open()
            return s, k
        except AuthRequired:
            raise
        except McpError as e:
            last = e
            if k == "http" and len(order) > 1 and not str(e).startswith("Couldn't reach"):
                continue
            break
    raise last or McpError("Couldn't connect.")


# ---------------------------------------------------------------- results
def result_text(res, limit=24000):
    """A tool result as text for the model, and whether it reports an error."""
    parts = []
    for c in res.get("content") or []:
        if not isinstance(c, dict):
            continue
        t = c.get("type")
        if t == "text":
            parts.append(str(c.get("text") or ""))
        elif t in ("image", "audio"):
            parts.append(f"[{t} ({c.get('mimeType') or 'unknown type'}) returned; it can't be shown here]")
        elif t == "resource":
            r = c.get("resource") or {}
            parts.append(f"[resource {r.get('uri', '')}]\n{r.get('text') or ''}".strip())
        elif t == "resource_link":
            parts.append(f"[link: {c.get('name') or ''} {c.get('uri') or ''}]".strip())
    if not parts and res.get("structuredContent") is not None:
        parts.append(json.dumps(res["structuredContent"], ensure_ascii=False))
    text = "\n\n".join(p for p in parts if p) or "(no output)"
    if len(text) > limit:
        text = text[:limit] + f"\n[… cut: {len(text) - limit:,} more characters]"
    return text, bool(res.get("isError"))
