"""Multi-engine inference bundler, auto-benchmarker, and pruner for Shiel on Linux.

Supports bundling and head-to-head benchmarking of:
  - NVIDIA Linux: llama.cpp (CUDA 12/13 with bundled cudart), Strata (CUDA 12/13),
    and Basalt (Blackwell sm_120/sm_121, CUDA 13).
  - AMD Linux: llama.cpp (Vulkan via Mesa RADV), llama.cpp (ROCm/HIP with bundled
    user-space ROCm libs when /opt/rocm is absent), and Radiance (ROCm/HIP + optional
    Vulkan backend when exposed by the build).

During setup (or via `shiel bench`), eligible engines are installed into isolated folders
under `<app_dir>/engines/<id>/`, benchmarked sequentially against the user's chosen model
and use-case profile (`balanced`, `chat`, `code`), and only the fastest working engine is
kept while losing engines are deleted to reclaim disk space.

Standard library only.
"""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import hostos
import setup_plan

USER_AGENT = "Shiel-Setup/1.0"

# Weights for normalized (prefill, decode) scoring per use-case profile.
BENCH_PROFILES = {
    "balanced": {
        "label": "Balanced (chat & general use)",
        "prefill_weight": 0.35,
        "decode_weight": 0.65,
        "prompt_repeat": 18,
        "max_tokens": 48,
    },
    "chat": {
        "label": "Interactive chat (decode speed & latency)",
        "prefill_weight": 0.20,
        "decode_weight": 0.80,
        "prompt_repeat": 8,
        "max_tokens": 64,
    },
    "code": {
        "label": "Coding & long context (prompt processing + decode)",
        "prefill_weight": 0.55,
        "decode_weight": 0.45,
        "prompt_repeat": 40,
        "max_tokens": 48,
    },
}

_BENCH_SENTENCE = (
    "Explain how memory bandwidth, KV cache quantization, and Mixture-of-Experts routing "
    "interact during autoregressive decoding and long-context prefill on modern GPUs. "
)


def _dir_size(path):
    total = 0
    if not path or not os.path.exists(path):
        return 0
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _glibc_ok(probe, min_glibc):
    if not min_glibc:
        return True
    cur = probe.get("glibc") or []
    if len(cur) < 2:
        return True
    return tuple(int(x) for x in cur[:2]) >= tuple(int(x) for x in min_glibc[:2])


def radiance_supports_vulkan(radiance_bin=None, run_cmd=subprocess.run, native=None):
    """Return True if a local Radiance binary advertises a Vulkan backend/plugin. `native` is the metadata
    of an unpacked image (radiance_fetch): it is run through its own loader."""
    if not radiance_bin or not os.path.isfile(radiance_bin):
        return False
    try:
        if native:
            import radiance_fetch
            cmd, kw = radiance_fetch.launch_argv(native, "x")[:-2] + ["--help"], {"env": radiance_fetch.launch_env(native)}
        else:
            cmd, kw = [radiance_bin, "--help"], {}
        r = run_cmd(cmd, capture_output=True, text=True, timeout=4 if not native else 30, check=False, **kw)
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).lower()
        if "vulkan" in out:
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    # Also check alongside plugins dir for libvulkan* / vulkan.so
    rdir = os.path.dirname(os.path.abspath(radiance_bin))
    for sub in ("plugins", "kernels", os.path.join("..", "radiance_home", "kernels")):
        pdir = os.path.join(rdir, sub)
        if os.path.isdir(pdir):
            try:
                if any("vulkan" in f.lower() for f in os.listdir(pdir)):
                    return True
            except OSError:
                pass
    return False


def system_rocm_ok(probe, min_major=7):
    """True when the ROCm installed on this computer is at least `min_major` (the prebuilt llama.cpp
    HIP build links libamdhip64.so.7), so Shiel needn't bundle its own."""
    if not (probe.get("has") or {}).get("rocm"):
        return False
    ver = str((probe.get("gpuInfo") or {}).get("rocm_version") or "")
    m = re.match(r"(\d+)", ver)
    return bool(m) and int(m.group(1)) >= int(min_major)


def eligible_engines(probe, model_id, catalog, choices=None, run_cmd=subprocess.run):
    """Return ordered list of eligible Linux GPU inference engine descriptors for `(probe, model_id)`.

    Returns `[]` on macOS, Windows, or CPU-only hosts (those stay on the single llama.cpp flow).
    """
    if not probe or probe.get("osKind") != "linux":
        return []
    accel = probe.get("accel", "cpu")
    if accel not in ("cuda", "rocm"):
        return []

    engines_cat = (catalog or {}).get("inference_engines") or {}
    if not engines_cat:
        return []

    arch = probe.get("arch", "x64")
    has = probe.get("has") or {}
    gpu = probe.get("gpuInfo") or {}
    choices = choices or {}
    out = []

    def add(eid, **extra):
        spec = engines_cat.get(eid)
        if not spec:
            return
        entry = {
            "id": eid,
            "name": spec.get("name", eid),
            "family": spec.get("family", "llama"),
            "backend": spec.get("backend", accel),
            "model_format": spec.get("model_format", "gguf"),
            "runtime_lora": spec.get("runtime_lora", True),
            "mb": int(spec.get("mb") or 0),
            "desc": spec.get("desc", ""),
        }
        entry.update(extra)
        out.append(entry)

    want_lora = bool(choices.get("lora"))
    explicit_engine = str(choices.get("engine") or "auto").strip()
    # Strata and Basalt are third-party engines with no pinned release: they are never part of an automatic
    # (Express) benchmark, only when the user names one or turns on `allowExperimental`.
    allow_third_party = bool(choices.get("allowExperimental"))

    def third_party_ok(eid):
        return allow_third_party or explicit_engine == eid
    filter_lora = want_lora and (not explicit_engine or explicit_engine == "auto")

    if accel == "cuda":
        drv_major = int(gpu.get("driver_major") or 0)
        supports_cuda13 = bool(gpu.get("supports_cuda13")) or drv_major >= 580
        is_blackwell = bool(gpu.get("is_blackwell")) or (
            gpu.get("compute_cap") is not None and float(gpu["compute_cap"]) >= 12.0
        )

        # 1. llama.cpp CUDA (always eligible, bundles cudart)
        if arch == "arm64":
            add("llama-cuda13", llama_target="linux-arm64-cuda13")
        elif supports_cuda13 and "llama-cuda13" in engines_cat:
            add("llama-cuda13", llama_target="linux-cuda13")
        else:
            add("llama-cuda", llama_target="linux-cuda")

        # 2. Strata (NVIDIA CUDA 12 / 13 — bundles CUDA runtime)
        strata_spec = engines_cat.get("strata") or {}
        strata_models = set(strata_spec.get("models") or [])
        if (
            third_party_ok("strata")
            and not filter_lora
            and (not strata_models or model_id in strata_models)
            and (arch == "x64" or (arch == "arm64" and supports_cuda13))
        ):
            variant = f"cuda13-{arch}" if supports_cuda13 else f"cuda12-{arch}"
            if variant in (strata_spec.get("engine_patterns") or {}):
                add("strata", cuda_variant=variant)

        # 3. Basalt (Blackwell sm_120/sm_121 + CUDA 13 + driver >= 580 + glibc >= 2.38)
        basalt_spec = engines_cat.get("basalt") or {}
        basalt_models = set(basalt_spec.get("models") or [])
        if (
            third_party_ok("basalt")
            and not filter_lora
            and is_blackwell
            and supports_cuda13
            and _glibc_ok(probe, basalt_spec.get("min_glibc"))
            and (not basalt_models or model_id in basalt_models)
            and arch in (basalt_spec.get("patterns") or {})
        ):
            add("basalt")

        return out

    # The AMD llama.cpp builds (Vulkan, ROCm) and Radiance are x64-only
    if arch != "x64":
        return out

    # AMD Linux (`accel == "rocm"`): always benchmark Vulkan vs ROCm (+ Radiance when supported)
    gfx = str(gpu.get("gfx_target") or "").lower()
    kfd_ok = gpu.get("kfd_ok")
    if kfd_ok is None:
        kfd_ok = True  # assume available in synthetic/mock probes unless explicitly False

    # 1. llama.cpp Vulkan (Mesa RADV)
    add("llama-vulkan", llama_target="linux-vulkan")

    # 2. llama.cpp ROCm/HIP (bundled rocm[libraries], or a system ROCm new enough for the build).
    #    Needs /dev/kfd, a gfx target the prebuilt kernels cover, and dedicated GPU memory: on an APU
    #    with a small carve-out HIP can't use the shared memory, so Vulkan is the only candidate there.
    rocm_spec = engines_cat.get("llama-rocm") or {}
    covered = rocm_spec.get("gfx_targets") or []
    gfx_covered = (not gfx) or (not covered) or gfx in covered
    if kfd_ok and gfx_covered and not gpu.get("apu"):
        add("llama-rocm", llama_target="linux-rocm",
            needs_rocm_bundle=not system_rocm_ok(probe, rocm_spec.get("min_system_rocm", 7)))

    # 3. Radiance (ROCm/HIP native kernels; plus Vulkan backend when supported by the build)
    rad_spec = engines_cat.get("radiance-rocm") or {}
    rad_models = set(rad_spec.get("models") or [])
    gfx_ok = (not gfx) or any(gfx.startswith(p) for p in (rad_spec.get("gfx_prefixes") or []))
    rad_bin = shutil.which("radiance") or ""
    # Native (the image's layers unpacked, no Docker, no binary on PATH) is the default whenever /dev/kfd
    # works and the image's kernels cover this GPU; Docker is only offered when that is not the case.
    import radiance_fetch
    rad_native = radiance_fetch.native_candidate_ok(probe, rad_spec)
    can_rad = bool(rad_bin) or rad_native or bool(has.get("docker"))
    if gfx_ok and (not rad_models or model_id in rad_models) and (kfd_ok or has.get("rocm")) and can_rad:
        rad_mode = "binary" if rad_bin else ("native" if rad_native else "docker")
        add("radiance-rocm", mode=rad_mode, radiance_bin=rad_bin)
        # Radiance 2.9.0 has no Vulkan backend: the catalog marks radiance-vulkan unavailable. It is a
        # candidate only when a build on PATH advertises Vulkan, or a future catalog entry says it can.
        vk_spec = engines_cat.get("radiance-vulkan") or {}
        if (choices.get("radianceVulkan") and vk_spec.get("available", True)) or \
                (rad_bin and radiance_supports_vulkan(rad_bin, run_cmd=run_cmd)):
            add("radiance-vulkan", mode=rad_mode, radiance_bin=rad_bin)

    return out


def default_bench_profile(choices):
    """Pick the default benchmark profile from the user's setup choices."""
    explicit = str((choices or {}).get("benchProfile") or "").strip().lower()
    if explicit in BENCH_PROFILES:
        return explicit
    return "code" if (choices or {}).get("code") else "balanced"


# ------------------------------------------------------------------ Engine-optimal model format planning & prep

_FAMILY_FORMAT = {"llama": "gguf", "strata": "strata", "basalt": "basalt", "radiance": "rad"}


def resolve_engine_model_plan(engine_family, model, probe, choices=None, catalog=None):
    """Pick the optimal model format & download/conversion plan for `(engine_family, model, probe)`.

    - `llama` always uses GGUF directly (`strategy: "gguf"`).
    - `strata` / `basalt` / `radiance` prefer the highest-tier prebuilt native HF pack in
      `model["engine_formats"][engine_family]` that fits VRAM + RAM (and disk, when known).
    - When no native pack exists or fits, falls back to converting the downloaded GGUF using
      that engine's own converter (`strategy: "convert_gguf"`).
    """
    choices = choices or {}
    fmt = _FAMILY_FORMAT.get(engine_family, "gguf")
    if engine_family == "llama" or not model:
        return {"family": "llama", "format": "gguf", "strategy": "gguf", "includes_vision": False, "gb": 0.0}

    ef = (model.get("engine_formats") or {}).get(engine_family)
    if not isinstance(ef, dict):
        return {
            "family": engine_family, "format": fmt, "strategy": "convert_gguf",
            "includes_vision": engine_family in ("basalt", "radiance"), "gb": 0.0,
            "label": f"Convert GGUF to .{fmt}",
        }

    pools = (probe or {}).get("pools") or []
    vram = next((float(p["gb"]) for p in pools if p.get("id") == "vram"), 0.0)
    ram = next((float(p["gb"]) for p in pools if p.get("id") == "ram"), 0.0)
    main = next((float(p["gb"]) for p in pools if p.get("id") == "main"), 0.0)
    total_mem = main if main > 0 else (vram + ram)
    disk_gb = float((probe or {}).get("disk") or 0.0)
    want_vision = bool(choices.get("vision", True)) and bool(model.get("vision"))

    for pack in ef.get("packs") or []:
        min_vram = float(pack.get("min_vram_gb") or 0.0)
        min_total = float(pack.get("min_total_mem_gb") or 0.0)
        pack_gb = float(pack.get("gb") or 0.0)
        extra_gb = 0.0
        files = list(pack.get("files") or [])
        if want_vision and ef.get("vision_file") and not ef.get("includes_vision"):
            files.append(ef["vision_file"])
            extra_gb += float(ef.get("vision_gb") or 0.0)
        if ef.get("mtp_file"):
            files.append(ef["mtp_file"])
            extra_gb += float(ef.get("mtp_gb") or 0.0)
        files.extend(ef.get("tokenizer_files") or [])
        total_gb = round(pack_gb + extra_gb, 2)
        if vram > 0 and min_vram > vram:
            continue
        if total_mem > 0 and min_total > total_mem:
            continue
        if disk_gb > 0 and total_gb > max(0.0, disk_gb - 5.0):
            continue
        return {
            "family": engine_family,
            "format": ef.get("format", fmt),
            "strategy": "native_download",
            "repo": ef["repo"],
            "pack_id": pack.get("id", "default"),
            "label": pack.get("label") or f"{engine_family} native pack",
            "files": files,
            "primary": pack.get("primary") or (files[0] if files else ""),
            "ple": pack.get("ple") or "",
            "vision_file": (ef.get("vision_file") or "") if (want_vision and not ef.get("includes_vision")) else "",
            "mtp_file": ef.get("mtp_file") or "",
            "includes_vision": bool(ef.get("includes_vision")) or bool(ef.get("vision_file")),
            "gb": total_gb,
        }

    return {
        "family": engine_family, "format": ef.get("format", fmt), "strategy": "convert_gguf",
        "includes_vision": bool(ef.get("includes_vision")), "gb": 0.0,
        "label": f"Convert GGUF to .{ef.get('format', fmt)}",
    }


def _hf_file_metadata(repo, wanted_paths, catalog, fetch_json, token=""):
    """Look up LFS SHA-256 & byte sizes for specific paths in a Hugging Face repo."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    url = f"https://huggingface.co/api/models/{repo}/tree/main?recursive=true"
    by_path = {}
    try:
        entries = fetch_json(url, headers=headers, catalog=catalog)
        for e in entries or []:
            if e.get("type") == "file" and e.get("path"):
                lfs = e.get("lfs") or {}
                by_path[e["path"]] = {
                    "size": int(lfs.get("size") or e.get("size") or 0),
                    "sha256": lfs.get("oid") if len(str(lfs.get("oid") or "")) == 64 else None,
                }
    except Exception:
        pass
    out = []
    for rel in wanted_paths:
        meta = by_path.get(rel) or {"size": 0, "sha256": None}
        out.append({
            "path": rel,
            "url": f"https://huggingface.co/{repo}/resolve/main/{urllib.parse.quote(rel)}",
            "size": meta["size"],
            "sha256": meta["sha256"],
        })
    return out


def prepare_engine_model(engine_meta, model_plan, model_id, paths, *, gguf_path="", mmproj_path="",
                         hf_token="", catalog, fetch_json, downloader, run_cmd=subprocess.run,
                         log=lambda m: None, on_progress=None):
    """Download an engine's optimal native HF pack, or convert the downloaded GGUF into its format.

    Returns `{family, format, strategy, dir, model_path, ple_path, vision_path, mtp_path}`.
    """
    family = model_plan.get("family") or engine_meta.get("family", "llama")
    strategy = model_plan.get("strategy", "gguf")
    if family == "llama" or strategy == "gguf":
        return {"family": "llama", "format": "gguf", "strategy": "gguf",
                "dir": os.path.dirname(gguf_path) if gguf_path else "", "model_path": gguf_path,
                "ple_path": "", "vision_path": mmproj_path, "mtp_path": ""}

    out_dir = os.path.join(paths["models_dir"], model_id, family)
    os.makedirs(out_dir, exist_ok=True)

    if strategy == "native_download":
        repo = model_plan["repo"]
        files = _hf_file_metadata(repo, model_plan.get("files") or [], catalog, fetch_json, token=hf_token)
        if not files:
            raise RuntimeError(f"No native model files listed for {family} ({repo})")
        total_bytes = sum(max(f["size"], 1) for f in files) or 1
        done_bytes = 0
        local_map = {}
        for f in files:
            rel = f["path"].lstrip("/")
            if ".." in rel.split("/"):
                raise RuntimeError(f"Unsafe relative path in model pack: {rel}")
            dest = os.path.join(out_dir, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            log(f"  fetching {rel} from {repo} ({model_plan.get('label', family)})")
            fsize = max(f["size"], 1)

            def prog(frac, base=done_bytes, sz=fsize):
                if on_progress:
                    on_progress(round(min(0.99, (base + frac * sz) / total_bytes), 3))

            downloader(
                f["url"], dest,
                expected_sha256=f.get("sha256"),
                token=hf_token,
                on_progress=prog,
                catalog=catalog,
            )
            done_bytes += fsize
            local_map[f["path"]] = dest
        primary = local_map.get(model_plan.get("primary") or "") or next(iter(local_map.values()))
        return {
            "family": family,
            "format": model_plan.get("format", family),
            "strategy": "native_download",
            "dir": out_dir,
            "model_path": primary,
            "ple_path": local_map.get(model_plan.get("ple") or "", ""),
            "vision_path": local_map.get(model_plan.get("vision_file") or "", ""),
            "mtp_path": local_map.get(model_plan.get("mtp_file") or "", ""),
        }

    # Fallback: convert downloaded GGUF into the engine's native format using the engine's own converter.
    if not gguf_path or not os.path.isfile(gguf_path):
        raise RuntimeError(f"Cannot convert model for {family}: source GGUF not found ({gguf_path})")
    stem = re.sub(r"\.gguf$", "", os.path.basename(gguf_path), flags=re.I)

    if family == "basalt":
        root_dir = engine_meta.get("root_dir") or engine_meta.get("dir") or ""
        conv = os.path.join(root_dir, "tools", "convert", "convert.py")
        vpy = os.path.join(root_dir, ".venv", "bin", "python")
        py = vpy if os.path.isfile(vpy) else sys.executable
        if not os.path.isfile(conv):
            raise RuntimeError(f"Basalt converter tools/convert/convert.py not found in {root_dir}")
        dst = os.path.join(out_dir, f"{stem}.basalt")
        cmd = [py, conv, "--gguf", gguf_path, "--out", dst]
        if mmproj_path and os.path.isfile(mmproj_path):
            cmd.extend(["--mmproj", mmproj_path])
        log(f"  converting {os.path.basename(gguf_path)} -> {os.path.basename(dst)} via Basalt convert.py")
        r = run_cmd(cmd, capture_output=True, text=True, check=False)
        if getattr(r, "returncode", 1) != 0 or not os.path.isfile(dst):
            raise RuntimeError((getattr(r, "stderr", "") or getattr(r, "stdout", "") or "Basalt conversion failed").strip()[-300:])
        return {"family": "basalt", "format": "basalt", "strategy": "convert_gguf",
                "dir": out_dir, "model_path": dst, "ple_path": "", "vision_path": "", "mtp_path": ""}

    if family == "radiance":
        dst = os.path.join(out_dir, f"{stem}.rad")
        log(f"  packing {os.path.basename(gguf_path)} -> {os.path.basename(dst)} via rad-convert")
        if engine_meta.get("mode") == "docker":
            docker = engine_meta.get("bin") or shutil.which("docker") or "docker"
            image = engine_meta.get("docker_image", "stilldeadcode/radiance")
            src_dir = os.path.dirname(os.path.abspath(gguf_path))
            cmd = [
                docker, "run", "--rm", "--entrypoint", "rad-convert",
                "-v", f"{src_dir}:/in:ro",
                "-v", f"{out_dir}:/out:rw",
                image, f"/in/{os.path.basename(gguf_path)}", "--cpu", "-o", f"/out/{stem}.rad",
            ]
        else:
            rad_conv = os.path.join(os.path.dirname(engine_meta["bin"]), "rad-convert")
            if not os.path.isfile(rad_conv):
                rad_conv = shutil.which("rad-convert") or ""
            if not rad_conv:
                raise RuntimeError("rad-convert tool not found for Radiance GGUF conversion")
            cmd = [rad_conv, gguf_path, "--cpu", "-o", dst]
        r = run_cmd(cmd, capture_output=True, text=True, check=False)
        if getattr(r, "returncode", 1) != 0 or not os.path.isfile(dst):
            raise RuntimeError((getattr(r, "stderr", "") or getattr(r, "stdout", "") or "rad-convert failed").strip()[-300:])
        return {"family": "radiance", "format": "rad", "strategy": "convert_gguf",
                "dir": out_dir, "model_path": dst, "ple_path": "", "vision_path": "", "mtp_path": ""}

    if family == "strata":
        ctrl_dir = engine_meta.get("control_dir") or engine_meta.get("dir") or ""
        split_py = _find_binary_in_tree(ctrl_dir, ("qwen4_split_gguf.py",))
        pack_py = _find_binary_in_tree(ctrl_dir, ("iq_pack.py",))
        if not split_py or not pack_py:
            raise RuntimeError("Strata GGUF conversion tools (qwen4_split_gguf.py / iq_pack.py) not found")
        trunk = os.path.join(out_dir, f"{stem}-trunk40.gguf")
        pack_dir = os.path.join(out_dir, "pack-trunk40")
        log(f"  converting {os.path.basename(gguf_path)} -> Strata pack")
        r1 = run_cmd([sys.executable, split_py, "--gguf", gguf_path, "--out", trunk], capture_output=True, text=True, check=False)
        if getattr(r1, "returncode", 1) != 0:
            raise RuntimeError((getattr(r1, "stderr", "") or "qwen4_split_gguf.py failed").strip()[-300:])
        r2 = run_cmd([sys.executable, pack_py, "--gguf", trunk, "--out", pack_dir, "--compat-bf16"], capture_output=True, text=True, check=False)
        if getattr(r2, "returncode", 1) != 0:
            raise RuntimeError((getattr(r2, "stderr", "") or "iq_pack.py failed").strip()[-300:])
        return {"family": "strata", "format": "strata", "strategy": "convert_gguf",
                "dir": out_dir, "model_path": pack_dir, "ple_path": gguf_path, "vision_path": "", "mtp_path": ""}

    raise RuntimeError(f"No model conversion path for engine family: {family}")


# ------------------------------------------------------------------ Release resolution & installation

def _match_asset(assets, patterns):
    """First asset matching the first pattern that matches any. Names starting `cudart-` are the CUDA
    runtime bundles, not the engine: they are skipped unless the pattern itself targets `cudart`, so an
    unanchored `llama-.*-bin-ubuntu-cuda-...` can't pick `cudart-llama-...` (which sorts first)."""
    for pat in patterns or []:
        rx = re.compile(pat, re.I)
        want_cudart = pat.lstrip("^").lower().startswith("cudart")
        for a in assets or []:
            name = a.get("name") or ""
            if name.lower().startswith("cudart") and not want_cudart:
                continue
            if rx.search(name):
                return a
    return None


def _asset_info(asset, tag=""):
    digest = asset.get("digest") or ""
    sha = digest.split(":", 1)[1] if digest.startswith("sha256:") else None
    return {
        "tag": tag,
        "name": asset["name"],
        "url": asset["browser_download_url"],
        "size": int(asset.get("size") or 0),
        "sha256": sha,
    }


def _http_text(url, catalog=None, timeout=20):
    if catalog and not setup_plan.check_allowed_url(url, catalog):
        raise ValueError(f"Refusing request to non-allowlisted host: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def _release_from_pinned_tag(repo, tag, patterns, extra_patterns, catalog, fetch_text, pins=None):
    """Build release info for `tag` from github.com's asset listing, with no API call (the API
    allows only 60 requests an hour per address). Asset links are then the direct
    github.com/<repo>/releases/download/<tag>/<asset> URLs. The listing carries no checksum, so `sha256`
    comes from `pins` (asset name -> sha256, the catalog's pin map) when it has the asset, else it is None
    and `resolve_github_release` asks the API for the digest."""
    pins = pins or {}
    html = fetch_text(f"https://github.com/{repo}/releases/expanded_assets/{tag}", catalog=catalog)
    prefix = f"/{repo}/releases/download/{tag}/"
    names = []
    for m in re.finditer(re.escape(prefix) + r'([^"\'<>\s?#]+)', html):
        n = urllib.parse.unquote(m.group(1))
        if n not in names:
            names.append(n)
    assets = [{"name": n, "browser_download_url": f"https://github.com{prefix}{urllib.parse.quote(n)}", "size": 0}
              for n in names]
    asset = _match_asset(assets, patterns)
    if not asset:
        return None
    info = _asset_info(asset, tag=tag)
    info["sha256"] = _pin(pins, info["name"]) or info["sha256"]
    if extra_patterns:
        extra = _match_asset(assets, extra_patterns)
        if extra:
            info["extra"] = _asset_info(extra, tag=tag)
            info["extra"]["sha256"] = _pin(pins, info["extra"]["name"]) or info["extra"]["sha256"]
    return info


def _pin(pins, name):
    v = (pins or {}).get(name)
    return v.lower() if isinstance(v, str) and re.fullmatch(r"[0-9a-fA-F]{64}", v) else None


def _fill_digests(info, repo, tag, catalog, fetch_json):
    """Best effort: when a pinned-tag release came without checksums, read the API's per-asset `digest`
    (one request) so the download is verified. Silent when the API is rate limited or unreachable."""
    wanted = [i for i in (info, info.get("extra")) if i and not i.get("sha256")]
    if not wanted:
        return
    try:
        rel = fetch_json(f"https://api.github.com/repos/{repo}/releases/tags/{tag}", catalog=catalog)
    except Exception:
        return
    if not isinstance(rel, dict):
        return
    by_name = {a.get("name"): _asset_info(a, tag=tag) for a in rel.get("assets") or []
               if isinstance(a, dict) and a.get("name") and a.get("browser_download_url")}
    for i in wanted:
        got = by_name.get(i["name"])
        if got and got.get("sha256"):
            i["sha256"] = got["sha256"]


def resolve_github_release(repo, patterns, catalog, fetch_json, fallback_tag=None, extra_patterns=None,
                           fetch_text=None, pins=None, tag=None):
    """Find a GitHub release in `repo` that carries an asset matching `patterns`.

    With `fallback_tag` the pinned release is tried first through github.com's direct download
    links (no API call, so the 60 an hour rate limit never applies); `fetch_text` supplies the page
    (the real one is used automatically when `fetch_json` is the real fetcher, so tests that pass
    a fake `fetch_json` never touch the network). Then `/releases/latest` and
    `/releases?per_page=10` (needed for repos like ggml-org/llama.cpp where build releases are
    prereleases and `latest` may be a source tag), then the API entry for `fallback_tag`.
    `pins` maps asset names to sha256 (the catalog's pin map) for the pinned-tag path, which otherwise has
    its digests read from the API on a best-effort basis. With `tag`, only that release's API entry is used.
    """
    last_err = None
    if tag:
        rel = fetch_json(f"https://api.github.com/repos/{repo}/releases/tags/{tag}", catalog=catalog)
        asset = _match_asset((rel or {}).get("assets") or [], patterns)
        if not asset or not asset.get("browser_download_url"):
            raise RuntimeError(f"No matching release archive in {repo} {tag}")
        return _asset_info(asset, tag=rel.get("tag_name") or tag)
    if fetch_text is None and getattr(fetch_json, "_shiel_real", False):
        fetch_text = _http_text
    if fallback_tag and fetch_text is not None:
        try:
            info = _release_from_pinned_tag(repo, fallback_tag, patterns, extra_patterns, catalog, fetch_text,
                                            pins=pins)
            if info:
                _fill_digests(info, repo, fallback_tag, catalog, fetch_json)
                return info
        except Exception as e:
            last_err = e

    candidates = []
    for url in (
        f"https://api.github.com/repos/{repo}/releases/latest",
        f"https://api.github.com/repos/{repo}/releases?per_page=10",
    ):
        try:
            data = fetch_json(url, catalog=catalog)
        except Exception as e:
            last_err = e
            continue
        if isinstance(data, list):
            candidates.extend(r for r in data if isinstance(r, dict))
        elif isinstance(data, dict):
            candidates.append(data)
        for rel in candidates:
            asset = _match_asset(rel.get("assets") or [], patterns)
            if asset and asset.get("browser_download_url"):
                info = _asset_info(asset, tag=rel.get("tag_name") or "")
                if extra_patterns:
                    extra = _match_asset(rel.get("assets") or [], extra_patterns)
                    if extra and extra.get("browser_download_url"):
                        info["extra"] = _asset_info(extra, tag=info["tag"])
                return info
        candidates.clear()

    if fallback_tag:
        try:
            rel = fetch_json(f"https://api.github.com/repos/{repo}/releases/tags/{fallback_tag}", catalog=catalog)
        except Exception as e:
            last_err = e
            rel = None
        if isinstance(rel, dict):
            asset = _match_asset(rel.get("assets") or [], patterns)
            if asset and asset.get("browser_download_url"):
                info = _asset_info(asset, tag=rel.get("tag_name") or "")
                if extra_patterns:
                    extra = _match_asset(rel.get("assets") or [], extra_patterns)
                    if extra and extra.get("browser_download_url"):
                        info["extra"] = _asset_info(extra, tag=info["tag"])
                return info

    err = RuntimeError(f"Could not find a prebuilt release archive in {repo}")
    if last_err is not None:
        raise err from last_err
    raise err


def resolve_strata_packages(probe, catalog, fetch_json):
    """Resolve Strata control + engine packages for Linux NVIDIA from Strata's GitHub release."""
    spec = (catalog.get("inference_engines") or {}).get("strata") or {}
    repo = spec.get("repo", "Niko1221/Strata")
    arch = probe.get("arch", "x64")
    gpu = probe.get("gpuInfo") or {}
    supports_cuda13 = bool(gpu.get("supports_cuda13")) or int(gpu.get("driver_major") or 0) >= 580
    variant = f"cuda13-{arch}" if supports_cuda13 else f"cuda12-{arch}"

    ctrl_pats = (spec.get("control_patterns") or {}).get(arch) or []
    eng_pats = (spec.get("engine_patterns") or {}).get(variant) or []
    if not eng_pats:
        raise RuntimeError(f"No Strata engine pattern configured for {variant}")

    # A catalog `pinned_tag` wins over the newest release; assets carry SHA-256 digests when GitHub has them.
    pinned = spec.get("pinned_tag")
    rel = fetch_json(f"https://api.github.com/repos/{repo}/releases/" + (f"tags/{pinned}" if pinned else "latest"),
                     catalog=catalog)
    assets = rel.get("assets") or []
    tag = rel.get("tag_name") or ""
    eng_asset = _match_asset(assets, eng_pats)
    if not eng_asset or not eng_asset.get("browser_download_url"):
        raise RuntimeError(f"No Strata engine archive found for {variant} in {repo} {tag}")
    out = {"tag": tag, "variant": variant, "engine": _asset_info(eng_asset, tag=tag)}
    ctrl_asset = _match_asset(assets, ctrl_pats)
    if ctrl_asset and ctrl_asset.get("browser_download_url"):
        out["control"] = _asset_info(ctrl_asset, tag=tag)
    return out


def resolve_basalt_package(probe, catalog, fetch_json):
    """Resolve the newest Basalt prebuilt Linux archive from `jesdga95/basalt`."""
    spec = (catalog.get("inference_engines") or {}).get("basalt") or {}
    repo = spec.get("repo", "jesdga95/basalt")
    arch = probe.get("arch", "x64")
    pats = (spec.get("patterns") or {}).get(arch) or []
    if not pats:
        raise RuntimeError(f"No Basalt release pattern configured for {arch}")
    return resolve_github_release(repo, pats, catalog, fetch_json, tag=spec.get("pinned_tag"))


def _require_sha(info, what):
    """Third-party engines run as the user, so refuse an archive that has no checksum to verify."""
    if not (info or {}).get("sha256"):
        raise RuntimeError(f"Refusing to install {what}: the release publishes no SHA-256 checksum to verify it against.")


def _find_binary_in_tree(root, names):
    """Find the first executable/regular file matching one of `names` under `root`."""
    want = set(names)
    for dirpath, _, files in os.walk(root):
        for fn in files:
            if fn in want:
                full = os.path.join(dirpath, fn)
                if os.path.isfile(full):
                    return full
    return None


def _copy_shared_libs(extracted, dest_dir):
    os.makedirs(dest_dir, exist_ok=True)
    copied = []
    for fpath in extracted:
        base = os.path.basename(fpath)
        if base.endswith((".so", ".dylib", ".dll")) or ".so." in base:
            dst = os.path.join(dest_dir, base)
            if os.path.lexists(dst):
                os.remove(dst)
            link = os.readlink(fpath) if os.path.islink(fpath) else ""
            if link and "/" not in link and os.sep not in link:
                os.symlink(link, dst)   # libfoo.so.1 -> libfoo.so.1.2.3 stays a link beside its target
            else:
                shutil.copy2(fpath, dst)
            copied.append(dst)
    return copied


class GpuBackendError(RuntimeError):
    """A GPU engine was installed but cannot see a GPU; the message is a plain sentence for the user."""


_LLAMA_DEVICE_RE = re.compile(r"^\s*(Vulkan|ROCm|HIP|CUDA|Metal|SYCL)\d*\s*:", re.M | re.I)


def llama_gpu_check(exe, backend, env, run_cmd=subprocess.run, access=None, lib_error=None):
    """Make sure a llama.cpp GPU build can see a GPU: "" when it can (or when we can't tell), else the plain
    sentence to show. llama.cpp loads GPU backends as plugins and carries on with the processor when one
    fails to load, so without this a missing Vulkan driver or ROCm library only shows as a model that
    answers very slowly. Asks `llama-server --list-devices`, which lists the devices each backend found."""
    if backend not in ("vulkan", "rocm", "cuda"):
        return ""
    try:
        r = run_cmd([exe, "--list-devices"], capture_output=True, text=True, check=False, timeout=60, env=env)
    except (OSError, subprocess.SubprocessError):
        return ""
    out = f"{getattr(r, 'stderr', '') or ''}\n{getattr(r, 'stdout', '') or ''}"
    if not isinstance(out, str) or not out.strip():
        return ""
    low = out.lower()
    if "error while loading shared libraries" in low:
        return (lib_error(out) if lib_error else "") or "The AI engine needs a system library this computer doesn't have."
    if "invalid argument" in low or "unknown argument" in low or "unrecognized" in low:
        return ""   # a build too old to list devices
    want = {"vulkan": ("vulkan",), "rocm": ("rocm", "hip"), "cuda": ("cuda",)}[backend]
    kinds = {m.group(1).lower() for m in _LLAMA_DEVICE_RE.finditer(out)}
    if kinds & set(want):
        return ""
    access_hint = ""
    if access and not access.get("ok"):
        access_hint = (f" This user can't open the graphics card's device files yet: run "
                       f"{access.get('fix', 'sudo usermod -aG render,video $USER')} and restart the computer.")
    if backend == "vulkan":
        return ("The Vulkan engine started but found no graphics card. Run: sudo apt install -y "
                "mesa-vulkan-drivers libvulkan1" + ("." if access_hint else " (if they are already installed, check the "
                "graphics card's device permission).") + access_hint)
    if backend == "cuda":
        return ("The CUDA engine started but found no NVIDIA graphics card it can use. The driver may be too old "
                "for this build (CUDA 13 needs driver 580 or newer): update the NVIDIA driver, or pick the CUDA 12 engine.")
    return ("The ROCm engine started but found no graphics card it can use (the ROCm libraries are missing, "
            "or this card isn't supported by the prebuilt kernels)." + access_hint)


def install_engine(engine_id, probe, catalog, paths, *, fetch_json, downloader, extract_archive,
                   run_cmd=subprocess.run, log=lambda m: None, on_progress=None, engine_params=None,
                   lib_error=None):
    """Install a single inference engine into `<app_dir>/engines/<engine_id>/`.

    Returns a metadata dict describing the installed engine for launching and benchmarking.
    """
    spec = (catalog.get("inference_engines") or {}).get(engine_id) or {}
    family = spec.get("family", "llama")
    backend = spec.get("backend", probe.get("accel", "cpu"))
    engines_root = os.path.join(paths["app_dir"], "engines")
    edir = os.path.join(engines_root, engine_id)
    os.makedirs(edir, exist_ok=True)
    engine_params = engine_params or {}

    if family == "llama":
        target = engine_params.get("llama_target") or spec.get("llama_target") or probe.get("llamaTarget", "linux-cpu")
        lc = catalog["llama_cpp"]
        t_info = lc["targets"].get(target)
        if not t_info:
            raise RuntimeError(f"Unsupported llama.cpp target: {target}")
        exe_name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
        bench_name = "llama-bench.exe" if sys.platform == "win32" else "llama-bench"
        existing = os.path.join(edir, exe_name)
        if os.path.isfile(existing) and os.access(existing, os.X_OK):
            log(f"  {engine_id} already installed at {existing}")
            return {
                "id": engine_id, "name": spec.get("name", engine_id), "family": "llama",
                "backend": backend, "target": target, "dir": edir, "bin": existing,
                "bench_bin": os.path.join(edir, bench_name) if os.path.isfile(os.path.join(edir, bench_name)) else "",
                "mode": "binary", "env": {},
            }

        rel = resolve_github_release(
            lc["repo"], t_info["patterns"], catalog, fetch_json,
            fallback_tag=lc.get("fallback_tag"),
            extra_patterns=t_info.get("cudart_patterns"),
            pins=lc.get("sha256"),
        )
        log(f"  {engine_id}: release {rel['tag']} ({rel['name']})")
        archive = os.path.join(edir, rel["name"])
        downloader(
            rel["url"], archive,
            expected_sha256=rel.get("sha256"),
            on_progress=(lambda f: on_progress(round(f * 0.65, 3))) if on_progress else None,
            catalog=catalog,
        )
        stage = os.path.join(edir, "_extract")
        if os.path.isdir(stage):
            shutil.rmtree(stage)
        extracted = extract_archive(archive, stage)
        found_exe = None
        found_bench = ""
        for fpath in extracted:
            base = os.path.basename(fpath)
            if base in (exe_name, bench_name) or base.endswith((".so", ".dylib", ".dll", ".metallib")) or ".so." in base:
                dst = os.path.join(edir, base)
                shutil.copy2(fpath, dst)
                if base in (exe_name, bench_name) and sys.platform != "win32":
                    os.chmod(dst, 0o755)
                if base == exe_name:
                    found_exe = dst
                elif base == bench_name:
                    found_bench = dst
        shutil.rmtree(stage, ignore_errors=True)
        try:
            os.remove(archive)
        except OSError:
            pass
        if not found_exe or not os.path.isfile(found_exe):
            raise RuntimeError(f"llama-server binary not found inside {rel['name']}")

        # A GPU build that can't see a GPU would quietly run on the processor and could even win the
        # benchmark. Say so here, and drop the files (the ROCm build alone is 1.4 GB).
        if sys.platform.startswith("linux") and backend in ("vulkan", "rocm"):
            genv = dict(os.environ)
            genv["LD_LIBRARY_PATH"] = _merge_ld_library_path(paths, extra_dirs=[edir])
            problem = llama_gpu_check(found_exe, backend, genv, run_cmd=run_cmd,
                                      access=(probe.get("gpuInfo") or {}).get("access"), lib_error=lib_error)
            if problem:
                shutil.rmtree(edir, ignore_errors=True)
                raise GpuBackendError(problem)

        # Bundle companion CUDA runtime libraries (`cudart-llama-...`) into `<app_dir>/runtimes/cuda/lib`
        # AND into `edir` so neither llama.cpp nor Basalt needs a host CUDA Toolkit install.
        extra = rel.get("extra")
        if extra:
            log(f"  bundling CUDA runtime: {extra['name']}")
            rt_archive = os.path.join(edir, extra["name"])
            downloader(
                extra["url"], rt_archive,
                expected_sha256=extra.get("sha256"),
                on_progress=(lambda f: on_progress(round(0.65 + f * 0.3, 3))) if on_progress else None,
                catalog=catalog,
            )
            rt_stage = os.path.join(edir, "_cudart")
            if os.path.isdir(rt_stage):
                shutil.rmtree(rt_stage)
            rt_files = extract_archive(rt_archive, rt_stage)
            cuda_lib_dir = os.path.join(paths["app_dir"], "runtimes", "cuda", "lib")
            _copy_shared_libs(rt_files, cuda_lib_dir)
            _copy_shared_libs(rt_files, edir)
            shutil.rmtree(rt_stage, ignore_errors=True)
            try:
                os.remove(rt_archive)
            except OSError:
                pass

        # A CUDA build whose driver is too old falls back to the processor without a word. Check it only now,
        # once the bundled CUDA runtime libraries are in place.
        if sys.platform.startswith("linux") and backend == "cuda":
            genv = dict(os.environ)
            genv["LD_LIBRARY_PATH"] = _merge_ld_library_path(paths, extra_dirs=[edir])
            problem = llama_gpu_check(found_exe, backend, genv, run_cmd=run_cmd, lib_error=lib_error)
            if problem:
                shutil.rmtree(edir, ignore_errors=True)
                raise GpuBackendError(problem)

        return {
            "id": engine_id, "name": spec.get("name", engine_id), "family": "llama",
            "backend": backend, "target": target, "dir": edir, "bin": found_exe,
            "bench_bin": found_bench, "mode": "binary", "env": {},
        }

    if family == "strata":
        pkgs = resolve_strata_packages(probe, catalog, fetch_json)
        eng = pkgs["engine"]
        _require_sha(eng, f"Strata ({eng['name']})")
        if pkgs.get("control"):
            _require_sha(pkgs["control"], f"Strata control ({pkgs['control']['name']})")
        log(f"  strata: release {pkgs['tag']} ({eng['name']})")
        eng_archive = os.path.join(edir, eng["name"])
        downloader(
            eng["url"], eng_archive,
            expected_sha256=eng.get("sha256"),
            on_progress=(lambda f: on_progress(round(f * 0.65, 3))) if on_progress else None,
            catalog=catalog,
        )
        eng_dir = os.path.join(edir, "engine")
        extract_archive(eng_archive, eng_dir)
        try:
            os.remove(eng_archive)
        except OSError:
            pass
        ctrl = pkgs.get("control")
        ctrl_dir = os.path.join(edir, "control")
        if ctrl:
            log(f"  strata control: {ctrl['name']}")
            ctrl_archive = os.path.join(edir, ctrl["name"])
            downloader(
                ctrl["url"], ctrl_archive,
                expected_sha256=ctrl.get("sha256"),
                on_progress=(lambda f: on_progress(round(0.65 + f * 0.3, 3))) if on_progress else None,
                catalog=catalog,
            )
            extract_archive(ctrl_archive, ctrl_dir)
            try:
                os.remove(ctrl_archive)
            except OSError:
                pass
        exe = _find_binary_in_tree(eng_dir, ("strata", "strata-server", "strata-q4-lite")) or _find_binary_in_tree(ctrl_dir, ("strata",))
        if not exe:
            raise RuntimeError("Strata executable not found inside downloaded archive")
        if sys.platform != "win32":
            os.chmod(exe, 0o755)
        return {
            "id": engine_id, "name": spec.get("name", "Strata"), "family": "strata",
            "backend": backend, "variant": pkgs["variant"], "dir": edir, "bin": exe,
            "control_dir": ctrl_dir if os.path.isdir(ctrl_dir) else "",
            "mode": "binary", "env": {"CUDA_DEVICE_ORDER": "PCI_BUS_ID"},
        }

    if family == "basalt":
        pkg = resolve_basalt_package(probe, catalog, fetch_json)
        _require_sha(pkg, f"Basalt ({pkg['name']})")
        log(f"  basalt: release {pkg['tag']} ({pkg['name']})")
        archive = os.path.join(edir, pkg["name"])
        downloader(
            pkg["url"], archive,
            expected_sha256=pkg.get("sha256"),
            on_progress=(lambda f: on_progress(round(f * 0.7, 3))) if on_progress else None,
            catalog=catalog,
        )
        extract_archive(archive, edir)
        try:
            os.remove(archive)
        except OSError:
            pass
        exe = _find_binary_in_tree(edir, ("basalt",))
        bench = _find_binary_in_tree(edir, ("basalt-bench",)) or ""
        if not exe:
            raise RuntimeError("Basalt executable not found inside downloaded archive")
        if sys.platform != "win32":
            os.chmod(exe, 0o755)
            if bench:
                os.chmod(bench, 0o755)
        # Set up Basalt's lightweight server venv if requirements.txt is present
        root_dir = os.path.dirname(os.path.dirname(exe)) if os.path.basename(os.path.dirname(exe)) == "bin" else edir
        reqs = os.path.join(root_dir, "requirements.txt")
        if os.path.isfile(reqs):
            uv = shutil.which("uv") or os.path.join(paths["local_bin"], "uv")
            venv_dir = os.path.join(root_dir, ".venv")
            vpy = os.path.join(venv_dir, "bin", "python")
            if not os.path.isfile(vpy):
                if os.path.isfile(uv) or shutil.which("uv"):
                    run_cmd([uv, "venv", "--python", "3.12", venv_dir], capture_output=True, text=True, check=False)
                else:
                    run_cmd([sys.executable, "-m", "venv", venv_dir], capture_output=True, text=True, check=False)
            if os.path.isfile(vpy):
                pip_cmd = [uv, "pip", "install", "--python", vpy] if (os.path.isfile(uv) or shutil.which("uv")) else [vpy, "-m", "pip", "install"]
                r = run_cmd(pip_cmd + ["-r", reqs], capture_output=True, text=True, check=False)
                if getattr(r, "returncode", 0) != 0:
                    log("  warning: basalt Python server requirements failed to install (will still try binary)")
        return {
            "id": engine_id, "name": spec.get("name", "Basalt"), "family": "basalt",
            "backend": backend, "dir": edir, "root_dir": root_dir, "bin": exe,
            "bench_bin": bench, "mode": "binary", "env": {},
        }

    if family == "radiance":
        rad_bin = engine_params.get("radiance_bin") or shutil.which("radiance") or ""
        if rad_bin and os.path.isfile(rad_bin):
            log(f"  radiance: using bare-metal binary at {rad_bin}")
            return {
                "id": engine_id, "name": spec.get("name", engine_id), "family": "radiance",
                "backend": backend, "dir": edir, "bin": rad_bin, "mode": "binary",
                "pulled_image": False, "env": {},
            }
        native_err = ""
        if engine_params.get("mode") != "docker" and spec.get("image"):
            # Default: the published image's layers unpacked into engines/radiance-rocm/root and run
            # through the image's own loader (radiance_fetch.py). Docker is only the fallback.
            import radiance_fetch
            try:
                meta = radiance_fetch.install_native(
                    spec, paths, engine_id, downloader=downloader, run_cmd=run_cmd,
                    write_yaml=_write_radiance_yaml, log=log, on_progress=on_progress)
                meta.update({"id": engine_id, "name": spec.get("name", engine_id), "family": "radiance", "backend": backend})
                return meta
            except Exception as exc:
                native_err = str(exc) or exc.__class__.__name__
                if not shutil.which("docker"):
                    raise RuntimeError(f"Radiance could not be set up: {native_err}") from exc
                log(f"  radiance: native install failed ({native_err}); trying Docker")
        docker = shutil.which("docker")
        image = spec.get("docker_image", "stilldeadcode/radiance")
        if not docker:
            raise RuntimeError("Radiance requires either a local `radiance` binary or Docker (`stilldeadcode/radiance`)")
        # Check if image already exists locally before pulling (so pruning won't delete a user-owned image).
        inspect = run_cmd([docker, "image", "inspect", image], capture_output=True, text=True, check=False)
        already_had = getattr(inspect, "returncode", 1) == 0
        if not already_had:
            log(f"  radiance: pulling Docker image {image} (bundles ROCm runtime + AMD kernels)")
            r = run_cmd([docker, "pull", image], capture_output=True, text=True, check=False)
            if getattr(r, "returncode", 1) != 0:
                raise RuntimeError((getattr(r, "stderr", "") or getattr(r, "stdout", "") or f"docker pull {image} failed").strip()[-300:])
        return {
            "id": engine_id, "name": spec.get("name", engine_id), "family": "radiance",
            "backend": backend, "dir": edir, "bin": docker, "docker_image": image,
            "mode": "docker", "pulled_image": not already_had, "env": {},
        }

    raise RuntimeError(f"Unknown inference engine family: {family}")


# ------------------------------------------------------------------ Launch specifications

def _merge_ld_library_path(paths, extra_dirs=(), base_env=None):
    dirs = hostos.bundled_runtime_lib_dirs(paths["app_dir"], extra_dirs=extra_dirs)
    existing = (base_env or os.environ).get("LD_LIBRARY_PATH", "")
    if existing:
        for d in existing.split(os.pathsep):
            if d and d not in dirs:
                dirs.append(d)
    # A system ROCm, last so a bundled runtime always wins over it.
    sys_rocm = "/opt/rocm/lib"
    if sys.platform.startswith("linux") and os.path.isdir(sys_rocm) and sys_rocm not in dirs:
        dirs.append(sys_rocm)
    return os.pathsep.join(dirs)


def _write_radiance_yaml(path, model_id, model_path, host, port, ctx, parallel, backend="rocm",
                         api_key_env="RADIANCE_API_KEY", lora_name="", lora_path="", radiance_home=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = [
        "server:",
        f"  host: {host}",
        f"  port: {int(port)}",
    ]
    if radiance_home:   # native install: where kernels/ lives (also given as RADIANCE_HOME)
        lines.append(f"  radiance-home: {radiance_home}")
    if api_key_env:
        lines.append(f"  api-key-env: {api_key_env}")
    # No `backend:` key: Radiance 2.9.0 refuses unknown server keys ("server.backend is not a server
    # key") and its builds are HIP only; a Vulkan build, if one ships, is picked by RADIANCE_BACKEND.
    lines.extend([
        "models:",
        f"  {model_id}:",
        f"    model: {model_path}",
        f"    max-model-len: {int(ctx)}",
        f"    max-num-seqs: {max(1, int(parallel))}",
    ])
    if lora_name and lora_path:
        # `lora` takes NAME=PATH strings (radiance --help; `--check` refuses name/path maps).
        lines.extend([
            "    max-loras: 1",
            "    lora:",
            f"      - {lora_name}={lora_path}",
        ])
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def _write_basalt_config(path, model_path, host, port, ctx, parallel):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    cfg = {
        "version": 2,
        "models": [{"model": model_path, "gpu": "0", "kv": "int8"}],
        "engine": {"resident-experts": True, "max-context": int(ctx), "max-running": max(1, int(parallel))},
        "server": {"host": host, "port": int(port)},
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    return path


def _docker_group_args():
    """`--group-add` arguments so the container's user can open /dev/kfd and /dev/dri. The host's numeric
    group ids, because the image's own `render` group (if it has one) has a different id."""
    out = []
    try:
        import grp  # noqa: PLC0415
    except ImportError:
        return ["--group-add=video", "--group-add=render"]
    for name in ("video", "render"):
        try:
            out.append(f"--group-add={grp.getgrnam(name).gr_gid}")
        except KeyError:
            out.append(f"--group-add={name}")
    return out


def llama_cache_ram_args(exe, paths, run=subprocess.run):
    """`["--cache-ram", N]` for a managed llama-server launch, else []. llama.cpp's prompt cache is 8 GiB by
    default, so it gets the broker's cap for this computer's RAM (shiel.runtime.engines). A value the user set
    wins: LLAMA_ARG_CACHE_RAM, or models.json policy "cache_ram_mib". Builds without the flag get nothing."""
    if os.environ.get("LLAMA_ARG_CACHE_RAM"):
        return []
    try:
        if paths["app_dir"] not in sys.path:   # Shiel Desktop runs the wizard from its bundle, which has no shiel/
            sys.path.append(paths["app_dir"])
        from shiel.runtime import engines, memctl
        try:
            with open(os.path.join(paths["config_dir"], "models.json"), encoding="utf-8") as f:
                override = json.load(f)["policy"]["cache_ram_mib"]
        except (OSError, ValueError, KeyError, TypeError):
            override = None
        if not isinstance(override, int):
            override = None
        args = engines._cache_ram_args(None, engines._host_ram_gb(memctl), override)
    except Exception:
        return []
    if not args:
        return []
    env = dict(os.environ)
    if sys.platform.startswith("linux"):
        ld = _merge_ld_library_path(paths, extra_dirs=[os.path.dirname(exe)])
        if ld:
            env["LD_LIBRARY_PATH"] = ld
    try:
        out = run([exe, "--help"], capture_output=True, text=True, errors="replace", timeout=30, env=env)
    except (OSError, subprocess.SubprocessError):
        return []
    return args if "--cache-ram" in f"{out.stdout}{out.stderr}" else []


def engine_launch_spec(engine_meta, stack, paths, *, host="127.0.0.1", port=8080, api_key_file=None, container_name=None):
    """Build `{argv, env, working_dir, health_url, api_base, cleanup_cmd}` to run `engine_meta`."""
    family = engine_meta.get("family", "llama")
    backend = engine_meta.get("backend", "cpu")
    edir = engine_meta.get("dir") or paths["bin_dir"]
    run = stack.get("llama_run") or {}
    model_path = engine_meta.get("model_path") or stack.get("model_path", "")
    model_id = stack.get("model_id", "default")
    ctx = int(run.get("ctx", 65536))
    parallel = int(run.get("parallel", 2))
    key_file = api_key_file if api_key_file is not None else os.path.join(paths["config_dir"], "api-key")

    extra_lib_dirs = [edir]
    for sub in ("lib", "engine", os.path.join("engine", "lib")):
        cand = os.path.join(edir, sub)
        if os.path.isdir(cand):
            extra_lib_dirs.append(cand)
    # An engine found on this computer keeps its libraries beside its own binary (engine_scan.adopt_found); `dir`
    # is only Shiel's work folder for it.
    extra_lib_dirs.extend(d for d in (engine_meta.get("lib_dirs") or []) if d not in extra_lib_dirs)
    env = dict(engine_meta.get("env") or {})
    if sys.platform.startswith("linux"):
        ld = _merge_ld_library_path(paths, extra_dirs=extra_lib_dirs)
        if ld:
            env["LD_LIBRARY_PATH"] = ld

    api_base = f"http://{host}:{int(port)}"
    cleanup_cmd = None

    if family == "llama":
        exe = engine_meta.get("bin") or stack.get("llama_bin") or os.path.join(paths["bin_dir"], "llama-server.exe" if sys.platform == "win32" else "llama-server")
        argv = [
            exe,
            "-m", model_path,
            "--alias", model_id,
            "--host", host,
            "--port", str(int(port)),
            "--jinja",
            "-fa", "on",
            "-ngl", str(run.get("ngl", 999)),
            "-c", str(ctx),
            "-np", str(parallel),
        ]
        if key_file:
            argv.extend(["--api-key-file", key_file])
        if stack.get("mmproj_path"):
            argv.extend(["--mmproj", stack["mmproj_path"]])
        if stack.get("lora_path"):
            argv.extend(["--lora-scaled", f"{stack['lora_path']}:0"])
        if int(run.get("n_cpu_moe") or 0) > 0:
            argv.extend(["--n-cpu-moe", str(int(run["n_cpu_moe"]))])
        kv_type = setup_plan.normalize_kv_type(run.get("kv_type")) or setup_plan.DEFAULT_KV_TYPE
        argv.extend(["-ctk", kv_type, "-ctv", kv_type])
        if stack.get("spec_type"):
            argv.extend(["--spec-type", stack["spec_type"]])
        argv.extend(llama_cache_ram_args(exe, paths))
        return {
            "argv": argv, "env": env, "working_dir": edir,
            "health_url": f"{api_base}/health", "api_base": api_base, "cleanup_cmd": None,
        }

    if family == "strata":
        exe = engine_meta["bin"]
        argv = [
            exe,
            "--pack" if (model_path.endswith(".strata") or os.path.isdir(model_path)) else "--model",
            model_path,
            "--host", host,
            "--port", str(int(port)),
            "--max-context", str(ctx),
            "--parallel", str(parallel),
        ]
        if engine_meta.get("ple_path"):
            argv.extend(["--ple-gguf", engine_meta["ple_path"]])
        if engine_meta.get("vision_path"):
            argv.extend(["--vision-pack", engine_meta["vision_path"]])
        elif stack.get("mmproj_path"):
            argv.extend(["--mmproj", stack["mmproj_path"]])
        if engine_meta.get("mtp_path"):
            argv.extend(["--mtp", engine_meta["mtp_path"]])
        return {
            "argv": argv, "env": env, "working_dir": edir,
            "health_url": f"{api_base}/v1/models", "api_base": api_base, "cleanup_cmd": None,
        }

    if family == "basalt":
        exe = engine_meta["bin"]
        root_dir = engine_meta.get("root_dir") or edir
        cfg_path = os.path.join(edir, f"basalt_config_{port}.json")
        _write_basalt_config(cfg_path, model_path, host, port, ctx, parallel)
        argv = [exe, "serve", "--config", cfg_path, "--host", host, "--port", str(int(port))]
        if key_file and os.path.isfile(key_file):
            try:
                with open(key_file, encoding="utf-8") as f:
                    key_val = f.readline().strip()
                if key_val:
                    argv.extend(["--api-key", key_val])
            except OSError:
                pass
        return {
            "argv": argv, "env": env, "working_dir": root_dir,
            "health_url": f"{api_base}/v1/models", "api_base": api_base, "cleanup_cmd": None,
        }

    if family == "radiance":
        yaml_path = os.path.join(edir, f"radiance_{backend}_{port}.yaml")
        native = engine_meta.get("mode") == "native"
        model_dir = os.path.dirname(os.path.abspath(model_path)) if model_path else paths["models_dir"]
        model_in_cfg = f"/models/{os.path.basename(model_path)}" if engine_meta.get("mode") == "docker" else model_path
        lora_info = stack.get("lora_info") or {}
        has_rad_lora = lora_info.get("protocol") == "radiance" and bool(lora_info.get("path"))
        lora_host_path = lora_info.get("path", "") if has_rad_lora else ""
        lora_name = lora_info.get("adapter_name", "unfiltered") if has_rad_lora else ""
        lora_cfg_path = f"/loras/{lora_name}" if (has_rad_lora and engine_meta.get("mode") == "docker") else lora_host_path
        _write_radiance_yaml(
            yaml_path, model_id, model_in_cfg, host, port, ctx, parallel,
            backend=backend, lora_name=lora_name, lora_path=lora_cfg_path,
            radiance_home=engine_meta.get("home", "") if native and engine_meta.get("home_in_yaml") else "",
        )
        if key_file and os.path.isfile(key_file):
            try:
                with open(key_file, encoding="utf-8") as f:
                    env["RADIANCE_API_KEY"] = f.readline().strip()
            except OSError:
                pass
        if backend == "vulkan":
            env["RADIANCE_BACKEND"] = "vulkan"
        if engine_meta.get("mode") == "docker":
            cname = container_name or f"shiel-radiance-{backend}-{port}"
            docker = engine_meta.get("bin") or shutil.which("docker") or "docker"
            image = engine_meta.get("docker_image", "stilldeadcode/radiance")
            argv = [
                docker, "run", "--rm", "--name", cname,
                "--device=/dev/kfd", "--device=/dev/dri",
                *_docker_group_args(),
                "-p", f"{host}:{int(port)}:{int(port)}",
                "-v", f"{model_dir}:/models:ro",
                "-v", f"{yaml_path}:/etc/radiance.yaml:ro",
            ]
            if has_rad_lora and lora_host_path:
                argv.extend(["-v", f"{lora_host_path}:/loras/{lora_name}:ro"])
            if env.get("RADIANCE_API_KEY"):
                argv.extend(["-e", f"RADIANCE_API_KEY={env['RADIANCE_API_KEY']}"])
            if backend == "vulkan":
                argv.extend(["-e", "RADIANCE_BACKEND=vulkan"])
            argv.extend([image, "--config", "/etc/radiance.yaml"])
            cleanup_cmd = [docker, "rm", "-f", cname]
            return {
                "argv": argv, "env": env, "working_dir": edir,
                "health_url": f"{api_base}/health", "api_base": api_base, "cleanup_cmd": cleanup_cmd,
            }
        if native:
            # The image's own loader and libraries; a host LD_LIBRARY_PATH would mix in another ROCm.
            import radiance_fetch
            env.pop("LD_LIBRARY_PATH", None)
            env.update(radiance_fetch.launch_env(engine_meta, env.get("RADIANCE_API_KEY", "")))
            return {
                "argv": radiance_fetch.launch_argv(engine_meta, yaml_path), "env": env, "working_dir": edir,
                "health_url": f"{api_base}/health", "api_base": api_base, "cleanup_cmd": None,
            }
        exe = engine_meta["bin"]
        argv = [exe, "--config", yaml_path]
        return {
            "argv": argv, "env": env, "working_dir": edir,
            "health_url": f"{api_base}/health", "api_base": api_base, "cleanup_cmd": None,
        }

    raise RuntimeError(f"Unsupported engine family: {family}")


# ------------------------------------------------------------------ Benchmarking & scoring

def parse_llama_bench_json(text):
    """Parse `llama-bench -o json` output into `{prefill_tok_s, decode_tok_s}`."""
    try:
        rows = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(rows, list):
        return None
    pp, tg = 0.0, 0.0
    for r in rows:
        if not isinstance(r, dict):
            continue
        ts = float(r.get("avg_ts") or 0.0)
        if int(r.get("n_prompt") or 0) > 0 and int(r.get("n_gen") or 0) == 0:
            pp = max(pp, ts)
        elif int(r.get("n_gen") or 0) > 0:
            tg = max(tg, ts)
    if pp <= 0 and tg <= 0:
        return None
    return {"prefill_tok_s": round(pp, 2), "decode_tok_s": round(tg, 2), "ttft_ms": round(1000.0 / max(pp, 1.0) * 64.0, 1) if pp > 0 else 0.0}


def score_results(results, profile="balanced"):
    """Compute normalized use-case scores across benchmark results and pick the winning engine id.

    Uses per-metric normalization (`value / max_value`) so high-magnitude prefill throughput
    doesn't numerically drown out decode speed, then applies the profile's weights.
    Returns `(winner_id_or_None, scored_results)`.
    """
    prof = BENCH_PROFILES.get(profile) or BENCH_PROFILES["balanced"]
    pw, dw = prof["prefill_weight"], prof["decode_weight"]
    ok_rows = [r for r in results if r.get("ok")]
    max_pp = max((float(r.get("prefill_tok_s") or 0.0) for r in ok_rows), default=0.0)
    max_tg = max((float(r.get("decode_tok_s") or 0.0) for r in ok_rows), default=0.0)

    scored = []
    for r in results:
        row = dict(r)
        if row.get("ok"):
            pp_norm = (float(row.get("prefill_tok_s") or 0.0) / max_pp) if max_pp > 0 else 0.0
            tg_norm = (float(row.get("decode_tok_s") or 0.0) / max_tg) if max_tg > 0 else 0.0
            if max_pp <= 0:
                score = tg_norm
            elif max_tg <= 0:
                score = pp_norm
            else:
                score = pw * pp_norm + dw * tg_norm
            row["score"] = round(score, 4)
        else:
            row["score"] = 0.0
        scored.append(row)

    ok_scored = [r for r in scored if r.get("ok")]
    if not ok_scored:
        return None, scored
    ok_scored.sort(
        key=lambda r: (
            r["score"],
            float(r.get("decode_tok_s") or 0.0),
            float(r.get("prefill_tok_s") or 0.0),
            -float(r.get("ttft_ms") or 0.0),
        ),
        reverse=True,
    )
    return ok_scored[0]["id"], scored


def _wait_for_server(urls, proc, timeout_s=90.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False, f"exited early with code {proc.returncode}"
        for url in urls:
            try:
                with opener.open(url, timeout=1.5) as r:
                    if r.status < 500:
                        return True, ""
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    return True, ""
            except OSError:
                pass
        time.sleep(0.25)
    return False, f"did not become ready within {int(timeout_s)}s"


def _stop_process(proc, cleanup_cmd=None, run_cmd=subprocess.run):
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=6)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
    if cleanup_cmd:
        try:
            run_cmd(cleanup_cmd, capture_output=True, check=False, timeout=10)
        except Exception:
            pass


def _measure_chat_completion(api_base, model_id, prompt, max_tokens, api_key="", timeout_s=90.0):
    """Send one OpenAI `/v1/chat/completions` request and return `{prefill_tok_s, decode_tok_s, ttft_ms}`."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = api_base.rstrip("/") + "/v1/chat/completions"
    payload = json.dumps({
        "model": model_id,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": int(max_tokens),
        "temperature": 0.0,
        "stream": False,
    }).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    t0 = time.perf_counter()
    with opener.open(req, timeout=timeout_s) as r:
        data = json.loads(r.read().decode("utf-8", errors="replace"))
    elapsed_ms = max(1.0, (time.perf_counter() - t0) * 1000.0)

    # Prefer native timings reported by llama-server, Basalt, Strata, or Radiance.
    timings = data.get("timings") if isinstance(data, dict) else None
    usage = data.get("usage") if isinstance(data, dict) else None
    pp_ts = 0.0
    tg_ts = 0.0
    ttft_ms = 0.0
    if isinstance(timings, dict):
        pp_ts = float(timings.get("prompt_per_second") or 0.0)
        tg_ts = float(timings.get("predicted_per_second") or timings.get("decode_per_second") or 0.0)
        prompt_ms = float(timings.get("prompt_ms") or 0.0)
        decode_ms = float(timings.get("predicted_ms") or timings.get("decode_ms") or 0.0)
        p_n = int(timings.get("prompt_n") or (usage or {}).get("prompt_tokens") or 0)
        g_n = int(timings.get("predicted_n") or (usage or {}).get("completion_tokens") or 0)
        if pp_ts <= 0 and p_n > 0 and prompt_ms > 0:
            pp_ts = p_n / (prompt_ms / 1000.0)
        if tg_ts <= 0 and g_n > 0 and decode_ms > 0:
            tg_ts = g_n / (decode_ms / 1000.0)
        ttft_ms = prompt_ms
    if isinstance(data, dict) and (tg_ts <= 0 or pp_ts <= 0 or ttft_ms <= 0):
        # oMLX reports its speeds in "usage" instead of "timings".
        from shiel.ops import telemetry
        sp = telemetry.speed_from(data)
        tg_ts = tg_ts or sp.get("gen_tps", 0.0)
        pp_ts = pp_ts or sp.get("prompt_tps", 0.0)
        ttft_ms = ttft_ms or sp.get("ttft_s", 0.0) * 1000.0
    if tg_ts <= 0:
        comp_toks = int((usage or {}).get("completion_tokens") or 0)
        if comp_toks <= 0:
            choices = data.get("choices") or []
            txt = ((choices[0].get("message") or {}).get("content") or "") if choices else ""
            comp_toks = max(1, len(txt.split()) * 4 // 3)
        tg_ts = comp_toks / (elapsed_ms / 1000.0)
    if pp_ts <= 0:
        prompt_toks = int((usage or {}).get("prompt_tokens") or max(16, len(prompt.split()) * 4 // 3))
        pp_ts = prompt_toks / (max(1.0, ttft_ms or (elapsed_ms * 0.35)) / 1000.0)
    if ttft_ms <= 0:
        ttft_ms = elapsed_ms * 0.35
    return {
        "prefill_tok_s": round(pp_ts, 2),
        "decode_tok_s": round(tg_ts, 2),
        "ttft_ms": round(ttft_ms, 1),
    }


def benchmark_single_engine(engine_meta, stack, paths, *, profile="balanced", startup_timeout_s=240.0,
                            request_timeout_s=90.0, popen=subprocess.Popen, run_cmd=subprocess.run,
                            measure_fn=None, log=lambda m: None):
    """Benchmark one installed candidate engine end-to-end on the user's chosen model."""
    prof = BENCH_PROFILES.get(profile) or BENCH_PROFILES["balanced"]
    eid = engine_meta["id"]
    port = _free_port()
    spec = engine_launch_spec(
        engine_meta, stack, paths, host="127.0.0.1", port=port,
        api_key_file="", container_name=f"shiel-bench-{eid}-{port}",
    )
    proc_env = {**os.environ, **(spec.get("env") or {})}
    log_path = os.path.join(paths["logs_dir"], f"bench-{eid}.log")
    os.makedirs(paths["logs_dir"], exist_ok=True)
    proc = None
    try:
        with open(log_path, "wb") as lf:
            proc = popen(
                spec["argv"],
                cwd=spec["working_dir"],
                stdout=lf,
                stderr=lf,
                env=proc_env,
            )
        ready, err = _wait_for_server([spec["health_url"], f"{spec['api_base']}/v1/models"], proc, timeout_s=startup_timeout_s)
        if not ready:
            return {
                "id": eid, "name": engine_meta.get("name", eid), "family": engine_meta.get("family", ""),
                "backend": engine_meta.get("backend", ""), "ok": False, "error": f"Server failed to start ({err})",
            }
        model_id = stack.get("model_id") or "default"
        measurer = measure_fn or _measure_chat_completion
        # Short warmup so JIT kernels / shader caches don't skew the timed run.
        try:
            measurer(spec["api_base"], model_id, "Say ok.", 8, timeout_s=request_timeout_s)
        except Exception:
            pass
        prompt = (_BENCH_SENTENCE * int(prof["prompt_repeat"])).strip()
        metrics = measurer(spec["api_base"], model_id, prompt, int(prof["max_tokens"]), timeout_s=request_timeout_s)
        log(
            f"  {engine_meta.get('name', eid)}: "
            f"{metrics['decode_tok_s']:.1f} tok/s decode, "
            f"{metrics['prefill_tok_s']:.1f} tok/s prompt"
        )
        return {
            "id": eid,
            "name": engine_meta.get("name", eid),
            "family": engine_meta.get("family", ""),
            "backend": engine_meta.get("backend", ""),
            "ok": True,
            "prefill_tok_s": metrics["prefill_tok_s"],
            "decode_tok_s": metrics["decode_tok_s"],
            "ttft_ms": metrics["ttft_ms"],
        }
    except Exception as e:
        return {
            "id": eid, "name": engine_meta.get("name", eid), "family": engine_meta.get("family", ""),
            "backend": engine_meta.get("backend", ""), "ok": False, "error": str(e) or e.__class__.__name__,
        }
    finally:
        _stop_process(proc, cleanup_cmd=spec.get("cleanup_cmd"), run_cmd=run_cmd)


def benchmark_engines(candidates, stack, paths, *, profile="balanced", log=lambda m: None,
                      on_progress=None, bench_one=None, **bench_kwargs):
    """Benchmark all installed candidate engines sequentially and pick the fastest winner."""
    if not candidates:
        raise RuntimeError("No candidate inference engines were installed to benchmark.")
    runner = bench_one or benchmark_single_engine
    raw = []
    n = len(candidates)
    for i, eng in enumerate(candidates):
        log(f"  benchmarking {eng.get('name', eng['id'])} ({i + 1}/{n})…")
        res = runner(eng, stack, paths, profile=profile, log=log, **bench_kwargs)
        raw.append(res)
        if not res.get("ok"):
            log(f"  {eng.get('name', eng['id'])} failed benchmark: {res.get('error', 'unknown error')}")
        if on_progress:
            on_progress(round((i + 1) / n, 3))

    winner_id, scored = score_results(raw, profile=profile)
    if not winner_id:
        reasons = "; ".join(f"{r['id']}: {r.get('error', 'failed')}" for r in scored)
        raise RuntimeError(f"All candidate inference engines failed benchmarking ({reasons})")
    win_row = next(r for r in scored if r["id"] == winner_id)
    log(
        f"  winner: {win_row['name']} ({win_row['decode_tok_s']:.1f} tok/s decode, "
        f"{win_row['prefill_tok_s']:.1f} tok/s prompt, profile={profile})"
    )
    return {
        "profile": profile,
        "winner": winner_id,
        "winner_name": win_row["name"],
        "winner_backend": win_row["backend"],
        "results": scored,
    }


def prune_losing_engines(winner_id, candidates, paths, *, keep_rocm_runtime=False, keep_cuda_runtime=True,
                         unused_gguf_paths=(), run_cmd=subprocess.run, log=lambda m: None):
    """Delete all non-winning candidate engine folders, their unused native model packs,
    and pulled Docker images / unused runtimes."""
    removed = []
    freed = 0
    winner_meta = next((c for c in candidates if c["id"] == winner_id), None)
    winner_dir = os.path.realpath(winner_meta["dir"]) if winner_meta and winner_meta.get("dir") else ""
    winner_model_dir = os.path.realpath(winner_meta["model_dir"]) if winner_meta and winner_meta.get("model_dir") else ""

    for eng in candidates:
        eid = eng["id"]
        if eid == winner_id:
            continue
        if eng.get("source") == "found":
            # Not Shiel's: only its empty work folder (engines/<id>) goes, never the engine's own files.
            wd = eng.get("dir") or ""
            if wd and os.path.isdir(wd) and os.path.realpath(wd) != winner_dir \
                    and os.path.realpath(os.path.dirname(eng.get("bin") or "")) != os.path.realpath(wd) \
                    and os.path.realpath(wd).startswith(os.path.realpath(os.path.join(paths["app_dir"], "engines")) + os.sep):
                shutil.rmtree(wd, ignore_errors=True)
            continue
        edir = eng.get("dir")
        if edir and os.path.isdir(edir) and os.path.realpath(edir) != winner_dir:
            sz = _dir_size(edir)
            shutil.rmtree(edir, ignore_errors=True)
            freed += sz
            removed.append(eid)
            log(f"  deleted slower engine {eng.get('name', eid)} ({round(sz / (1024 * 1024), 1)} MB freed)")
        # Also reclaim losing engine's native/converted model pack directory (e.g. .basalt / .strata / .rad)
        mdir = eng.get("model_dir")
        if mdir and os.path.isdir(mdir) and os.path.realpath(mdir) != winner_model_dir:
            # Never delete the top-level models/<model_id> folder — only per-engine subdirs under it.
            if os.path.basename(mdir) in ("strata", "basalt", "radiance"):
                sz = _dir_size(mdir)
                shutil.rmtree(mdir, ignore_errors=True)
                freed += sz
                removed.append(f"model-{eid}")
                log(f"  deleted unused {eng.get('name', eid)} model pack ({round(sz / (1024 ** 3), 2)} GiB freed)")
        if eng.get("mode") == "docker" and eng.get("pulled_image") and eng.get("docker_image"):
            # Only remove the Docker image if the winner doesn't use the same image.
            if not (winner_meta and winner_meta.get("docker_image") == eng.get("docker_image")):
                docker = eng.get("bin") or shutil.which("docker")
                if docker:
                    run_cmd([docker, "rmi", eng["docker_image"]], capture_output=True, check=False)
                    log(f"  removed unused Docker image {eng['docker_image']}")

    # If a non-llama engine won with its own self-contained native pack, remove temporary GGUF files
    # that setup downloaded solely to benchmark llama.cpp (never user-owned local GGUFs).
    if winner_meta and winner_meta.get("family") != "llama" and winner_meta.get("model_strategy") == "native_download":
        for gp in unused_gguf_paths or ():
            if gp and os.path.isfile(gp) and os.path.realpath(gp) != os.path.realpath(winner_meta.get("model_path") or ""):
                try:
                    sz = os.path.getsize(gp)
                    os.remove(gp)
                    freed += sz
                    removed.append(os.path.basename(gp))
                    log(f"  deleted unused benchmark GGUF {os.path.basename(gp)} ({round(sz / (1024 ** 3), 2)} GiB freed)")
                except OSError:
                    pass

    # Reclaim bundled ROCm runtime if the winning engine doesn't use ROCm and ComfyUI doesn't need it.
    if winner_meta and winner_meta.get("backend") != "rocm" and not keep_rocm_runtime:
        rocm_rt = os.path.join(paths["app_dir"], "runtimes", "rocm")
        if os.path.isdir(rocm_rt):
            sz = _dir_size(rocm_rt)
            shutil.rmtree(rocm_rt, ignore_errors=True)
            freed += sz
            removed.append("rocm-runtime")
            log(f"  removed unused bundled ROCm runtime ({round(sz / (1024 * 1024), 1)} MB freed)")

    if winner_meta and winner_meta.get("backend") != "cuda" and not keep_cuda_runtime:
        cuda_rt = os.path.join(paths["app_dir"], "runtimes", "cuda")
        if os.path.isdir(cuda_rt):
            sz = _dir_size(cuda_rt)
            shutil.rmtree(cuda_rt, ignore_errors=True)
            freed += sz
            removed.append("cuda-runtime")

    return {"kept": winner_id, "removed": removed, "freed_bytes": freed}
