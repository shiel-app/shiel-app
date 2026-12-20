"""Minimal GGUF metadata reader and memory-fit facts for Shiel's setup wizard.

Parses the key/value metadata section at the start of a GGUF file (versions 1-3) from a
byte prefix, so setup can read a few hundred KB over HTTP Range instead of the whole model.
Arrays the planner does not need (tokenizer vocab, merges, scores) are skipped by length
without being materialized. When the prefix ends mid-record, `NeedMore` says so and the
caller fetches a longer prefix.

`model_facts()` turns the metadata into the numbers `setup_plan` uses: layers, KV cache
bytes per token (f16 cache, as llama-server runs by default), sliding-window layers and
MoE expert counts.

`read_local_facts()` does the same for a file on disk (reads at most 2 MB).

Standard library only.
"""
import re
import struct

MAGIC = b"GGUF"

# GGUF value types
T_UINT8, T_INT8, T_UINT16, T_INT16, T_UINT32, T_INT32, T_FLOAT32, T_BOOL, T_STRING, T_ARRAY, \
    T_UINT64, T_INT64, T_FLOAT64 = range(13)

_SCALAR = {
    T_UINT8: "<B", T_INT8: "<b", T_UINT16: "<H", T_INT16: "<h", T_UINT32: "<I", T_INT32: "<i",
    T_FLOAT32: "<f", T_BOOL: "<?", T_UINT64: "<Q", T_INT64: "<q", T_FLOAT64: "<d",
}
_SIZE = {t: struct.calcsize(f) for t, f in _SCALAR.items()}

# Arrays longer than this are skipped unless explicitly wanted (per-layer arrays are ~100 long).
MAX_KEPT_ARRAY = 4096


MAX_DEPTH = 8  # real headers nest arrays at most 1 deep
MAX_LAYERS = 1024  # real models have well under 300 layers


class NeedMore(Exception):
    """The buffer ended before the metadata needed was read. `.need` is a lower bound on bytes."""

    def __init__(self, need):
        super().__init__(f"need at least {need} bytes")
        self.need = int(need)


class NotGGUF(ValueError):
    pass


class _Reader:
    __slots__ = ("buf", "pos", "len_fmt", "len_size")

    def __init__(self, buf, version):
        self.buf = buf
        self.pos = 0
        # GGUF v1 used uint32 for string lengths and counts; v2+ use uint64.
        self.len_fmt = "<I" if version == 1 else "<Q"
        self.len_size = 4 if version == 1 else 8

    def _need(self, n):
        if self.pos + n > len(self.buf):
            raise NeedMore(self.pos + n)

    def scalar(self, t):
        n = _SIZE[t]
        self._need(n)
        v = struct.unpack_from(_SCALAR[t], self.buf, self.pos)[0]
        self.pos += n
        return v

    def length(self):
        self._need(self.len_size)
        v = struct.unpack_from(self.len_fmt, self.buf, self.pos)[0]
        self.pos += self.len_size
        return v

    def string(self):
        n = self.length()
        self._need(n)
        s = bytes(self.buf[self.pos:self.pos + n]).decode("utf-8", errors="replace")
        self.pos += n
        return s

    def skip_string(self):
        n = self.length()
        self._need(n)
        self.pos += n

    def value(self, t, keep=True, depth=0):
        if depth > MAX_DEPTH:
            raise NotGGUF("arrays nested too deeply")
        if t in _SCALAR:
            return self.scalar(t)
        if t == T_STRING:
            if keep:
                return self.string()
            self.skip_string()
            return None
        if t == T_ARRAY:
            self._need(4)
            et = struct.unpack_from("<I", self.buf, self.pos)[0]
            self.pos += 4
            count = self.length()
            if keep and count <= MAX_KEPT_ARRAY:
                return [self.value(et, keep=True, depth=depth + 1) for _ in range(count)]
            # Skip without materializing.
            if et in _SIZE:
                n = _SIZE[et] * count
                self._need(n)
                self.pos += n
            elif et == T_STRING:
                for _ in range(count):
                    self.skip_string()
            elif et == T_ARRAY:
                for _ in range(count):
                    self.value(T_ARRAY, keep=False, depth=depth + 1)
            else:
                raise NotGGUF(f"bad array element type {et}")
            return None
        raise NotGGUF(f"bad value type {t}")


def parse_metadata(buf, want=None, stop=None):
    """Parse GGUF header + metadata KV pairs from the byte prefix `buf`.

    want(key) -> bool decides which values are kept (default: everything except tokenizer.*).
    stop(kv, key) -> bool is called before each key is read; returning True ends parsing early
    (the result has "complete": False, "stopped": True).
    Raises NeedMore if the buffer ends before parsing finishes or stops, NotGGUF for bad data.
    """
    buf = memoryview(buf) if not isinstance(buf, memoryview) else buf
    if len(buf) < 4:
        raise NeedMore(24)
    if bytes(buf[:4]) != MAGIC:
        raise NotGGUF("missing GGUF magic")
    if len(buf) < 8:
        raise NeedMore(24)
    version = struct.unpack_from("<I", buf, 4)[0]
    if version not in (1, 2, 3):
        raise NotGGUF(f"unsupported GGUF version {version}")
    r = _Reader(buf, version)
    r.pos = 8
    tensor_count = r.length()
    kv_count = r.length()
    if kv_count > 1_000_000:
        raise NotGGUF("implausible metadata count")
    if want is None:
        want = lambda k: not k.startswith("tokenizer.")  # noqa: E731
    kv = {}
    for i in range(kv_count):
        if stop is not None:
            # Peek the key without consuming, so stop() can see it.
            save = r.pos
            key = r.string()
            r.pos = save
            if stop(kv, key):
                return {"version": version, "tensor_count": tensor_count, "kv_count": kv_count,
                        "kv": kv, "complete": False, "stopped": True, "offset": r.pos, "read": i}
        key = r.string()
        t = r.scalar(T_UINT32)
        keep = bool(want(key))
        v = r.value(t, keep=keep)
        if keep:
            kv[key] = v
    return {"version": version, "tensor_count": tensor_count, "kv_count": kv_count,
            "kv": kv, "complete": True, "stopped": False, "offset": r.pos, "read": kv_count}


def default_stop(kv, key):
    """Stop once the architecture block has been read and the tokenizer section begins.

    llama.cpp's converters write general.*, then <arch>.*, then tokenizer.* (which holds the
    multi-megabyte vocab). Everything the planner needs comes before the tokenizer.
    """
    arch = kv.get("general.architecture")
    return bool(arch) and key.startswith("tokenizer.") and f"{arch}.block_count" in kv


# llama.cpp hard-codes sliding-window layer patterns for some architectures
# (llama_hparams::set_swa_pattern): layer il is SWA when il % n < n - 1.
_SWA_PATTERN = {"gemma2": 2, "gemma3": 6, "gemma3n": 5, "cohere2": 4, "gpt-oss": 2, "llama4": 4, "exaone4": 4}
# Architectures without a growing KV cache (recurrent state only).
_RECURRENT = ("mamba", "mamba2", "rwkv6", "rwkv6qwen2", "rwkv7", "arwkv7")


def _per_layer(v, n, default=None):
    if isinstance(v, list):
        out = [int(x or 0) for x in v[:n]]
        return out + [out[-1] if out else (default or 0)] * (n - len(out))
    if v is None:
        v = default
    return [int(v or 0)] * n


def parse_size_label(label):
    """'30B-A3B' -> (30.0, 3.0); '8B' -> (8.0, None); else (None, None).

    'NxM' labels ('8x7B', '256x23B') don't give a reliable total (shared weights aren't
    multiplied), so they return (None, None) and callers fall back to file size.
    """
    s = str(label or "").strip().upper()
    m = re.match(r"^(?:(\d+)X)?(\d+(?:\.\d+)?)([BMK])(?:-A(\d+(?:\.\d+)?)([BMK]))?", s)
    if not m:
        return None, None
    scale = {"B": 1.0, "M": 1e-3, "K": 1e-6}
    if m.group(1):
        return None, None
    total = float(m.group(2)) * scale[m.group(3)]
    active = float(m.group(4)) * scale[m.group(5)] if m.group(4) else None
    return total, active


def model_facts(kv, file_bytes=0, bpw=None):
    """Derive memory-planning facts from GGUF metadata.

    Returns a dict (all byte figures assume llama-server's default f16 KV cache):
      arch, layers, ctxTrain, embd, attnLayers, swaLayers, swaWindow,
      kvBytesPerToken   - KV bytes per token for layers whose cache grows with context
      swaBytesPerToken  - KV bytes per token for sliding-window layers (capped at the window)
      kvKB, swaKB       - the same in KiB per token (setup_plan's unit)
      params            - total parameters, billions (size label, else file size / bpw)
      moe               - None, or {experts, used, expertFrac, activeParams, moeLayers, leadingDense}
    Returns None if the architecture block is missing.
    """
    arch = kv.get("general.architecture")
    if not arch:
        return None
    g = lambda k, d=None: kv.get(f"{arch}.{k}", d)  # noqa: E731
    try:
        layers = int(g("block_count") or 0)
    except (TypeError, ValueError):
        return None
    if layers <= 0 or layers > MAX_LAYERS:
        return None
    embd = int(g("embedding_length") or 0)
    heads = _per_layer(g("attention.head_count"), layers, 0)
    kv_heads = _per_layer(g("attention.head_count_kv"), layers, None) if g("attention.head_count_kv") is not None else list(heads)
    key_len = g("attention.key_length")
    val_len = g("attention.value_length")

    # Which layers have attention at all.
    attn = [kv_heads[i] > 0 for i in range(layers)]
    interval = g("full_attention_interval")
    if interval:
        interval = int(interval)
        attn = [((i + 1) % interval == 0) for i in range(layers)]
    rec = g("attention.recurrent_layers")
    if isinstance(rec, list) and rec:
        attn = [attn[i] and not bool(rec[i] if i < len(rec) else False) for i in range(layers)]
    if arch in _RECURRENT:
        attn = [False] * layers

    # Which attention layers are sliding-window.
    window = int(g("attention.sliding_window") or 0)
    pattern = g("attention.sliding_window_pattern")
    swa = [False] * layers
    if window > 0:
        if isinstance(pattern, list) and pattern:
            pl = [bool(x) for x in pattern]
            swa = [pl[i % len(pl)] for i in range(layers)]
        else:
            n = int(pattern) if isinstance(pattern, int) and pattern > 0 else _SWA_PATTERN.get(arch, 0)
            if n > 0:
                swa = [(i % n) < (n - 1) for i in range(layers)]
            elif pattern is None and arch not in _SWA_PATTERN:
                # A window with no known pattern: treat every layer as sliding-window (Mistral v0.1 style).
                swa = [True] * layers

    kv_lora = g("attention.kv_lora_rank")
    rope_dim = int(g("rope.dimension_count") or 0)
    full_b = swa_b = 0
    for i in range(layers):
        if not attn[i]:
            continue
        if kv_lora:
            # MLA (DeepSeek-style): cache holds the compressed latent + rope part, K only.
            per = (int(kv_lora) + rope_dim) * 2
        else:
            h = heads[i] or (heads[0] if heads else 0)
            kl = int(key_len or (embd // h if h else 0))
            vl = int(val_len or kl)
            per = kv_heads[i] * (kl + vl) * 2
        if swa[i]:
            swa_b += per
        else:
            full_b += per

    n_exp = int(g("expert_count") or 0)
    n_used = int(g("expert_used_count") or 0)
    total_label, active_label = parse_size_label(kv.get("general.size_label"))
    params = total_label
    if not params and file_bytes and bpw:
        params = round(file_bytes * 8 / float(bpw) / 1e9, 2)

    moe = None
    if n_exp > 1:
        ff_exp = int(g("expert_feed_forward_length") or 0)
        leading = int(g("leading_dense_block_count") or 0)
        step = int(g("interleave_moe_layer_step") or 1) or 1
        moe_layers = len([i for i in range(leading, layers) if (i + 1) % step == 0]) if step > 1 else layers - leading
        exp_params = moe_layers * n_exp * 3 * embd * ff_exp / 1e9 if ff_exp and embd else 0.0
        frac = None
        if params and exp_params:
            frac = max(0.0, min(0.98, exp_params / params))
        active = active_label
        if active is None and params and exp_params and n_used:
            active = round(params - exp_params * (1 - n_used / n_exp), 2)
        moe = {"experts": n_exp, "used": n_used, "expertFrac": round(frac, 4) if frac is not None else None,
               "activeParams": active, "moeLayers": moe_layers, "leadingDense": leading}

    return {
        "arch": arch,
        "name": kv.get("general.name") or "",
        "layers": layers,
        "embd": embd,
        "ctxTrain": int(g("context_length") or 0),
        "attnLayers": sum(1 for a in attn if a),
        "swaLayers": sum(1 for i in range(layers) if attn[i] and swa[i]),
        "swaWindow": window if any(swa) else 0,
        "kvBytesPerToken": full_b,
        "swaBytesPerToken": swa_b,
        "kvKB": round(full_b / 1024.0, 3),
        "swaKB": round(swa_b / 1024.0, 3),
        "params": params,
        "moe": moe,
    }


def is_split_shard(name):
    return re.search(r"-\d{5}-of-\d{5}\.gguf$", str(name), re.I) is not None


def first_shard(name):
    """Return the -00001-of-N shard name for a split GGUF, or `name` unchanged."""
    return re.sub(r"-(\d{5})-of-(\d{5})(\.gguf)$", lambda m: f"-00001-of-{m.group(2)}{m.group(3)}", str(name), flags=re.I)


LOCAL_STEPS = (64 * 1024, 512 * 1024, 2 * 1024 * 1024)


def read_local_facts(path, bpw=None):
    """Read GGUF metadata from a file on disk (at most 2 MB) and return `model_facts()`, or None."""
    import os
    try:
        if not os.path.isfile(path):
            return None
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            buf = b""
            for step in LOCAL_STEPS:
                buf += f.read(step - len(buf))
                try:
                    res = parse_metadata(buf, stop=default_stop)
                except NeedMore:
                    if len(buf) < step:
                        return None
                    continue
                total = size
                if is_split_shard(path):
                    total = _split_total(path) or size
                return model_facts(res["kv"], file_bytes=total, bpw=bpw)
    except (OSError, ValueError, struct.error, RecursionError, MemoryError, TypeError, OverflowError):
        return None
    return None


def _split_total(path):
    import os
    m = re.search(r"^(.*)-\d{5}-of-(\d{5})\.gguf$", path, re.I)
    if not m:
        return 0
    total = 0
    for i in range(1, int(m.group(2)) + 1):
        p = f"{m.group(1)}-{i:05d}-of-{m.group(2)}.gguf"
        if not os.path.isfile(p):
            return 0
        total += os.path.getsize(p)
    return total
