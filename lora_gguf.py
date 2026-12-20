"""Convert a PEFT LoRA adapter (adapter_model.safetensors) into the GGUF adapter llama-server loads.

llama.cpp's --lora / --lora-scaled take a GGUF file, but the public Qwen4 35B-A3B Unfiltered adapter
(OpenUncensored/Qwen4-35B-A3B-Uncensored-LoRA) is published only as PEFT safetensors. The setup wizard
converts it after downloading, with the standard library alone (no torch, numpy or gguf package).

The layout is the one llama.cpp reads for this model's adapter (architecture "qwen4exp"):

    PEFT name (…layers.N.<module>.lora_A/B.weight)    GGUF name (blk.N.<tensor>.weight.lora_a/b)
    linear_attn.out_proj                               ssm_out
    self_attn.o_proj                                   attn_output
    mlp.shared_expert.down_proj                        ffn_down_shexp
    mlp.experts (all experts fused)                    ffn_down_exps

A plain linear layer keeps its bytes (GGUF just lists the dimensions in the opposite order), with one
exception: the Gated DeltaNet output projection (ssm_out) takes its input columns in the order llama.cpp
stores the value heads, "tiled" instead of PEFT's "grouped" (head k*v_per_k+v moves to v*k_heads+k).
The fused experts hold one rank-r pair per expert: lora_A is stored as [experts*r, in] and needs no
change, while lora_B is stored as [out, r*experts] (column k*experts+e) and is rewritten as
[experts, out, r]. The output for OpenUncensored's Qwen4 35B-A3B adapter was checked byte for byte against
a GGUF adapter that llama-server already loads.

The oMLX engine reads neither format. gguf_to_omlx() turns a llama.cpp GGUF adapter into an "omlx-lora" v1 folder
(see "oMLX adapters" at the end of this file); omlx_adapter_dir() does it once per GGUF and caches the result.
"""
import array
import hashlib
import json
import mmap
import os
import re
import shutil
import struct
import sys
import tempfile

try:
    import gguf_header
except ImportError:
    gguf_header = None

ALIGN = 32
GGUF_VERSION = 3
T_UINT32, T_FLOAT32, T_STRING = 4, 6, 8
TYPE_F32 = 0

_QWEN4_MODULES = (
    (re.compile(r"(?:^|\.)layers\.(\d+)\.linear_attn\.out_proj\.lora_([AB])\.weight$"), "ssm_out", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.self_attn\.o_proj\.lora_([AB])\.weight$"), "attn_output", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.mlp\.shared_expert\.down_proj\.lora_([AB])\.weight$"), "ffn_down_shexp", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.mlp\.experts\.lora_([AB])\.weight$"), "ffn_down_exps", True),
)

# Broader PEFT -> GGUF module mappings for non-qwen4exp architectures (Qwen3, Qwen3-MoE, Gemma 3, Llama, etc.).
_GENERIC_MODULES = _QWEN4_MODULES + (
    (re.compile(r"(?:^|\.)layers\.(\d+)\.self_attn\.q_proj\.lora_([AB])\.weight$"), "attn_q", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.self_attn\.k_proj\.lora_([AB])\.weight$"), "attn_k", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.self_attn\.v_proj\.lora_([AB])\.weight$"), "attn_v", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.self_attn\.qkv_proj\.lora_([AB])\.weight$"), "attn_qkv", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.linear_attn\.in_proj_qkv\.lora_([AB])\.weight$"), "ssm_in", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.mlp\.gate_proj\.lora_([AB])\.weight$"), "ffn_gate", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.mlp\.up_proj\.lora_([AB])\.weight$"), "ffn_up", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.mlp\.down_proj\.lora_([AB])\.weight$"), "ffn_down", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.mlp\.gate_up_proj\.lora_([AB])\.weight$"), "ffn_gate_up", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.mlp\.shared_expert\.gate_proj\.lora_([AB])\.weight$"), "ffn_gate_shexp", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.mlp\.shared_expert\.up_proj\.lora_([AB])\.weight$"), "ffn_up_shexp", False),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.mlp\.experts\.gate_proj\.lora_([AB])\.weight$"), "ffn_gate_exps", True),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.mlp\.experts\.up_proj\.lora_([AB])\.weight$"), "ffn_up_exps", True),
    (re.compile(r"(?:^|\.)layers\.(\d+)\.mlp\.experts\.down_proj\.lora_([AB])\.weight$"), "ffn_down_exps", True),
)

_GGUF_TO_PEFT = {
    "ssm_out": ("linear_attn.out_proj", False),
    "attn_output": ("self_attn.o_proj", False),
    "ffn_down_shexp": ("mlp.shared_expert.down_proj", False),
    "ffn_down_exps": ("mlp.experts", True),
    "attn_q": ("self_attn.q_proj", False),
    "attn_k": ("self_attn.k_proj", False),
    "attn_v": ("self_attn.v_proj", False),
    "attn_qkv": ("self_attn.qkv_proj", False),
    "ssm_in": ("linear_attn.in_proj_qkv", False),
    "ffn_gate": ("mlp.gate_proj", False),
    "ffn_up": ("mlp.up_proj", False),
    "ffn_down": ("mlp.down_proj", False),
    "ffn_gate_up": ("mlp.gate_up_proj", False),
    "ffn_gate_shexp": ("mlp.shared_expert.gate_proj", False),
    "ffn_up_shexp": ("mlp.shared_expert.up_proj", False),
    "ffn_gate_exps": ("mlp.experts.gate_proj", True),
    "ffn_up_exps": ("mlp.experts.up_proj", True),
}

_MODULES = _QWEN4_MODULES
_BYTES = {"F32": 4, "BF16": 2, "F16": 2}


class ConvertError(ValueError):
    """The adapter is not one this converter knows how to write."""


def _gguf_name(key, architecture=None):
    table = _QWEN4_MODULES if (architecture in (None, "qwen4exp")) else _GENERIC_MODULES
    for pat, tensor, fused in table:
        m = pat.search(key)
        if m:
            return f"blk.{int(m.group(1))}.{tensor}.weight.lora_{m.group(2).lower()}", fused
    raise ConvertError(f"unsupported adapter tensor {key!r}")


def _read_header(buf):
    n = struct.unpack_from("<Q", buf, 0)[0]
    if n > 100 * 1024 * 1024:
        raise ConvertError("not a safetensors file")
    try:
        header = json.loads(bytes(buf[8:8 + n]))
    except ValueError as e:
        raise ConvertError("not a safetensors file") from e
    header.pop("__metadata__", None)
    return header, 8 + n


def _f32(raw, dtype):
    """The tensor's bytes as an array('f') in host byte order."""
    out = array.array("f")
    if dtype == "F32":
        out.frombytes(raw)
        if sys.byteorder == "big":
            out.byteswap()
    elif dtype == "BF16":
        half = array.array("H")
        half.frombytes(raw)
        if sys.byteorder == "big":
            half.byteswap()
        bits = array.array("I", (h << 16 for h in half))
        out.frombytes(bits.tobytes())
    else:  # F16
        n = len(raw) // 2
        out.extend(struct.unpack(f"<{n}e", raw))
    return out


def _expert_b(b, out_dim, experts, rank):
    """lora_B [out, r*experts] (column k*experts+e) -> [experts, out, r] as one flat array."""
    res = array.array("f", bytes(4 * len(b)))
    width = experts * rank
    for e in range(experts):
        base = e * out_dim * rank
        for k in range(rank):
            res[base + k:base + out_dim * rank:rank] = b[k * experts + e::width]
    return res


def _tile_heads(a, rows, cols, k_heads, v_heads, head_dim):
    """Reorder the value heads along the columns of each row from grouped (k*v_per_k+v) to tiled (v*k_heads+k)."""
    if k_heads < 1 or v_heads % k_heads or cols != v_heads * head_dim:
        raise ConvertError(f"ssm_out has {cols} input columns, not {v_heads} heads of {head_dim}")
    per_k = v_heads // k_heads
    res = array.array("f", bytes(4 * len(a)))
    for r in range(rows):
        row = r * cols
        for k in range(k_heads):
            for v in range(per_k):
                src = row + (k * per_k + v) * head_dim
                dst = row + (v * k_heads + k) * head_dim
                res[dst:dst + head_dim] = a[src:src + head_dim]
    return res


def _kv(key, kind, value):
    k = key.encode("utf-8")
    out = struct.pack("<Q", len(k)) + k + struct.pack("<I", kind)
    if kind == T_STRING:
        v = value.encode("utf-8")
        return out + struct.pack("<Q", len(v)) + v
    return out + struct.pack("<I" if kind == T_UINT32 else "<f", value)


def _pad(n):
    return (-n) % ALIGN


def convert(src, dst, *, alpha, rank, meta):
    """Write the GGUF adapter `dst` for the PEFT adapter file `src`.

    alpha and rank come from the adapter's adapter_config.json (lora_alpha, r); llama.cpp scales the
    update by alpha/rank. meta: the model facts GGUF records, {"architecture", "name", "finetune",
    "basename", "size_label"} (all but architecture optional), plus "ssm_heads": {"k_heads", "v_heads",
    "head_dim"} when the adapter touches a Gated DeltaNet output projection. Returns the number of
    tensors written."""
    rank = int(rank)
    if rank < 1:
        raise ConvertError("adapter rank must be at least 1")
    with open(src, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as buf:
        header, base = _read_header(buf)
        arch = meta.get("architecture")
        plan = []  # (gguf name, dims, key, dtype, fused, shape)
        for key in sorted(header):
            gname, fused = _gguf_name(key, architecture=arch)
            info = header[key]
            dtype, shape = info["dtype"], info["shape"]
            if dtype not in _BYTES:
                raise ConvertError(f"unsupported adapter dtype {dtype} (F32, BF16 and F16 are handled)")
            if len(shape) != 2:
                raise ConvertError(f"{key} is not a matrix")
            if fused:
                if gname.endswith("lora_a"):
                    if shape[0] % rank:
                        raise ConvertError(f"{key}: {shape[0]} rows is not a multiple of rank {rank}")
                    dims = [shape[1], rank, shape[0] // rank]
                else:
                    if shape[1] % rank:
                        raise ConvertError(f"{key}: {shape[1]} columns is not a multiple of rank {rank}")
                    dims = [rank, shape[0], shape[1] // rank]
            else:
                dims = [shape[1], shape[0]]
            plan.append((gname, dims, key, dtype, fused, shape))
        if not plan:
            raise ConvertError("the adapter has no tensors")

        kv = [
            _kv("general.architecture", T_STRING, meta["architecture"]),
            _kv("general.type", T_STRING, "adapter"),
            _kv("adapter.type", T_STRING, "lora"),
        ]
        for field in ("name", "finetune", "basename", "size_label"):
            if meta.get(field):
                kv.append(_kv(f"general.{field}", T_STRING, str(meta[field])))
        kv.append(_kv("adapter.lora.alpha", T_FLOAT32, float(alpha)))
        kv.append(_kv("general.quantization_version", T_UINT32, 2))

        infos, offset = [], 0
        for gname, dims, _key, _dt, _fused, _shape in plan:
            nb = 4
            for d in dims:
                nb *= d
            n = gname.encode("utf-8")
            infos.append(struct.pack("<Q", len(n)) + n + struct.pack("<I", len(dims))
                         + struct.pack(f"<{len(dims)}Q", *dims) + struct.pack("<I", TYPE_F32)
                         + struct.pack("<Q", offset))
            offset += nb + _pad(nb)
        head = struct.pack("<4sIQQ", b"GGUF", GGUF_VERSION, len(plan), len(kv)) + b"".join(kv) + b"".join(infos)
        head += bytes(_pad(len(head)))

        tmp = dst + ".part"
        try:
            with open(tmp, "wb") as out:
                out.write(head)
                for gname, dims, key, dtype, fused, shape in plan:
                    info = header[key]
                    lo, hi = info["data_offsets"]
                    raw = bytes(buf[base + lo:base + hi])
                    if len(raw) != shape[0] * shape[1] * _BYTES[dtype]:
                        raise ConvertError(f"{key}: data does not match its shape")
                    data = _f32(raw, dtype)
                    if fused and gname.endswith("lora_b"):
                        data = _expert_b(data, shape[0], dims[2], rank)
                    elif ".ssm_out." in gname and gname.endswith("lora_a"):
                        h = meta.get("ssm_heads")
                        if not h:
                            raise ConvertError("the adapter has a Gated DeltaNet projection but no ssm_heads were given")
                        data = _tile_heads(data, shape[0], shape[1], h["k_heads"], h["v_heads"], h["head_dim"])
                    if sys.byteorder == "big":
                        data.byteswap()
                    blob = data.tobytes()
                    out.write(blob)
                    out.write(bytes(_pad(len(blob))))
            os.replace(tmp, dst)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return len(plan)


def convert_peft_dir(model_file, config_file, dst, meta):
    """convert() with alpha and rank read from the adapter's adapter_config.json."""
    with open(config_file, encoding="utf-8") as f:
        cfg = json.load(f)
    if cfg.get("use_rslora") or cfg.get("use_dora"):
        raise ConvertError("DoRA / rank-stabilised adapters are not supported")
    return convert(model_file, dst, alpha=cfg.get("lora_alpha", cfg["r"]), rank=cfg["r"], meta=meta)


# ------------------------------------------------------------------ Multi-architecture & multi-engine adapter prep

def _unexpert_b(b, out_dim, experts, rank):
    """Inverse of _expert_b: GGUF [experts, out, r] -> PEFT [out, r*experts] (column k*experts+e)."""
    res = array.array("f", bytes(4 * len(b)))
    width = experts * rank
    for e in range(experts):
        base = e * out_dim * rank
        for k in range(rank):
            res[k * experts + e::width] = b[base + k:base + out_dim * rank:rank]
    return res


def _untile_heads(a, rows, cols, k_heads, v_heads, head_dim):
    """Inverse of _tile_heads: tiled (v*k_heads+k) -> PEFT grouped (k*v_per_k+v)."""
    if k_heads < 1 or v_heads % k_heads or cols != v_heads * head_dim:
        raise ConvertError(f"ssm_out has {cols} input columns, not {v_heads} heads of {head_dim}")
    per_k = v_heads // k_heads
    res = array.array("f", bytes(4 * len(a)))
    for r in range(rows):
        row = r * cols
        for k in range(k_heads):
            for v in range(per_k):
                src = row + (v * k_heads + k) * head_dim
                dst = row + (k * per_k + v) * head_dim
                res[dst:dst + head_dim] = a[src:src + head_dim]
    return res


def infer_meta_from_gguf(gguf_path):
    """Read GGUF model metadata needed for LoRA conversion straight from a local model file."""
    if not gguf_header or not gguf_path or not os.path.isfile(gguf_path):
        return None
    try:
        with open(gguf_path, "rb") as f:
            buf = f.read(2 * 1024 * 1024)
        res = gguf_header.parse_metadata(buf, stop=gguf_header.default_stop)
        kv = res.get("kv") or {}
    except Exception:
        return None
    arch = kv.get("general.architecture")
    if not arch:
        return None
    meta = {"architecture": str(arch)}
    for field in ("name", "basename", "size_label"):
        if kv.get(f"general.{field}"):
            meta[field] = str(kv[f"general.{field}"])
    # Infer GDN/SSM head geometry when present in GGUF metadata
    k_heads = kv.get(f"{arch}.ssm.group_count") or kv.get(f"{arch}.attention.head_count_kv")
    v_heads = kv.get(f"{arch}.ssm.time_step_rank")
    head_dim = kv.get(f"{arch}.ssm.state_size")
    if k_heads and v_heads and head_dim:
        meta["ssm_heads"] = {"k_heads": int(k_heads), "v_heads": int(v_heads), "head_dim": int(head_dim)}
    return meta


def _read_gguf_adapter(path):
    """Read an F32/F16 GGUF LoRA file into `(kv, [(name, dims, f32_array), ...])`."""
    with open(path, "rb") as f:
        d = f.read()
    if len(d) < 24 or d[:4] != b"GGUF":
        raise ConvertError("not a GGUF adapter file")
    _, ver, nt, nkv = struct.unpack_from("<4sIQQ", d, 0)
    if ver not in (2, 3):
        raise ConvertError(f"unsupported GGUF version {ver}")
    pos = 24

    def rs():
        nonlocal pos
        n = struct.unpack_from("<Q", d, pos)[0]
        pos += 8
        s = d[pos:pos + n].decode("utf-8", errors="replace")
        pos += n
        return s

    def rval(vt):
        nonlocal pos
        if vt == 8:
            return rs()
        if vt == 9:
            et = struct.unpack_from("<I", d, pos)[0]
            pos += 4
            cnt = struct.unpack_from("<Q", d, pos)[0]
            pos += 8
            return [rval(et) for _ in range(cnt)]
        fmts = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
        fmt = fmts.get(vt)
        if not fmt:
            raise ConvertError(f"unsupported GGUF kv type {vt}")
        val = struct.unpack_from(fmt, d, pos)[0]
        pos += struct.calcsize(fmt)
        return val

    kv = {}
    for _ in range(nkv):
        k = rs()
        vt = struct.unpack_from("<I", d, pos)[0]
        pos += 4
        kv[k] = rval(vt)

    infos = []
    for _ in range(nt):
        name = rs()
        nd = struct.unpack_from("<I", d, pos)[0]
        pos += 4
        dims = struct.unpack_from("<" + "Q" * nd, d, pos)
        pos += 8 * nd
        ty, off = struct.unpack_from("<IQ", d, pos)
        pos += 12
        infos.append((name, dims, ty, off))

    align = int(kv.get("general.alignment") or ALIGN)
    data_start = pos + ((-pos) % align)
    tensors = []
    for name, dims, ty, off in infos:
        cnt = 1
        for x in dims:
            cnt *= x
        if ty == 0:  # F32
            raw = d[data_start + off:data_start + off + 4 * cnt]
            arr = _f32(raw, "F32")
        elif ty == 1:  # F16
            raw = d[data_start + off:data_start + off + 2 * cnt]
            arr = _f32(raw, "F16")
        elif ty == 30:  # BF16
            raw = d[data_start + off:data_start + off + 2 * cnt]
            arr = _f32(raw, "BF16")
        else:
            raise ConvertError(f"unsupported GGUF adapter tensor type {ty} for {name}")
        tensors.append((name, dims, arr))
    return kv, tensors


def gguf_to_peft(src_gguf, dst_dir, *, ssm_heads=None, prefix="base_model.model.model.layers."):
    """Convert a GGUF LoRA adapter into a PEFT directory (`adapter_model.safetensors` + `adapter_config.json`).

    Used when an Unfiltered adapter is published as GGUF-only but the chosen engine (e.g. Radiance)
    loads PEFT safetensors directly. Returns `(tensor_count, config_dict)`.
    """
    kv, tensors = _read_gguf_adapter(src_gguf)
    if not tensors:
        raise ConvertError("GGUF adapter contains no tensors")
    os.makedirs(dst_dir, exist_ok=True)
    rx = re.compile(r"^blk\.(\d+)\.([a-z0-9_]+)\.weight\.lora_([ab])$")
    peft_tensors = {}
    target_modules = set()
    rank = None
    for name, dims, arr in tensors:
        m = rx.match(name)
        if not m or m.group(2) not in _GGUF_TO_PEFT:
            raise ConvertError(f"unsupported GGUF adapter tensor {name!r}")
        layer, gmod, side = int(m.group(1)), m.group(2), m.group(3).upper()
        peft_mod, fused = _GGUF_TO_PEFT[gmod]
        target_modules.add(peft_mod.split(".")[-1])
        if fused and len(dims) == 3:
            if side == "A":
                # GGUF dims [in, rank, experts] -> PEFT shape [experts*rank, in]
                in_dim, r, experts = dims
                rank = rank or r
                shape = [experts * r, in_dim]
                data = arr
            else:
                # GGUF dims [rank, out, experts] -> PEFT shape [out, rank*experts]
                r, out_dim, experts = dims
                rank = rank or r
                shape = [out_dim, r * experts]
                data = _unexpert_b(arr, out_dim, experts, r)
        elif len(dims) == 2:
            shape = [dims[1], dims[0]]
            if side == "A":
                rank = rank or dims[1]
            else:
                rank = rank or dims[0]
            data = arr
            if gmod == "ssm_out" and side == "A":
                if not ssm_heads:
                    raise ConvertError("GGUF adapter has ssm_out but no ssm_heads were provided for reverse conversion")
                data = _untile_heads(arr, shape[0], shape[1], ssm_heads["k_heads"], ssm_heads["v_heads"], ssm_heads["head_dim"])
        else:
            raise ConvertError(f"unexpected GGUF adapter dims {dims} for {name}")
        peft_tensors[f"{prefix}{layer}.{peft_mod}.lora_{side}.weight"] = (shape, data)

    rank = int(rank or 1)
    alpha = float(kv.get("adapter.lora.alpha") or rank)
    header, blobs, off = {"__metadata__": {"format": "pt"}}, [], 0
    for name in sorted(peft_tensors):
        shape, data = peft_tensors[name]
        if sys.byteorder == "big":
            data = array.array("f", data)
            data.byteswap()
        raw = data.tobytes()
        header[name] = {"dtype": "F32", "shape": shape, "data_offsets": [off, off + len(raw)]}
        blobs.append(raw)
        off += len(raw)
    h_bytes = json.dumps(header).encode("utf-8")
    st_path = os.path.join(dst_dir, "adapter_model.safetensors")
    tmp = st_path + ".part"
    try:
        with open(tmp, "wb") as f:
            f.write(struct.pack("<Q", len(h_bytes)) + h_bytes)
            for b in blobs:
                f.write(b)
        os.replace(tmp, st_path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)

    cfg = {
        "peft_type": "LORA",
        "r": rank,
        "lora_alpha": alpha,
        "target_modules": sorted(target_modules),
        "converted_from_gguf": True,
        "architecture": kv.get("general.architecture") or "",
    }
    with open(os.path.join(dst_dir, "adapter_config.json"), "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    return len(peft_tensors), cfg


def _inspect_peft_safetensors(st_path, cfg_path=None):
    with open(st_path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as buf:
        header, _ = _read_header(buf)
    if not header:
        raise ConvertError("the PEFT adapter has no tensors")
    cfg = {}
    if cfg_path and os.path.isfile(cfg_path):
        with open(cfg_path, encoding="utf-8") as f:
            cfg = json.load(f)
    return header, cfg


def prepare_adapter_for_engine(src_path, dst_dir, engine_family, *, config_path=None, meta=None,
                               model_gguf=None, adapter_name="unfiltered"):
    """Prepare an Unfiltered LoRA adapter for any Shiel engine family (`llama`, `radiance`, `strata`, `basalt`).

    - `llama`: produces `unfiltered.gguf` (converts PEFT `.safetensors` -> GGUF, auto-inferring metadata
      from `model_gguf` if `meta` wasn't provided in catalog.json).
    - `radiance`: produces a clean PEFT directory (`lora-radiance/`) with `adapter_model.safetensors`
      + `adapter_config.json` (converting `.gguf` -> PEFT if the source was GGUF-only!).
    - `strata` / `basalt`: produces a clean PEFT directory (`lora-<family>/`) + manifest recording whether
      runtime per-request LoRA switching is supported by the engine (currently False for standard
      abliteration LoRAs on Strata/Basalt, True for Strata Looped adapters).
    """
    os.makedirs(dst_dir, exist_ok=True)
    is_gguf = str(src_path).lower().endswith(".gguf")
    eff_meta = dict(meta or {})
    if not eff_meta.get("architecture") and model_gguf:
        inferred = infer_meta_from_gguf(model_gguf)
        if inferred:
            eff_meta = {**inferred, **eff_meta}

    if engine_family == "llama":
        dest = os.path.join(dst_dir, f"{adapter_name}.gguf")
        if is_gguf:
            if os.path.abspath(src_path) != os.path.abspath(dest):
                shutil.copy2(src_path, dest)
            return {
                "engine_family": "llama", "format": "gguf", "path": dest,
                "adapter_name": adapter_name, "protocol": "llama", "runtime_toggle": True,
            }
        if not config_path or not os.path.isfile(config_path):
            raise ConvertError("PEFT adapter requires adapter_config.json for GGUF conversion")
        if not eff_meta.get("architecture"):
            raise ConvertError("This adapter is a PEFT file but no model architecture metadata was found")
        n = convert_peft_dir(src_path, config_path, dest, eff_meta)
        return {
            "engine_family": "llama", "format": "gguf", "path": dest, "tensors": n,
            "adapter_name": adapter_name, "protocol": "llama", "runtime_toggle": True,
        }

    # Radiance / Strata / Basalt all take PEFT safetensors (or convert GGUF -> PEFT when needed).
    peft_dir = os.path.join(dst_dir, f"lora-{engine_family}")
    os.makedirs(peft_dir, exist_ok=True)
    if is_gguf:
        n, cfg = gguf_to_peft(src_path, peft_dir, ssm_heads=eff_meta.get("ssm_heads"))
        header = {}
    else:
        header, cfg = _inspect_peft_safetensors(src_path, config_path)
        n = len(header)
        st_dst = os.path.join(peft_dir, "adapter_model.safetensors")
        if os.path.abspath(src_path) != os.path.abspath(st_dst):
            shutil.copy2(src_path, st_dst)
        norm_cfg = dict(cfg)
        norm_cfg.setdefault("peft_type", "LORA")
        with open(os.path.join(peft_dir, "adapter_config.json"), "w", encoding="utf-8") as f:
            json.dump(norm_cfg, f, indent=2)
            f.write("\n")

    if engine_family == "radiance":
        targets = set(cfg.get("target_modules") or [])
        if not targets and header:
            for k in header:
                for tok in ("out_proj", "o_proj", "down_proj", "experts"):
                    if tok in k:
                        targets.add(tok)
        rotated_targets = bool(targets & {"out_proj", "o_proj", "down_proj"}) and eff_meta.get("architecture") == "qwen4exp"
        info = {
            "engine_family": "radiance", "format": "peft", "path": peft_dir, "tensors": n,
            "adapter_name": adapter_name, "protocol": "radiance", "runtime_toggle": True,
            "needs_lora_plain": rotated_targets,
        }
        with open(os.path.join(peft_dir, "radiance-lora.json"), "w", encoding="utf-8") as f:
            json.dump(info, f, indent=2)
            f.write("\n")
        return info

    if engine_family == "strata":
        is_loop = bool(cfg.get("coda_lora_layers") or cfg.get("t_max") or cfg.get("core_start") is not None)
        info = {
            "engine_family": "strata", "format": "peft", "path": peft_dir, "tensors": n,
            "adapter_name": adapter_name,
            "protocol": "strata_loop" if is_loop else "none",
            "runtime_toggle": is_loop,
            "note": "" if is_loop else "Strata does not support per-request abliteration LoRA toggling; PEFT files were saved for offline use, or switch to llama.cpp / Radiance for live Unfiltered profiles.",
        }
        with open(os.path.join(peft_dir, "strata-lora.json"), "w", encoding="utf-8") as f:
            json.dump(info, f, indent=2)
            f.write("\n")
        return info

    if engine_family == "basalt":
        info = {
            "engine_family": "basalt", "format": "peft", "path": peft_dir, "tensors": n,
            "adapter_name": adapter_name, "protocol": "none", "runtime_toggle": False,
            "note": "Basalt does not support runtime per-request LoRA toggling; PEFT files were saved for offline merging, or use llama.cpp for live Unfiltered profiles.",
        }
        with open(os.path.join(peft_dir, "basalt-lora.json"), "w", encoding="utf-8") as f:
            json.dump(info, f, indent=2)
            f.write("\n")
        return info

    raise ConvertError(f"unsupported engine family for LoRA preparation: {engine_family!r}")


# ------------------------------------------------------------------ oMLX adapters
#
# The oMLX engine (the Shiel fork, docs/superpowers/specs/2026-12-19-omlx-engine-design.md) loads one folder per
# adapter, format "omlx-lora" v1:
#
#   adapter_config.json   {"format": "omlx-lora", "version": 1, "rank": R, "base_model": "...", "source": "..."}
#                         plus provenance (source_sha256, architecture, scale, ssm_heads, converter)
#   adapters.safetensors  F32 tensors "layers.{N}.{module path}.lora_a" / ".lora_b" (paths relative to the decoder
#                         stack, so no "language_model.model." prefix) and "embed_tokens.lora_a" / ".lora_b"
#
#   linear     lora_a [r, in]       lora_b [r, out]
#   experts    lora_a [E, r, in]    lora_b [E, r, out]      (SwitchLinear: one rank-r pair per routed expert)
#   embedding  lora_a [vocab, r]    lora_b [r, dims]
#
# y = base(x) + (x @ lora_a.T) @ lora_b, so lora_b is the transpose of PEFT's / llama.cpp's [out, r] matrix, and the
# factor the source runtime applied is already folded into it. llama.cpp's factor (llama_adapter_lora_weight::
# get_scale) is alpha/rank when the GGUF key "adapter.lora.alpha" is present and non-zero, else 1, times the
# per-request scale (which stays a runtime setting in oMLX too). rank is lora_b's first GGUF dimension. No other
# spelling counts: Atomic Chat's abliteration adapter carries "adapter.lora_alpha" = 1.0, which llama.cpp ignores,
# so its factor is 1.
#
# GGUF lists dimensions in the opposite order to numpy shapes, so a GGUF tensor with dims (a, b, c) is numpy
# [c, b, a], row-major. That is how the stored flat arrays are read here: Qwen4 ffn_down_exps lora_a dims
# (512, 2, 256) is [E=256, r=2, in=512], and lora_b dims (2, 2048, 256) is [E, out, r] before the transpose.
#
# MLX module names come from the model classes the oMLX venv loads (mlx_vlm/models/qwen4_exp/language.py,
# mlx_lm/models/gemma4*.py, mlx_vlm/models/gemma4/language.py) and were checked against the weight names in
# ~/models/mlx/Qwen4-35B-A3B-oQ5e-mtp/model.safetensors.index.json. MLX keeps the Hugging Face layout, which for
# the Gated DeltaNet output projection is the "grouped" value-head order, so ssm_out un-tiles exactly like
# gguf_to_peft does. Tensors that llama.cpp stores permuted in ways this file does not undo (ssm_in, the PLE key
# projection, fused gate_up experts) are refused instead of converted wrongly.

OMLX_FORMAT = "omlx-lora"
OMLX_VERSION = 1
OMLX_CONVERTER = 1   # bump when the mapping or layout changes: cached folders from an older converter are redone
OMLX_CONFIG = "adapter_config.json"
OMLX_WEIGHTS = "adapters.safetensors"

# GGUF tensor -> (MLX module path inside layers.N, kind). kinds: linear, experts, ssm_out
_OMLX_QWEN4 = {
    "ssm_out": ("linear_attn.out_proj", "ssm_out"),
    "attn_output": ("self_attn.o_proj", "linear"),
    "attn_q": ("self_attn.q_proj", "linear"),
    "attn_k": ("self_attn.k_proj", "linear"),
    "attn_v": ("self_attn.v_proj", "linear"),
    "ffn_gate_shexp": ("mlp.shared_expert.gate_proj", "linear"),
    "ffn_up_shexp": ("mlp.shared_expert.up_proj", "linear"),
    "ffn_down_shexp": ("mlp.shared_expert.down_proj", "linear"),
    "ffn_gate_exps": ("mlp.switch_mlp.gate_proj", "experts"),
    "ffn_up_exps": ("mlp.switch_mlp.up_proj", "experts"),
    "ffn_down_exps": ("mlp.switch_mlp.down_proj", "experts"),
    # Qwen4ExpPLELayer.value_proj: Linear(ple_embed_dim, hidden). llama.cpp's blk.N.ple_value is the same matrix
    # (the adapter's A is [r, 2048] and B [2048, r]; key_proj would have 8192 outputs).
    "ple_value": ("ple.value_proj", "linear"),
}
_OMLX_GEMMA4 = {
    "attn_output": ("self_attn.o_proj", "linear"),
    "attn_q": ("self_attn.q_proj", "linear"),
    "attn_k": ("self_attn.k_proj", "linear"),
    "attn_v": ("self_attn.v_proj", "linear"),
    "ffn_gate": ("mlp.gate_proj", "linear"),
    "ffn_up": ("mlp.up_proj", "linear"),
    "ffn_down": ("mlp.down_proj", "linear"),
    "ffn_gate_exps": ("experts.switch_glu.gate_proj", "experts"),
    "ffn_up_exps": ("experts.switch_glu.up_proj", "experts"),
    "ffn_down_exps": ("experts.switch_glu.down_proj", "experts"),
}
_OMLX_ARCHS = {"qwen4exp": _OMLX_QWEN4, "gemma4": _OMLX_GEMMA4}
_OMLX_EMBED = "embed_tokens"
_GGUF_BLK = re.compile(r"^blk\.(\d+)\.([a-z0-9_]+)\.weight\.lora_([ab])$")
_GGUF_EMBD = re.compile(r"^token_embd\.weight\.lora_([ab])$")


def _transpose_last2(arr, batch, rows, cols):
    """[batch, rows, cols] -> [batch, cols, rows] as one flat array('f') (loops over the small rank axis)."""
    res = array.array("f", bytes(4 * len(arr)))
    block = rows * cols
    for b in range(batch):
        base = b * block
        for c in range(cols):
            res[base + c * rows:base + (c + 1) * rows] = arr[base + c:base + block:cols]
    return res


def _scaled(arr, factor):
    if factor == 1.0:
        return arr
    return array.array("f", [x * factor for x in arr])


def lora_factor(kv, rank):
    """The factor llama.cpp multiplies a GGUF LoRA by (before the per-request scale): alpha/rank when
    "adapter.lora.alpha" is present and non-zero, else 1."""
    alpha = kv.get("adapter.lora.alpha")
    try:
        alpha = float(alpha) if alpha is not None else 0.0
    except (TypeError, ValueError):
        alpha = 0.0
    return alpha / rank if alpha else 1.0


def ssm_heads_from_mlx_config(model_dir):
    """{"k_heads", "v_heads", "head_dim"} for the Gated DeltaNet value heads, read from an MLX model folder's
    config.json (text_config.linear_num_key_heads / linear_num_value_heads / linear_value_head_dim), or None."""
    try:
        with open(os.path.join(model_dir, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return None
    text = cfg.get("text_config") or cfg
    k, v, d = (text.get(x) for x in ("linear_num_key_heads", "linear_num_value_heads", "linear_value_head_dim"))
    if not (k and v and d):
        return None
    return {"k_heads": int(k), "v_heads": int(v), "head_dim": int(d)}


def write_safetensors(path, tensors, metadata=None):
    """Write {name: (shape, array('f'))} as an F32 safetensors file: u64 LE header length, a JSON header padded
    with spaces to a multiple of 8, then the raw little-endian bytes in sorted-name order."""
    header = {"__metadata__": {str(k): str(v) for k, v in (metadata or {}).items()}}
    blobs, off = [], 0
    for name in sorted(tensors):
        shape, data = tensors[name]
        n = 1
        for d in shape:
            n *= d
        if n != len(data):
            raise ConvertError(f"{name}: {len(data)} values do not fill shape {list(shape)}")
        if sys.byteorder == "big":
            data = array.array("f", data)
            data.byteswap()
        raw = data.tobytes()
        header[name] = {"dtype": "F32", "shape": list(shape), "data_offsets": [off, off + len(raw)]}
        blobs.append(raw)
        off += len(raw)
    h = json.dumps(header, separators=(",", ":")).encode("utf-8")
    h += b" " * ((-len(h)) % 8)
    with open(path, "wb") as f:
        f.write(struct.pack("<Q", len(h)) + h)
        for raw in blobs:
            f.write(raw)


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def gguf_to_omlx(gguf_path, out_dir, base_meta=None):
    """Convert the llama.cpp GGUF LoRA adapter `gguf_path` into the "omlx-lora" v1 folder `out_dir`.

    base_meta (all optional): "architecture" (default: the GGUF's general.architecture; qwen4exp and gemma4 are
    known), "base_model" (a label written to the config), "ssm_heads" {"k_heads", "v_heads", "head_dim"} (needed
    only when the adapter touches ssm_out; or "model_dir", an MLX model folder whose config.json gives them).
    Returns (tensor_count, config dict). Raises ConvertError for anything it cannot map exactly."""
    meta = dict(base_meta or {})
    kv, tensors = _read_gguf_adapter(gguf_path)
    if not tensors:
        raise ConvertError("GGUF adapter contains no tensors")
    arch = meta.get("architecture") or kv.get("general.architecture")
    table = _OMLX_ARCHS.get(arch)
    if table is None:
        raise ConvertError(f"no oMLX adapter mapping for architecture {arch!r} (known: {', '.join(sorted(_OMLX_ARCHS))})")
    heads = meta.get("ssm_heads") or (ssm_heads_from_mlx_config(meta["model_dir"]) if meta.get("model_dir") else None)

    pairs = {}  # output module key -> {"a": (dims, arr), "b": (dims, arr), "kind": kind, "gguf": tensor name}
    for name, dims, arr in tensors:
        m = _GGUF_BLK.match(name)
        if m:
            entry = table.get(m.group(2))
            if entry is None:
                raise ConvertError(f"unsupported GGUF adapter tensor {name!r} for architecture {arch}")
            module, kind = f"layers.{int(m.group(1))}.{entry[0]}", entry[1]
            side = m.group(3)
        else:
            m = _GGUF_EMBD.match(name)
            if not m:
                raise ConvertError(f"unsupported GGUF adapter tensor {name!r}")
            module, kind, side = _OMLX_EMBED, "embed", m.group(1)
        slot = pairs.setdefault(module, {"kind": kind, "gguf": name})
        if side in slot:
            raise ConvertError(f"{name}: duplicate tensor")
        slot[side] = (tuple(dims), arr)

    out, ranks, factors = {}, [], set()
    for module in sorted(pairs):
        slot = pairs[module]
        kind = slot["kind"]
        if "a" not in slot or "b" not in slot:
            raise ConvertError(f"{module}: the adapter has only one of lora_a and lora_b ({slot['gguf']})")
        (da, a), (db, b) = slot["a"], slot["b"]
        want = 3 if kind == "experts" else 2
        if len(da) != want or len(db) != want:
            raise ConvertError(f"{module}: unexpected GGUF dims {list(da)} / {list(db)}")
        rank = db[0]
        factor = lora_factor(kv, rank)
        factors.add(factor)
        ranks.append(rank)
        if kind == "experts":
            in_dim, r_a, experts = da
            r_b, out_dim, experts_b = db
            if r_a != rank or experts_b != experts:
                raise ConvertError(f"{module}: lora_a dims {list(da)} do not match lora_b dims {list(db)}")
            # a [E, r, in] as stored; b numpy [E, out, r] -> [E, r, out]
            out[f"{module}.lora_a"] = ([experts, rank, in_dim], a)
            out[f"{module}.lora_b"] = ([experts, rank, out_dim],
                                       _scaled(_transpose_last2(b, experts, out_dim, rank), factor))
            continue
        if kind == "embed":
            r_a, vocab = da
            r_b, dims_out = db
            if r_a != rank:
                raise ConvertError(f"{module}: lora_a dims {list(da)} do not match lora_b dims {list(db)}")
            out[f"{module}.lora_a"] = ([vocab, rank], a)  # numpy [vocab, r], as stored
            out[f"{module}.lora_b"] = ([rank, dims_out], _scaled(_transpose_last2(b, 1, dims_out, rank), factor))
            continue
        in_dim, r_a = da
        r_b, out_dim = db
        if r_a != rank:
            raise ConvertError(f"{module}: lora_a dims {list(da)} do not match lora_b dims {list(db)}")
        if kind == "ssm_out":
            if not heads:
                raise ConvertError("the adapter has a Gated DeltaNet projection (ssm_out) but no ssm_heads were given")
            a = _untile_heads(a, rank, in_dim, heads["k_heads"], heads["v_heads"], heads["head_dim"])
        out[f"{module}.lora_a"] = ([rank, in_dim], a)
        out[f"{module}.lora_b"] = ([rank, out_dim], _scaled(_transpose_last2(b, 1, out_dim, rank), factor))

    os.makedirs(out_dir, exist_ok=True)
    st_path = os.path.join(out_dir, OMLX_WEIGHTS)
    cfg_path = os.path.join(out_dir, OMLX_CONFIG)
    cfg = {
        "format": OMLX_FORMAT,
        "version": OMLX_VERSION,
        "rank": max(ranks),
        "base_model": str(meta.get("base_model") or meta.get("name") or ""),
        "source": os.path.basename(str(gguf_path)),
        "source_sha256": file_sha256(gguf_path),
        "architecture": arch,
        "scale": factors.pop() if len(factors) == 1 else sorted(factors),
        "ssm_heads": heads,
        "converter": OMLX_CONVERTER,
    }
    # weights first, config last: a folder with a config is a complete one
    tmp = st_path + ".part"
    try:
        write_safetensors(tmp, out, {"format": "mlx"})
        os.replace(tmp, st_path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    tmp = cfg_path + ".part"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        os.replace(tmp, cfg_path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return len(out), cfg


def _omlx_dir_ok(path, sha, heads):
    """True when `path` holds a finished conversion of the GGUF with this sha256 by this converter."""
    try:
        with open(os.path.join(path, OMLX_CONFIG), encoding="utf-8") as f:
            cfg = json.load(f)
        size = os.path.getsize(os.path.join(path, OMLX_WEIGHTS))
    except (OSError, ValueError):
        return False
    return (isinstance(cfg, dict) and cfg.get("format") == OMLX_FORMAT and cfg.get("version") == OMLX_VERSION
            and cfg.get("converter") == OMLX_CONVERTER and cfg.get("source_sha256") == sha
            and cfg.get("ssm_heads") == heads and size > 0)


def _omlx_is_ours(path):
    try:
        with open(os.path.join(path, OMLX_CONFIG), encoding="utf-8") as f:
            return json.load(f).get("format") == OMLX_FORMAT
    except (OSError, ValueError, AttributeError):
        return False


def omlx_adapter_dir(gguf_path, base_meta=None, *, cache_dir=None):
    """The "omlx-lora" folder for the GGUF adapter `gguf_path`, converting it first if needed.

    The folder is `<stem>.omlx-<first 16 hex of the GGUF's sha256>` next to the GGUF, or under `cache_dir` when
    one is given. When that place cannot be written (a read-only models folder), Shiel's per-user cache is used.
    Converting is skipped when the folder is already there for this exact file, converter and head layout, so
    calling this on every model start is cheap (it hashes the GGUF, nothing else). A folder for an older
    version of the same GGUF is removed. Concurrent callers are safe: each converts into its own scratch folder
    and the first to finish wins. Returns the folder's path. base_meta is gguf_to_omlx's."""
    gguf_path = os.path.abspath(os.path.expanduser(str(gguf_path)))
    if not os.path.isfile(gguf_path):
        raise ConvertError(f"adapter file not found: {gguf_path}")
    meta = dict(base_meta or {})
    heads = meta.get("ssm_heads") or (ssm_heads_from_mlx_config(meta["model_dir"]) if meta.get("model_dir") else None)
    meta["ssm_heads"] = heads
    sha = file_sha256(gguf_path)
    stem = os.path.splitext(os.path.basename(gguf_path))[0]
    leaf = f"{stem}.omlx-{sha[:16]}"
    roots = [os.path.abspath(os.path.expanduser(cache_dir)) if cache_dir else os.path.dirname(gguf_path)]
    if not cache_dir:
        try:
            import hostos
            roots.append(os.path.join(hostos.cache_dir("Shiel"), "omlx-lora"))
        except ImportError:
            roots.append(os.path.join(tempfile.gettempdir(), "shiel-omlx-lora"))
    last = None
    for root in roots:
        dest = os.path.join(root, leaf)
        if _omlx_dir_ok(dest, sha, heads):
            return dest
        scratch = f"{dest}.part-{os.getpid()}"
        try:
            os.makedirs(root, exist_ok=True)
            shutil.rmtree(scratch, ignore_errors=True)
            gguf_to_omlx(gguf_path, scratch, meta)
            try:
                if os.path.isdir(dest):
                    shutil.rmtree(dest)  # unfinished, or from another converter/head layout
                os.rename(scratch, dest)
            except OSError:
                if not _omlx_dir_ok(dest, sha, heads):
                    raise
            # a concurrent caller finished first: keep its folder
        except OSError as e:
            last = e
            continue
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        prefix = f"{stem}.omlx-"
        for name in os.listdir(root):
            old = os.path.join(root, name)
            if name.startswith(prefix) and name != leaf and ".part-" not in name and _omlx_is_ours(old):
                shutil.rmtree(old, ignore_errors=True)
        return dest
    raise ConvertError(f"cannot write the converted adapter: {last}")
