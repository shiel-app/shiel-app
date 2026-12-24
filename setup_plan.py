"""Pure setup planner and memory-fit calculator for Shiel.

Turns `(probe, choices, catalog)` into:
  - memory pool layout and quant fit ratings (`fit_layout`, `recommend_quant`)
  - validated Express one-click defaults (`express_choices`)
  - an ordered, idempotent action plan (`build_plan`) that `setup_apply.py` runs

Standard library only; no network calls or filesystem writes.
"""
import copy
import math
import os
import re
import urllib.parse

try:
    import engine_bench
except ImportError:
    engine_bench = None
try:
    import engine_scan
except ImportError:
    engine_scan = None


def check_allowed_url(url, catalog):
    """Ensure a download URL uses HTTPS and points to an allowlisted host."""
    parts = urllib.parse.urlsplit(str(url or ""))
    if parts.scheme != "https" or not parts.hostname:
        return False
    host = parts.hostname.lower().rstrip(".")
    allowed = [h.lower().rstrip(".") for h in (catalog or {}).get("allowed_hosts") or []]
    return any(host == a or host.endswith("." + a) for a in allowed)


def _find_model(model_id, choices, catalog):
    if model_id == "custom":
        custom = choices.get("customModel") or {}
        return {
            "id": custom.get("id") or "custom-model",
            "name": custom.get("name") or custom.get("repo") or "Custom model",
            "display_name": custom.get("display_name") or custom.get("name") or "Custom model",
            "repo": custom.get("repo") or "",
            "fallback_repos": [],
            "params": float(custom.get("params") or (custom.get("gguf") or {}).get("params") or 8.0),
            "moe": bool(custom.get("moe") or (custom.get("gguf") or {}).get("moe")),
            "vision": bool(custom.get("vision")),
            "lora": False,
            "kvKB": float(custom.get("kvKB") or 64),
            "files": custom.get("files") or {},
            # Exact facts read from the GGUF header (gguf_header.model_facts), when available.
            "kv": custom.get("gguf") if isinstance(custom.get("gguf"), dict) else None,
            "localPath": custom.get("localPath") or "",
            "localBytes": int(custom.get("localBytes") or 0),
            "localQuant": custom.get("localQuant") or "",
            "license": custom.get("license") or "unknown",
            "commercial_ok": bool(custom.get("commercial_ok")),
        }
    models = catalog.get("chat_models") or []
    found = next((m for m in models if m["id"] == model_id), None)
    if found:
        return found
    # An id the catalog doesn't know: the model the catalog ranks first.
    return (ranked_models(None, catalog) or models)[0]


def chat_models(catalog, legacy=False):
    """The catalog's chat models; `legacy` entries (kept so existing installs and engines that only
    run them still resolve) are left out unless `legacy` is true."""
    return [m for m in (catalog or {}).get("chat_models") or [] if legacy or not m.get("legacy")]


def est_decode_tok_s(model, bandwidth_gbs):
    """Estimated decode speed of `model` on a computer with `bandwidth_gbs` GB/s of memory bandwidth,
    from the catalog's benchmark (bench.tok_s measured at bench.ref_gbs; decode speed follows bandwidth).
    None when either is unknown."""
    b = model.get("bench") or {}
    try:
        tps, ref, bw = float(b.get("tok_s") or 0), float(b.get("ref_gbs") or 0), float(bandwidth_gbs or 0)
    except (TypeError, ValueError):
        return None
    return tps * bw / ref if tps > 0 and ref > 0 and bw > 0 else None


def ranked_models(probe, catalog):
    """Wizard chat models (no legacy ones), most recommended first.

    The order is each entry's catalog `rank`. A model with `prefer_over` moves ahead of the first of
    those models when this computer's measured memory bandwidth (`probe["memBandwidthGBs"]`) puts its
    estimated decode speed at `catalog["recommend"]["min_tok_s"]` or more; with no reading it stays put.
    """
    models = sorted(chat_models(catalog), key=lambda m: (m.get("rank") is None, m.get("rank") or 0))
    bw = (probe or {}).get("memBandwidthGBs")
    floor = float(((catalog or {}).get("recommend") or {}).get("min_tok_s") or 0)
    for m in list(models):
        over = m.get("prefer_over") or []
        tps = est_decode_tok_s(m, bw)
        if not over or tps is None or tps < floor:
            continue
        at = [i for i, x in enumerate(models) if x["id"] in over]
        if at and models.index(m) > min(at):
            models.remove(m)
            models.insert(min(at), m)
    return models


# ------------------------------------------------------------------ reuse of GGUF files already on disk

_QUANT_NAMES = ("IQ1_S", "IQ1_M", "IQ2_XXS", "IQ2_XS", "IQ2_S", "IQ2_M", "IQ3_XXS", "IQ3_XS", "IQ3_S", "IQ3_M",
                "IQ4_XS", "IQ4_NL", "Q2_K", "Q2_K_L", "Q3_K_S", "Q3_K_M", "Q3_K_L", "Q3_K_XL", "Q4_0", "Q4_1",
                "Q4_K_S", "Q4_K_M", "Q4_K_L", "Q4_K_XL", "Q5_0", "Q5_1", "Q5_K_S", "Q5_K_M", "Q5_K_L",
                "Q6_K", "Q6_K_L", "Q8_0", "F16", "BF16", "F32")


def _norm(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def quant_from_name(name):
    """Best-effort quant tag in a GGUF filename or Ollama tag ('Qwen3-8B-Q4_K_M.gguf' -> 'Q4_K_M')."""
    base = os.path.basename(str(name or ""))
    for q in sorted(_QUANT_NAMES, key=len, reverse=True):
        rx = re.escape(q).replace("_", "[_-]?")
        if re.search(rf"(?:^|[-_.:]){rx}(?:[-_.]|$)", base, re.I):
            return q
    return ""


def _repo_stem(repo):
    stem = str(repo or "").rstrip("/").split("/")[-1]
    return _norm(re.sub(r"[-_.]?gguf$", "", stem, flags=re.I))


def local_gguf_entries(probe):
    """The probe's list of GGUF files already on this computer (missing key -> empty list)."""
    out = []
    for e in (probe or {}).get("localGguf") or []:
        if isinstance(e, dict) and e.get("path"):
            out.append(e)
    return out


def _entry_quant(e):
    return str(e.get("quant") or "").upper() or quant_from_name(e.get("file") or e.get("path")) or quant_from_name(e.get("name"))


def match_local_gguf(probe, model, quant):
    """Find a local GGUF that is the same file as `model` at `quant`, or None.

    Matches, strongest first: the custom model's own local file; same HF repo and quant;
    same filename as the HF file setup would download; a filename carrying the repo's model
    name and the quant; an Ollama model whose name matches the repo and whose quant or size
    agrees. Returns a dict {path, name, file, sizeBytes, source, quant, how, mmproj}.
    """
    if not model:
        return None
    quant = str(quant or "").upper()
    if model.get("localPath"):
        if not model.get("localQuant") or str(model["localQuant"]).upper() == quant:
            return {"path": model["localPath"], "name": model.get("name") or "", "file": os.path.basename(model["localPath"]),
                    "sizeBytes": int(model.get("localBytes") or 0), "source": "local", "quant": quant, "how": "picked", "mmproj": None}
        return None
    entries = local_gguf_entries(probe)
    if not entries:
        return None
    repos = {r.lower() for r in [model.get("repo"), *(model.get("fallback_repos") or [])] if r}
    finfo = (model.get("files") or {}).get(quant) or {}
    want_files = {os.path.basename(str(f.get("path") or "")).lower() for f in finfo.get("files") or [] if f.get("path")}
    want_bytes = int(finfo.get("bytes") or 0) or int(float(finfo.get("gb") or 0) * 1024 ** 3)
    stems = {_repo_stem(r) for r in repos} - {""}

    def size_ok(e, tol):
        sz = int(e.get("sizeBytes") or 0)
        if not sz or not want_bytes:
            return None
        return abs(sz - want_bytes) <= tol * want_bytes

    best = None
    for e in entries:
        if e.get("isMmproj"):
            continue
        eq = _entry_quant(e)
        fname = os.path.basename(str(e.get("file") or e.get("path") or "")).lower()
        src = e.get("source") or ""
        how = None
        if e.get("repo") and str(e["repo"]).lower() in repos and eq == quant:
            how, rank = "repo", 0
        elif fname and fname in want_files and size_ok(e, 0.001) is not False:
            how, rank = "file", 1
        elif src != "ollama" and fname.endswith(".gguf") and eq == quant and any(st and st in _norm(fname) for st in stems)                 and size_ok(e, 0.02) is not False:
            how, rank = "name", 2
        elif src == "ollama" and stems:
            nm = str(e.get("name") or "")
            fam, _, tag = nm.partition(":")
            tag = re.sub(r"[-_](instruct|it|chat|q\d.*|iq\d.*|f16|bf16|fp16)$", "", tag, flags=re.I)
            fam_n, tag_n = _norm(fam), _norm(tag)
            name_ok = any(st.startswith(fam_n) and (not tag_n or st[len(fam_n):].startswith(tag_n)) for st in stems) if fam_n else False
            if name_ok:
                sok = size_ok(e, 0.03)
                if (eq and eq == quant and sok is not False) or (not eq and sok):
                    how, rank = "ollama", 3
        if how and (best is None or rank < best[0]):
            best = (rank, e, how)
    if not best:
        return None
    _, e, how = best
    mm = None
    edir = os.path.dirname(str(e["path"]))
    for x in entries:
        if x.get("isMmproj") and ((e.get("repo") and x.get("repo") == e.get("repo")) or os.path.dirname(str(x["path"])) == edir):
            mm = {"path": x["path"], "sizeBytes": int(x.get("sizeBytes") or 0)}
            break
    return {"path": e["path"], "name": e.get("name") or "", "file": e.get("file") or os.path.basename(str(e["path"])),
            "sizeBytes": int(e.get("sizeBytes") or 0), "source": e.get("source") or "", "quant": quant, "how": how, "mmproj": mm}


def image_needs_license(im):
    """True when the model has terms the person must accept before download (catalog `terms`).
    `license` is only a name for display now, so it no longer gates anything."""
    return bool(im.get("terms"))


def license_info(model):
    """The license facts the UI shows in Technical mode: `{license, commercial_ok, license_note}`.
    A model with no recorded license reads as unknown and not cleared for commercial use."""
    return {"license": model.get("license") or "unknown",
            "commercial_ok": bool(model.get("commercial_ok")),
            "license_note": model.get("license_note") or ""}


def _image_variant(im, accel):
    return (im.get("variants") or {}).get(accel)


def comfy_downloads(variant):
    """The files a ComfyUI image variant needs, from catalog `comfy_downloads`: url, dest (relative to the
    shared models folder, e.g. "checkpoints/x.safetensors"), bytes, sha256 (or None), auth ("hf", "civitai" or
    None). Entries with an unsafe dest are dropped."""
    out = []
    for d in (variant or {}).get("comfy_downloads") or []:
        dest = str(d.get("dest") or "").replace("\\", "/")
        parts = dest.split("/")
        if len(parts) != 2 or not all(parts) or ".." in parts or not d.get("url"):
            continue
        size = int(d.get("bytes") or round(float(d.get("size_gb") or 0) * 1e9))
        out.append({"url": d["url"], "dest": dest, "bytes": size, "sha256": d.get("sha256") or None,
                    "auth": d.get("auth") or None, "license": d.get("license") or ""})
    return out


def selected_images(probe, choices, catalog):
    if not choices.get("wantImages"):
        return []
    wanted = set(choices.get("images") or [])
    accel = probe.get("accel", "cpu")
    out = []
    for im in catalog.get("image_models") or []:
        if im["id"] in wanted and _image_variant(im, accel):
            out.append(im)
    return out


def is_iquant(q):
    """True for I-quants (IQ2_M, UD-IQ2_M, ...): they run at roughly half a K-quant's speed on a CPU."""
    return str(q or "").upper().replace("UD-", "").startswith("IQ")


SLOW_IQUANT_NOTE = ("This computer has no graphics card and too little memory for a better quality level, "
                    "so replies will be slow.")


def plan_notes(probe, choices):
    """Warnings to show beside a plan: an I-quant on the processor alone makes replies slow."""
    cpu = probe.get("accel", "cpu") == "cpu" or bool(choices.get("cpuOnly"))
    notes = []
    if choices.get("backend", "managed") == "managed" and cpu and is_iquant(choices.get("quant")):
        notes.append(SLOW_IQUANT_NOTE)
    acc = (probe.get("gpuInfo") or {}).get("access")
    if probe.get("accel") == "rocm" and not cpu and acc and not acc.get("ok"):
        notes.append("Restart the computer before Shiel can use the graphics card: you are in its device groups, "
                     "but this login started earlier." if acc.get("relogin") else
                     f"Shiel can't open the graphics card's device files from a service that starts at boot. "
                     f"Run this once in a terminal, then restart the computer: {acc.get('fix', 'sudo usermod -aG render,video $USER')}")
    return notes


def llama_ctx_tokens(ctx, parallel):
    """Total KV slots llama-server allocates: `-c` in build_plan's llama_run.

    llama-server splits `-c` evenly across its `-np` slots, so each chat gets `ctx` K tokens,
    as the wizard promises ("context per chat").
    """
    return int(ctx) * 1024 * max(1, int(parallel))


def runtime_overhead_gb(tokens):
    """Compute buffers and runtime overhead on top of the KV cache: 1.2 GB at 16K tokens or more.

    llama-server's compute buffers grow with the context it is started with, so a small context
    (the 8K Express uses on 8 GB computers) needs less: half of the 1.2 GB is a fixed
    cost, the other half scales with the context up to 16K. Contexts of 16K and up are unchanged."""
    return 0.6 + 0.6 * min(1.0, max(0, int(tokens)) / 16384.0)


# KV cache type llama-server runs with unless a model says otherwise (`-ctk/-ctv`). Since
# llama.cpp PR #21038 quantized K/V are Hadamard-rotated, so q8_0 is near-lossless at about half
# the memory of f16.
DEFAULT_KV_TYPE = "q8_0"

# Bytes per cached value for each cache type llama.cpp accepts for `-ctk/-ctv`.
KV_TYPE_BYTES = {
    "f32": 4.0, "f16": 2.0, "bf16": 2.0,
    "q8_0": 34 / 32, "q5_1": 24 / 32, "q5_0": 22 / 32,
    "q4_1": 20 / 32, "q4_0": 18 / 32, "iq4_nl": 18 / 32,
}


def normalize_kv_type(kv_type):
    """Lower-cased cache type name if llama.cpp supports it for the KV cache, else None."""
    t = str(kv_type or "").strip().lower()
    return t if t in KV_TYPE_BYTES else None


def kv_types_from_args(args):
    """(k, v) cache types named by `-ctk/--cache-type-k` and `-ctv/--cache-type-v` in an argv list.

    Each is the last value given (`--cache-type-k X` or `--cache-type-k=X` form, lower-cased) or
    None when the flag is absent."""
    found = {"k": None, "v": None}
    names = {"-ctk": "k", "--cache-type-k": "k", "-ctv": "v", "--cache-type-v": "v"}
    items = [str(a) for a in (args or [])]
    for i, a in enumerate(items):
        flag, eq, val = a.partition("=")
        if flag in names:
            if not eq:
                val = items[i + 1] if i + 1 < len(items) else ""
            found[names[flag]] = val.strip().lower() or None
    return found["k"], found["v"]


def catalog_kv_type(model):
    """The cache type a `catalog.json` entry asks for (its top-level `kv_type`), or None for the default.

    Gemma 4 sets "f16": with a q8_0 cache its global layers (head dim 512) fall off llama.cpp's fast
    Metal flash-attention path, which costs 20-30% decode speed for about 0.5 GiB of memory."""
    return normalize_kv_type((model or {}).get("kv_type"))


def kv_args_mixed(args):
    """True when `args` name both `-ctk` and `-ctv` with different types."""
    k, v = kv_types_from_args(args)
    return bool(k and v and k != v)


def effective_kv_types(kv_type, extra_args=None):
    """(k, v) cache types a llama-server launch ends up with. Always the same type twice.

    llama.cpp on Metal runs 5-9x slower with K and V in different types, so they are never mixed.
    The type is the model's `kv_type` (None or invalid = DEFAULT_KV_TYPE), overridden by `-ctk/-ctv`
    in `extra_args`. If only one of them is given the other side follows it. If both are given and
    differ, K wins."""
    base = normalize_kv_type(kv_type) or DEFAULT_KV_TYPE
    k, v = kv_types_from_args(extra_args)
    t = k or v or base
    return t, t


def kv_type_factor(kv_type):
    """KV cache size relative to f16 (1.0) for a type name or a (k, v) pair of names.

    A pair averages the two, since K and V are the same size. An unknown or empty type counts
    as f16, the conservative choice."""
    pair = kv_type if isinstance(kv_type, (tuple, list)) else (kv_type, kv_type)
    k, v = (pair[0], pair[-1]) if pair else (None, None)
    bk = KV_TYPE_BYTES.get(normalize_kv_type(k), 2.0)
    bv = KV_TYPE_BYTES.get(normalize_kv_type(v), 2.0)
    return (bk + bv) / 2.0 / 2.0


def kv_cache_gb(model, ctx, parallel, kv_type=None, tokens=None, overhead_gb=None):
    """KV cache + compute buffer estimate in GB.

    With exact facts (`model["kv"]`, from catalog.json or a custom repo's GGUF header): f16
    K+V bytes per token summed over the layers that cache keys, for the `-c` tokens
    llama-server allocates (ctx per chat x chats); sliding-window layers only hold
    min(all tokens, window * chats + ubatch). Otherwise ctx * parallel * kvKB (KiB per
    token, f16) is used. The cache term is scaled by `kv_type` (None = the model's catalog
    `kv_type`, else DEFAULT_KV_TYPE; a name or a (k, v) pair, see kv_type_factor); the compute
    buffer is not. `tokens` replaces llama-server's `ctx` x `parallel` token count (oMLX budgets fewer, see
    `omlx_kv_tokens`), and `overhead_gb` replaces `runtime_overhead_gb(tokens)` (oMLX uses `OMLX_OVERHEAD_GB`).
    """
    f = kv_type_factor((catalog_kv_type(model) or DEFAULT_KV_TYPE) if kv_type is None else kv_type)
    kv = model.get("kv")
    tokens = llama_ctx_tokens(ctx, parallel) if tokens is None else int(tokens)
    overhead = runtime_overhead_gb(tokens) if overhead_gb is None else float(overhead_gb)
    if kv and kv.get("kvBytesPerToken") is not None:
        b = tokens * float(kv.get("kvBytesPerToken") or 0)
        win = int(kv.get("swaWindow") or 0)
        if kv.get("swaBytesPerToken"):
            swa_tokens = min(tokens, win * int(parallel) + 512) if win else tokens
            b += swa_tokens * float(kv["swaBytesPerToken"])
        return b * f / (1024.0 ** 3) + overhead
    return tokens * float(model.get("kvKB", 64)) / (1024.0 * 1024.0) * f + overhead


# Smallest context (K tokens per chat) a plan may ever use. Shiel's own system prompt plus the
# tool definitions measured ~3,650 tokens on the first request of a real run (llama-server logged
# "n_tokens = 2048, progress = 0.56" mid-prompt), so a 4K context was full before the user typed.
# 8K leaves ~4.5K for the question, history, tool results and the reply. Setup steps down quant,
# then model, before it goes under this; when even that doesn't fit, the computer is "too small".
MIN_CHAT_CTX_K = 8
_SMALL_CTX = (MIN_CHAT_CTX_K,)


def _ctx_candidates(choices, catalog, small_ctx=False):
    """(ctx, parallel) settings to try, roomiest first, starting from the choices' own.

    Keeps at least 32K per chat by going to one chat at once before cutting context further.
    `small_ctx` (Express on a computer with 10 GB or less) also tries 8K (MIN_CHAT_CTX_K) at the end, never less.
    """
    sizes = sorted({int(x) for x in (catalog.get("context_sizes") or [16, 32, 64, 128])}
                   | (set(_SMALL_CTX) if small_ctx else set()))
    ctx0, par0 = int(choices.get("ctx", 64)), int(choices.get("parallel", 2))
    ladder = sorted([x for x in sizes if x <= ctx0] or [sizes[0]], reverse=True)
    roomy, short = [x for x in ladder if x >= 32] or ladder[:1], [x for x in ladder if x < 32]
    pars = [par0, 1] if par0 > 1 else [par0]
    cands = [(x, p) for p in pars for x in roomy] + [(x, p) for x in short for p in pars]
    return [c for i, c in enumerate(cands) if c not in cands[:i]]


def fit_context(probe, choices, catalog):
    """Lower the default context (then chats at once) until a good quant fits without strain.

    Tries the given ctx and smaller catalog sizes down to 32K with the given chats at once,
    then the same with one chat, then smaller contexts. The first setting where the recommended quant is one of the
    good ones (Q4_K_M or better) and fits ("ok", or experts in RAM) wins; failing that, the
    first where anything fits at all; failing that, the smallest. Returns updated choices.
    """
    c = dict(choices)
    if c.get("backend", "managed") != "managed":
        return c
    cands = _ctx_candidates(c, catalog)
    good = [x["q"] for x in (catalog.get("quants") or [])][:4]
    fallback = None
    for ctx, par in cands:
        t = dict(c, ctx=ctx, parallel=par, quant=None)
        q = recommend_quant(probe, t, catalog)
        st = fit_of_quant(probe, t, catalog, q)
        if q in good and st in ("ok", "offload"):
            return dict(c, ctx=ctx, parallel=par)
        if fallback is None and st != "no":
            fallback = (ctx, par)
    ctx, par = fallback or cands[-1]
    return dict(c, ctx=ctx, parallel=par)


def lora_adapter(model):
    """The model's Unfiltered adapter, or None. A catalog chat model may carry
    "lora_adapter": {"repo": "<hf repo>", "file": "<path in repo>", "sha256": "<hex, optional>", "gb": 0.35}
    alongside "lora": true; a model without one gets no adapter step. A GGUF file is used as it is. A PEFT
    adapter_model.safetensors is converted to GGUF after the download (lora_gguf.py), which also needs
    "config": "<adapter_config.json in the repo>" and "gguf": {the model facts lora_gguf.convert records}."""
    a = model.get("lora_adapter") if model.get("lora") else None
    if isinstance(a, dict) and str(a.get("repo") or "").strip() and str(a.get("file") or "").strip():
        return a
    return None


def llm_parts(model, quant, ctx, parallel, vision, lora, catalog, local=None, kv_type=None):
    quants = catalog.get("quants") or []
    q_info = next((x for x in quants if x["q"] == quant), quants[3] if len(quants) > 3 else {"bpw": 4.85})
    custom_files = model.get("files") or {}
    if local and local.get("sizeBytes"):
        file_gb = float(local["sizeBytes"]) / (1024 ** 3)
    elif quant in custom_files and custom_files[quant].get("gb"):
        file_gb = float(custom_files[quant]["gb"])
    else:
        # sizeParams: effective size for file estimates when the GGUF is larger than the
        # headline count (Qwen4 35B-A3B UD-Q5_K_M is 39.5 GiB on disk = ~55.4B at 5.7 bpw).
        file_gb = float(model.get("sizeParams") or model["params"]) * float(q_info["bpw"]) / 8.0
    w = file_gb
    if vision and model.get("vision"):
        w += float(model.get("mmprojGB") or 0.9)
    if lora and lora_adapter(model):
        w += float(lora_adapter(model).get("gb") or 0.35)
    ctx_gb = kv_cache_gb(model, ctx, parallel, kv_type)
    return {"w": round(w, 2), "file": round(file_gb, 2), "ctx": round(ctx_gb, 2)}


def moe_split(model, w, budget_gb):
    """Split MoE weights between GPU and RAM using exact expert counts.

    `budget_gb` is what the GPU has left for weights (after system reserve and KV). Dense
    weights (attention, shared experts, embeddings) stay on the GPU; whole layers of routed
    experts go to RAM from the first layer on, which is what `--n-cpu-moe N` does.
    Returns (gb_on_gpu, n_cpu_moe), or None without exact expert facts.
    """
    moe = (model.get("kv") or {}).get("moe") or {}
    frac = moe.get("expertFrac")
    n = int(moe.get("moeLayers") or 0)
    if not frac or n <= 0:
        return None
    dense = w * (1.0 - float(frac))
    per_layer = w * float(frac) / n
    room = budget_gb - dense - 0.5
    k = max(0, min(n, int(room // per_layer))) if per_layer > 0 and room > 0 else 0
    return dense + k * per_layer, int(moe.get("leadingDense") or 0) + (n - k)


def fit_layout(probe, choices, catalog, quant=None, with_images=True):
    """Place chat model, KV cache, and optional image model peak into the machine's memory pools."""
    pools = []
    for p in probe.get("pools") or [{"id": "ram", "label": "System RAM", "gb": 16.0, "sys": 4.0}]:
        sys_gb = float(p.get("sys", 4.0))
        pools.append({"id": p["id"], "label": p["label"], "gb": float(p["gb"]), "sys": sys_gb,
                      "segs": [{"k": "sys", "gb": sys_gb}], "used": sys_gb})

    def add(pool, kind, gb):
        if pool is not None and gb > 0:
            pool["segs"].append({"k": kind, "gb": round(gb, 2)})
            pool["used"] = round(pool["used"] + gb, 2)

    # cpuOnly: run on the processor (ngl 0) with everything in system RAM; the GPU is not used.
    gpu = None if choices.get("cpuOnly") else next((p for p in pools if p["id"] == "vram"), None)
    ram = next((p for p in pools if p["id"] == "ram"), None)
    main = next((p for p in pools if p["id"] == "main"), None) or (ram if not gpu else None)

    backend = choices.get("backend", "managed")
    mode = "ok"
    img_where = None
    n_cpu_moe = None
    q = quant or choices.get("quant") or "Q4_K_M"

    if backend == "managed":
        model = _find_model(choices.get("model", "qwen4-35b-a3b"), choices, catalog)
        local = match_local_gguf(probe, model, q) if choices.get("useLocal", True) else None
        parts = llm_parts(
            model, q,
            int(choices.get("ctx", 64)),
            int(choices.get("parallel", 2)),
            bool(choices.get("vision", True)),
            bool(choices.get("lora", False)),
            catalog,
            local=local,
            kv_type=normalize_kv_type(choices.get("kvType")),
        )
        w, ctx_gb = parts["w"], parts["ctx"]
        if main:
            add(main, "weights", w)
            add(main, "kv", ctx_gb)
        elif w + ctx_gb <= gpu["gb"] - gpu["sys"]:
            add(gpu, "weights", w)
            add(gpu, "kv", ctx_gb)
        else:
            split = moe_split(model, w, gpu["gb"] - gpu["sys"] - ctx_gb) if model.get("moe") else None
            if split is not None:
                on_gpu, n_cpu_moe = split
            else:
                on_gpu = w * 0.12 if model.get("moe") else max(0.0, gpu["gb"] - gpu["sys"] - ctx_gb - 1.0)
            add(gpu, "weights", on_gpu)
            add(gpu, "kv", ctx_gb)
            add(ram, "weights", max(0.0, w - on_gpu))
            mode = "offload" if model.get("moe") else "slow"
    elif backend == "ollama":
        tag = choices.get("ollamaTag", "")
        tags = probe.get("ollamaTags") or []
        t = next((x for x in tags if x["tag"] == tag), tags[0] if tags else {"gb": 8.0})
        target = main or gpu or ram
        add(target, "weights", float(t.get("gb") or 8.0))
        add(target, "kv", 2.5)

    imgs = selected_images(probe, choices, catalog) if with_images else []
    accel = probe.get("accel", "cpu")
    peak = max((float(_image_variant(im, accel)["peak"]) for im in imgs), default=0.0)
    if peak > 0:
        if main:
            add(main, "img", peak)
        elif gpu and gpu["gb"] - gpu["used"] >= peak:
            add(gpu, "img", peak)
            img_where = "gpu"
        elif ram:
            add(ram, "img", peak)
            img_where = "ram"

    for p in pools:
        p["free"] = round(p["gb"] - p["used"], 2)
        if p["free"] < 0:
            p["state"] = "no"
        elif p["free"] < max(1.5, p["gb"] * 0.1):
            p["state"] = "tight"
        else:
            p["state"] = "ok"

    out = {"pools": pools, "mode": mode, "imgWhere": img_where}
    if n_cpu_moe is not None:
        out["nCpuMoe"] = n_cpu_moe
    return out


def fit_of_quant(probe, choices, catalog, quant):
    shared = not any(p["id"] == "vram" for p in probe.get("pools") or [])
    lay = fit_layout(probe, choices, catalog, quant=quant, with_images=shared)
    return _state_of_layout(lay)


def _state_of_layout(lay):
    if any(p["state"] == "no" for p in lay["pools"]):
        return "no"
    if lay["mode"] != "ok":
        return lay["mode"]
    return "tight" if any(p["state"] == "tight" for p in lay["pools"]) else "ok"


def recommend_quant(probe, choices, catalog):
    if choices.get("model") == "custom" and (choices.get("customModel") or {}).get("localQuant"):
        return str(choices["customModel"]["localQuant"]).upper()
    quants = [x["q"] for x in (catalog.get("quants") or [])]
    if not quants:
        return "Q4_K_M"
    st = {q: fit_of_quant(probe, choices, catalog, q) for q in quants}
    good = quants[:4]
    low = quants[4:]
    if choices.get("backend", "managed") == "managed" and choices.get("useLocal", True) and local_gguf_entries(probe):
        # A good quant already on disk that fits beats a download.
        model = _find_model(choices.get("model", "qwen4-35b-a3b"), choices, catalog)
        for q in good:
            if st[q] in ("ok", "tight") and match_local_gguf(probe, model, q):
                return q
    for q in good:
        if st[q] == "ok":
            return q
    for q in good:
        if st[q] == "tight":
            return q
    for q in ("Q5_K_M", "Q4_K_M"):
        if st.get(q) == "offload":
            return q
    for q in low:
        if st[q] in ("ok", "tight"):
            return q
    for q in reversed(good):
        if st[q] != "no":
            return q
    return quants[-1]


def express_choices(probe, catalog, use_ollama=False):
    """Build a zero-blocker one-click Express Setup configuration for beginners.

    Always picks local access, built-in web search, autostart enabled, and either:
      - Ollama (if requested and Ollama already has a model pulled -> instant 0 GB install), or
      - managed llama.cpp + the best chat model & quant that fits comfortably on this computer.
    Images are left off in Express so beginners never hit license-gate or 20+ GB surprise waits;
    they can always enable Images or Code mode in Customize or later via `shiel setup`.
    """
    choices = _express_base(probe, catalog, use_ollama)
    if choices["backend"] == "managed":
        choices.update(express_model_choice(probe, choices, catalog))
    return choices


def _express_base(probe, catalog, use_ollama=False):
    """Express choices before the chat model, quant and context are picked."""
    defaults = probe.get("defaults") or {}
    ollama_tags = probe.get("ollamaTags") or []
    model_id = defaults.get("model", "qwen3-8b")
    ctx = int(defaults.get("ctx", 32))
    parallel = int(defaults.get("parallel", 1))
    model = _find_model(model_id, {}, catalog)

    return {
        "access": "local",
        "backend": "ollama" if (use_ollama and ollama_tags) else "managed",
        "engine": "auto",
        # Express installs one engine and never the extra native model packs a benchmark pulls
        # (33-54 GB), which its disk check does not count. Customize can turn the benchmark on.
        "autoBench": False,
        "benchProfile": "",
        "model": model_id,
        "quant": None,
        "ctx": ctx,
        "parallel": parallel,
        "vision": bool(model.get("vision")),
        "lora": False,
        "ollamaTag": ollama_tags[0]["tag"] if ollama_tags else "",
        "serverUrl": "",
        "serverKey": "",
        "wantImages": False,
        "images": [],
        "dt": "existing" if probe.get("has", {}).get("drawthings") else "install",
        "dtPath": probe.get("details", {}).get("drawthings_bin", ""),
        "dtLoras": False,
        "comfy": defaults.get("comfy", "install"),
        "comfyDir": probe.get("details", {}).get("comfy_dir", ""),
        "comfyUrl": "",
        "hfToken": "",
        "licenses": [],
        "code": False,
        "codeHarness": "native",
        "claudeProvider": "proxy",
        "claudeApiKey": "",
        "search": "builtin",
        "braveKey": "",
        "searxUrl": "",
        "api": False,
        "autostart": True,
        "cfUrl": "",
        "cfDomain": "",
        "cfAud": "",
        "cfAdmin": "",
    }


# Chat models Express never picks on its own (still offered in Customize). A catalog entry
# can opt out with "express": false; "legacy" entries are never offered at all.
_EXPRESS_SKIP = frozenset()

# Quants whose experts may spill from a separate GPU into system RAM ("offload"); Q8_0 and
# Q6_K would put so much in RAM that a smaller quant fully on the GPU side is the better trade.
_OFFLOAD_QUANTS = frozenset({"Q5_K_M", "Q4_K_M", "Q3_K_M", "IQ2_M"})

# Express limits (the Customize path has none of these).
_EXPRESS_SMALL_GB = 10.0       # at or under this, Express may use an 8K context
_EXPRESS_COMFORT_GB = 0.8      # free memory a small computer must keep after loading the model
_EXPRESS_FLOOR_COMFORT_GB = 0.4  # ...relaxed to this at MIN_CHAT_CTX_K when 0.8 can't be had (an 8 GB Mac)
_EXPRESS_SMALL_QUANTS = ("Q4_K_M", "Q3_K_M")
_EXPRESS_Q5_MAX_GB = 5.0       # Q5_K_M only when the model download is under this
_EXPRESS_RAM_FLOOR_GB = 2.0    # free system RAM an offload pick must leave
_EXPRESS_MAX_DL_GB = 10.0      # download cap away from the Mac (Mac memory is unified, so it can hold more)
_EXPRESS_MAX_DL_BUDGET_GB = 16.0  # ...and only on computers with this much model memory or less
_EXPRESS_DISK_MARGIN_GB = 5.0  # free disk to keep after the download
_EXPRESS_CTX_CAP_GB = 16.0     # at or under this much memory, Express uses at most 16K context
_EXPRESS_MIN_NEED_GB = 8       # "needs at least N GB" never says less than this


def express_models(catalog, probe=None):
    """Chat models Express may pick, best first (see ranked_models)."""
    return [m for m in ranked_models(probe, catalog)
            if m.get("express", True) is not False and m["id"] not in _EXPRESS_SKIP]


def _express_limits(probe, base, catalog):
    """Express limits for this computer (see the _EXPRESS_* constants)."""
    pools = probe.get("pools") or []
    gpu = next((p for p in pools if p["id"] == "vram"), None)
    main = next((p for p in pools if p["id"] == "main"), None)
    ram = next((p for p in pools if p["id"] == "ram"), None)
    mem = float((main or ram or {"gb": 16.0})["gb"])
    cpu = probe.get("accel", "cpu") == "cpu" or bool(base.get("cpuOnly"))
    budget = float(gpu["gb"]) if (gpu and not base.get("cpuOnly")) else mem
    disk = float(probe.get("disk") or 0.0)
    return {
        "small": budget <= _EXPRESS_SMALL_GB,
        "max_ctx": 16 if mem <= _EXPRESS_CTX_CAP_GB else None,
        "max_dl": (None if probe.get("osKind") == "mac" or budget > _EXPRESS_MAX_DL_BUDGET_GB
                   else _EXPRESS_MAX_DL_GB),
        "disk": disk if disk > 0 else None,
        "cpu": cpu,
    }


def _express_eval(probe, t, catalog, model, q, lim):
    """(state, layout, download GB) for one Express candidate, or ("no", ...) when a limit rejects it."""
    shared = not any(p["id"] == "vram" for p in probe.get("pools") or [])
    lay = fit_layout(probe, t, catalog, quant=q, with_images=shared)
    state = _state_of_layout(lay)
    local = match_local_gguf(probe, model, q) if t.get("useLocal", True) else None
    parts = llm_parts(model, q, int(t["ctx"]), int(t["parallel"]), bool(t.get("vision")), False, catalog, local=local,
                      kv_type=normalize_kv_type(t.get("kvType")))
    dl = 0.0 if local else parts["w"]
    if lim and state != "no":
        ram = next((p for p in lay["pools"] if p["id"] == "ram"), None)
        has_gpu = any(p["id"] == "vram" for p in lay["pools"]) and not t.get("cpuOnly")
        if lim["max_dl"] and dl > lim["max_dl"]:
            state = "no"
        elif lim["disk"] and dl + _EXPRESS_DISK_MARGIN_GB > lim["disk"]:
            state = "no"
        elif has_gpu and state in ("offload", "slow") and ram and ram["free"] < _EXPRESS_RAM_FLOOR_GB:
            state = "no"
    return state, lay, dl


def _express_quant_ok(model, q, catalog, lim):
    """Express never goes above Q4_K_M, except Q5_K_M when the model download is small."""
    if not lim or q not in ("Q8_0", "Q6_K", "Q5_K_M"):
        return True
    if q != "Q5_K_M":
        return False
    return llm_parts(model, q, 16, 1, False, False, catalog)["file"] < _EXPRESS_Q5_MAX_GB


def _express_fit(probe, base, catalog, model, quants, states, local_tight=False, lim=None, floor=0.0):
    """First (ctx, parallel, quant) for `model`, roomiest context first, whose fit is in `states`
    and (with `floor`) that leaves at least `floor` GB free in every memory pool.

    A quant already on disk wins over a download at the same setting (as in recommend_quant),
    and with `local_tight` it may also be "tight". With `lim` (Express limits) quants above
    Q4_K_M, large downloads, too little disk and too little spare RAM are skipped. Returns a
    choices update or None.
    """
    c = dict(base, model=model["id"], vision=bool(model.get("vision")), lora=False, quant=None)
    use_local = c.get("useLocal", True) and bool(local_gguf_entries(probe))
    quants = [q for q in quants if _express_quant_ok(model, q, catalog, lim)]

    def accepts(q, st, local):
        if st == "offload" and (q not in _OFFLOAD_QUANTS or not model.get("moe")):
            return False
        return st in states or (local and local_tight and st == "tight")

    for ctx, par in _ctx_candidates(c, catalog, small_ctx=bool(lim and lim["small"])):
        t = dict(c, ctx=ctx, parallel=par)
        ev = {q: _express_eval(probe, t, catalog, model, q, lim) for q in quants}
        st = {q: ev[q][0] if not floor or min(p["free"] for p in ev[q][1]["pools"]) >= floor else "no"
              for q in quants}
        if use_local:
            for q in quants:
                if accepts(q, st[q], True) and match_local_gguf(probe, model, q):
                    return dict(t, quant=q)
        for q in quants:
            if accepts(q, st[q], False):
                return dict(t, quant=q)
    return None


def _express_small_fit(probe, base, catalog, models, lim):
    """Pick for computers with 10 GB or less: Q4_K_M, then Q3_K_M, at the roomiest context that
    leaves _EXPRESS_COMFORT_GB free in every memory pool. Contexts never go below MIN_CHAT_CTX_K:
    when 8K doesn't fit, the next quant, then the next (smaller) model, is tried instead.
    A model gets the relaxed margin (_EXPRESS_FLOOR_COMFORT_GB, at 8K only) before the next, smaller
    model is tried at the same quant, so the best-ranked model that fits at all keeps the pick."""
    for q in _EXPRESS_SMALL_QUANTS:
        for m in models:
            c = dict(base, model=m["id"], vision=bool(m.get("vision")), lora=False, quant=None)
            for comfort in (_EXPRESS_COMFORT_GB, _EXPRESS_FLOOR_COMFORT_GB):
                for ctx, par in _ctx_candidates(c, catalog, small_ctx=True):
                    if ctx < MIN_CHAT_CTX_K:
                        continue
                    if comfort < _EXPRESS_COMFORT_GB and ctx > MIN_CHAT_CTX_K:
                        continue  # the relaxed margin is only for the floor itself
                    t = dict(c, ctx=ctx, parallel=par)
                    state, lay, _ = _express_eval(probe, t, catalog, m, q, lim)
                    if state not in ("ok", "tight") or lay["mode"] != "ok":
                        continue
                    if min(p["free"] for p in lay["pools"]) >= comfort:
                        return dict(t, quant=q)
    return None


def _express_search(probe, base, catalog, models, strict=False, low_pass=False):
    """Run the Express passes (see express_model_choice) over `models`; a choices update or None.
    `low_pass` runs only the Q3_K_M and IQ2_M passes, otherwise the others. Those first need
    _EXPRESS_FLOOR_COMFORT_GB free, so a roomier IQ2_M beats a Q3_K_M with nothing to spare; only
    when no model meets that does the tightest plan that validates win."""
    quants = [x["q"] for x in (catalog.get("quants") or [])] or ["Q4_K_M"]
    good, low = quants[:4], quants[4:]
    lim = _express_limits(probe, base, catalog)
    if lim["max_ctx"]:
        base = dict(base, ctx=min(int(base.get("ctx", 32)), lim["max_ctx"]))
    if lim["cpu"]:
        # No graphics card to help: the smaller model answers noticeably faster.
        models = [m for m in models if float(m.get("params") or 0) <= 5] or models
    if low_pass:
        passes = [([q], ("ok", "offload", "tight"), False, fl)
                  for fl in (_EXPRESS_FLOOR_COMFORT_GB, 0.0) for q in low]
    else:
        passes = [(good, ("ok", "offload"), True, 0.0)]
        if not strict:
            passes += [(good, ("tight",), False, 0.0)]
    for _ in (0, 1):  # the second round ignores disk, so a full disk is reported as a disk problem
        if lim["small"] and not strict and not low_pass:
            hit = _express_small_fit(probe, base, catalog, models, lim)
            if hit:
                return hit
        for qs, states, local_tight, floor in passes:
            for m in models:
                hit = _express_fit(probe, base, catalog, m, qs, states, local_tight, lim, floor)
                if hit:
                    return hit
        if not lim["disk"]:
            break
        lim = dict(lim, disk=None)
    return None


def express_model_choice(probe, choices, catalog, models=None, strict=False):
    """Pick Express's chat model, quant and context: a smaller model at good quality beats a
    bigger one at poor quality.

    Express is more careful than Customize. It never goes above Q4_K_M (Q5_K_M only for a
    download under 5 GB), uses at most 16K context on 16 GB or less, skips candidates whose
    download plus 5 GB would not fit on the disk, caps the download at 10 GB away from the Mac,
    leaves at least 2 GB of RAM free when part of the model sits there, and on a computer with
    no graphics card prefers the smaller, faster model.

    On 10 GB or less the first pass is Q4_K_M, then Q3_K_M, at 8K or more context with at least
    0.8 GB left over. Then, walking the Express models best first and shrinking context (then
    chats at once) before stepping down a model:
      1. a good quant (Q4_K_M or better) that fits comfortably ("ok", or MoE experts in RAM
         on a separate GPU; a good quant already on disk may be "tight");
      2. a good quant that fits "tight";
      3. with a separate GPU too small for the model: passes 1 and 2 on the processor alone
         (`cpuOnly`, ngl 0, everything in system RAM);
      4. Q3_K_M, then 5. IQ2_M (last resort) -- reached only when not even the smallest
         model fits at Q4_K_M;
      6. anything that runs at all, smallest model first (e.g. a dense model spilling to RAM).
    If nothing fits, returns the smallest model with `tooSmall` and a readable `tooSmallMsg`
    (validate_choices surfaces it) instead of a plan that can't load.

    `models` limits the candidates and `strict` runs only pass 1 and returns None when nothing
    fits; express_tiers uses both.
    """
    base = dict(choices, tooSmall=False, tooSmallMsg="")
    all_models = express_models(catalog, probe) or (catalog.get("chat_models") or [])[-1:]
    models = models if models is not None else all_models
    quants = [x["q"] for x in (catalog.get("quants") or [])] or ["Q4_K_M"]
    hit = _express_search(probe, base, catalog, models, strict)
    if hit or strict:
        return hit
    if any(p["id"] == "vram" for p in probe.get("pools") or []):
        # The graphics card is too small: running on the processor beats a lower quant on the card.
        hit = _express_search(probe, dict(base, cpuOnly=True, autoBench=False), catalog, models)
        if hit:
            return hit
    hit = _express_search(probe, base, catalog, models, low_pass=True)
    if hit:
        return hit
    # On the processor an I-quant (IQ2_M) prompts about half as fast as a K-quant, so it is the
    # last resort: every K-quant of every model is tried first.
    cpu = probe.get("accel", "cpu") == "cpu" or bool(base.get("cpuOnly"))
    for qs in ([[q for q in quants if not is_iquant(q)], [q for q in quants if is_iquant(q)]] if cpu else [quants]):
        for m in reversed(models):
            hit = qs and _express_fit(probe, base, catalog, m, qs, ("ok", "offload", "tight", "slow"))
            if hit:
                return hit
    # Nothing fits: report it rather than return a plan validate_choices would reject.
    m = models[-1]
    sizes = sorted({int(x) for x in (catalog.get("context_sizes") or [16])} | set(_SMALL_CTX))
    out = dict(base, model=m["id"], vision=bool(m.get("vision")), lora=False, ctx=sizes[0], parallel=1,
               quant=_EXPRESS_SMALL_QUANTS[0])
    lay = fit_layout(probe, out, catalog, quant=out["quant"], with_images=False)
    sys_gb = max((float(p.get("sys", 0.0)) for p in lay["pools"] if p["id"] != "vram"), default=3.0)
    parts = llm_parts(m, out["quant"], sizes[0], 1, False, False, catalog, kv_type=normalize_kv_type(out.get("kvType")))
    need = max(_EXPRESS_MIN_NEED_GB, 2 * int(-(-(sys_gb + parts["w"] + parts["ctx"]) // 2)))
    out["tooSmall"] = True
    out["tooSmallMsg"] = (
        "This computer doesn't have enough memory to run Shiel's AI model. Closing other apps "
        f"won't free enough. Shiel needs a computer with at least {need} GB of memory."
    )
    return out


_TIER_COPY = {
    "faster": ("Faster", "Quick replies, lighter on this computer"),
    "balanced": ("Balanced", "Good answers at a comfortable speed"),
    "smarter": ("Smarter", "Better answers, slower and a bigger download"),
}


def express_tiers(probe, catalog):
    """Up to three Express speed choices, faster to smarter, as a list of
    {"tier", "label", "blurb", "recommended", "choices"} (the caller adds the plan and download size).

    balanced is exactly express_choices(). faster is the best smaller model that fits with
    plenty of headroom; smarter the largest bigger model that does, both under the Express
    limits. Identical picks collapse into one, a computer that fits only one model gets one
    tier, and the list is empty when nothing fits (or Express would use Ollama's model).
    """
    base = _express_base(probe, catalog)
    if base["backend"] != "managed":
        return []
    bal = express_choices(probe, catalog)
    if bal.get("tooSmall"):
        return []
    models = express_models(catalog, probe)
    bal_model = _find_model(bal["model"], {}, catalog)
    size = float(bal_model.get("params") or 0)

    def pick(group):
        hit = express_model_choice(probe, base, catalog, models=group, strict=True) if group else None
        return dict(base, **hit) if hit else None

    smaller = sorted([m for m in models if float(m.get("params") or 0) < size],
                     key=lambda m: -float(m.get("params") or 0))
    larger = sorted([m for m in models if float(m.get("params") or 0) > size],
                    key=lambda m: -float(m.get("params") or 0))
    out, seen = [], set()
    for tier, choices in (("faster", pick(smaller)), ("balanced", bal), ("smarter", pick(larger))):
        if not choices:
            continue
        key = (choices["model"], choices["quant"], bool(choices.get("cpuOnly")))
        if key in seen:
            continue
        seen.add(key)
        label, blurb = _TIER_COPY[tier]
        out.append({"tier": tier, "label": label, "blurb": blurb, "recommended": tier == "balanced",
                    "choices": choices})
    return out


def public_url(raw):
    """The public address behind Cloudflare as "https://host", or "" when `raw` isn't one."""
    host = re.sub(r"^https://", "", str(raw or "").strip(), flags=re.I).rstrip("/")
    return f"https://{host}" if re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+(:\d+)?", host) else ""


def validate_choices(probe, choices, catalog):
    """Return a user-friendly error message if choices are incomplete or invalid, else empty string."""
    access = choices.get("access", "local")
    if access == "cloudflare":
        if not (choices.get("cfDomain") or "").strip() or "." not in choices.get("cfDomain", ""):
            return "Enter your Cloudflare Access team domain."
        if len((choices.get("cfAud") or "").strip()) < 8:
            return "Enter your Cloudflare Access application AUD tag."
        if str(choices.get("cfUrl") or "").strip() and not public_url(choices.get("cfUrl")):
            return "Enter the public address, such as https://chat.example.com."
        admin = (choices.get("cfAdmin") or "").strip()
        if "@" not in admin or admin.startswith("@") or admin.endswith("@"):
            return "Enter the email you sign in with through Cloudflare Access. It becomes the admin."
    elif access == "tailscale":
        if not probe.get("has", {}).get("tailscale"):
            return "Install and sign in to Tailscale, then click Check again."

    backend = choices.get("backend", "managed")
    if backend == "server":
        url = (choices.get("serverUrl") or "").strip()
        if not url.startswith(("http://", "https://")):
            return "Enter your model server's address (starting with http:// or https://)."
    elif backend == "ollama":
        if not (choices.get("ollamaTag") or "").strip():
            return "Pick an Ollama model."
    else:
        q = choices.get("quant") or recommend_quant(probe, choices, catalog)
        if fit_of_quant(probe, choices, catalog, q) == "no":
            if choices.get("tooSmall") and choices.get("tooSmallMsg"):
                return choices["tooSmallMsg"]
            return "That quantization doesn't fit in memory. Pick a smaller one or reduce context."
        if choices.get("model") == "custom":
            cm = choices.get("customModel") or {}
            repo = (cm.get("repo") or "").strip()
            if "/" not in repo and not cm.get("localPath"):
                return "Enter a Hugging Face repository like owner/model-gguf."

    imgs = selected_images(probe, choices, catalog)
    if choices.get("wantImages"):
        accel = probe.get("accel", "cpu")
        # never drop a chosen model quietly: the install would report ready without it
        missing = [im["name"] for im in catalog.get("image_models") or []
                   if im["id"] in (choices.get("images") or []) and not _image_variant(im, accel)]
        if missing:
            return f"{' and '.join(missing)} can't be set up automatically on this computer. Untick it."
        if not imgs:
            return "Pick at least one image model, or choose Not now."
        accepted = set(choices.get("licenses") or [])
        missing_lic = [im["name"] for im in imgs if image_needs_license(im) and im["id"] not in accepted]
        if missing_lic:
            return f"Accept the license for {' and '.join(missing_lic)}, or untick it."
        needs_hf = [im for im in imgs if im.get("gated") and _image_variant(im, accel)["engine"] != "drawthings"]
        if needs_hf and len((choices.get("hfToken") or "").strip()) < 8:
            return "Paste a Hugging Face token for the gated image models."
        uses_comfy = any(_image_variant(im, accel)["engine"] == "comfy" for im in imgs)
        if uses_comfy:
            cmode = choices.get("comfy", "")
            if not cmode:
                return "Choose where ComfyUI runs."
            if cmode == "folder" and not (choices.get("comfyDir") or "").strip():
                return "Enter your ComfyUI folder."
            if cmode == "url" and not (choices.get("comfyUrl") or "").startswith(("http://", "https://")):
                return "Enter ComfyUI's address."
        uses_dt = any(_image_variant(im, accel)["engine"] == "drawthings" for im in imgs)
        if uses_dt and choices.get("dt") == "path" and not (choices.get("dtPath") or "").strip():
            return "Enter the path to draw-things-cli."

    if choices.get("code"):
        harness = choices.get("codeHarness") or "native"
        if harness not in ("native", "claude", "qwen", "both", "custom"):
            return "Choose a coding harness."
        if harness == "custom":
            cid = (choices.get("customAgentId") or "").strip()
            if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", cid) or cid in ("native", "qwen", "claude"):
                return "Enter a lowercase id for your custom harness (letters, numbers, hyphens)."
            if not (choices.get("customAgentCmd") or "").strip():
                return "Enter the command to launch your custom ACP harness."

    search = choices.get("search", "builtin")
    if search == "brave" and len((choices.get("braveKey") or "").strip()) < 8:
        return "Paste your Brave Search API key, or choose Built-in search."
    if search == "searxng" and not probe.get("has", {}).get("docker"):
        if not (choices.get("searxUrl") or "").startswith(("http://", "https://")):
            return "Install Docker or enter your SearXNG address."

    return ""


# ------------------------------------------------------------------ oMLX engine (macOS, Apple Silicon)
#
# On a Mac with Apple Silicon, a model whose catalog entry has an "mlx" build runs on oMLX (the Shiel fork,
# docs/superpowers/specs/2026-12-19-omlx-engine-design.md) instead of llama.cpp. Everything else keeps llama.cpp:
# Linux, Windows, Intel Macs, models with no MLX build (no catalog entry has one until a repository is verified),
# a model that needs images or an adapter the MLX path can't give, and a Mac with no oMLX that setup can't fetch
# (catalog "omlx.source" is null until the fork is published). The decision is `omlx_decision`; build_plan acts on it.

_OWNER_REPO = re.compile(r"[\w.-]+/[\w.-]+")


def omlx_source(catalog):
    """The catalog's `omlx.source` when setup can download from it, else None.

    `{"repo": "owner/name", "patterns": [regex...], "tag": optional, "mb": N}` is a GitHub release archive;
    `{"url": "https://...", "sha256": "<64 hex>", "mb": N}` is one direct download (https, a host in allowed_hosts,
    and a checksum: nothing unverified is ever unpacked). Anything else, including null, means "no source yet"."""
    omlx = (catalog or {}).get("omlx")
    src = omlx.get("source") if isinstance(omlx, dict) else None
    if not isinstance(src, dict):
        return None
    if src.get("url"):
        ok = check_allowed_url(src["url"], catalog) and re.fullmatch(r"[0-9a-fA-F]{64}", str(src.get("sha256") or ""))
        return src if ok else None
    pats = src.get("patterns")
    if _OWNER_REPO.fullmatch(str(src.get("repo") or "")) and isinstance(pats, list) and pats \
            and all(isinstance(x, str) and x for x in pats):
        return src
    return None


def mlx_variant(model):
    """A model's MLX build, or None. A catalog chat model may carry
    "mlx": {"repo": "<hf repo, one MLX model folder>", "gb": <download size>, "vision": <bool, reads images>,
    "quant": "<label, e.g. 4-bit>", "revision": "<optional branch or commit, default main>"}.
    The field is left out where no build has been checked: setup never guesses a repository."""
    v = (model or {}).get("mlx")
    if not isinstance(v, dict):
        return None
    try:
        gb = float(v.get("gb") or 0)
    except (TypeError, ValueError):
        gb = 0.0
    if not _OWNER_REPO.fullmatch(str(v.get("repo") or "")) or gb <= 0:
        return None
    return v


# oMLX's KV cache is one paged pool shared by every request, allocated lazily as tokens arrive (a slot that is idle
# holds none), so its memory is budgeted as ONE pool of `ctx` tokens (like llama-server's `--kv-unified`), not
# llama.cpp's `ctx` x `parallel`, and only a fraction of that pool is reserved up front: the estimate is what the
# model needs to be loaded and used, and the fork's memory guard (registry docstring, docs/reference.md) rejects a
# prompt that would take the process past the Metal limit. The Model Broker's estimate (registry.omlx_kv_tokens) uses
# the same numbers.
#
# Default reserve: 0.25 of the pool, so Qwen4-35B-A3B at ctx 262144 x 2 chats (65536 tokens, 1.46 GiB) is admitted on a
# 64 GB Mac whose Metal cap is 51.84 GiB while other apps hold up to about 6.5 GB wired. A model's `pack_meta`
# "omlx_kv_reserve" and the `models.json` policy key of the same name (a fraction of ctx, 0 < x <= 1; 1 reserves the
# whole window) override it. It is never less than OMLX_KV_RESERVE_FLOOR_TOKENS, or the whole `ctx` when that is smaller.
OMLX_KV_RESERVE = 0.25
OMLX_KV_RESERVE_FLOOR_TOKENS = 32768
# What an oMLX process holds on top of weights, recurrent state and KV: the fixed half of llama.cpp's compute-buffer
# allowance (`runtime_overhead_gb(0)`). Measured on Qwen4-35B-A3B (oQ5e, 4 slots, MTP off, KV not yet allocated): 39.2
# to 39.7 GiB of process footprint after load for 38.98 GiB of weights and 0.24 GiB of state, i.e. at most 0.5 GiB.
# llama.cpp's 1.2 GB (it grows with the context) does not apply: the fork's guard accounts for prefill scratch itself.
OMLX_OVERHEAD_GB = 0.6
# Added to an oMLX model's weights when its Lightning MTP head is on (`pack_meta` `"mtp": true`): measured about
# +0.6 GB at load and +0.5 GB of footprint on Qwen4-35B-A3B, budgeted at 1.5 GB.
OMLX_MTP_EXTRA_GB = 1.5


def omlx_kv_reserve_fraction(value):
    """A `pack_meta` / policy `omlx_kv_reserve` as a fraction of the context in (0, 1]: a number or a string such
    as "0.3" or "30%". None for anything else (unset, zero, negative, above 1, not a number, a bool), which means
    the caller's default."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, str):
            text = value.strip()
            frac = float(text[:-1]) / 100.0 if text.endswith("%") else float(text)
        else:
            frac = float(value)
    except (TypeError, ValueError):
        return None
    return frac if 0.0 < frac <= 1.0 and frac == frac else None


def omlx_kv_tokens(ctx, parallel=1, reserve=None):
    """Tokens of KV an oMLX model reserves in the estimate: one pool shared by all chats (`parallel` does not
    multiply it; each slot's fixed recurrent state is priced apart), of which `reserve` (a fraction of `ctx`, default
    `OMLX_KV_RESERVE`) is counted, never fewer than `OMLX_KV_RESERVE_FLOOR_TOKENS` and never more than `ctx`.
    What this guarantees: that many tokens of context in flight, across all chats together, fit the estimate; a
    longer one is up to the fork's memory guard, which admits it while the process stays under the Metal limit."""
    ctx = max(1, int(ctx))
    frac = omlx_kv_reserve_fraction(reserve) or OMLX_KV_RESERVE
    return min(ctx, max(OMLX_KV_RESERVE_FLOOR_TOKENS, int(math.ceil(ctx * frac))))


def _omlx_kv_model(model):
    """`model` with the cache oMLX adds on top of the GGUF header's KV facts: a catalog `kv` may carry
    `omlxExtraBytesPerToken`, the fork's QSA indexer cache of the full-attention layers (Qwen4-35B-A3B: 10 layers x
    (256 index key + 24 position + 64 block key) bytes = 3440; llama.cpp has no such cache, so the GGUF header and
    llama.cpp's estimate leave it out). Without it the model is returned unchanged."""
    kv = (model or {}).get("kv")
    extra = float(kv.get("omlxExtraBytesPerToken") or 0) if isinstance(kv, dict) else 0.0
    if not (extra > 0 and kv.get("kvBytesPerToken") is not None):
        return model
    return dict(model, kv=dict(kv, kvBytesPerToken=float(kv["kvBytesPerToken"]) + extra))


def omlx_fit(probe, choices, model, mlx, catalog, lora=False, kv_reserve=None):
    """"ok", "tight" or "no": whether the MLX build, its KV cache (always f16: oMLX has no KV cache type setting,
    so the choice's kvType, a llama.cpp option, does not shrink it; budgeted for `omlx_kv_tokens`, the reserved part
    of one shared pool, not `ctx` x `parallel`; `kv_reserve` overrides `OMLX_KV_RESERVE`) and the adapter fit the
    Mac's unified memory next to the system's own share. oMLX has no GPU and RAM split to offload to."""
    main = next((p for p in probe.get("pools") or [] if p.get("id") == "main"), None)
    if not main:
        return "no"
    adapter = lora_adapter(model) if lora else None
    w = float(mlx["gb"]) + (float(adapter.get("gb") or 0.35) if adapter else 0.0)
    ctx_k, parallel = int(choices.get("ctx", 64)), int(choices.get("parallel", 2))
    kv = kv_cache_gb(_omlx_kv_model(model), ctx_k, parallel, "f16", tokens=omlx_kv_tokens(ctx_k * 1024, parallel, kv_reserve),
                     overhead_gb=OMLX_OVERHEAD_GB)
    free = float(main["gb"]) - float(main.get("sys", 4.0)) - w - kv
    if free < 0:
        return "no"
    return "tight" if free < max(1.5, float(main["gb"]) * 0.1) else "ok"


def omlx_decision(probe, choices, model, catalog):
    """Whether this install runs the chat model on oMLX, and why not when it doesn't.

    Returns {"use": bool, "install": bool, "mlx": the model's MLX build or None, "found": the working oMLX already
    on this computer (probe["omlx"]) or None, "why": a plain sentence when `use` is false and a person would
    wonder, else ""}. `install` means setup downloads oMLX itself (catalog omlx.source) because none works here.
    `choices["engine"]` starting with "llama" opts out; "auto" (the default) and "omlx" both mean "use oMLX
    when it can run this model"."""
    out = {"use": False, "install": False, "mlx": None, "found": None, "why": ""}
    if probe.get("osKind") != "mac" or probe.get("arch") != "arm64":
        return out
    if choices.get("backend", "managed") != "managed" or model.get("id") == "custom":
        return out
    if str(choices.get("engine") or "auto").strip().lower().startswith("llama"):
        out["why"] = "You chose llama.cpp."
        return out
    name = model.get("display_name") or model.get("name") or "This model"
    mlx = mlx_variant(model)
    if not mlx:
        out["why"] = f"There is no MLX build of {name} in Shiel's list, so llama.cpp runs it."
        return out
    out["mlx"] = mlx
    if bool(choices.get("vision", True)) and model.get("vision") and not mlx.get("vision"):
        out["why"] = f"The MLX build of {name} can't read images, so llama.cpp runs it."
        return out
    adapter = lora_adapter(model) if choices.get("lora") else None
    if adapter and not (str(adapter["file"]).lower().endswith(".gguf") or (adapter.get("gguf") or {}).get("architecture")):
        out["why"] = "The Unfiltered adapter can't be prepared for oMLX yet, so llama.cpp runs this model."
        return out
    have = probe.get("omlx") if isinstance(probe.get("omlx"), dict) else {}
    if have.get("found") and have.get("ok"):
        out["found"] = have
    elif omlx_source(catalog):
        out["install"] = True
    else:
        bad = f" The one at {have['path']} can't be used: {have['reason']}" if have.get("found") and have.get("reason") else ""
        out["why"] = "oMLX isn't installed and Shiel has no download for it yet, so llama.cpp runs this model." + bad
        return out
    if omlx_fit(probe, choices, model, mlx, catalog, lora=bool(adapter)) == "no":
        out["why"] = f"The MLX build of {name} doesn't fit in this Mac's memory, so llama.cpp runs it."
        out["found"] = None
        out["install"] = False
        return out
    out["use"] = True
    return out


OMLX_PROXY_URL = "http://127.0.0.1:8081"   # an oMLX model is started by the Model Broker in api_proxy.py: the web app talks to it


def _omlx_engine_action(omlx, catalog, choices):
    """The plan step that makes oMLX available: use the working one on this computer, or install the catalog's."""
    found = omlx.get("found")
    if found:
        ver = f"version {found['version']}, " if found.get("version") else ""
        return {"id": "omlx", "kind": "omlx_install", "what": "Use the oMLX already on this computer",
                "detail": f"{found['path']}, {ver}nothing to download", "gb": 0.0, "params": {"found": found}}
    src = omlx_source(catalog) or {}
    try:
        mb = float(src.get("mb") or 0)
    except (TypeError, ValueError):
        mb = 0.0
    return {"id": "omlx", "kind": "omlx_install", "what": "Install oMLX",
            "detail": "The Apple Silicon model engine, into Shiel's own engines folder (no admin needed)",
            "gb": round(mb / 1024.0, 3), "params": {"source": src}}


def build_plan(probe, choices, catalog):
    """Turn `(probe, choices, catalog)` into an ordered list of install actions + summary."""
    c = copy.deepcopy(choices)
    accel = probe.get("accel", "cpu")
    os_kind = probe.get("osKind", "linux")
    has = probe.get("has") or {}
    actions = []

    imgs = selected_images(probe, c, catalog)
    dt_imgs = [im for im in imgs if _image_variant(im, accel)["engine"] == "drawthings"]
    comfy_imgs = [im for im in imgs if _image_variant(im, accel)["engine"] == "comfy"]
    selected_engines = []
    auto_bench = False
    bench_profile = engine_bench.default_bench_profile(c) if engine_bench else "balanced"
    rocm_runtime_planned = False

    backend = c.get("backend", "managed")
    omlx = {"use": False, "install": False, "mlx": None, "found": None, "why": ""}
    if backend == "managed":
        model = _find_model(c.get("model", "qwen4-35b-a3b"), c, catalog)
        quant = c.get("quant") or recommend_quant(probe, c, catalog)
        c["quant"] = quant
        ctx = int(c.get("ctx", 64))
        parallel = int(c.get("parallel", 2))
        vision = bool(c.get("vision", True)) and bool(model.get("vision"))
        adapter = lora_adapter(model)
        lora = bool(c.get("lora", False)) and adapter is not None
        local = match_local_gguf(probe, model, quant) if c.get("useLocal", True) else None
        kv_type = normalize_kv_type(c.get("kvType")) or catalog_kv_type(model) or DEFAULT_KV_TYPE
        parts = llm_parts(model, quant, ctx, parallel, vision, lora, catalog, local=local, kv_type=kv_type)
        omlx = omlx_decision(probe, c, model, catalog)
        omlx_use = omlx["use"]
        llama_info = probe.get("llama") or {"build": probe.get("llamaTarget", "cpu"), "mb": 35}
        lay = fit_layout(probe, c, catalog, quant=quant, with_images=False)
        n_cpu_moe = (int(lay.get("nCpuMoe", 12)) if lay["mode"] == "offload" else 0)
        ngl = 0 if (accel == "cpu" or c.get("cpuOnly")) else (30 if lay["mode"] == "slow" else 999)

        # On Linux NVIDIA/AMD GPUs, bundle eligible multi-engine candidates and auto-benchmark.
        if engine_bench and os_kind == "linux" and accel in ("cuda", "rocm") and not c.get("cpuOnly"):
            cands = engine_bench.eligible_engines(probe, model["id"], catalog, choices=c)
            found_pin = None
            if engine_scan:
                # engines already on this computer take the place of the download with the same family and backend
                cands, found_pin = engine_scan.merge_bench_candidates(cands, probe, c, catalog, model["id"])
            req_eng = str(c.get("engine") or "auto").strip()
            if found_pin:
                selected_engines = [e for e in cands if e["id"] == found_pin["id"]]
                auto_bench = False
            elif req_eng and req_eng != "auto":
                chosen = [e for e in cands if e["id"] == req_eng or e.get("replaces") == req_eng]
                if not chosen:
                    spec = (catalog.get("inference_engines") or {}).get(req_eng)
                    if spec:
                        chosen = [{
                            "id": req_eng, "name": spec.get("name", req_eng),
                            "family": spec.get("family", "llama"), "backend": spec.get("backend", accel),
                            "mb": int(spec.get("mb") or 0), "desc": spec.get("desc", ""),
                            "llama_target": spec.get("llama_target", probe.get("llamaTarget", "linux-cpu")),
                        }]
                selected_engines = chosen
                auto_bench = False
            else:
                want_bench = bool(c.get("autoBench", True))
                if want_bench and len(cands) >= 2:
                    selected_engines = cands
                    auto_bench = True
                elif cands:
                    selected_engines = cands[:1]
                    auto_bench = False

        if selected_engines:
            needs_rocm_rt = (
                accel == "rocm"
                and not (engine_bench and engine_bench.system_rocm_ok(probe))
                and any(e.get("family") == "llama" and e.get("backend") == "rocm" and e.get("source") != "found"
                        for e in selected_engines)
            )
            if needs_rocm_rt:
                rocm_runtime_planned = True
                actions.append({
                    "id": "rocm-runtime",
                    "kind": "rocm_runtime_install",
                    "what": "Bundle ROCm user-space runtime",
                    "detail": "Installs pip ROCm libraries into Shiel's private runtime (no sudo, no /opt/rocm needed)",
                    "gb": 1.2,
                    "params": {"gfx_target": (probe.get("gpuInfo") or {}).get("gfx_target", "")},
                })
            for eng in selected_engines:
                if eng.get("source") == "found":
                    actions.append({
                        "id": f"engine-{eng['id']}",
                        "kind": "engine_install",
                        "what": "Use the " + {"llama": "llama.cpp", "radiance": "Radiance"}.get(eng["family"], eng["family"])
                                + " already on this computer",
                        "detail": f"{eng['path']}"
                                  + (f", build {eng['build']}" if eng.get("build") else "") + ", nothing to download",
                        "gb": 0.0,
                        "params": {"engine_id": eng["id"], "engine": eng},
                    })
                    continue
                actions.append({
                    "id": f"engine-{eng['id']}",
                    "kind": "engine_install",
                    "what": f"Bundle {eng['name']}",
                    "detail": eng.get("desc") or f"{eng['name']} inference engine",
                    "gb": round(float(eng.get("mb") or 0) / 1024.0, 3),
                    "params": {"engine_id": eng["id"], "engine": eng},
                })
        elif omlx_use:
            actions.append(_omlx_engine_action(omlx, catalog, c))
        else:
            found_llama = engine_scan.pick_llama_to_use(probe, c, catalog) if engine_scan else None
            if found_llama:
                actions.append({
                    "id": "llama",
                    "kind": "llama_download",
                    "what": "Use the llama.cpp already on this computer",
                    "detail": f"{found_llama['path']}, build {found_llama.get('build')}, nothing to download",
                    "gb": 0.0,
                    "params": {"target": probe.get("llamaTarget", "linux-cpu"), "found": found_llama},
                })
            else:
                actions.append({
                    "id": "llama",
                    "kind": "llama_download",
                    "what": "Download llama.cpp",
                    "detail": f"{llama_info['build']} build from ggml-org/llama.cpp",
                    "gb": round(float(llama_info["mb"]) / 1024.0, 3),
                    "params": {"target": probe.get("llamaTarget", "linux-cpu")},
                })
        # Plan optimal model format(s) per selected engine family:
        # - llama.* uses GGUF (+ mmproj)
        # - strata / basalt / radiance use their native HF pack when available & fitting,
        #   else convert the downloaded GGUF with the engine's own converter.
        family_plans = {}
        if selected_engines and engine_bench:
            for eng in selected_engines:
                fam = eng.get("family", "llama")
                if fam not in family_plans:
                    family_plans[fam] = engine_bench.resolve_engine_model_plan(fam, model, probe, choices=c, catalog=catalog)
        else:
            family_plans["llama"] = {"family": "llama", "format": "gguf", "strategy": "gguf", "includes_vision": False, "gb": 0.0}

        needs_gguf = not omlx_use and any(fp.get("strategy") in ("gguf", "convert_gguf") for fp in family_plans.values())
        needs_gguf_mmproj = needs_gguf and vision and (model["repo"] or (local or {}).get("mmproj"))

        if needs_gguf:
            model_params = {
                "model_id": model["id"],
                "repo": model["repo"],
                "fallback_repos": model.get("fallback_repos") or [],
                "quant": quant,
                "hf_token": c.get("hfToken", ""),
                **license_info(model),
            }
            if local:
                model_params["local_path"] = local["path"]
                src = {"ollama": "Ollama", "lmstudio": "LM Studio", "hf": "Hugging Face cache"}.get(local.get("source"), "this computer")
                actions.append({
                    "id": "model",
                    "kind": "model_download",
                    "what": f"Use your existing {model['name']}, {quant}",
                    "detail": f"{local['path']} (from {src}), nothing to download",
                    "gb": 0.0,
                    "params": model_params,
                })
            else:
                actions.append({
                    "id": "model",
                    "kind": "model_download",
                    "what": f"Download {model['name']}, {quant}",
                    "detail": f"From {model['repo']} on Hugging Face (GGUF)",
                    "gb": parts["file"],
                    "params": model_params,
                })

        if omlx_use:
            mlx = omlx["mlx"]
            actions.append({
                "id": "model",
                "kind": "mlx_model_download",
                "what": f"Download {model['name']} (MLX)",
                "detail": f"From {mlx['repo']} on Hugging Face" + (f", {mlx['quant']}" if mlx.get("quant") else ""),
                "gb": round(float(mlx["gb"]), 2),
                "params": {
                    "model_id": model["id"],
                    "repo": mlx["repo"],
                    "revision": str(mlx.get("revision") or "main"),
                    "bytes": int(mlx.get("bytes") or 0),
                    "hf_token": c.get("hfToken", ""),
                    **license_info(model),
                },
            })

        # Emit per-engine native model download / GGUF conversion steps for non-llama engines.
        for fam, fp in family_plans.items():
            if fam == "llama":
                continue
            if fp.get("strategy") == "native_download":
                actions.append({
                    "id": f"model-{fam}",
                    "kind": "engine_model_prep",
                    "what": f"Download {model['name']} ({fp.get('label', fam)})",
                    "detail": f"Native .{fp.get('format', fam)} format from {fp['repo']} on Hugging Face",
                    "gb": float(fp.get("gb") or 0.0),
                    "params": {
                        "model_id": model["id"],
                        "family": fam,
                        "model_plan": fp,
                        "hf_token": c.get("hfToken", ""),
                    },
                })
            else:
                actions.append({
                    "id": f"model-{fam}",
                    "kind": "engine_model_prep",
                    "what": f"Convert {model['name']} to .{fp.get('format', fam)}",
                    "detail": f"Packs the downloaded GGUF into {fam}'s native format",
                    "gb": 0.0,
                    "params": {
                        "model_id": model["id"],
                        "family": fam,
                        "model_plan": fp,
                        "hf_token": c.get("hfToken", ""),
                    },
                })

        local_mm = (local or {}).get("mmproj")
        if needs_gguf_mmproj:
            mm_params = {
                "model_id": model["id"],
                "repo": model["repo"],
                "fallback_repos": model.get("fallback_repos") or [],
                "hf_token": c.get("hfToken", ""),
            }
            if local_mm:
                mm_params["local_path"] = local_mm["path"]
            actions.append({
                "id": "mmproj",
                "kind": "mmproj_download",
                "what": "Use your existing image reader" if local_mm else "Download the image reader",
                "detail": local_mm["path"] if local_mm else "mmproj GGUF, lets the model see pictures you upload",
                "gb": 0.0 if local_mm else float(model.get("mmprojGB") or 0.9),
                "params": mm_params,
            })
        if lora:
            target_fams = sorted({e.get("family", "llama") for e in selected_engines}) if selected_engines else ["llama"]
            lora_params = {"model_id": model["id"], "repo": adapter["repo"], "file": adapter["file"],
                           "sha256": adapter.get("sha256") or "", "hf_token": c.get("hfToken", ""),
                           **{k: adapter[k] for k in ("config", "gguf") if adapter.get(k)}}
            if target_fams != ["llama"] or omlx_use:   # oMLX takes the llama.cpp GGUF adapter and converts it itself
                lora_params["engine_families"] = target_fams
            actions.append({
                "id": "lora",
                "kind": "lora_download",
                "what": "Download & prepare the Unfiltered adapter",
                "detail": "Prepared for your selected engine(s); profiles turn it on per chat",
                "gb": float(adapter.get("gb") or 0.35),
                "params": lora_params,
            })
        actions.append({
            "id": "key",
            "kind": "api_key",
            "what": "Create a local model key",
            "detail": "Generated on this computer and kept in ~/.config/shiel/api-key",
            "gb": 0.0,
            "params": {"mode": "generate"},
        })
        model_id = model["id"]
        model_name = model.get("display_name") or model["name"]
        upstream = OMLX_PROXY_URL if omlx_use else "http://127.0.0.1:8080"
        llama_run = {"ctx": llama_ctx_tokens(ctx, parallel), "parallel": parallel, "ngl": ngl, "n_cpu_moe": n_cpu_moe, "vision": vision, "lora": lora,
                     "kv_type": kv_type}
        if auto_bench and len(selected_engines) >= 2:
            names = ", ".join(e["name"] for e in selected_engines)
            actions.append({
                "id": "bench",
                "kind": "engine_benchmark",
                "what": "Benchmark inference engines & keep fastest",
                "detail": f"Measures {names} ({bench_profile} profile), keeps the fastest and deletes the rest",
                "gb": 0.0,
                "params": {
                    "engines": [e["id"] for e in selected_engines],
                    "profile": bench_profile,
                    "model_id": model_id,
                    "llama_run": llama_run,
                    "keep_rocm_runtime": bool(comfy_imgs and accel == "rocm"),
                },
            })
    elif backend == "ollama":
        tag = c.get("ollamaTag") or ((probe.get("ollamaTags") or [{}])[0].get("tag") or "qwen3:8b")
        actions.append({
            "id": "ollama",
            "kind": "verify_upstream",
            "what": "Connect to Ollama",
            "detail": f"Model {tag} on http://127.0.0.1:11434",
            "gb": 0.0,
            "params": {"url": "http://127.0.0.1:11434", "api_key": ""},
        })
        actions.append({
            "id": "key",
            "kind": "api_key",
            "what": "Save local key file",
            "detail": "Placeholder key for Ollama (stays on this computer)",
            "gb": 0.0,
            "params": {"mode": "value", "value": "ollama"},
        })
        model_id = tag
        model_name = tag
        upstream = "http://127.0.0.1:11434"
        llama_run = None
    else:
        url = (c.get("serverUrl") or "http://127.0.0.1:8080").rstrip("/")
        model_id = c.get("serverModel") or "default"
        model_name = c.get("serverModel") or "Local model"
        actions.append({
            "id": "server",
            "kind": "verify_upstream",
            "what": "Connect to your model server",
            "detail": url,
            "gb": 0.0,
            "params": {"url": url, "api_key": c.get("serverKey", "")},
        })
        actions.append({
            "id": "key",
            "kind": "api_key",
            "what": "Save model server key",
            "detail": "Stored in ~/.config/shiel/api-key",
            "gb": 0.0,
            "params": {"mode": "value", "value": c.get("serverKey", "") or "none"},
        })
        upstream = url
        llama_run = None

    # Images (selected_images already resolved above)

    if dt_imgs:
        dt_mode = c.get("dt", "existing" if has.get("drawthings") else "install")
        if dt_mode == "install":
            dt_cat = catalog.get("draw_things") or {}
            actions.append({
                "id": "dt",
                "kind": "drawthings_install",
                "what": "Install draw-things-cli",
                "detail": f"{dt_cat.get('version', 'v26.1128.0')} from GitHub releases into ~/.local/bin",
                "gb": round(float(dt_cat.get("mb", 280)) / 1024.0, 2),
                "params": {"version": dt_cat.get("version", "v26.1128.0")},
            })
        else:
            dt_path = c.get("dtPath") if dt_mode == "path" else (probe.get("details", {}).get("drawthings_bin") or "~/.local/bin/draw-things-cli")
            actions.append({
                "id": "dt",
                "kind": "noop",
                "what": "Use your draw-things-cli",
                "detail": dt_path,
                "gb": 0.0,
                "params": {"path": dt_path},
            })
        for im in dt_imgs:
            v = _image_variant(im, accel)
            actions.append({
                "id": f"img-{im['id']}",
                "kind": "drawthings_model",
                "what": f"Download {im['name']}",
                "detail": f"{v['label']}, via draw-things-cli models ensure",
                "gb": float(v["dl"]),
                "params": {"dt_model": v["dt_model"]},
            })

    if comfy_imgs:
        cmode = c.get("comfy", "existing" if has.get("comfy") else "install")
        if cmode == "install":
            actions.append({
                "id": "comfy",
                "kind": "comfy_install",
                "what": "Install ComfyUI",
                "detail": f"In ~/ComfyUI with its own Python environment and {probe.get('torch', 'PyTorch')}"
                          + (" (bundles ROCm libs)" if accel == "rocm" and not has.get("rocm") else ""),
                "gb": round(float((catalog.get("comfyui") or {}).get("mb", 4600)) / 1024.0, 1),
                "params": {
                    "accel": accel,
                    "rocm_found": bool(has.get("rocm")),
                    "gfx_target": (probe.get("gpuInfo") or {}).get("gfx_target", ""),
                },
            })
        elif cmode == "existing":
            actions.append({
                "id": "comfy",
                "kind": "noop",
                "what": "Connect to your ComfyUI",
                "detail": "Port 8188, sharing ~/ComfyUI-Shared/models",
                "gb": 0.0,
                "params": {"url": "http://127.0.0.1:8188"},
            })
        elif cmode == "folder":
            actions.append({
                "id": "comfy",
                "kind": "comfy_link",
                "what": "Use your ComfyUI folder",
                "detail": f"{c.get('comfyDir', '~/ComfyUI')}: Shiel shares its models folder",
                "gb": 0.0,
                "params": {"dir": c.get("comfyDir", "~/ComfyUI")},
            })
        else:
            actions.append({
                "id": "comfy",
                "kind": "noop",
                "what": "Connect to ComfyUI",
                "detail": c.get("comfyUrl", ""),
                "gb": 0.0,
                "params": {"url": c.get("comfyUrl", "")},
            })
        accepted = set(c.get("licenses") or [])
        for im in comfy_imgs:
            v = _image_variant(im, accel)
            downloads = comfy_downloads(v)
            if cmode == "url":
                # A ComfyUI on another computer reads its own models folder: nothing to fetch here.
                actions.append({
                    "id": f"img-{im['id']}",
                    "kind": "noop",
                    "what": f"Put {im['name']} on your ComfyUI computer",
                    "detail": "Into its models folder: " + ", ".join(d["dest"] for d in downloads),
                    "gb": 0.0,
                    "params": {"id": im["id"], "downloads": downloads},
                })
                continue
            gb = round(sum(d["bytes"] for d in downloads) / 1e9, 1)
            actions.append({
                "id": f"img-{im['id']}",
                "kind": "comfy_model_download",
                "what": f"Download {im['name']}",
                "detail": f"{v['label']}, {len(downloads)} file{'s' if len(downloads) != 1 else ''} into ~/ComfyUI-Shared/models",
                "gb": gb,
                "params": {
                    "id": im["id"],
                    "name": im["name"],
                    "downloads": downloads,
                    "hf_token": c.get("hfToken", "") if any(d["auth"] == "hf" for d in downloads) else "",
                    "civitai_key": c.get("civitaiKey", "") if any(d["auth"] == "civitai" for d in downloads) else "",
                    "license_accepted": (not image_needs_license(im)) or im["id"] in accepted,
                    **license_info(im),
                    "license_page": ("https://huggingface.co/" + v["hf_repo"]) if v.get("hf_repo") else im.get("page", ""),
                },
            })

    # Extras
    code_harness = c.get("codeHarness") or "native"
    needs_native = bool(c.get("code")) and code_harness == "native"
    needs_claude = bool(c.get("code")) and code_harness in ("claude", "both")
    needs_qwen = bool(c.get("code")) and code_harness in ("qwen", "both")
    needs_custom = bool(c.get("code")) and code_harness == "custom"
    api_asked = bool(c.get("api")) or needs_native or (needs_claude and c.get("claudeProvider", "proxy") == "proxy")
    wants_api = api_asked or omlx["use"]   # the Model Broker (inside the API proxy) is what starts an oMLX model

    if needs_native:
        actions.append({
            "id": "native-code",
            "kind": "noop",
            "what": "Configure Shiel Code",
            "detail": "Built-in local coding harness pointed at your local model (no extra download)",
            "gb": 0.0,
            "params": {"model_id": model_id, "upstream": upstream},
        })

    if needs_claude:
        cprov = c.get("claudeProvider", "proxy")
        ckey = c.get("claudeApiKey", "")
        if has.get("claude"):
            cbin = (probe.get("details") or {}).get("claude_bin") or "claude"
            actions.append({
                "id": "claude",
                "kind": "claude_setup",
                "what": "Configure Claude Code",
                "detail": f"Uses existing {cbin} as Shiel's default coding harness",
                "gb": 0.0,
                "params": {"model_id": model_id, "upstream": upstream, "provider": cprov, "api_key": ckey},
            })
        else:
            cc_cat = catalog.get("claude_code") or {}
            actions.append({
                "id": "claude",
                "kind": "claude_install",
                "what": "Install Claude Code",
                "detail": "Native Claude Code CLI into ~/.local/bin (no sudo), set as default harness",
                "gb": round(float(cc_cat.get("mb", 120)) / 1024.0, 2),
                "params": {"os_kind": os_kind, "model_id": model_id, "upstream": upstream,
                           "provider": cprov, "api_key": ckey},
            })

    if needs_qwen:
        if not has.get("node") and os_kind in ("linux", "mac"):
            node_cat = catalog.get("node") or {}
            nver = node_cat.get("version", "22.14.0")
            actions.append({
                "id": "node",
                "kind": "node_install",
                "what": f"Bundle Node.js {nver}",
                "detail": "Standalone Node.js runtime into ~/.local/share/shiel-app/node (no sudo)",
                "gb": round(float(node_cat.get("mb", 26)) / 1024.0, 3),
                "params": {"os_kind": os_kind, "arch": probe.get("arch", "x64")},
            })
        actions.append({
            "id": "code",
            "kind": "code_install",
            "what": "Install Qwen Code",
            "detail": "Into ~/.local/share/qwen-code (no global npm install), pointed at your model",
            "gb": round(float((catalog.get("qwen_code") or {}).get("mb", 250)) / 1024.0, 2),
            "params": {"model_id": model_id, "upstream": upstream},
        })

    if needs_custom:
        cid = (c.get("customAgentId") or "custom-agent").strip()
        clabel = (c.get("customAgentLabel") or cid).strip()
        ccmd = (c.get("customAgentCmd") or "").strip()
        actions.append({
            "id": "custom-agent",
            "kind": "noop",
            "what": f"Configure {clabel}",
            "detail": f"Runs {ccmd} over Agent Client Protocol as Shiel's coding harness",
            "gb": 0.0,
            "params": {"id": cid, "label": clabel, "command": ccmd},
        })

    if c.get("search") == "searxng" and has.get("docker") and not (c.get("searxUrl") or "").strip():
        actions.append({
            "id": "searx",
            "kind": "searxng_docker",
            "what": "Run SearXNG in Docker",
            "detail": "Port 8888 on 127.0.0.1, JSON results enabled",
            "gb": 0.2,
            "params": {"port": 8888},
        })

    if wants_api:
        actions.append({
            "id": "api",
            "kind": "noop",
            "what": "Turn on the model API proxy",
            "detail": ("Port 8081, with per-account keys from Settings" if api_asked
                       else "Port 8081, starts and stops the oMLX model for the web app"),
            "gb": 0.0,
            "params": {"port": 8081},
        })

    access = c.get("access", "local")
    if access == "tailscale":
        ts_dns = (probe.get("tailscaleDns") or "").rstrip(".")   # never invent a tailnet name
        actions.append({
            "id": "ts",
            "kind": "tailscale_serve",
            "what": "Turn on tailscale serve",
            "detail": f"HTTPS at https://{ts_dns}" if ts_dns else "HTTPS at this computer's Tailscale address",
            "gb": 0.0,
            "params": {"port": 8090},
        })
        access_url = f"https://{ts_dns}" if ts_dns else "http://127.0.0.1:8090"
    elif access == "cloudflare":
        actions.append({
            "id": "cf",
            "kind": "noop",
            "what": "Enable Cloudflare Access verification",
            "detail": c.get("cfDomain", ""),
            "gb": 0.0,
            "params": {"domain": c.get("cfDomain", ""), "aud": c.get("cfAud", "")},
        })
        access_url = public_url(c.get("cfUrl")) or "http://127.0.0.1:8090"
    else:
        access_url = "http://127.0.0.1:8090"

    actions.append({
        "id": "save",
        "kind": "write_config",
        "what": "Save your Shiel configuration",
        "detail": "~/.config/shiel/webui.json and stack.json",
        "gb": 0.0,
        "params": {
            "choices": c,
            "model_id": model_id,
            "model_name": model_name,
            "upstream": upstream,
            "llama_run": llama_run,
            "access_url": access_url,
            "has_images": bool(imgs),
            "uses_dt": bool(dt_imgs),
            "uses_comfy": bool(comfy_imgs),
            "omlx": ({"model_id": model_id, "model_name": model_name, "ctx": int(ctx) * 1024, "parallel": parallel,
                      "vision": bool(vision and omlx["mlx"].get("vision")),
                      "lora": bool(lora), "api_asked": api_asked}
                     if omlx["use"] else None),
        },
    })

    if c.get("autostart", True):
        actions.append({
            "id": "svc",
            "kind": "install_services",
            "what": f"Set up {probe.get('svc', 'background service')}",
            "detail": f"{probe.get('svcPath', '')}, so Shiel starts with your computer",
            "gb": 0.0,
            "params": {"autostart": True, "os_kind": os_kind, "backend": backend, "code": bool(c.get("code")),
                       "code_qwen": needs_qwen, "api": wants_api},
        })
    else:
        actions.append({
            "id": "svc",
            "kind": "install_services",
            "what": "Start Shiel in the background",
            "detail": "Run `shiel start` or `shiel stop` anytime from a terminal",
            "gb": 0.0,
            "params": {"autostart": False, "os_kind": os_kind, "backend": backend, "code": bool(c.get("code")),
                       "code_qwen": needs_qwen, "api": wants_api},
        })

    actions.append({
        "id": "start",
        "kind": "health_check",
        "what": "Start everything and verify it answers",
        "detail": "Checks Shiel on http://127.0.0.1:8090",
        "gb": 0.0,
        "params": {"webui_url": "http://127.0.0.1:8090", "upstream": upstream,
                   "managed_llama": backend == "managed" and not omlx["use"],
                   "broker": OMLX_PROXY_URL if omlx["use"] else ""},
    })

    total_gb = round(sum(float(a.get("gb") or 0.0) for a in actions), 2)
    disk_gb = float(probe.get("disk") or 0.0)
    used_found = [e for e in selected_engines if e.get("source") == "found"]
    for a in actions:
        if a.get("kind") == "llama_download" and (a.get("params") or {}).get("found"):
            used_found.append(a["params"]["found"])
    engine_notes = []
    if engine_scan and backend == "managed":
        engine_notes = engine_scan.skipped_notes(probe, c, catalog, used_ids={f["id"] for f in used_found})
        # the llama.cpp download says why a copy already on the computer wasn't used
        llama_why = next((n for n in engine_notes if n.startswith("Found llama.cpp")), "")
        for a in actions:
            if llama_why and a.get("kind") == "llama_download" and not (a.get("params") or {}).get("found"):
                a["detail"] = f"{a['detail']}. {llama_why}"
    return {
        "actions": actions,
        "total_gb": total_gb,
        "disk_gb": disk_gb,
        "disk_ok": total_gb <= max(0.0, disk_gb - 5.0) if disk_gb > 0 else True,
        "model_id": model_id,
        "model_name": model_name,
        "upstream": upstream,
        "access_url": access_url,
        "engines": [e["id"] for e in selected_engines],
        "omlx": {k: omlx[k] for k in ("use", "install", "why", "found", "mlx")},
        "auto_bench": auto_bench,
        "bench_profile": bench_profile,
        "notes": plan_notes(probe, c),
        "found_engine": ({"id": used_found[0]["id"], "family": used_found[0]["family"], "path": used_found[0]["path"],
                          "build": used_found[0].get("build"), "backend": used_found[0].get("backend", ""),
                          "benchmarked": bool(auto_bench),
                          "summary": engine_scan.found_summary(used_found[0], bool(auto_bench))} if used_found and engine_scan else None),
        "engine_notes": engine_notes,
    }
