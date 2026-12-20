"""MCP servers and skills for Shiel's native Code harness (code_native.py).

A new native session asks the Connectors layer (connectors_fn(owner) -> {"mcp_servers": {...}, "skills": [...]})
for the account's enabled MCP servers and skills once, at creation:

- Each server is opened with shiel.mcp.mcp_client (Streamable HTTP, SSE or stdio, the same client Chat mode
  uses) in its own thread under a short discovery budget (DISCOVER_S). Its tools become OpenAI function
  schemas named mcp__<server>__<tool> (sanitized to [A-Za-z0-9_-], at most 64 characters). At most MAX_TOOLS
  are kept; a server that can't be reached or tools beyond the cap are reported in a notice.
- The schemas and the {schema name: [server, tool]} map are frozen on the session and saved in messages.json,
  so a resumed session sends byte-identical tools (KV cache). Server settings (which carry secrets) are never
  saved: after a restart the first call to a server's tool reads them from connectors_fn again.
- Skills: each enabled skill folder is copied into the agent's home (<home>/skills/<name>), which the
  file tools can read under the sandbox rules, and a compact index (name, one line, path of its SKILL.md)
  is built once and saved. The system prompt appends st.skills_index.

A client is a session-scoped object with list_tools(), call_tool(name, arguments) -> MCP result dict and
close(); the default factory wraps mcp_client.open_any. Tests pass their own factory.

Standard library only.
"""
import json
import os
import re
import shutil
import threading
import time

DISCOVER_S = 5.0          # discovery budget per server (servers run in parallel)
CALL_TIMEOUT_S = 120.0    # one tool call
MAX_TOOLS = 40            # small models choke on long tool lists
MAX_DESC = 300
MAX_NAME = 64
SKILLS_INDEX_CHARS = 2000
MAX_SKILL_FILES = 200
MAX_SKILL_FILE_BYTES = 1024 * 1024
PREFIX = "mcp__"


def is_mcp_name(name):
    return isinstance(name, str) and name.startswith(PREFIX)


def _clean(s):
    return re.sub(r"[^A-Za-z0-9_-]+", "_", str(s or "")).strip("_") or "x"


def _one_line(text, limit):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def default_factory(name, cfg):
    """A client for one connectors_fn "mcp_servers" entry, via the Chat mode MCP client. An entry that carries
    allow_private / cwd attributes (connectors.ServerEntry) gets the owner's private-network permission and the
    stdio working folder, as in Chat mode."""
    from shiel.mcp import mcp_client
    kind = str(cfg.get("type") or "http")
    if kind == "stdio":
        spec = {"transport": "stdio", "command": cfg.get("command"), "args": list(cfg.get("args") or []),
                "env": cfg.get("env") or None}
        if getattr(cfg, "cwd", None):
            spec["cwd"] = cfg.cwd
    else:
        spec = {"transport": "sse" if kind == "sse" else "http", "url": cfg.get("url"),
                "headers": dict(cfg.get("headers") or {}), "fixed": True}
    session, _ = mcp_client.open_any(spec, bool(getattr(cfg, "allow_private", False)))
    return session


def tool_schema(name, tool):
    desc = _one_line(tool.get("description") or tool.get("title") or "", MAX_DESC)
    params = tool.get("inputSchema")
    if not isinstance(params, dict) or not params:
        params = {"type": "object", "properties": {}}
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": params}}


def discover(servers, factory, owner_clients):
    """Opens every server in parallel and lists its tools. Returns (schemas, name map, notices).
    Live clients land in owner_clients {server key: client}; failed or late ones are closed."""
    results = {}
    lock = threading.Lock()
    state = {"over": False}

    def work(key, cfg):
        client = None
        try:
            client = factory(key, cfg)
            tools = [t for t in client.list_tools() if isinstance(t, dict) and t.get("name")]
            with lock:
                if state["over"] or key in results:
                    late = True
                else:
                    late = False
                    results[key] = (client, tools)
            if late:
                _close(client)
        except Exception as e:  # noqa: BLE001
            if client is not None:
                _close(client)
            with lock:
                results.setdefault(key, (None, str(e)))

    threads = []
    for key, cfg in servers.items():
        if isinstance(cfg, dict):
            t = threading.Thread(target=work, args=(key, cfg), daemon=True, name=f"mcp-{key}")
            t.start()
            threads.append(t)
    deadline = time.time() + DISCOVER_S
    for t in threads:
        t.join(max(0.0, deadline - time.time()))
    with lock:
        state["over"] = True
        got = dict(results)

    schemas, names, notices, dropped = [], {}, [], []
    used = set()
    for key in servers:
        res = got.get(key)
        if res is None or res[0] is None:
            why = "didn't answer in time" if res is None else "failed: " + _one_line(res[1], 120)
            notices.append(f"MCP server {key} {why}; its tools aren't available in this session.")
            continue
        client, tools = res
        owner_clients[key] = client
        skey = re.sub(r"_{2,}", "_", _clean(key))
        for tool in tools:
            full = PREFIX + skey + "__" + _clean(tool["name"])
            if len(full) > MAX_NAME:
                full = full[:MAX_NAME]
            base, n = full, 2
            while full in used:
                suffix = f"_{n}"
                full = base[: MAX_NAME - len(suffix)] + suffix
                n += 1
            if len(schemas) >= MAX_TOOLS:
                dropped.append(full)
                continue
            used.add(full)
            names[full] = [key, tool["name"]]
            schemas.append(tool_schema(full, tool))
    if dropped:
        shown = ", ".join(dropped[:5]) + (", …" if len(dropped) > 5 else "")
        notices.append(f"Kept the first {MAX_TOOLS} MCP tools; left out {len(dropped)}: {shown}.")
    return schemas, names, notices


def _close(client):
    try:
        client.close()
    except Exception:  # noqa: BLE001
        pass


def close_all(st):
    clients = getattr(st, "mcp_clients", None)
    if not clients:
        return
    for c in list(clients.values()):
        _close(c)
    clients.clear()


def result_text(res):
    """(text, is_error) for an MCP tools/call result."""
    if not isinstance(res, dict):
        return str(res), False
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
    return "\n\n".join(p for p in parts if p) or "(no output)", bool(res.get("isError"))


def _client_for(st, key, factory, connectors_fn):
    clients = st.mcp_clients
    c = clients.get(key)
    if c is not None:
        return c
    cfg = {}
    if connectors_fn:
        try:
            conn = connectors_fn(st.owner) or {}
            cfg = (conn.get("mcp_servers") or {}).get(key) or {}
        except Exception:  # noqa: BLE001
            cfg = {}
    if not cfg:
        raise RuntimeError(f"MCP server {key} isn't enabled any more.")
    c = factory(key, cfg)
    clients[key] = c
    return c


def _call(client, tool, args, cancel_ev, timeout):
    box = {}

    def run():
        try:
            box["res"] = client.call_tool(tool, args)
        except BaseException as e:  # noqa: BLE001
            box["err"] = e

    t = threading.Thread(target=run, daemon=True, name="mcp-call")
    t.start()
    end = time.time() + timeout
    while t.is_alive():
        if cancel_ev is not None and cancel_ev.is_set():
            raise TimeoutError("cancelled")
        if time.time() >= end:
            raise TimeoutError(f"the call took longer than {int(timeout)} s")
        t.join(0.2)
    if "err" in box:
        raise box["err"]
    return box["res"]


def call_tool(st, name, args, factory, connectors_fn, timeout=None):
    """Runs one frozen MCP tool. Returns (ok, text). Reconnects once when the connection is dead."""
    timeout = CALL_TIMEOUT_S if timeout is None else timeout
    target = (st.mcp_map or {}).get(name)
    if not target:
        return False, f"Error: unknown tool '{name}'"
    key, tool = target
    last = None
    for attempt in range(2):
        try:
            client = _client_for(st, key, factory, connectors_fn)
            res = _call(client, tool, args, st.cancel_ev, timeout)
            text, is_err = result_text(res)
            return (not is_err), text
        except TimeoutError as e:
            return False, f"Error: MCP tool {name}: {e}"
        except Exception as e:  # noqa: BLE001
            last = e
            old = st.mcp_clients.pop(key, None)
            if old is not None:
                _close(old)
    return False, f"Error: MCP tool {name} failed: {last}"


# ---------------------------------------------------------------- skills
def _front(text):
    fields = {}
    m = re.match(r"﻿?---\s*\n(.*?)\n---\s*(?:\n|$)", text, re.S)
    if m:
        for line in m.group(1).splitlines():
            k, sep, v = line.partition(":")
            if sep and k.strip() and not line.startswith((" ", "\t")):
                fields[k.strip().lower()] = v.strip().strip("'\"")
    return fields


def sync_skills(skills, home_dir):
    """Copies each enabled skill folder into <home_dir>/skills/<name> and returns the index text."""
    lines = []
    seen = set()
    for sk in skills or []:
        if not isinstance(sk, dict) or sk.get("kind") not in (None, "skill"):
            continue
        src = str(sk.get("dir") or "")
        main = os.path.join(src, "SKILL.md")
        if not os.path.isfile(main):
            continue
        name = re.sub(r"[^a-z0-9_-]+", "-", str(sk.get("name") or sk.get("id") or "skill").lower()).strip("-") or "skill"
        if name in seen:
            continue
        seen.add(name)
        dst = os.path.join(home_dir, "skills", name)
        try:
            shutil.rmtree(dst, ignore_errors=True)
            count = 0
            for root, dirs, files in os.walk(src):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                rel = os.path.relpath(root, src)
                out = dst if rel == "." else os.path.join(dst, rel)
                os.makedirs(out, mode=0o700, exist_ok=True)
                for fn in files:
                    p = os.path.join(root, fn)
                    if fn.startswith(".") or os.path.islink(p) or count >= MAX_SKILL_FILES \
                            or os.path.getsize(p) > MAX_SKILL_FILE_BYTES:
                        continue
                    shutil.copy2(p, os.path.join(out, fn))
                    count += 1
        except OSError:
            continue
        desc = str(sk.get("description") or "")
        if not desc:
            try:
                with open(main, encoding="utf-8", errors="replace") as f:
                    desc = _front(f.read(4000)).get("description", "")
            except OSError:
                pass
        lines.append(f"- {name}: {_one_line(desc, 160) or 'no description'} (read {os.path.join(dst, 'SKILL.md')})")
    text = ""
    for line in lines:
        if len(text) + len(line) + 1 > SKILLS_INDEX_CHARS:
            break
        text += line + "\n"
    return text.rstrip("\n")
