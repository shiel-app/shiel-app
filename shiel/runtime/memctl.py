"""Cross-platform OS memory, VRAM, swap, and checkpoint controller for Shiel's runtime.

Provides:
  - Unified MemorySnapshot across macOS (Apple Silicon unified memory + Metal wired limit),
    Linux (RAM, swap/zram, NVIDIA/AMD dedicated VRAM), and Windows (RAM + dedicated VRAM only,
    strictly excluding WDDM shared system RAM).
  - Placement check `can_fit()` and load-mode sanitization `validate_load_mode()`.
  - Safe, non-throwing Linux reclaim/checkpoint primitives: cgroup v2 `memory.reclaim`,
    `process_madvise(..., MADV_PAGEOUT)` on anonymous private VMAs only (never file-backed
    GGUF/weights), and `cuda-checkpoint` suspend/resume.

Standard library only (plus `hostos` and `shiel.ops.sysstats`).
"""
from dataclasses import asdict, dataclass
import ctypes
import os
import re
import shutil
import subprocess
import sys

# Ensure repo root is importable when invoked standalone.
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import hostos  # noqa: E402
from shiel.ops import sysstats  # noqa: E402

_GIB = float(1024 ** 3)
_MADV_PAGEOUT = 21
_DEFAULT_METAL_FRACTION = 0.72
_DEFAULT_PAGE_SIZE = 4096

# Anonymous / model-weight file extensions that must never be MADV_PAGEOUT-targeted.
_WEIGHT_FILE_EXTS = (".gguf", ".safetensors", ".strata", ".basalt", ".rad", ".bin", ".pt", ".pth")


@dataclass
class MemorySnapshot:
    """Point-in-time host RAM, swap/zram, and GPU VRAM telemetry."""

    platform: str
    unified: bool
    total_ram_gb: float = 0.0
    used_ram_gb: float = 0.0
    avail_ram_gb: float = 0.0
    cached_gb: float = 0.0
    swap_total_gb: float = 0.0
    swap_used_gb: float = 0.0
    wired_gb: float = 0.0
    compressed_gb: float = 0.0
    vram_total_gb: float = 0.0
    vram_used_gb: float = 0.0
    vram_free_gb: float = 0.0
    metal_budget_gb: float = 0.0
    zram_gb: float = 0.0
    pressure: str = "ok"

    def to_dict(self):
        return asdict(self)


@dataclass
class ActionResult:
    """Outcome of a memory reclaim or GPU checkpoint action."""

    ok: bool
    action: str
    detail: str
    bytes_reclaimed: int = 0
    supported: bool = True

    def to_dict(self):
        return asdict(self)


def _current_platform():
    if hostos.IS_MAC:
        return "mac"
    if sys.platform == "win32":
        return "windows"
    return "linux"


def _run_cmd(args, timeout=3):
    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except (OSError, subprocess.SubprocessError):
        return -1, "", ""


def _windows_memory():
    """Query physical + pagefile memory via GlobalMemoryStatusEx on Windows."""
    if sys.platform != "win32":
        return None
    try:
        class _MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_uint32),
                ("dwMemoryLoad", ctypes.c_uint32),
                ("ullTotalPhys", ctypes.c_uint64),
                ("ullAvailPhys", ctypes.c_uint64),
                ("ullTotalPageFile", ctypes.c_uint64),
                ("ullAvailPageFile", ctypes.c_uint64),
                ("ullTotalVirtual", ctypes.c_uint64),
                ("ullAvailVirtual", ctypes.c_uint64),
                ("ullAvailExtendedVirtual", ctypes.c_uint64),
            ]

        st = _MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return None
        total = int(st.ullTotalPhys)
        avail = int(st.ullAvailPhys)
        swap_total = max(0, int(st.ullTotalPageFile) - total)
        swap_used = max(0, swap_total - max(0, int(st.ullAvailPageFile) - avail))
        return {
            "total": total,
            "used": max(0, total - avail),
            "avail": avail,
            "cached": 0,
            "swap_total": swap_total,
            "swap_used": swap_used,
        }
    except Exception:
        return None


_METAL_WORKING_SET = []  # cached MTLDevice.recommendedMaxWorkingSetSize (bytes), 0 when unreadable


def _metal_recommended_working_set_bytes():
    """`MTLDevice.recommendedMaxWorkingSetSize` of the default Metal device, or 0.

    This is the GPU working-set limit llama.cpp and other Metal engines actually get when
    `iogpu.wired_limit_mb` is unset (about 81% of RAM on a 64 GB M1 Max, not the 72% guess).
    Read once through the Objective-C runtime with ctypes, then cached.
    """
    if _METAL_WORKING_SET:
        return _METAL_WORKING_SET[0]
    value = 0
    if sys.platform == "darwin":
        try:
            metal = ctypes.CDLL("/System/Library/Frameworks/Metal.framework/Metal")
            objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
            metal.MTLCreateSystemDefaultDevice.restype = ctypes.c_void_p
            metal.MTLCreateSystemDefaultDevice.argtypes = []
            objc.sel_registerName.restype = ctypes.c_void_p
            objc.sel_registerName.argtypes = [ctypes.c_char_p]
            msg_u64 = ctypes.CFUNCTYPE(ctypes.c_uint64, ctypes.c_void_p, ctypes.c_void_p)(
                ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value)
            msg_void = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)(
                ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value)
            device = metal.MTLCreateSystemDefaultDevice()
            if device:
                try:
                    value = int(msg_u64(device, objc.sel_registerName(b"recommendedMaxWorkingSetSize")))
                finally:
                    msg_void(device, objc.sel_registerName(b"release"))
        except (OSError, AttributeError, TypeError, ValueError):
            value = 0
    _METAL_WORKING_SET.append(max(0, value))
    return _METAL_WORKING_SET[0]


def _mac_metal_budget_gb(total_ram_gb, sysctl_fn=None, metal_fn=None):
    """Return the macOS Metal GPU budget in GiB.

    Order: `iogpu.wired_limit_mb` when set; else the Metal device's
    `recommendedMaxWorkingSetSize` (`metal_fn`, defaulting to the real device only when
    `sysctl_fn` is not injected, so tests stay hermetic); else 72% of RAM.
    """
    mb = 0
    try:
        if sysctl_fn is not None:
            raw = sysctl_fn("iogpu.wired_limit_mb")
        else:
            rc, out, _ = _run_cmd(["sysctl", "-n", "iogpu.wired_limit_mb"])
            raw = out if rc == 0 else ""
        if raw is not None and str(raw).strip():
            mb = int(float(str(raw).strip()))
    except (ValueError, TypeError):
        mb = 0
    if mb > 0:
        return round(mb / 1024.0, 3)
    if metal_fn is None and sysctl_fn is None:
        metal_fn = _metal_recommended_working_set_bytes
    if metal_fn is not None:
        try:
            ws = int(metal_fn() or 0)
        except (OSError, TypeError, ValueError):
            ws = 0
        # Trust it only when plausible: no more than physical RAM.
        if ws > 0 and (total_ram_gb <= 0 or ws / _GIB <= float(total_ram_gb)):
            return round(ws / _GIB, 3)
    return round(_DEFAULT_METAL_FRACTION * max(0.0, float(total_ram_gb)), 3)


def detect_zram(swaps_path="/proc/swaps"):
    """Return total Linux zram swap capacity in GiB from `/proc/swaps`, or 0.0."""
    total_kb = 0
    try:
        with open(swaps_path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return 0.0
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 3:
            continue
        filename = parts[0].lower()
        if "zram" not in filename:
            continue
        try:
            total_kb += max(0, int(parts[2]))
        except ValueError:
            continue
    return round(total_kb / (1024.0 * 1024.0), 3)


def _compute_pressure(plat, unified, avail_ram_gb, swap_used_gb, wired_gb, metal_budget_gb, vram_total_gb, vram_free_gb):
    if unified:
        if (metal_budget_gb > 0 and wired_gb > 0.85 * metal_budget_gb) or avail_ram_gb < 2.0:
            return "critical"
        if (metal_budget_gb > 0 and wired_gb > 0.72 * metal_budget_gb) or avail_ram_gb < 5.0 or swap_used_gb > 8.0:
            return "tight"
        return "ok"
    if vram_total_gb > 0:
        if vram_free_gb < 1.0 or avail_ram_gb < 2.0:
            return "critical"
        if vram_free_gb < 3.0 or avail_ram_gb < 4.0:
            return "tight"
        return "ok"
    if avail_ram_gb < 2.0:
        return "critical"
    if avail_ram_gb < 4.0:
        return "tight"
    return "ok"


def _is_dedicated_gpu(gpu, plat):
    """Filter GPU entries so Windows WDDM shared memory is never treated as dedicated VRAM."""
    if not isinstance(gpu, dict):
        return False
    if gpu.get("shared") or gpu.get("is_shared") or gpu.get("wddm_shared"):
        return False
    mem_total = gpu.get("mem_total")
    if mem_total is None or float(mem_total) <= 0:
        return False
    if plat == "windows":
        name = str(gpu.get("name") or "").lower()
        if "microsoft basic" in name:
            return False
    return True


def snapshot(mem_fn=None, gpu_fn=None, *, platform_override=None, sysctl_fn=None, zram_fn=None):
    """Collect a cross-platform `MemorySnapshot`.

    `mem_fn` and `gpu_fn` default to `sysstats.memory` and `sysstats.gpus` and are
    injectable for deterministic testing.
    """
    plat = platform_override or _current_platform()
    unified = plat == "mac"

    mem = mem_fn() if mem_fn is not None else sysstats.memory()
    if mem is None and plat == "windows" and mem_fn is None:
        mem = _windows_memory()
    mem = mem or {}

    total_ram_gb = round(float(mem.get("total") or 0) / _GIB, 3)
    used_ram_gb = round(float(mem.get("used") or 0) / _GIB, 3)
    cached_gb = round(float(mem.get("cached") or 0) / _GIB, 3)
    if mem.get("avail") is not None:
        avail_ram_gb = round(max(0.0, float(mem["avail"]) / _GIB), 3)
    else:
        avail_ram_gb = round(max(0.0, total_ram_gb - used_ram_gb), 3)
    swap_total_gb = round(float(mem.get("swap_total") or 0) / _GIB, 3)
    swap_used_gb = round(float(mem.get("swap_used") or 0) / _GIB, 3)
    wired_gb = round(float(mem.get("wired") or 0) / _GIB, 3)
    compressed_gb = round(float(mem.get("compressed") or 0) / _GIB, 3)

    gpus = (gpu_fn() if gpu_fn is not None else sysstats.gpus()) or []

    metal_budget_gb = 0.0
    vram_total_gb = 0.0
    vram_used_gb = 0.0
    vram_free_gb = 0.0

    if unified:
        metal_budget_gb = _mac_metal_budget_gb(total_ram_gb, sysctl_fn=sysctl_fn)
        vram_total_gb = metal_budget_gb
        gpu_used_bytes = sum(float(g.get("mem_used") or 0) for g in gpus if isinstance(g, dict))
        vram_used_gb = round(gpu_used_bytes / _GIB, 3) if gpu_used_bytes > 0 else wired_gb
        vram_free_gb = round(max(0.0, vram_total_gb - max(vram_used_gb, wired_gb)), 3)
    else:
        ded = [g for g in gpus if _is_dedicated_gpu(g, plat)]
        if ded:
            vram_total_gb = round(sum(float(g.get("mem_total") or 0) for g in ded) / _GIB, 3)
            vram_used_gb = round(sum(float(g.get("mem_used") or 0) for g in ded) / _GIB, 3)
            if any(g.get("mem_free") is not None for g in ded):
                vram_free_gb = round(
                    sum(
                        float(g["mem_free"]) if g.get("mem_free") is not None
                        else max(0.0, float(g.get("mem_total") or 0) - float(g.get("mem_used") or 0))
                        for g in ded
                    ) / _GIB,
                    3,
                )
            else:
                vram_free_gb = round(max(0.0, vram_total_gb - vram_used_gb), 3)

    zram_gb = 0.0
    if plat == "linux":
        zram_gb = round(float(zram_fn() if zram_fn is not None else detect_zram()), 3)

    pressure = _compute_pressure(
        plat, unified, avail_ram_gb, swap_used_gb, wired_gb, metal_budget_gb, vram_total_gb, vram_free_gb
    )

    return MemorySnapshot(
        platform=plat,
        unified=unified,
        total_ram_gb=total_ram_gb,
        used_ram_gb=used_ram_gb,
        avail_ram_gb=avail_ram_gb,
        cached_gb=cached_gb,
        swap_total_gb=swap_total_gb,
        swap_used_gb=swap_used_gb,
        wired_gb=wired_gb,
        compressed_gb=compressed_gb,
        vram_total_gb=vram_total_gb,
        vram_used_gb=vram_used_gb,
        vram_free_gb=vram_free_gb,
        metal_budget_gb=metal_budget_gb,
        zram_gb=zram_gb,
        pressure=pressure,
    )


def can_fit(
    need_vram_gb,
    need_ram_gb=0.0,
    snap=None,
    safety_margin_gb=None,
    extra_used_vram_gb=0.0,
    extra_used_ram_gb=0.0,
    committed_vram_gb=0.0,
    committed_ram_gb=0.0,
    metal_fraction=None,
):
    """Determine whether a model requiring `(need_vram_gb, need_ram_gb)` fits safely.

    - `extra_used_*`: memory already claimed that `snap` can't show yet (a model still loading).
    - `committed_*`: everything the caller holds, loading ones included. `snap` may or may not
      show it (macOS unwires an idle model's buffers), so it is never added to measured usage:
      it only has to fit the capacity alongside the new need.
    - Unified memory (macOS): checks both `metal_fraction * metal_budget_gb` (default 0.85) minus the
      larger of wired and committed, and `avail_ram_gb + 0.8 * cached_gb - safety_margin`.
    - No dedicated GPU detected (`vram_total_gb` is 0, non-unified): VRAM needs, extras and
      commitments are charged to system RAM, so CPU-only hosts admit models that fit in RAM.
    - Discrete GPU (Linux/Windows): checks dedicated `vram_free_gb - vram_margin` and
      `avail_ram_gb - ram_margin`, then committed against the totals. On Windows, strictly uses
      dedicated VRAM and never counts WDDM shared system RAM as VRAM.

    Returns `(fits: bool, reason: str)`.
    """
    if snap is None:
        snap = snapshot()
    need_vram = max(0.0, float(need_vram_gb or 0.0))
    need_ram = max(0.0, float(need_ram_gb or 0.0))
    extra_vram = max(0.0, float(extra_used_vram_gb or 0.0))
    extra_ram = max(0.0, float(extra_used_ram_gb or 0.0))
    held_vram = max(0.0, float(committed_vram_gb or 0.0))
    held_ram = max(0.0, float(committed_ram_gb or 0.0))

    if snap.unified:
        margin = float(safety_margin_gb) if safety_margin_gb is not None else 2.0
        need = need_vram + need_ram
        pending = extra_vram + extra_ram
        in_use = max(snap.wired_gb + pending, held_vram + held_ram)
        try:
            frac = float(metal_fraction) if metal_fraction is not None else 0.85
        except (TypeError, ValueError):
            frac = 0.85
        frac = min(0.98, max(0.5, frac))
        metal_headroom = max(0.0, frac * snap.metal_budget_gb - in_use)
        if need > metal_headroom:
            return (
                False,
                f"requires {need:.2f} GB, exceeding Metal wired headroom ({metal_headroom:.2f} GB)",
            )
        ram_headroom = max(0.0, snap.avail_ram_gb + snap.cached_gb * 0.8 - margin - pending)
        if need > ram_headroom:
            return (
                False,
                f"requires {need:.2f} GB, exceeding available unified RAM ({ram_headroom:.2f} GB)",
            )
        return (
            True,
            f"fits unified memory ({need:.2f} GB <= {min(metal_headroom, ram_headroom):.2f} GB headroom)",
        )

    if snap.vram_total_gb <= 0:
        # No dedicated GPU was detected (CPU-only host, iGPU, or unreadable GPU): the model runs
        # from system RAM, so charge every VRAM figure against RAM instead of refusing outright.
        need_ram += need_vram
        extra_ram += extra_vram
        held_ram += held_vram
        need_vram = extra_vram = held_vram = 0.0

    vram_margin = float(safety_margin_gb) if safety_margin_gb is not None else 0.5
    ram_margin = float(safety_margin_gb) if safety_margin_gb is not None else 1.5

    vram_headroom = max(0.0, snap.vram_free_gb - vram_margin - extra_vram)
    if held_vram > 0:
        vram_headroom = min(vram_headroom, max(0.0, snap.vram_total_gb - vram_margin - held_vram))
    if need_vram > 0 and need_vram > vram_headroom:
        note = " (dedicated VRAM only; WDDM shared RAM excluded)" if snap.platform == "windows" else ""
        return (
            False,
            f"requires {need_vram:.2f} GB VRAM, exceeding free dedicated VRAM ({vram_headroom:.2f} GB){note}",
        )

    ram_headroom = max(0.0, snap.avail_ram_gb - ram_margin - extra_ram)
    if held_ram > 0:
        ram_headroom = min(ram_headroom, max(0.0, snap.total_ram_gb - ram_margin - held_ram))
    if need_ram > 0 and need_ram > ram_headroom:
        return (
            False,
            f"requires {need_ram:.2f} GB RAM, exceeding available system RAM ({ram_headroom:.2f} GB)",
        )

    return (
        True,
        f"fits discrete memory (VRAM {need_vram:.2f}/{vram_headroom:.2f} GB, "
        f"RAM {need_ram:.2f}/{ram_headroom:.2f} GB)",
    )


def validate_load_mode(mode, switchable=True, snap=None):
    """Validate and sanitize a model `load_mode`.

    Returns `(effective_mode, warning_or_none)`.
    Switchable models never allow `mlock` / `mmap+mlock` because locked pages cannot
    be reclaimed or paged out during multi-model swaps and risk system OOM.
    """
    m = str(mode or "mmap").strip().lower()
    if switchable and (m in ("mlock", "mmap+mlock") or "mlock" in m):
        return "mmap", "mlock disabled for switchable models to prevent OOM during hot-swap"
    if m == "dio":
        if snap is None or (snap.pressure == "ok" and snap.avail_ram_gb >= 16.0):
            return "dio", "dio bypasses OS page cache; mmap is recommended when ample RAM is available"
        return "dio", None
    if m not in ("mmap", "none", "dio", "mlock", "mmap+mlock"):
        return "mmap", f"unknown load_mode {mode!r}; falling back to mmap"
    return m, None


# ------------------------------------------------------------------ Linux cgroup v2 & pageout

def cgroup_path_for_pid(pid, proc_root="/proc", cgroup_root="/sys/fs/cgroup"):
    """Resolve the Linux cgroup v2 directory for `pid`, or None if unavailable."""
    try:
        cg_file = os.path.join(proc_root, str(int(pid)), "cgroup")
        with open(cg_file, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except (OSError, ValueError):
        return None

    rel = None
    for line in lines:
        # cgroup v2 unified hierarchy entry has hierarchy-ID 0 and empty controllers: "0::/..."
        parts = line.split(":", 2)
        if len(parts) == 3 and parts[0] == "0" and parts[1] == "":
            rel = parts[2].strip()
            break
    if rel is None:
        return None

    rel_clean = rel.lstrip("/")
    cand = os.path.join(cgroup_root, rel_clean) if rel_clean else cgroup_root
    if os.path.isdir(cand):
        return cand
    return None


def _read_int_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def cgroup_reclaim(pid, target_bytes, proc_root="/proc", cgroup_root="/sys/fs/cgroup"):
    """Ask Linux cgroup v2 `memory.reclaim` to reclaim `target_bytes` for `pid`'s cgroup."""
    cg_dir = cgroup_path_for_pid(pid, proc_root=proc_root, cgroup_root=cgroup_root)
    if not cg_dir:
        return ActionResult(
            ok=False,
            action="cgroup_reclaim",
            detail=f"cgroup v2 path not found for pid {pid}",
            supported=False,
        )
    reclaim_path = os.path.join(cg_dir, "memory.reclaim")
    if not os.path.exists(reclaim_path):
        return ActionResult(
            ok=False,
            action="cgroup_reclaim",
            detail=f"memory.reclaim not present in {cg_dir}",
            supported=False,
        )

    want = max(0, int(target_bytes or 0))
    current_path = os.path.join(cg_dir, "memory.current")
    before = _read_int_file(current_path)
    try:
        with open(reclaim_path, "w", encoding="utf-8") as f:
            f.write(str(want))
    except PermissionError as exc:
        return ActionResult(
            ok=False,
            action="cgroup_reclaim",
            detail=f"permission denied writing {reclaim_path}: {exc}",
            supported=False,
        )
    except OSError as exc:
        return ActionResult(
            ok=False,
            action="cgroup_reclaim",
            detail=f"failed writing {reclaim_path}: {exc}",
            supported=getattr(exc, "errno", None) not in (95, 2),  # EOPNOTSUPP, ENOENT
        )

    after = _read_int_file(current_path)
    reclaimed = max(0, before - after) if (before is not None and after is not None) else want
    return ActionResult(
        ok=True,
        action="cgroup_reclaim",
        detail=f"wrote {want} bytes to {reclaim_path}",
        bytes_reclaimed=reclaimed,
        supported=True,
    )


def parse_anonymous_vmas(maps_text, min_bytes=4 * 1024 * 1024):
    """Parse `/proc/<pid>/maps` and return `[(start_addr, length), ...]` for large anonymous rw-p VMAs.

    Explicitly skips any file-backed mappings (such as mmap'd `.gguf` / `.safetensors` weights,
    shared libraries, `[stack]`, `[vdso]`, `[vvar]`, and shared `rw-s` regions).
    """
    out = []
    min_len = max(1, int(min_bytes or 0))
    for line in (maps_text or "").splitlines():
        parts = line.split(None, 5)
        if len(parts) < 5:
            continue
        addr_range, perms, _offset, dev, inode = parts[:5]
        pathname = parts[5].strip() if len(parts) > 5 else ""

        if perms != "rw-p":
            continue
        if inode != "0" or dev not in ("00:00", "0:0"):
            continue
        if pathname:
            low = pathname.lower()
            if pathname.startswith("/") or any(low.endswith(ext) or ext in low for ext in _WEIGHT_FILE_EXTS):
                continue
            if not pathname.startswith("[anon") and pathname != "[heap]":
                continue

        lo_s, _, hi_s = addr_range.partition("-")
        try:
            start = int(lo_s, 16)
            end = int(hi_s, 16)
        except ValueError:
            continue
        length = end - start
        if length >= min_len:
            out.append((start, length))
    return out


class _IOVec(ctypes.Structure):
    _fields_ = [("iov_base", ctypes.c_void_p), ("iov_len", ctypes.c_size_t)]


def _linux_syscall_numbers():
    """Return `(SYS_pidfd_open, SYS_process_madvise)` for current Linux architecture."""
    # Linux unified syscall numbers (x86_64, aarch64, riscv64 all use 434 / 440 since 5.10+).
    return 434, 440


def advise_pageout(pid, max_bytes=None, maps_path=None):
    """Advise the Linux kernel to page out large anonymous private VMAs of `pid`.

    Never targets file-backed weight mappings (`.gguf`, `.safetensors`, etc.).
    Gracefully returns `supported=False` on non-Linux, older kernels, or `EPERM`.
    """
    if not sys.platform.startswith("linux"):
        return ActionResult(
            ok=False,
            action="advise_pageout",
            detail="process_madvise(MADV_PAGEOUT) is only supported on Linux",
            supported=False,
        )

    path = maps_path or f"/proc/{int(pid)}/maps"
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            maps_text = f.read()
    except OSError as exc:
        return ActionResult(
            ok=False,
            action="advise_pageout",
            detail=f"could not read {path}: {exc}",
            supported=True,
        )

    vmas = parse_anonymous_vmas(maps_text)
    if not vmas:
        return ActionResult(
            ok=True,
            action="advise_pageout",
            detail="no eligible anonymous VMAs found",
            bytes_reclaimed=0,
            supported=True,
        )

    if max_bytes is not None:
        budget = max(0, int(max_bytes))
        capped = []
        for start, length in vmas:
            if budget <= 0:
                break
            take = min(length, budget)
            take = (take // _DEFAULT_PAGE_SIZE) * _DEFAULT_PAGE_SIZE
            if take > 0:
                capped.append((start, take))
                budget -= take
        vmas = capped
        if not vmas:
            return ActionResult(
                ok=True,
                action="advise_pageout",
                detail="pageout budget exhausted",
                bytes_reclaimed=0,
                supported=True,
            )

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        syscall = libc.syscall
        syscall.restype = ctypes.c_long
    except (OSError, AttributeError) as exc:
        return ActionResult(
            ok=False,
            action="advise_pageout",
            detail=f"libc syscall unavailable: {exc}",
            supported=False,
        )

    sys_pidfd_open, sys_process_madvise = _linux_syscall_numbers()
    pidfd = syscall(ctypes.c_long(sys_pidfd_open), ctypes.c_int(int(pid)), ctypes.c_uint(0))
    if pidfd < 0:
        err = ctypes.get_errno()
        return ActionResult(
            ok=False,
            action="advise_pageout",
            detail=f"pidfd_open({pid}) failed: errno={err} ({os.strerror(err)})",
            supported=err not in (1, 38),  # EPERM=1, ENOSYS=38
        )

    reclaimed = 0
    try:
        # Process in chunks of at most 1024 iovecs (UIO_MAXIOV).
        for idx in range(0, len(vmas), 1024):
            chunk = vmas[idx:idx + 1024]
            arr_t = _IOVec * len(chunk)
            iovs = arr_t(*(_IOVec(ctypes.c_void_p(s), ctypes.c_size_t(ln)) for s, ln in chunk))
            ret = syscall(
                ctypes.c_long(sys_process_madvise),
                ctypes.c_int(int(pidfd)),
                ctypes.byref(iovs),
                ctypes.c_size_t(len(chunk)),
                ctypes.c_int(_MADV_PAGEOUT),
                ctypes.c_uint(0),
            )
            if ret < 0:
                err = ctypes.get_errno()
                return ActionResult(
                    ok=False,
                    action="advise_pageout",
                    detail=f"process_madvise(MADV_PAGEOUT) failed: errno={err} ({os.strerror(err)})",
                    bytes_reclaimed=reclaimed,
                    supported=err not in (1, 38, 22),  # EPERM, ENOSYS, EINVAL
                )
            reclaimed += int(ret)
    finally:
        try:
            os.close(int(pidfd))
        except OSError:
            pass

    return ActionResult(
        ok=True,
        action="advise_pageout",
        detail=f"advised MADV_PAGEOUT across {len(vmas)} anonymous VMA(s)",
        bytes_reclaimed=reclaimed,
        supported=True,
    )


# ------------------------------------------------------------------ NVIDIA cuda-checkpoint

def cuda_checkpoint_available(which_fn=None, nvidia_smi_fn=None):
    """Return True if `cuda-checkpoint` binary exists and NVIDIA driver major >= 570."""
    if which_fn is None and nvidia_smi_fn is None and not hostos.IS_LINUX:
        return False
    which = which_fn or shutil.which
    if not which("cuda-checkpoint"):
        return False

    try:
        if nvidia_smi_fn is not None:
            raw = nvidia_smi_fn()
        else:
            rc, out, _ = _run_cmd(
                ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"]
            )
            raw = out if rc == 0 else ""
    except Exception:
        return False

    for line in str(raw or "").splitlines():
        m = re.match(r"\s*(\d+)", line)
        if m and int(m.group(1)) >= 570:
            return True
    return False


def _run_checkpoint_step(cmd, run_fn):
    try:
        if run_fn is not None:
            res = run_fn(cmd)
        else:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
        rc = getattr(res, "returncode", res[0] if isinstance(res, tuple) else 0)
        out = getattr(res, "stdout", res[1] if isinstance(res, tuple) and len(res) > 1 else "")
        err = getattr(res, "stderr", res[2] if isinstance(res, tuple) and len(res) > 2 else "")
        return int(rc), str(out or "").strip(), str(err or "").strip(), True
    except FileNotFoundError as exc:
        return -1, "", str(exc), False
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", str(exc), True


def cuda_checkpoint_suspend(pid, run_fn=None):
    """Lock and checkpoint CUDA context for `pid` using `cuda-checkpoint`."""
    pid_s = str(int(pid))
    for step in ("lock", "checkpoint"):
        cmd = ["cuda-checkpoint", "--action", step, "--pid", pid_s]
        rc, out, err, found = _run_checkpoint_step(cmd, run_fn)
        if not found:
            return ActionResult(
                ok=False,
                action="cuda_checkpoint_suspend",
                detail=f"cuda-checkpoint binary not found: {err}",
                supported=False,
            )
        if rc != 0:
            return ActionResult(
                ok=False,
                action="cuda_checkpoint_suspend",
                detail=f"{step} failed (rc={rc}): {err or out}",
                supported=True,
            )
    return ActionResult(
        ok=True,
        action="cuda_checkpoint_suspend",
        detail=f"CUDA context locked and checkpointed for pid {pid_s}",
        supported=True,
    )


def cuda_checkpoint_resume(pid, run_fn=None):
    """Restore and unlock CUDA context for `pid` using `cuda-checkpoint`."""
    pid_s = str(int(pid))
    for step in ("restore", "unlock"):
        cmd = ["cuda-checkpoint", "--action", step, "--pid", pid_s]
        rc, out, err, found = _run_checkpoint_step(cmd, run_fn)
        if not found:
            return ActionResult(
                ok=False,
                action="cuda_checkpoint_resume",
                detail=f"cuda-checkpoint binary not found: {err}",
                supported=False,
            )
        if rc != 0:
            return ActionResult(
                ok=False,
                action="cuda_checkpoint_resume",
                detail=f"{step} failed (rc={rc}): {err or out}",
                supported=True,
            )
    return ActionResult(
        ok=True,
        action="cuda_checkpoint_resume",
        detail=f"CUDA context restored and unlocked for pid {pid_s}",
        supported=True,
    )


def prepare_sleep_reclaim(pid, target_bytes=None):
    """Reclaim or page out anonymous memory for a sleeping engine process.

    - Linux: tries cgroup v2 `memory.reclaim` first, then falls back to `advise_pageout`.
    - macOS: returns an advisory result explaining UBC page-cache retention.
    """
    if hostos.IS_MAC:
        return ActionResult(
            ok=True,
            action="prepare_sleep_reclaim",
            detail="macOS UBC retains mmap weights in page cache; kernel compressor manages inactive pages",
            bytes_reclaimed=0,
            supported=True,
        )
    if hostos.IS_LINUX or sys.platform.startswith("linux"):
        want = int(target_bytes) if target_bytes is not None else 1024 ** 3
        cg_res = cgroup_reclaim(pid, want)
        if cg_res.ok:
            return cg_res
        return advise_pageout(pid, max_bytes=target_bytes)
    return ActionResult(
        ok=False,
        action="prepare_sleep_reclaim",
        detail=f"sleep reclaim unsupported on platform {sys.platform}",
        supported=False,
    )
